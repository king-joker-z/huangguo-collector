"""写真采集：分类扫描、套图下载、CBZ 合并、失败重试与定时任务。"""
from __future__ import annotations

import copy
import io
import logging
import os
import re
import shutil
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait
from pathlib import Path
from queue import Empty, Full, Queue
from typing import Any

from PIL import Image, ImageOps

from .adapters.danryoku import DanryokuPhotoScraper
from .adapters.wnacg_cosplay import WnacgCosplayPhotoScraper
from .adapters.xiuren import XiurenError, XiurenPhotoScraper
from .config import COVERS_DIR, PHOTO_SOURCES
from .db import Database, now_str
from .domain.progress import (
    ACTIVE_STATES, TERMINAL_TTL_SECONDS, attach_progress, progress_from_job,
)
from .job_registry import JobRegistry
from .photo_db import PhotoStore
from .photos_cbz import page_count as cbz_page_count
from .photos_cbz import write_cbz_from_files
from .settings import Settings

logger = logging.getLogger(__name__)

PHOTO_SCRAPERS = {
    "xiuren": XiurenPhotoScraper,
    "danryoku": DanryokuPhotoScraper,
    "wnacg_cos": WnacgCosplayPhotoScraper,
}


def _safe_name(value: str, limit: int = 120) -> str:
    text = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", str(value or "")).strip(" .")
    text = re.sub(r"\s+", " ", text)
    return (text[:limit].rstrip(" .") or "未命名")


# 写真四个子任务的展示顺序 = 任务中心的状态优先级（P0-4）。
PHOTO_KIND_ORDER = (("scan", "扫描"), ("collect", "采集"), ("merge", "合并"), ("tag", "标签"))


def photo_progress_summary(status: dict) -> dict:
    """写真页与任务中心共用同一份状态映射。

    以前任务中心只看 ``collect``：扫描、合并、标签在跑时显示「空闲」，
    点进写真页却能看到任务在跑；有采集又有合并时又只显示采集。
    现在按 scan > collect > merge > tag 取第一个在跑的任务，都不在跑时取最近
    结束的那个，字段名保持 ``photo_state`` 不变（旧前端不用改）。
    """
    status = status or {}
    jobs = {key: (status.get(key) or {}) for key, _ in PHOTO_KIND_ORDER}
    kind = label = ""
    for key, name in PHOTO_KIND_ORDER:
        if str(jobs[key].get("state") or "") == "running":
            kind, label = key, name
            break
    if not kind:
        finished = ""
        for key, name in PHOTO_KIND_ORDER:
            stamp = str(jobs[key].get("finished_at") or "")
            if stamp and stamp >= finished:
                finished, kind, label = stamp, key, name
    job = jobs.get(kind) or {}
    return {
        "photo_kind": kind,
        "photo_label": label,
        "photo_state": str(job.get("state") or "idle"),
        "photo_phase": str(job.get("phase") or ""),
        "photo_progress": job.get("progress") or {},
        "photo_message": str(job.get("message") or ""),
        "photo_merge_state": str((jobs.get("merge") or {}).get("state") or "idle"),
        "photo_queue": int(status.get("queue") or 0),
        "photo_merge_queue": int(status.get("merge_queue") or 0),
    }


class PhotoManager:
    def __init__(self, db: Database, settings: Settings,
                 scraper: XiurenPhotoScraper | None = None,
                 scrapers: dict[str, object] | None = None) -> None:
        self.db = db
        self.settings = settings
        # 懒加载：PhotoStore / JobRegistry 的构造会执行 DDL；
        # 放到真正访问或 start_restored() 时再建，import 模块不写真实库。
        self._store: PhotoStore | None = None
        self._registry: JobRegistry | None = None
        if scrapers:
            self.scrapers = dict(scrapers)
        elif scraper is not None:
            # 单测/自定义注入：只保留这一个源，避免测试意外联网抓其它站点。
            key = str(getattr(scraper, "source", "") or "xiuren")
            self.scrapers = {key: scraper}
        else:
            self.scrapers = {key: cls(settings) for key, cls in PHOTO_SCRAPERS.items()}
        self.scraper = self.scrapers.get("xiuren") or next(iter(self.scrapers.values()))
        self._nav_retry_lock = threading.Lock()
        self._nav_retry_at: dict[str, float] = {}
        self.lock = threading.RLock()
        self.queue: list[int] = []
        self.force_ids: set[int] = set()
        # F01：正在采集的套图（_collect_one 进行中）。入队时连同 queue /
        # merge_queue / merge_active / 库状态一起检查，同一套图不得重复入队；
        # 两个 worker 也不得共用同一工作目录（工作目录按套图隔离，见 _collect_one）。
        self._collecting: set[int] = set()
        # F04：停止代次。stop_collect 只动 _collect_epoch；合并是独立的
        # _merge_epoch，由 stop_merge 单独停。在跑的 _collect_one/_merge_one
        # 按进入时记下的代次比对，代次变了就中断；worker 循环也不再取新任务。
        # start_collect 不清代次——旧 worker 靠代次自行退出，退出时若队列里有
        # 停止后新入队的任务，由 finally 重启一个新 worker 来消费。
        self._collect_epoch = 0
        self._merge_epoch = 0
        self.worker: threading.Thread | None = None
        self.merge_queue: list[int] = []
        self.merge_active: set[int] = set()
        # 正在合并占用的目标路径：防止两本同名套图并发合并写到同一个 .cbz。
        self._merge_targets: set[str] = set()
        self.merge_worker: threading.Thread | None = None
        self.stop_event = threading.Event()
        # B11：worker 级取消标志。pool.shutdown(wait=False) 之后线程池里已提交的
        # 任务还会继续跑完，回调回来时这一代结果已经作废；靠这个标志让 worker
        # 每轮循环都能立刻看到「该收工了」，进程退出时不再继续写库。
        self._collect_cancelled = threading.Event()
        self._merge_cancelled = threading.Event()
        self.scan_stop = threading.Event()
        self.tag_stop = threading.Event()
        self.scan_job = self._job("扫描写真分类")
        self.collect_job = self._job("采集写真套图")
        self.merge_job = self._job("合并写真 CBZ")
        self.tag_job = self._job("同步写真标签")
        # 阶段 2：任务状态落库，容器重建后任务中心还能看到「上次中断」。
        # 注意：构造器保持纯对象语义，不再写库/起线程。中断标记、队列恢复
        # 统一放到 start_restored()，由 lifespan 调用；否则任何 import/测试
        # 都会把正在运行的任务标成中断，甚至开始下载上次的队列。
        self._restore_done = False
        self._registry_stop = threading.Event()
        self._registry_thread: threading.Thread | None = None
        self.cover_dir = COVERS_DIR / "photos"
        self.cover_dir.mkdir(parents=True, exist_ok=True)

    @property
    def store(self) -> PhotoStore:
        """懒加载写真表；构造 PhotoManager 本身不执行 DDL。"""
        if self._store is None:
            self._store = PhotoStore(self.db)
        return self._store

    @property
    def registry(self) -> JobRegistry:
        """懒加载任务注册表；构造 PhotoManager 本身不执行 DDL。"""
        if self._registry is None:
            self._registry = JobRegistry(self.db)
        return self._registry

    def start_restored(self) -> None:
        """启动期的恢复入口（lifespan 调用，且只执行一次）。

        构造 PhotoManager 本身不产生副作用；这里才：
        - 把上次中断的 downloading 套图放回 queued；
        - 把上次没跑完的任务标成中断；
        - 恢复最近快照供任务中心展示；
        - 恢复上次排队/合并中的套图并启动 worker。
        """
        if self._restore_done:
            return
        self._restore_done = True
        self.store.recover_pending()
        self.registry.mark_interrupted()
        self._restore_last_snapshots()
        self._restore_pending()

    # ---------------------------------------------------------- job registry
    def _restore_last_snapshots(self) -> None:
        """从 jobs 表恢复最近一次任务快照（只用于展示，不自动续跑）。

        扫描没有断点续跑：重启后显示成「已中断」，用户看得到上次跑到哪，
        而不是任务凭空消失。采集/合并的真实续跑仍由 _restore_pending 负责。
        """
        targets = {
            "scan": self.scan_job, "collect": self.collect_job,
            "merge": self.merge_job, "tag": self.tag_job,
        }
        for kind, job in targets.items():
            try:
                row = self.registry.get("photo", kind)
            except Exception:
                logger.debug("读取写真任务快照失败 kind=%s", kind, exc_info=True)
                continue
            progress = (row or {}).get("progress") or {}
            state = str(progress.get("state") or "")
            if not progress or not state or state == "idle":
                continue
            finished_at = str(progress.get("finished_at") or (row or {}).get("finished_at") or "")
            if state not in ACTIVE_STATES and not self._recent(finished_at):
                # 陈年快照不搬回来，否则任务中心会一直挂着上周的「完成」。
                continue
            job.update(
                state=state,
                phase=str(progress.get("phase") or ""),
                message=str(progress.get("message") or ""),
                done=int(progress.get("done") or 0),
                total=int(progress.get("total") or 0),
                unit=str(progress.get("unit") or ""),
                failed=int(progress.get("failed") or 0),
                sub_done=int(progress.get("sub_done") or 0),
                sub_total=int(progress.get("sub_total") or 0),
                sub_unit=str(progress.get("sub_unit") or ""),
                started_at=str(progress.get("started_at") or ""),
                updated_at=str(progress.get("updated_at") or ""),
                finished_at=str(progress.get("finished_at") or (row or {}).get("finished_at") or ""),
                current="",
            )

    @staticmethod
    def _recent(stamp: str) -> bool:
        """finished_at 是否还在终态展示窗口内（默认 10 分钟）。"""
        try:
            from datetime import datetime

            when = datetime.strptime(str(stamp or ""), "%Y-%m-%d %H:%M:%S")
        except (TypeError, ValueError):
            return False
        return (datetime.now() - when).total_seconds() <= TERMINAL_TTL_SECONDS

    def _ensure_registry_thread(self) -> None:
        """第一次真正开始任务时才启动落库线程（空跑的实例不占线程、不写库）。"""
        if self._registry_thread and self._registry_thread.is_alive():
            return
        self._registry_stop.clear()
        self._registry_thread = threading.Thread(
            target=self._registry_loop, name="photo-jobs", daemon=True
        )
        self._registry_thread.start()

    def _registry_loop(self) -> None:
        while not self._registry_stop.wait(2.0):
            try:
                self._publish_jobs()
            except Exception:
                logger.debug("写真任务状态落库失败", exc_info=True)

    def _publish_jobs(self) -> None:
        with self.lock:
            snapshots = {
                "scan": dict(self.scan_job),
                "collect": dict(self.collect_job),
                "merge": dict(self.merge_job),
                "tag": dict(self.tag_job),
            }
            queue_sizes = {"collect": len(self.queue), "merge": len(self.merge_queue)}
        for kind, job in snapshots.items():
            progress = progress_from_job(job).to_dict()
            if str(progress.get("state") or "") == "idle":
                # 没跑过的任务不落库；否则「最近任务」会被 4 条空任务占满。
                continue
            self.registry.publish(
                "photo", kind, progress,
                title=str(job.get("name") or kind), group="photo",
                payload={"queue": queue_sizes.get(kind, 0)},
            )

    def shutdown(self) -> None:
        """进程退出：停掉落库线程，并把当前快照最后一次写进库。"""
        # B11：先把两个 worker 的取消标志打上，让它们下一轮循环就退出，
        # 不要在进程收尾阶段继续提交任务/写库。
        self._collect_cancelled.set()
        self._merge_cancelled.set()
        self._registry_stop.set()
        thread = self._registry_thread
        if thread and thread.is_alive():
            thread.join(timeout=1.5)
        try:
            self._publish_jobs()
        except Exception:
            logger.debug("退出前写任务快照失败", exc_info=True)

    def _restore_pending(self) -> None:
        """把上次进程留下的下载/合并队列恢复出来，避免重启后要用户重新添加。"""
        queued = self.store.list_ids_by_state("queued")
        merging = self.store.list_ids_by_state("merging")
        if queued:
            self.queue = queued
            self.collect_job = self._job("采集写真套图")
            self.collect_job.update(
                state="running", total=len(queued), started_at=now_str(), unit="本",
                current=f"已恢复下载队列：{len(queued)} 本",
            )
            self.worker = threading.Thread(target=self._collect_worker, name="photo-collect", daemon=True)
            self.worker.start()
            logger.info("恢复写真下载队列 %d 本", len(queued))
        if merging:
            self.merge_queue = merging
            self.merge_job = self._job("合并写真 CBZ")
            self.merge_job.update(
                state="running", total=len(merging), started_at=now_str(), unit="本",
                current=f"已恢复合并队列：{len(merging)} 本",
            )
            self.merge_worker = threading.Thread(target=self._merge_worker, name="photo-merge", daemon=True)
            self.merge_worker.start()
            logger.info("恢复写真合并队列 %d 本", len(merging))
        if queued or merging:
            self._ensure_registry_thread()

    @staticmethod
    def _job(name: str) -> dict:
        """任务状态字典。

        进度字段遵循 app/domain/progress.py 的契约：
        - ``state/phase/done/total/unit/failed`` 是整体进度；
        - ``sub_done/sub_total/sub_unit`` 是「当前子项」（当前分类的页 / 当前套图的图片）；
        - ``total=0`` 表示总量未知，对外会转成 None，前端画 indeterminate。
        旧字段（page/pages/current/current_done/current_total）保留，兼容旧前端。
        """
        return {
            "name": name, "state": "idle", "phase": "", "message": "",
            "total": 0, "done": 0, "unit": "", "failed": 0,
            "sub_done": 0, "sub_total": 0, "sub_unit": "",
            "current": "", "page": 0, "pages": 0, "new": 0,
            "found": 0, "started_at": "", "updated_at": "", "finished_at": "",
            "errors": [], "active": 0, "stopping": False, "logs": [],
            "current_done": 0, "current_total": 0,
            # 扫描两阶段：list=翻列表页，detail=逐本抓详情/标签
            "cats_done": 0, "cats_total": 0, "pages_done": 0,
            # 采集并行时每本自己的进度：{set_id: {id,title,done,total,state}}
            "sets": {},
        }

    # ------------------------------------------------------------------ paths
    @property
    def root(self) -> Path:
        """写真独立根目录：优先取 photo 分区的 download_root，未设置才回退全局。

        ``status()`` 会被前端每 1~5 秒轮询一次，旧实现每次都 ``settings.root_for``
        （里面 mkdir）+ ``path.mkdir``，等于每次轮询两次建目录系统调用。这里缓存
        15 秒并只在目录不存在时 mkdir，省掉高频磁盘操作。
        """
        raw = str(self.settings.get("photo_subdir", "写真", group="photo") or "").strip()
        cache = getattr(self, "_root_cache", None)
        now = time.monotonic()
        if cache and cache[0] == raw and now - cache[1] < 15:
            return cache[2]
        base = self.settings.root_for("photo")
        path = base / _safe_name(raw, 60) if raw else base
        if not path.exists():
            path.mkdir(parents=True, exist_ok=True)
        self._root_cache = (raw, now, path)
        return path

    # ----------------------------------------------------------------- status
    def status(self) -> dict:
        with self.lock:
            collect = copy.deepcopy(self.collect_job)
            collect["queue"] = len(self.queue)
            merge = copy.deepcopy(self.merge_job)
            merge["queue"] = len(self.merge_queue)
            return {
                # 每个 job 都带一份统一契约（progress），旧字段保持不变。
                "scan": attach_progress(copy.deepcopy(self.scan_job)),
                "collect": attach_progress(collect, unit="本"),
                "merge": attach_progress(merge, unit="本"),
                "tag": attach_progress(copy.deepcopy(self.tag_job), unit="本"),
                "queue": len(self.queue),
                "merge_queue": len(self.merge_queue),
                "root": str(self.root),
                "sources": self.source_summary(ttl=10),
                "stats": self.photo_stats(ttl=10),
            }

    def busy(self) -> bool:
        with self.lock:
            return (
                self.scan_job["state"] == "running"
                or self.collect_job["state"] == "running"
                or self.merge_job["state"] == "running"
                or self.tag_job["state"] == "running"
                or bool(self.queue)
                or bool(self.merge_queue)
            )

    def _log(self, job: dict, message: str, level: str = "info") -> None:
        line = f"{now_str()} {message}"
        with self.lock:
            job["logs"] = (job.get("logs") or [])[-39:] + [line]
            job["message"] = message
            job["updated_at"] = now_str()
        getattr(logger, level if level in ("info", "warning", "error") else "info")(message)

    @staticmethod
    def _touch(job: dict) -> None:
        """进度有变化时更新时间戳，前端据此区分「慢」和「卡住」。"""
        job["updated_at"] = now_str()

    # ------------------------------------------------------------------- nav
    def scraper_for(self, source: str):
        """按套图/分类所属 source 取适配器；未知 source 回退到第一个源。"""
        key = str(source or "")
        return self.scrapers.get(key) or self.scraper

    @staticmethod
    def _fetch_detail(scraper, url: str, summary: bool = False) -> dict:
        """优先用适配器的轻量详情接口。

        Wnacg Cosplay 的完整详情要再打开阅读器拿几十张 page_url；扫描时勾选
        「同步详情」如果对几万本都走完整详情，会把阅读器也翻一遍。这里让
        ``fetch_summary`` 只读详情页，真正采集仍走 ``fetch_detail``。
        """
        if summary:
            light = getattr(scraper, "fetch_summary", None)
            # 只认适配器自己实现的绑定方法；Mock 会自动生成任意属性，
            # 不能把 Mock 的 fetch_summary 当成真接口调用。
            if callable(light) and getattr(light, "__self__", None) is scraper:
                return light(url)
        return scraper.fetch_detail(url)

    def sources(self) -> list[dict]:
        out: list[dict] = []
        for key, scraper in self.scrapers.items():
            meta = PHOTO_SOURCES.get(key) or {}
            out.append({
                "key": str(key),
                "label": str(meta.get("label") or key),
                "base": str(getattr(scraper, "site_base", "") or meta.get("base") or ""),
            })
        return out

    def source_summary(self, ttl: float = 10.0) -> list[dict]:
        out = self.sources()
        for item in out:
            stat = self.photo_stats(ttl=ttl, source=item["key"])
            item["total"] = int(stat.get("total") or 0)
            item["done"] = int(stat.get("done") or 0)
        return out

    def refresh_nav(self, source: str = "") -> list[dict]:
        targets = [str(source)] if source else list(self.scrapers)
        errors: list[str] = []
        for key in targets:
            scraper = self.scrapers.get(key)
            if not scraper:
                errors.append(f"{key}：未注册适配器")
                continue
            try:
                items = scraper.fetch_nav()
                self.store.replace_categories(items, key)
                with self._nav_retry_lock:
                    self._nav_retry_at.pop(key, None)
            except Exception as exc:
                label = str((PHOTO_SOURCES.get(key) or {}).get("label") or key)
                logger.warning("写真站点 %s 分类刷新失败：%s", key, exc)
                errors.append(f"{label}：{str(exc)[:160]}")
                with self._nav_retry_lock:
                    self._nav_retry_at[key] = time.time()
        if errors and len(errors) >= len(targets):
            raise XiurenError("；".join(errors))
        if errors:
            logger.warning("部分写真站点分类刷新失败：%s", "；".join(errors))
        return self.store.categories(source=source)

    def ensure_nav(self) -> list[dict]:
        cats = self.store.categories()
        if cats:
            # 新站点接入后老库只有秀人网的分类：只补缺失的源，不整树重拉。
            missing = [
                key for key in self.scrapers
                if not any(str(item.get("source")) == key for item in cats)
            ]
            for key in missing:
                # 站点被 Cloudflare 拦/断网时，10 分钟内不再自动重试，避免每次开页都卡住。
                with self._nav_retry_lock:
                    failed_at = self._nav_retry_at.get(key, 0.0)
                if time.time() - failed_at < 600:
                    continue
                try:
                    self.refresh_nav(key)
                except Exception as exc:
                    logger.warning("写真站点 %s 首次拉取分类失败：%s", key, exc)
                    with self._nav_retry_lock:
                        self._nav_retry_at[key] = time.time()
            return self.store.categories()
        with self._nav_retry_lock:
            retryable = [
                key for key in self.scrapers
                if time.time() - self._nav_retry_at.get(key, 0.0) >= 600
            ]
        if not retryable:
            return cats
        self.refresh_nav()
        return self.store.categories()

    # ------------------------------------------------------------------ scan
    def start_scan(self, categories: list[str] | None = None, pages: int = 0,
                   details: bool = False, auto_collect: bool = False,
                   incremental: bool = False,
                   exclude: list[str] | None = None) -> tuple[bool, str]:
        with self.lock:
            if self.scan_job["state"] == "running":
                return False, "写真扫描已在进行中"
            self.scan_stop.clear()
            self.scan_job = self._job("扫描写真分类")
            self.scan_job.update(state="running", started_at=now_str())
        thread = threading.Thread(
            target=self._scan_worker,
            args=(categories or [], pages, details, auto_collect, incremental, exclude),
            name="photo-scan", daemon=True,
        )
        thread.start()
        self._ensure_registry_thread()
        return True, "已开始扫描写真分类"

    def hidden_categories(self) -> set[str]:
        """写真页和设置里不展示的分类；隐藏一级分组会连同子分类一起隐藏。"""
        raw = self.settings.get("photo_hide_categories", "", group="photo") or ""
        values = raw if isinstance(raw, (list, tuple, set)) else str(raw).replace("\n", ",").replace("，", ",").split(",")
        keys = {str(item).strip() for item in values if str(item).strip()}
        if keys:
            cats = self.store.category_relations()
            for item in cats:
                if str(item.get("key")) in keys and item.get("kind") == "group":
                    keys.update(
                        str(child.get("key")) for child in cats
                        if str(child.get("parent_key") or "") == str(item.get("key"))
                    )
        return keys

    def photo_stats(self, ttl: float = 10.0, source: str = "") -> dict:
        return self.store.stats(ttl=ttl, source=source, exclude_categories=self.hidden_categories())

    def _scan_excluded(self, exclude: list[str] | None = None,
                       expand_groups: bool = False) -> set[str]:
        """全量扫描要跳过的分类：全局排除 + 当前任务额外排除。"""
        if exclude is None:
            values: list = []
        elif isinstance(exclude, (list, tuple, set)):
            values = list(exclude)
        else:
            values = [exclude]
        raw = self.settings.get("photo_scan_exclude", "", group="photo") or ""
        if isinstance(raw, (list, tuple, set)):
            values.extend(raw)
        else:
            values.extend(str(raw).replace("\n", ",").replace("，", ",").split(","))
        keys = {str(item).strip() for item in values if str(item).strip()}
        if expand_groups and keys:
            cats = self.store.categories()
            for item in cats:
                if str(item.get("key")) in keys and item.get("kind") == "group":
                    keys.update(
                        str(child.get("key")) for child in cats
                        if str(child.get("parent_key") or "") == str(item.get("key"))
                    )
        return keys

    def _scan_worker(self, categories: list[str], pages: int, details: bool,
                     auto_collect: bool, incremental: bool,
                     exclude: list[str] | None = None) -> None:
        """扫描列表；details=True 时边翻页边抓新增套图的详情/标签。

        - 整体 ``done/total`` 仍是列表页进度；总页数未知时 ``total=0``，前端画
          indeterminate。当前分类的页码走 ``page/pages``（``sub_done/sub_total``）。
        - 详情不再等全部分类扫完才另起一轮：每页入库的新套图会立刻进入详情队列，
          由 ``photo_detail_workers`` 个线程并行消费，和后面的列表页重叠执行。
          详情进度写在 ``detail_done/detail_total/detail_failed``，不再把扫描整体
          进度切到第二个阶段，避免用户看到「扫完一遍再扫一遍」。
        """
        job = self.scan_job
        detail_queue: Queue | None = None
        detail_threads: list[threading.Thread] = []

        def finish_detail_pipeline() -> None:
            """列表扫完后等详情队列消费完；停止时尽快收线程。"""
            nonlocal detail_queue
            queue = detail_queue
            threads = list(detail_threads)
            if queue is None:
                return
            detail_queue = None
            detail_threads.clear()
            if not self.scan_stop.is_set():
                # 每个消费者一个哨兵：FIFO 下所有详情项都在哨兵之前，不会被漏掉。
                for _ in threads:
                    while True:
                        try:
                            queue.put(None, timeout=0.2)
                            break
                        except Full:
                            if self.scan_stop.is_set():
                                break
                    if self.scan_stop.is_set():
                        break
            timeout = 5 if self.scan_stop.is_set() else None
            for thread in threads:
                thread.join(timeout=timeout)
                if thread.is_alive():
                    logger.warning("写真详情队列线程未能在停止后退出")

        def enqueue_details(ids: list[int]) -> None:
            """把本页新增套图放进详情队列；队满时反压列表扫描，不堆上万 future。"""
            queue = detail_queue
            if queue is None:
                return
            for set_id in ids:
                if self.scan_stop.is_set():
                    return
                with self.lock:
                    job["detail_total"] = int(job.get("detail_total") or 0) + 1
                    job["updated_at"] = now_str()
                while True:
                    try:
                        queue.put(int(set_id), timeout=0.2)
                        break
                    except Full:
                        if self.scan_stop.is_set():
                            return

        if details:
            workers = self._photo_detail_workers()
            detail_queue = Queue(maxsize=max(16, workers * 8))
            for index in range(workers):
                thread = threading.Thread(
                    target=self._scan_detail_consumer,
                    args=(detail_queue, job),
                    name=f"photo-scan-detail-{index + 1}",
                    daemon=True,
                )
                thread.start()
                detail_threads.append(thread)

        heartbeat_stop = threading.Event()

        def _heartbeat_loop() -> None:
            # 列表页或详情页卡在网络上时，至少每 20 秒留一行日志，配合前端
            # updated_at 的「上游可能较慢」判断，避免看起来完全没动静。
            while not heartbeat_stop.wait(20):
                with self.lock:
                    if job.get("state") != "running":
                        return
                    current = str(job.get("current") or job.get("message") or "")
                    done = int(job.get("done") or 0)
                    total = int(job.get("total") or 0)
                    new_count = int(job.get("new") or 0)
                    detail_done = int(job.get("detail_done") or 0)
                    detail_total = int(job.get("detail_total") or 0)
                logger.info(
                    "写真扫描心跳：%s（%s/%s 页，新增 %s 本，标签 %s/%s，任务仍在运行）",
                    current, done, total, new_count, detail_done, detail_total,
                )

        heartbeat = threading.Thread(
            target=_heartbeat_loop, name="photo-scan-heartbeat", daemon=True,
        )
        heartbeat.start()
        new_ids: list[int] = []
        try:
            self.ensure_nav()
            leaves = self.store.leaf_categories(categories)
            skipped = 0
            if not categories:
                excluded = self._scan_excluded(exclude)
                if excluded:
                    before = len(leaves)
                    leaves = [
                        cat for cat in leaves
                        if str(cat.get("key")) not in excluded
                        and str(cat.get("parent_key") or "") not in excluded
                    ]
                    skipped = before - len(leaves)
            if not leaves:
                raise XiurenError("排除分类后没有可扫描的分类")
            max_pages = int(pages or self.settings.get_int("photo_max_pages", 0, group="photo") or 0)
            if incremental and not max_pages:
                max_pages = 1
            # 上一次扫描记录在每个分类上的总页数：只知道这些，未知的分类会让整轮
            # 标记为「总量未知」，而不是用一个猜出来的分母画假进度。
            known_pages = {
                str(item.get("key")): int(item.get("total_pages") or 0)
                for item in self.store.categories()
            }
            plan: list[dict] = []
            unknown_total = False
            estimated_total = 0
            for cat in leaves:
                known = known_pages.get(str(cat.get("key"))) or 0
                if max_pages:
                    expected = min(known, max_pages) if known else max_pages
                else:
                    expected = known
                    if not expected:
                        unknown_total = True
                plan.append({"cat": cat, "expected": expected})
                estimated_total += expected
            with self.lock:
                job["phase"] = "list"
                job["unit"] = "页"
                job["sub_unit"] = "页"
                job["cats_total"] = len(leaves)
                job["cats_done"] = 0
                job["done"] = 0
                job["pages_total"] = 0 if unknown_total else estimated_total
                job["total"] = 0 if unknown_total else estimated_total
                job["page"] = 0
                job["pages"] = 0
                job["sub_done"] = 0
                job["sub_total"] = 0
                job["detail_done"] = 0
                job["detail_total"] = 0
                job["detail_failed"] = 0
                job["message"] = (
                    f"开始扫描 {len(leaves)} 个分类"
                    + ("" if unknown_total else f"，约 {estimated_total} 页")
                )
                job["updated_at"] = now_str()
            if skipped:
                self._log(job, f"已跳过 {skipped} 个排除分类")
            failed_cats = 0
            pages_done = 0
            total_cats = len(plan)
            for index, item in enumerate(plan):
                cat = item["cat"]
                remaining = sum(max(0, other["expected"]) for other in plan[index + 1:])
                if self.scan_stop.is_set():
                    raise XiurenError("扫描已停止")
                self._log(job, f"扫描分类 {index + 1}/{total_cats}：{cat['label']}")
                with self.lock:
                    job["current"] = str(cat["label"])
                    job["cats_done"] = index
                    job["sub_done"] = 0
                    job["sub_total"] = item["expected"]
                    job["updated_at"] = now_str()
                try:
                    scanned = self._scan_category(
                        cat, max_pages, job, new_ids,
                        base_pages=pages_done, remaining_pages=remaining,
                        on_created=enqueue_details if details else None,
                    )
                except Exception as exc:
                    if self.scan_stop.is_set():
                        raise XiurenError("扫描已停止") from exc
                    # 单个站点被限流/验证码拦住时，只跳过这个分类，别让整轮扫描陪葬。
                    logger.warning("写真分类扫描失败 %s：%s", cat.get("label"), exc)
                    message = f"{cat.get('label')}：{str(exc)[:220]}"
                    failed_cats += 1
                    with self.lock:
                        job["errors"] = (job.get("errors") or [])[-9:] + [str(message)]
                        job["cats_done"] = index + 1
                        job["failed"] = failed_cats
                        job["sub_done"] = 0
                        job["sub_total"] = 0
                        job["updated_at"] = now_str()
                    self._log(job, f"分类扫描失败：{message}", "error")
                    continue
                pages_done += scanned
                with self.lock:
                    job["done"] = pages_done
                    job["cats_done"] = index + 1
                    job["page"] = 0
                    job["pages"] = 0
                    job["sub_done"] = 0
                    job["sub_total"] = 0
                    job["updated_at"] = now_str()
            # F06：全部分类都失败时扫描状态不得判 done（否则定时任务误报完成，
            # 失败页的套图也永远不再补扫）。
            if plan and failed_cats >= len(plan):
                with self.lock:
                    job["state"] = "error"
                    job["finished_at"] = now_str()
                    job["updated_at"] = now_str()
                self._log(job, f"扫描失败：{failed_cats}/{len(plan)} 个分类全部失败", "error")
                return
            if details:
                # 详情队列和列表页并行消费；这里只等队列收尾，不再切到第二个
                # 扫描阶段重新扫一遍列表。详情失败已经在 _scan_detail_consumer
                # 里计入 failed，这里保留分类失败数取较大值。
                finish_detail_pipeline()
            if self.scan_stop.is_set():
                # 详情队列被停止时不能报 done。
                with self.lock:
                    job["state"] = "canceled"
                    job["phase"] = ""
                    job["finished_at"] = now_str()
                    job["updated_at"] = now_str()
                self._log(job, "扫描已停止", "warn")
                return
            with self.lock:
                # 分类部分失败时仍算「扫描完成」（明细在 errors 里），但失败单列、
                # 且不把 done 强行顶到 total，避免 failed 被进度契约钳成 0（T3）。
                job["state"] = "done"
                job["phase"] = ""
                # 分类失败数 + 详情失败数，别把详情失败覆盖掉。
                job["failed"] = max(failed_cats, int(job.get("failed") or 0))
                if not job["failed"]:
                    job["done"] = int(job.get("total") or job.get("done") or 0)
                job["finished_at"] = now_str()
                job["updated_at"] = now_str()
            tag_note = ""
            if int(job.get("detail_total") or 0):
                tag_note = (
                    f"；标签 {int(job.get('detail_done') or 0)}/{int(job.get('detail_total') or 0)}"
                    + (f"，失败 {int(job.get('detail_failed') or 0)}" if int(job.get('detail_failed') or 0) else "")
                )
            self._log(job, f"扫描完成：{job['found']} 本，新增 {job['new']} 本{tag_note}")
            if auto_collect and new_ids:
                # F05：自动入队只采本次扫描新增的套图（按 new_ids），不按
                # state=new 全库取前 50 本；本次无新增时不自动开始下载旧积压。
                limit = max(0, self.settings.get_int("photo_auto_collect_limit", 50, group="photo"))
                seen: set[int] = set()
                ids = []
                for set_id in new_ids:
                    if set_id not in seen:
                        seen.add(set_id)
                        ids.append(set_id)
                if limit:
                    ids = ids[:limit]
                else:
                    # 0 在设置页表示「不自动入队」，不能继续用全部新增。
                    ids = []
                if ids:
                    started, message = self.start_collect(ids=ids)
                    self._log(job, f"扫描完成，自动入队 {len(ids)} 本：{message}")
        except Exception as exc:
            canceled = "已停止" in str(exc) or self.scan_stop.is_set()
            if not canceled:
                logger.exception("写真扫描失败")
            with self.lock:
                job["state"] = "canceled" if canceled else "error"
                job["finished_at"] = now_str()
                job["updated_at"] = now_str()
                if not canceled:
                    job["errors"] = (job.get("errors") or [])[-9:] + [str(exc)[:300]]
            self._log(job, f"扫描{'已停止' if canceled else '失败'}：{exc}",
                      "info" if canceled else "error")
        finally:
            try:
                finish_detail_pipeline()
            finally:
                heartbeat_stop.set()
                heartbeat.join(timeout=2)

    def _photo_scan_workers(self) -> int:
        """写真列表扫描并发（同时翻几页）。"""
        return max(1, min(32, self.settings.get_int("photo_scan_workers", 6, group="photo") or 6))

    def _photo_detail_workers(self) -> int:
        """写真详情/标签同步并发（同时打开几本详情页）。"""
        return max(1, min(32, self.settings.get_int("photo_detail_workers", 8, group="photo") or 8))

    def _ingest_cards(self, cards: list[dict], cat: dict, job: dict,
                      new_ids: list[int], on_created=None) -> None:
        """把一页卡片写进库并更新 found/new 计数；整页一个事务，减少提交次数。

        注意：**事务内不要拿 self.lock**。shutdown 的顺序是「先 _write_lock
        再 self.lock」，若这里事务（持 _write_lock）里又去拿 self.lock，
        而采集侧是「先 self.lock 再写库（_write_lock）」，两边就会锁序反转。
        所以计数器先在本地累计，事务提交后再统一更新 job。
        """
        if not cards:
            return
        key = str(cat["key"])
        label = str(cat["label"])
        created_ids: list[int] = []
        found = 0

        def write_all() -> None:
            nonlocal found
            for card in cards:
                try:
                    set_id, created = self.store.upsert_set(card, key, label)
                except Exception as exc:
                    logger.warning("写真卡片入库失败 %s：%s", card.get("site_id"), exc)
                    continue
                found += 1
                if created:
                    created_ids.append(set_id)

        try:
            with self.db.transaction():
                write_all()
        except Exception as exc:
            # 事务整体失败（例如写锁超时）：退回逐条写，尽量不丢整页。
            logger.warning("写真卡片批量入库失败，改为逐条写：%s", exc)
            created_ids.clear()
            found = 0
            write_all()
        if found:
            with self.lock:
                job["found"] += found
                job["new"] += len(created_ids)
                new_ids.extend(created_ids)
            if on_created and created_ids:
                on_created(list(created_ids))

    @staticmethod
    def _fetch_listing_page(scraper, url: str, page: int):
        return scraper.fetch_listing(url, page)

    def _scan_category(self, cat: dict, max_pages: int, job: dict, new_ids: list[int],
                       base_pages: int = 0, remaining_pages: int = 0, on_created=None) -> int:
        """扫一个分类，返回实际翻过的页数。

        以前是「一个分类一页一页串行翻，每页之间还 sleep 0.12s」：十几万本
        要翻几千页，网络往返全叠在一起，扫一次就是几小时起步。现在先取第 1 页
        拿到总页数，其余页用线程池并发抓取（并发数取 ``photo_scan_workers``），
        单页失败只跳过该页，不再连累整分类。

        ``base_pages`` 是前面分类已翻页数，``remaining_pages`` 是后面分类的预计页数：
        每翻一页就把「已翻 / 已知总量」的估算校正一次，条不会在分类边界卡住。
        """
        scraper = self.scraper_for(str(cat.get("source") or ""))
        url = str(cat["url"])
        cards, total_pages, total_sets = scraper.fetch_listing(url, 1)
        total_pages = max(1, int(total_pages or 1))
        limit = min(total_pages, max_pages) if max_pages else total_pages
        self._ingest_cards(cards, cat, job, new_ids, on_created=on_created)
        self.store.set_category_stats(str(cat["key"]), total_pages, total_sets)
        processed = 1
        with self.lock:
            job["page"] = 1
            job["pages"] = limit
            job["sub_total"] = limit
            job["sub_done"] = 1
            job["current"] = str(cat["label"])
            job["done"] = base_pages + processed
            job["pages_done"] = job["done"]
            if int(job.get("total") or 0):
                job["pages_total"] = max(
                    int(job.get("pages_total") or 0), base_pages + limit + remaining_pages,
                )
                job["total"] = max(int(job["pages_total"]), int(job.get("done") or 0))
            job["updated_at"] = now_str()
        if limit <= 1:
            return processed

        workers = self._photo_scan_workers()
        next_page = 2
        while next_page <= limit:
            if self.scan_stop.is_set():
                raise XiurenError("扫描已停止")
            # 分批提交：一页一个 future，不能把一个分类几千页一次性全塞进线程池
            # （大分类会瞬间堆出上万个 future）。每次只放 workers*4 页。
            batch = max(1, workers * 4)
            pages = list(range(next_page, min(limit, next_page + batch - 1) + 1))
            next_page = pages[-1] + 1
            executor = ThreadPoolExecutor(
                max_workers=max(1, min(workers, len(pages))),
                thread_name_prefix="photo-page",
            )
            futures = {executor.submit(self._fetch_listing_page, scraper, url, p): p
                       for p in pages}
            try:
                for future in as_completed(futures):
                    if self.scan_stop.is_set():
                        break
                    page_no = futures[future]
                    try:
                        page_cards, page_total, page_sets = future.result()
                    except Exception as exc:
                        logger.warning("写真列表页失败 %s p%s：%s", cat.get("key"), page_no, exc)
                        page_cards, page_total, page_sets = [], 0, 0
                        with self.lock:
                            # 单页失败不再中断整个分类，但必须留痕，避免悄悄漏书。
                            job["errors"] = (job.get("errors") or [])[-9:] + [
                                f"{cat.get('label')} 第{page_no}页: {str(exc)[:160]}"]
                    self._ingest_cards(page_cards, cat, job, new_ids, on_created=on_created)
                    processed += 1
                    total_sets = page_sets or total_sets
                    # 站点实际页数可能比首页显示的多：扩大范围，下一轮继续补。
                    if not max_pages and int(page_total or 0) > limit:
                        limit = int(page_total)
                    with self.lock:
                        job["page"] = page_no
                        job["pages"] = limit
                        job["sub_total"] = limit
                        job["sub_done"] = min(processed, limit)
                        job["done"] = base_pages + processed
                        job["pages_done"] = job["done"]
                        if int(job.get("total") or 0):
                            job["total"] = max(int(job["total"]), job["done"])
                        job["updated_at"] = now_str()
            finally:
                executor.shutdown(wait=not self.scan_stop.is_set(), cancel_futures=True)
            if self.scan_stop.is_set():
                raise XiurenError("扫描已停止")
        if total_sets:
            self.store.set_category_stats(str(cat["key"]), limit, total_sets)
        return processed

    def _scan_detail_consumer(self, queue: Queue, job: dict) -> None:
        """扫描详情队列消费者：与列表翻页同时进行，逐本写回标签/日期。"""
        while True:
            if self.scan_stop.is_set():
                return
            try:
                set_id = queue.get(timeout=0.2)
            except Empty:
                continue
            if set_id is None:
                queue.task_done()
                return
            failed = False
            try:
                self._sync_detail_one(int(set_id))
            except Exception as exc:
                failed = True
                logger.warning("写真扫描详情失败 id=%s：%s", set_id, exc)
                with self.lock:
                    job["detail_failed"] = int(job.get("detail_failed") or 0) + 1
                    job["failed"] = int(job.get("failed") or 0) + 1
                    job["errors"] = (job.get("errors") or [])[-9:] + [
                        f"{set_id}: {str(exc)[:160]}"]
            finally:
                with self.lock:
                    job["detail_done"] = int(job.get("detail_done") or 0) + 1
                    job["updated_at"] = now_str()
                queue.task_done()
                if failed:
                    logger.debug("写真扫描详情失败已计入 failed：id=%s", set_id)

    def stop_scan(self) -> None:
        self.scan_stop.set()

    # --------------------------------------------------------------- metadata
    def _sync_detail_one(self, set_id: int) -> None:
        """详情同步 worker 入口：任务结束关掉本线程只读连接，防止大库累积连接。"""
        try:
            self._sync_detail_one_body(set_id)
        finally:
            self.db.close_thread_read_conn()

    def _sync_detail_one_body(self, set_id: int) -> None:
        """抓一本详情页并写回标题/封面/发布日期/标签/图片。"""
        if self.scan_stop.is_set():
            return
        row = self.store.get_set(set_id)
        if not row:
            return
        detail = self._fetch_detail(
            self.scraper_for(str(row.get("source") or "")), str(row["url"]), summary=True,
        )
        images = detail.get("images") or []
        fields: dict = {
            "title": detail["title"],
            "cover_url": detail.get("cover_url") or row.get("cover_url") or "",
            "published_at": detail.get("published_at") or "",
            "tags": detail.get("tags") or [],
            "last_scraped_at": now_str(),
        }
        summary_total = int(detail.get("total_images") or 0)
        if not images and summary_total > 0:
            # 轻量详情只给总页数（如 Wnacg Cosplay），不拿 page_url；
            # 先更新总图数，真正采集时再 replace_images。
            fields["total_images"] = summary_total
        if images:
            # F06：详情解析出空图片列表时，不替换已有图片记录、不把总图数写成 0。
            fields["total_images"] = int(detail.get("total_images") or 0) or len(images)
            with self.db.transaction():
                self.store.update_set(set_id, **fields)
                self.store.replace_images(set_id, images)
        else:
            self.store.update_set(set_id, **fields)

    def _sync_details_for_ids(self, ids: list[int], job: dict | None = None) -> None:
        """并发同步一批详情/标签。

        以前是「一本一本串行打开详情页」：十几万本要开十几万次详情页，
        网络往返一叠加就是一两天。现在按 ``photo_detail_workers`` 并发
        （默认 8），分批推进，支持随时停止，进度仍然逐本更新。
        """
        ids = list(dict.fromkeys(int(item) for item in ids))
        if not ids:
            return
        total = len(ids)
        workers = self._photo_detail_workers()
        if job is not None:
            with self.lock:
                job["sub_total"] = total
                job["sub_done"] = 0
                job["updated_at"] = now_str()
        done_total = 0
        batch_size = max(workers * 4, 16)
        # P0：整轮详情同步只建一个线程池，不再每 32 本 new 一个。线程复用后
        # 每本任务结束会 close_thread_read_conn()，连接不会随线程生灭累积。
        pool = ThreadPoolExecutor(
            max_workers=max(1, workers),
            thread_name_prefix="photo-detail",
        )
        try:
            for start in range(0, total, batch_size):
                if self.scan_stop.is_set():
                    return
                batch = ids[start:start + batch_size]
                futures = {pool.submit(self._sync_detail_one, set_id): set_id for set_id in batch}
                for future in as_completed(futures):
                    if self.scan_stop.is_set():
                        pool.shutdown(wait=False, cancel_futures=True)
                        return
                    set_id = futures[future]
                    try:
                        future.result()
                    except Exception as exc:
                        logger.warning("写真详情同步失败 id=%s：%s", set_id, exc)
                        if job is not None:
                            with self.lock:
                                # 详情失败必须计入 failed，不能只打日志——否则整轮
                                # 仍显示「完成 100%」，用户完全看不到这些本缺标签。
                                job["failed"] = int(job.get("failed") or 0) + 1
                                job["errors"] = (job.get("errors") or [])[-9:] + [
                                    f"{set_id}: {str(exc)[:160]}"]
                    done_total += 1
                    if job is not None:
                        with self.lock:
                            job["done"] = done_total
                            job["sub_done"] = done_total
                            job["current"] = f"同步标签 {done_total}/{total}"
                            job["updated_at"] = now_str()
        finally:
            pool.shutdown(wait=not self.scan_stop.is_set(), cancel_futures=True)

    def start_sync_tags(self, filters: dict | None = None, limit: int = 0) -> tuple[bool, str]:
        with self.lock:
            if self.tag_job["state"] == "running":
                return False, "标签同步已在进行中"
            self.tag_stop.clear()
            self.tag_job = self._job("同步写真标签")
            self.tag_job.update(state="running", started_at=now_str())
        thread = threading.Thread(target=self._tag_worker, args=(filters or {}, limit), name="photo-tags", daemon=True)
        thread.start()
        self._ensure_registry_thread()
        return True, "已开始同步写真标签"

    def _tag_sync_one(self, set_id: int) -> None:
        try:
            self._tag_sync_one_body(set_id)
        finally:
            self.db.close_thread_read_conn()

    def _tag_sync_one_body(self, set_id: int) -> None:
        if self.tag_stop.is_set():
            raise XiurenError("标签同步已停止")
        row = self.store.get_set(set_id)
        if not row:
            raise XiurenError("套图不存在")
        detail = self._fetch_detail(
            self.scraper_for(str(row.get("source") or "")), str(row["url"]), summary=True,
        )
        images = detail.get("images") or []
        fields = {
            "title": detail["title"],
            "cover_url": detail.get("cover_url") or row.get("cover_url") or "",
            "published_at": detail.get("published_at") or "",
            "tags": detail.get("tags") or [],
            "last_scraped_at": now_str(),
        }
        summary_total = int(detail.get("total_images") or 0)
        if not images and summary_total > 0:
            fields["total_images"] = summary_total
        if images:
            # F06：空图片列表不替换已有记录、不把总图数写成 0（同详情同步）。
            fields["total_images"] = int(detail.get("total_images") or 0) or len(images)
            with self.db.transaction():
                self.store.update_set(set_id, **fields)
                self.store.replace_images(set_id, images)
        else:
            self.store.update_set(set_id, **fields)

    def _tag_worker(self, filters: dict, limit: int) -> None:
        """P0-3：失败的套图计入终态进度，条不会永远停在 97% 然后消失。

        - ``done`` 只计成功，``failed`` 单独计；``done + failed`` 覆盖全部任务；
        - 有失败时终态是 ``partial``（成功+失败都有）或 ``error``（全失败），
          前端按终态显示「完成 970 · 失败 30」，不再一律 done；
        - 停止是 ``canceled``，不是失败。

        同步并发取 ``photo_detail_workers``（默认 8），分批推进，随时可停；
        以前逐本串行 + 每本 sleep 0.08s，十几万本根本跑不完。
        """
        job = self.tag_job
        skipped_fresh = 0
        try:
            ids = self.store.collect_ids(
                filters={**filters, "state": filters.get("state") or "all"}, limit=limit)
            # 增量：最近 N 天已同步过、已有标签且已知图片数的套图直接跳过，
            # 避免「刚扫描同步完又点同步标签」把十几万本全重抓一遍。
            resync_days = self.settings.get_int("photo_tag_resync_days", 7, group="photo")
            if resync_days > 0 and ids:
                from datetime import datetime, timedelta

                cutoff = (datetime.now() - timedelta(days=resync_days)).strftime(
                    "%Y-%m-%d %H:%M:%S")
                fresh = self.store.tag_sync_fresh_ids(ids, cutoff)
                if fresh:
                    skipped_fresh = len(fresh)
                    ids = [item for item in ids if item not in fresh]
            total = len(ids)
            if skipped_fresh:
                self._log(job, f"标签同步：{skipped_fresh} 本最近已同步，自动跳过")
            workers = self._photo_detail_workers()
            with self.lock:
                job["total"] = total
                job["unit"] = "本"
                job["sub_unit"] = "本"
                job["sub_total"] = total
                job["updated_at"] = now_str()
            done_total = 0
            batch_size = max(workers * 4, 16)
            # P0：标签同步整轮复用一个线程池；worker 每本结束会关掉只读连接。
            pool = ThreadPoolExecutor(
                max_workers=max(1, workers),
                thread_name_prefix="photo-tag",
            )
            try:
                for start in range(0, total, batch_size):
                    if self.tag_stop.is_set():
                        raise XiurenError("标签同步已停止")
                    batch = ids[start:start + batch_size]
                    futures = {pool.submit(self._tag_sync_one, set_id): set_id for set_id in batch}
                    for future in as_completed(futures):
                        if self.tag_stop.is_set():
                            pool.shutdown(wait=False, cancel_futures=True)
                            raise XiurenError("标签同步已停止")
                        set_id = futures[future]
                        done_total += 1
                        try:
                            future.result()
                            ok = True
                        except Exception as exc:
                            ok = False
                            logger.warning("写真标签同步失败 id=%s：%s", set_id, exc)
                            with self.lock:
                                job["errors"] = (job.get("errors") or [])[-9:] + [
                                    f"{set_id}: {str(exc)[:200]}"]
                        with self.lock:
                            if ok:
                                job["done"] += 1
                            else:
                                job["failed"] += 1
                            # done 只数成功；sub_done 记「已处理」，失败时进度条也走。
                            job["sub_done"] = done_total
                            job["current"] = f"同步标签 {done_total}/{total}"
                            job["updated_at"] = now_str()
            finally:
                pool.shutdown(wait=not self.tag_stop.is_set(), cancel_futures=True)
            with self.lock:
                failed = int(job.get("failed") or 0)
                done = int(job.get("done") or 0)
                if failed and done:
                    job["state"] = "partial"
                elif failed:
                    job["state"] = "error"
                else:
                    job["state"] = "done"
                job["finished_at"] = now_str()
                job["updated_at"] = now_str()
                job["current"] = ""
            self._log(
                job,
                f"标签同步完成：成功 {job['done']} 本，失败 {job['failed']} 本"
                + (f"，跳过 {skipped_fresh} 本已同步" if skipped_fresh else ""),
            )
        except Exception as exc:
            canceled = "已停止" in str(exc) or self.tag_stop.is_set()
            if not canceled:
                logger.exception("写真标签同步失败")
            with self.lock:
                job["state"] = "canceled" if canceled else "error"
                job["finished_at"] = now_str()
                job["updated_at"] = now_str()
                if not canceled:
                    job["errors"] = (job.get("errors") or [])[-9:] + [str(exc)[:300]]
            self._log(job, f"标签同步{'已停止' if canceled else '失败'}：{exc}",
                      "info" if canceled else "error")

    def stop_tags(self) -> None:
        self.tag_stop.set()

    # ----------------------------------------------------------------- collect
    def start_collect(self, ids: list[int] | None = None, filters: dict | None = None,
                      limit: int = 0, force: bool = False) -> tuple[bool, str]:
        ids = self.store.collect_ids(ids=ids, filters=filters, limit=limit)
        if not ids:
            return False, "没有需要采集的套图"
        ids = [int(item) for item in ids]
        # 批量取一次状态即可：旧实现每本都 get_set（还连带查图片表），
        # 「采集当前筛选全部」十几万本时会卡住很久并把状态轮询一起堵死。
        states = self.store.states_for_ids(ids)
        with self.lock:
            if force:
                self.force_ids.update(ids)
            added = 0
            added_ids: list[int] = []
            for set_id in ids:
                # F01：正在采集的套图不得重复入队——查等待队列、合并队列/进行中、
                # 本进程正在跑的 _collect_one，以及库里的 downloading/merging 状态。
                # 但正在被停止（stopping）的任务不算“正在采集”：用户停掉后立刻
                # 重新入队必须能进队，否则 stop→requeue 永远被旧状态挡住。
                stopping = bool(self.collect_job.get("stopping")
                                or self.merge_job.get("stopping"))
                if set_id in self.merge_active or set_id in self.merge_queue:
                    continue
                if set_id in self._collecting and not stopping:
                    continue
                if not stopping and states.get(set_id) in ("downloading", "merging"):
                    continue
                if set_id not in self.queue:
                    self.queue.append(int(set_id))
                    added_ids.append(int(set_id))
                    added += 1
            if not added:
                return False, "这些套图已经在下载或合并队列中"
            # 批量改状态（一条 UPDATE / 500 本），不再逐本提交。
            self.store.mark_queued(added_ids)
            worker_alive = bool(self.worker and self.worker.is_alive())
            if self.collect_job.get("state") != "running":
                self.collect_job = self._job("采集写真套图")
                self.collect_job.update(state="running", started_at=now_str())
            elif not worker_alive:
                # 旧 worker 已退出：这是一轮新采集，清掉上一轮的 stopping 标志。
                self.collect_job["stopping"] = False
            # F04：旧 worker 还活着（可能正在因停止而收尾）时，绝不清 stopping
            # 标志——新入队的任务等旧 worker 退出时由 finally 重启新 worker 消费，
            # 不能让旧 worker 把 stopping 清掉后继续消费新队列。
            self.collect_job["total"] = max(
                int(self.collect_job.get("total") or 0),
                int(self.collect_job.get("done", 0)) + int(self.collect_job.get("failed", 0))
                + int(self.collect_job.get("active") or 0) + len(self.queue),
            )
            self.collect_job["unit"] = "本"
            self.collect_job["sub_unit"] = "张"
            self.collect_job["current"] = self.collect_job.get("current") or "准备下载"
            self.collect_job["updated_at"] = now_str()
            if not worker_alive:
                self.worker = threading.Thread(target=self._collect_worker, name="photo-collect", daemon=True)
                self.worker.start()
        self._ensure_registry_thread()
        return True, f"已加入写真队列，共 {added} 本"

    def _collect_worker(self) -> None:
        job = self.collect_job
        epoch = self._collect_epoch
        # B11：每代 worker 自己的一份取消标志（实例级 Event，换代时清空）。
        cancelled = self._collect_cancelled
        cancelled.clear()
        set_workers = max(1, min(self.settings.get_int("photo_set_concurrency", 2, group="photo"), 6))
        futures = {}
        pool = ThreadPoolExecutor(max_workers=set_workers, thread_name_prefix="photo-set")
        stopped_early = False
        try:
            while True:
                if cancelled.is_set():
                    logger.info("写真采集 worker 收到取消标志，提前退出")
                    break
                with self.lock:
                    while (self.queue and len(futures) < set_workers
                           and not job.get("stopping") and self._collect_epoch == epoch):
                        set_id = self.queue.pop(0)
                        futures[pool.submit(self._collect_one, set_id)] = set_id
                    job["active"] = len(futures)
                    if futures:
                        job["current"] = self._collect_current_locked(job)
                    # F04：停止（或新一轮停止）后不再取新任务；正在跑的收尾后退出，
                    # 队列里剩下的（停止后新入队的）留给 finally 重启的新 worker。
                    if not futures and (not self.queue or job.get("stopping")
                                        or self._collect_epoch != epoch):
                        stopped_early = bool(self.queue)
                        stopped = bool(job.get("stopping") or self._collect_epoch != epoch)
                        failed = int(job.get("failed") or 0)
                        done = int(job.get("done") or 0)
                        if stopped:
                            job["state"] = "canceled"
                        elif failed and done:
                            job["state"] = "partial"
                        elif failed:
                            job["state"] = "error"
                        else:
                            job["state"] = "done"
                        job["finished_at"] = now_str()
                        job["updated_at"] = now_str()
                        job["current"] = ""
                        job["page"] = 0
                        job["pages"] = 0
                        job["sub_done"] = 0
                        job["sub_total"] = 0
                        job["active"] = 0
                        job["sets"] = {}
                        total = done + failed
                        if stopped:
                            job["message"] = f"写真队列已停止：成功 {done}，失败 {failed}"
                        else:
                            job["message"] = f"写真队列完成：成功 {done}，失败 {failed}，共 {total}"
                        if self.worker is threading.current_thread():
                            self.worker = None
                        break
                # B11：0.5s → 1.0s。这个 wait 只是「有结果就提前醒」的通知，
                # 轮询周期拉长不影响响应性，但少一半空转唤醒。
                done, _ = wait(list(futures), timeout=1.0, return_when=FIRST_COMPLETED)
                stale = cancelled.is_set() or self._collect_epoch != epoch
                for future in done:
                    set_id = futures.pop(future)
                    if stale:
                        # B11：这一代已作废（stop_collect 让代次 +1，或进程退出），
                        # 迟到的结果直接丢弃：不写 job 计数，只把套图落回 partial
                        # 等下一轮重新采集，避免旧代次污染新一轮统计。
                        logger.debug("丢弃过期的写真采集结果 id=%s epoch=%s", set_id, epoch)
                        try:
                            self.store.update_set(
                                set_id, state="partial", error="已停止，等待重新采集"
                            )
                        except Exception as exc:  # noqa: BLE001
                            logger.warning("回写过期套图状态失败 id=%s: %s", set_id, exc)
                        continue
                    try:
                        future.result()
                        with self.lock:
                            job["done"] += 1
                    except Exception as exc:
                        logger.exception("写真采集失败 id=%s", set_id)
                        stopped = "已停止" in str(exc)
                        with self.lock:
                            if not stopped:
                                job["failed"] += 1
                                job["errors"] = (job.get("errors") or [])[-19:] + [f"#{set_id}: {str(exc)[:240]}"]
                        try:
                            # F04：因停止而中断的不是失败，落 partial 等重新采集。
                            self.store.update_set(
                                set_id,
                                state="partial" if stopped else "failed",
                                error=("已停止，等待重新采集" if stopped else str(exc)[:500]),
                            )
                        except Exception:
                            logger.exception("记录写真失败状态出错 id=%s", set_id)
                    with self.lock:
                        job["active"] = len(futures)
                        job["updated_at"] = now_str()
                        if futures:
                            job["current"] = self._collect_current_locked(job)
        finally:
            pool.shutdown(wait=False)
            # B11：不等待线程池收尾，但立刻打上取消标志，让残留任务的结果和
            # 后续循环都以「作废」身份处理。
            cancelled.set()
            with self.lock:
                if self.worker is threading.current_thread():
                    self.worker = None
                if stopped_early and self.queue:
                    # 停止后又有新任务入队：旧 worker 已收尾，起一轮新采集消费它们。
                    self.collect_job = self._job("采集写真套图")
                    self.collect_job.update(state="running", started_at=now_str(),
                                            total=len(self.queue), current="准备下载")
                    self.worker = threading.Thread(target=self._collect_worker,
                                                   name="photo-collect", daemon=True)
                    self.worker.start()
        logger.info(job.get("message") or "写真采集队列结束")

    def _collect_current_locked(self, job: dict) -> str:
        """持锁调用：把「当前在采哪几本」写成一行人话（P0-2）。

        以前 ``current`` 只在启动时写一次「准备下载」，之后整个下载循环都不更新，
        用户看不到正在下哪本、下到第几张。现在每本进队/每张图完成都会刷新。
        """
        sets = [item for item in (job.get("sets") or {}).values() if item]
        if not sets:
            return ""
        if len(sets) == 1:
            item = sets[0]
            return f"套图 #{item.get('id')} {item.get('title') or ''}".strip()
        latest = sets[-1]
        return f"{len(sets)} 本并行 · 套图 #{latest.get('id')} {str(latest.get('title') or '')[:40]}".strip()

    def _collect_one(self, set_id: int) -> str:
        epoch = self._collect_epoch
        row = self.store.get_set(set_id)
        if not row:
            raise XiurenError("套图不存在")
        # F01：同一套图已有 worker 在采时直接拒绝，两个 worker 绝不共用工作目录。
        with self.lock:
            if set_id in self._collecting:
                raise XiurenError("套图正在采集中，请勿重复入队")
            self._collecting.add(set_id)
            self.collect_job.setdefault("sets", {})[int(set_id)] = {
                "id": int(set_id), "title": str(row.get("title") or ""),
                "done": 0, "total": int(row.get("total_images") or 0),
                "state": "downloading",
            }
            self.collect_job["current"] = self._collect_current_locked(self.collect_job)
            self.collect_job["updated_at"] = now_str()
        try:
            return self._collect_one_inner(set_id, row, epoch)
        finally:
            with self.lock:
                self._collecting.discard(set_id)
                (self.collect_job.get("sets") or {}).pop(int(set_id), None)
                self.collect_job["current"] = self._collect_current_locked(self.collect_job)
                self.collect_job["updated_at"] = now_str()

    def _check_collect_stopped(self, epoch: int) -> None:
        """F04：在跑的采集定期检查停止代次，停了就中断。"""
        if self._collect_epoch != epoch:
            raise XiurenError("已停止")

    def _collect_one_inner(self, set_id: int, row: dict, epoch: int) -> str:
        with self.lock:
            force = set_id in self.force_ids
            self.force_ids.discard(set_id)
        if not force and row.get("state") == "done" and row.get("pdf_path") and Path(row["pdf_path"]).is_file():
            logger.info("写真已采集，跳过 id=%s path=%s", set_id, row["pdf_path"])
            return str(row["pdf_path"])
        free = shutil.disk_usage(self.root).free
        min_free = self.settings.get_float("min_free_gb", 3, group="photo") * 1024 ** 3
        if free < min_free:
            raise XiurenError(f"磁盘剩余 {free / 1024 ** 3:.1f}GB，低于保留值 {min_free / 1024 ** 3:.1f}GB")
        self.store.update_set(set_id, state="downloading", downloaded_images=0, error="")
        scraper = self.scraper_for(str(row.get("source") or ""))
        # 扫描勾选「同步详情」时，Xiuren/Danryoku 已经把完整图片 URL 写进
        # photo_images；采集再打开一次详情页纯属重复请求。只有图片记录完整
        # 且不是强制重采时才复用；Wnacg 轻量详情没有 page_url，仍会
        # fetch_detail，但适配器内部会复用刚扫描过的详情页缓存。
        row_images = [
            image for image in (row.get("images") or [])
            if str(image.get("url") or "").strip()
        ]
        row_total = int(row.get("total_images") or 0)
        if not force and row_images and row_total and len(row_images) >= row_total:
            detail = {
                "title": row.get("title") or "",
                "cover_url": row.get("cover_url") or "",
                "published_at": row.get("published_at") or "",
                "tags": row.get("tags") or [],
                "images": [
                    {"idx": int(image["idx"]), "url": str(image["url"])}
                    for image in row_images
                ],
            }
        else:
            detail = scraper.fetch_detail(str(row["url"]))
        self._check_collect_stopped(epoch)
        images = detail.get("images") or []
        if not images:
            raise XiurenError("详情页没有解析到图片")
        # 详情字段与整批图片记录一个事务写完：一页几百条 INSERT 不再逐条提交。
        with self.db.transaction():
            self.store.update_set(
                set_id, title=detail["title"], cover_url=detail.get("cover_url") or "",
                published_at=detail.get("published_at") or "", tags=detail.get("tags") or [],
                total_images=len(images), last_scraped_at=now_str(), error="",
            )
            self.store.replace_images(set_id, images)
        # F07：采集开始不再清空工作目录。先按库里已有的图片记录，复用工作目录里
        # 已下载好的图片（失败重试只补下载缺失的）；库里记的旧路径若还在，也拷回
        # 工作目录复用。工作目录按套图隔离（.work/<set_id>），见 F01。
        work = self.root / ".work" / str(set_id)
        work.mkdir(parents=True, exist_ok=True)
        already: dict[int, str] = {}
        for item in row.get("images") or []:
            path = str(item.get("path") or "")
            if path and Path(path).is_file():
                already[int(item["idx"])] = path
        todo: list[dict] = []
        done = 0
        reuse_rows: list[tuple] = []
        for item in images:
            idx = int(item["idx"])
            path = work / f"{idx:04d}.img"
            if path.is_file() and path.stat().st_size > 0:
                done += 1
                reuse_rows.append((idx, str(path), path.stat().st_size, ""))
                continue
            src = already.get(idx)
            if src:
                try:
                    shutil.copyfile(src, path)
                    done += 1
                    reuse_rows.append((idx, str(path), path.stat().st_size, ""))
                    continue
                except OSError:
                    pass
            todo.append(item)
        if reuse_rows:
            # 断点复用也批量写库：几百张复用不再逐张提交。
            self.store.set_images_done_bulk(set_id, reuse_rows)
        if done:
            self.store.update_set(set_id, downloaded_images=done)
            logger.info("写真断点续采 id=%s：复用已下载 %d/%d 张", set_id, done, len(images))
        with self.lock:
            # P0-2：详情页一解析出来就把「当前这一本 i/n 张」写进任务状态。
            entry = (self.collect_job.get("sets") or {}).get(int(set_id))
            if entry is not None:
                entry.update(title=str(detail["title"]), total=len(images), done=done)
            sizes = self.collect_job.get("sets") or {}
            if len(sizes) <= 1:
                self.collect_job["current_done"] = done
                self.collect_job["current_total"] = len(images)
            self.collect_job["current"] = self._collect_current_locked(self.collect_job)
            self.collect_job["updated_at"] = now_str()
        workers = max(1, min(self.settings.get_int("photo_workers", 4, group="photo"), 8))
        failures: list[str] = []
        pending_rows: list[tuple] = []
        last_flush = time.time()

        def fetch(item: dict) -> tuple[int, Path, int, str]:
            idx = int(item["idx"])
            path = work / f"{idx:04d}.img"
            size, ctype = scraper.download_image(str(item["url"]), path)
            return idx, path, size, ctype

        def flush_rows(force: bool = False) -> None:
            nonlocal pending_rows, last_flush
            if not pending_rows:
                return
            if not force and len(pending_rows) < 16 and time.time() - last_flush < 0.5:
                return
            self.store.set_images_done_bulk(set_id, pending_rows)
            self.store.update_set(set_id, downloaded_images=done)
            pending_rows = []
            last_flush = time.time()

        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="photo-img") as pool:
            futures = [pool.submit(fetch, item) for item in todo]
            for future in as_completed(futures):
                self._check_collect_stopped(epoch)
                try:
                    idx, path, size, ctype = future.result()
                    done += 1
                    pending_rows.append((idx, str(path), size, ctype))
                    with self.lock:
                        entry = (self.collect_job.get("sets") or {}).get(int(set_id))
                        if entry is not None:
                            entry["done"] = done
                            entry["total"] = len(images)
                        if len(self.collect_job.get("sets") or {}) <= 1:
                            self.collect_job["current_done"] = done
                            self.collect_job["current_total"] = len(images)
                        self.collect_job["updated_at"] = now_str()
                    # 图片路径/计数批量落库（每 16 张或 0.5s 一次），不再每张两次提交。
                    flush_rows()
                except Exception as exc:
                    if "已停止" in str(exc):
                        raise
                    failures.append(str(exc)[:240])
        flush_rows(force=True)
        self._check_collect_stopped(epoch)
        if failures:
            if len(failures) >= len(images):
                raise XiurenError(f"{len(failures)}/{len(images)} 张图片下载失败：{failures[0]}")
            # 站点偶尔会挂掉个别图片（404）；只要还有可用图，就跳过坏图继续合成，
            # 否则一本 60 页的套图会因为第 16 张 404 整本失败。
            logger.warning(
                "写真部分图片缺失，继续合并 id=%s missing=%d/%d first=%s",
                set_id, len(failures), len(images), failures[0],
            )
        ordered = [work / f"{int(item['idx']):04d}.img" for item in images]
        ordered = [path for path in ordered if path.is_file()]
        if not ordered:
            raise XiurenError("没有可用图片，无法合并")
        # F02：可用图片严格少于总数一半时不得判 done，直接失败、可重试；
        # （旧代码用 len(images)//2 取整，3 张里 1 张可用也会放行。）
        if len(ordered) * 2 < len(images):
            raise XiurenError(f"可用图片不足：{len(ordered)}/{len(images)} 张（少于一半）")
        missing = len(images) - len(ordered)
        # F02：缺失超过 40%（但未到一半）时也不判 done，合并后落 partial，
        # 残缺套图保留在待处理里，可再次采集补齐。
        partial_missing = missing / len(images) > 0.4 if images else False
        warning = (
            f"缺少 {missing} 张图片，CBZ 已跳过坏图（残缺，可重试补采）"
            if partial_missing else
            (f"缺少 {missing} 张图片，CBZ 已跳过坏图" if missing else "")
        )
        self._save_cover(set_id, detail, work, scraper)
        # 图片下载完就释放下载槽，CBZ 打包进入独立队列；下一本可以立刻开始下载。
        with self.lock:
            self.store.update_set(
                set_id, state="merging", total_images=len(images),
                downloaded_images=len(ordered), error=warning,
            )
            self._enqueue_merge_locked(set_id)
            entry = (self.collect_job.get("sets") or {}).get(int(set_id))
            if entry is not None:
                entry.update(state="merging", done=len(ordered), total=len(images))
            self.collect_job["current"] = self._collect_current_locked(self.collect_job)
            self.collect_job["updated_at"] = now_str()
        logger.info(
            "写真下载完成，转入合并 id=%s title=%s images=%d missing=%d",
            set_id, detail["title"], len(ordered), missing,
        )
        return f"queued:{set_id}"

    def _enqueue_merge_locked(self, set_id: int) -> None:
        """下载线程持锁调用：把套图放进合并队列，并确保合并线程已启动。"""
        set_id = int(set_id)
        if set_id in self.merge_active or set_id in self.merge_queue:
            return
        self.merge_queue.append(set_id)
        merge_alive = bool(self.merge_worker and self.merge_worker.is_alive())
        if self.merge_job.get("state") != "running":
            self.merge_job = self._job("合并写真 CBZ")
            self.merge_job.update(state="running", started_at=now_str(), unit="本", sub_unit="页")
        elif not merge_alive:
            # 旧合并 worker 已退出：清掉上一轮的 stopping，起新一轮。
            self.merge_job["stopping"] = False
        # F04：旧合并 worker 还活着时绝不清 stopping，等它收尾退出后
        # 由 _merge_worker 的 finally 重启新 worker 消费队列。
        self.merge_job["total"] = max(
            int(self.merge_job.get("total") or 0),
            int(self.merge_job.get("done", 0)) + int(self.merge_job.get("failed", 0))
            + int(self.merge_job.get("active") or 0) + len(self.merge_queue),
        )
        self.merge_job["current"] = self.merge_job.get("current") or "准备合并"
        if not merge_alive:
            self.merge_worker = threading.Thread(
                target=self._merge_worker, name="photo-merge", daemon=True
            )
            self.merge_worker.start()

    def _merge_worker(self) -> None:
        job = self.merge_job
        epoch = self._merge_epoch
        # B11：同采集 worker，每代自己的一份取消标志。
        cancelled = self._merge_cancelled
        cancelled.clear()
        workers = max(1, min(self.settings.get_int("photo_merge_concurrency", 1, group="photo"), 2))
        futures = {}
        pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="photo-pdf")
        stopped_early = False
        try:
            while True:
                if cancelled.is_set():
                    logger.info("写真合并 worker 收到取消标志，提前退出")
                    break
                with self.lock:
                    while (self.merge_queue and len(futures) < workers
                           and not job.get("stopping") and self._merge_epoch == epoch):
                        set_id = self.merge_queue.pop(0)
                        self.merge_active.add(set_id)
                        futures[pool.submit(self._merge_one, set_id)] = set_id
                    job["active"] = len(futures)
                    if not futures and (not self.merge_queue or job.get("stopping")
                                        or self._merge_epoch != epoch):
                        stopped_early = bool(self.merge_queue)
                        stopped = bool(job.get("stopping") or self._merge_epoch != epoch)
                        failed = int(job.get("failed") or 0)
                        merged = int(job.get("done") or 0)
                        if stopped:
                            job["state"] = "canceled"
                        elif failed and merged:
                            job["state"] = "partial"
                        elif failed:
                            job["state"] = "error"
                        else:
                            job["state"] = "done"
                        job["finished_at"] = now_str()
                        job["updated_at"] = now_str()
                        job["current"] = ""
                        job["active"] = 0
                        job["sub_done"] = 0
                        job["sub_total"] = 0
                        job["message"] = (
                            ("写真 CBZ 合并已停止：" if stopped else "写真 CBZ 合并完成：")
                            + f"成功 {merged}，失败 {failed}"
                        )
                        if self.merge_worker is threading.current_thread():
                            self.merge_worker = None
                        break
                # B11：0.5s → 1.0s，同上，减少空转唤醒。
                done, _ = wait(list(futures), timeout=1.0, return_when=FIRST_COMPLETED)
                stale = cancelled.is_set() or self._merge_epoch != epoch
                for future in done:
                    set_id = futures.pop(future)
                    if stale:
                        # B11：过期回调直接丢弃（见采集 worker 同款说明）。
                        logger.debug("丢弃过期的写真合并结果 id=%s epoch=%s", set_id, epoch)
                        try:
                            self.store.update_set(
                                set_id, state="partial", error="已停止，等待重新合并"
                            )
                        except Exception as exc:  # noqa: BLE001
                            logger.warning("回写过期套图合并状态失败 id=%s: %s", set_id, exc)
                        # 过期分支也必须归还 merge_active，否则该套图会永远被
                        # 「已在合并中」挡住，无法重新采集/合并（只能重启进程）。
                        with self.lock:
                            self.merge_active.discard(set_id)
                            job["active"] = len(futures)
                        continue
                    try:
                        future.result()
                        with self.lock:
                            job["done"] += 1
                    except Exception as exc:
                        logger.exception("写真 CBZ 合并失败 id=%s", set_id)
                        stopped = "已停止" in str(exc)
                        with self.lock:
                            if not stopped:
                                job["failed"] += 1
                                job["errors"] = (job.get("errors") or [])[-19:] + [f"#{set_id}: {str(exc)[:240]}"]
                        try:
                            # F04：因停止而中断的不是失败，落 partial 等重新合并。
                            self.store.update_set(
                                set_id,
                                state="partial" if stopped else "failed",
                                error=("已停止，等待重新合并" if stopped else str(exc)[:500]),
                            )
                        except Exception:
                            logger.exception("记录写真合并失败状态出错 id=%s", set_id)
                    finally:
                        with self.lock:
                            self.merge_active.discard(set_id)
                            job["active"] = len(futures)
        finally:
            pool.shutdown(wait=False)
            # B11：立刻打上取消标志，残留任务结果按作废处理。
            cancelled.set()
            with self.lock:
                # 停机/取消时 futures 里还没被消费的任务不会再走上面的 discard，
                # 这里统一清掉，避免 merge_active 泄漏导致套图永久卡死。
                for _sid in list(futures.values()):
                    self.merge_active.discard(_sid)
                if self.merge_worker is threading.current_thread():
                    self.merge_worker = None
                if stopped_early and self.merge_queue:
                    self.merge_job = self._job("合并写真 CBZ")
                    self.merge_job.update(state="running", started_at=now_str(),
                                          total=len(self.merge_queue), current="准备合并")
                    self.merge_worker = threading.Thread(
                        target=self._merge_worker, name="photo-merge", daemon=True
                    )
                    self.merge_worker.start()
        logger.info(job.get("message") or "写真合并队列结束")

    def _cbz_page_transcode(self, path: Path, ext: str) -> tuple[str, bytes]:
        """只有阅读器普遍不认的格式（webp/avif/heic…）才转一张 JPEG 兜底。

        质量取高档：直通模式的目标是无损，个别兜底页不该被 PDF 的质量设置
        再砍一刀。绝大多数下载图是 JPEG/PNG，根本不会走到这里。
        """
        quality = max(92, self.settings.get_int("photo_cbz_quality", 85, group="photo"))
        with open(path, "rb") as fh, Image.open(fh) as image:
            image.load()
            image = ImageOps.exif_transpose(image)
            if image.mode not in ("RGB", "L"):
                image = image.convert("RGB")
            buf = io.BytesIO()
            image.save(buf, "JPEG", quality=quality, optimize=False)
        logger.info("CBZ 兜底转码 %s -> JPEG（原格式 %s 阅读器不通用）", path.name, ext)
        return ".jpg", buf.getvalue()

    # 小于这个体积的页不再压缩：下载站普遍预压过，二次编码反而更长。
    _CBZ_SHRINK_MIN_BYTES = 400 * 1024

    def _cbz_page_shrink(self, path: Path, ext: str, data: bytes | None) -> tuple[str, bytes] | None:
        """只对「太大」的页限边长重编，其余原样直通。

        直通保住了画质和速度，代价是体积等于原图总和；旧的重编码路线又粗暴
        地把每页塞进 A4 版心（1119x1678）并砍到 q70。这里取中间：仅当页的
        长边超过阈值时才把长边降到设定值，长宽比和清晰度都保住。

        两条兜底：体积不足 400KB 的页直接跳过；压完不比原图小的也回退原图
        （对已经压过的高质量图，重编码只会更大——实测 315KB -> 337KB）。
        """
        max_side = self.settings.get_int("photo_cbz_max_side", 1800, group="photo")
        quality = self.settings.get_int("photo_cbz_quality", 85, group="photo")
        if max_side <= 0 or quality <= 0:
            return None
        try:
            size = len(data) if data is not None else path.stat().st_size
            if size < self._CBZ_SHRINK_MIN_BYTES:
                return None
            with (io.BytesIO(data) if data is not None else open(path, "rb")) as fh:
                with Image.open(fh) as image:
                    if max(image.size) <= max_side:
                        return None
                    # JPEG 解码器按 DCT 整数倍降采样，画质几乎不变但快一倍
                    # （6000x4000 实测 426ms/页 -> 208ms/页）。非 JPEG 没有
                    # draft，忽略即可，后面照样按 max_side 精确缩放。
                    if hasattr(image, "draft"):
                        image.draft("RGB", (max_side, max_side))
                    image.load()
                    image = ImageOps.exif_transpose(image)
                    if image.mode not in ("RGB", "L"):
                        image = image.convert("RGB")
                    ratio = max_side / max(image.size)
                    target = (max(1, round(image.size[0] * ratio)),
                              max(1, round(image.size[1] * ratio)))
                    image = image.resize(target, Image.LANCZOS)
                    buf = io.BytesIO()
                    # optimize/progressive 只影响编码耗时与一点点体积，不影响画质；
                    # 关掉后同样 q85 下编码快一截，体积略大（对整体影响很小）。
                    image.save(buf, "JPEG", quality=quality, optimize=False,
                               progressive=False, subsampling=0)
        except Exception:
            logger.warning("CBZ 页面压缩失败，改按原图打包 path=%s", path, exc_info=True)
            return None
        shrunk = buf.getvalue()
        if len(shrunk) >= size:
            return None
        return ".jpg", shrunk

    def _merge_progress(self, done: int, total: int) -> None:
        """P0-8：当前这一本的页数写进 sub_*，不能覆盖队列级的 done/total。

        以前这里写 current_done/current_total，前端优先读它们，于是条在每本之间
        0→100→0 循环，而「第 3/10 本」的队列进度永远不显示。
        """
        with self.lock:
            self.merge_job["sub_done"] = int(done)
            self.merge_job["sub_total"] = int(total)
            self.merge_job["sub_unit"] = "页"
            self.merge_job["updated_at"] = now_str()

    def _merge_one(self, set_id: int) -> str:
        epoch = self._merge_epoch
        row = self.store.get_set(set_id)
        if not row:
            raise XiurenError("套图不存在")
        images = row.get("images") or []
        if not images:
            raise XiurenError("没有图片记录，无法合并")
        work = self.root / ".work" / str(set_id)
        ordered: list[Path] = []
        for item in images:
            path = Path(str(item.get("path") or ""))
            if not path.is_file():
                path = work / f"{int(item['idx']):04d}.img"
            if path.is_file():
                ordered.append(path)
        if not ordered:
            raise XiurenError("缺少待合并图片")
        missing = len(images) - len(ordered)
        detail = {"title": row.get("title") or row.get("site_id"), "category_label": row.get("category_label") or ""}
        if self._merge_epoch != epoch:
            raise XiurenError("已停止")
        # _pdf_target 会占住目标路径，防止两本同名套图并发合并时写进同一个文件；
        # 无论成功失败都必须在 finally 里归还（含测试直接调用 _merge_one 的场景）。
        target = self._pdf_target(row, detail)
        try:
            with self.lock:
                self.merge_job["current"] = f"合并 CBZ：{detail['title']}"
                self.merge_job["unit"] = "本"
                self.merge_job["sub_unit"] = "页"
                self.merge_job["sub_done"] = 0
                self.merge_job["sub_total"] = len(ordered)
                self.merge_job["updated_at"] = now_str()

            def _progress(done: int, total: int) -> None:
                self._merge_progress(done, total)
                if self._merge_epoch != epoch:
                    raise XiurenError("已停止")

            def _write_raw(tmp: Path, on_progress) -> dict:
                """直通打包：下载到的图是什么字节，就原样塞进 zip。

                CBZ 不需要 PDF 那套「按 A4 版心 + 目标 DPI 重排」的逻辑，阅读器
                自己会缩放。省掉解码+缩放+JPEG 重编码，画质零损失，一本 127 页
                从分钟级降到秒级。仍要占全局重型闸门名额：按需压缩/兜底转码
                仍是 Pillow CPU 活，必须和转码、ASR 一起排队。
                """
                transcode = None
                if self.settings.get_bool("photo_cbz_transcode", True, group="photo"):
                    transcode = self._cbz_page_transcode
                shrink = None
                if self.settings.get_bool("photo_cbz_shrink", True, group="photo"):
                    shrink = self._cbz_page_shrink
                return write_cbz_from_files(
                    ordered, tmp, title=detail["title"], progress=on_progress,
                    transcode=transcode, shrink=shrink,
                    max_workers=self.settings.get_int("photo_pdf_workers", 4, group="photo"),
                    cancel=lambda: self._merge_cancelled.is_set()
                    or self._merge_epoch != epoch,
                )

            writer = _write_raw
            if self._merge_epoch != epoch:
                raise XiurenError("已停止")
            # F03：先把新成品写到同目录临时路径并校验，成功后再原子替换旧成品；
            # 合并失败时旧成品必须还在，库中路径不指向已删文件。旧文件只在新成品
            # 落盘成功后才删除（且 _pdf_target 里不再提前删）。
            # 临时名带 set_id：两本并发合并时不能共用同一个临时文件（旧实现用
            # pid，同进程两个线程会写到同一路径，互相截断）。
            tmp_target = target.parent / (target.name + f".tmp-{set_id}")
            try:
                try:
                    result = writer(tmp_target, _progress)
                except Exception:
                    # 等重型闸门时被 stop_merge/shutdown 取消，统一转成「已停止」，
                    # 不能让合并 worker 把这次取消记成失败。
                    if self._merge_epoch != epoch or self._merge_cancelled.is_set():
                        raise XiurenError("已停止")
                    raise
                pages = cbz_page_count(tmp_target)
                if pages != len(ordered):
                    raise XiurenError(f"CBZ 页数校验失败：{pages} != {len(ordered)}")
                tmp_target.replace(target)
            except Exception:
                tmp_target.unlink(missing_ok=True)
                raise
            keep = self.settings.get_bool("photo_keep_images", False, group="photo")
            if keep:
                keep_dir = target.parent / f"{target.stem}_images"
                if keep_dir.exists():
                    shutil.rmtree(keep_dir, ignore_errors=True)
                shutil.move(str(work), str(keep_dir))
                self.store.replace_images(set_id, [
                    {"idx": int(item["idx"]), "url": item["url"]} for item in images
                ])
                for item in images:
                    path = keep_dir / f"{int(item['idx']):04d}.img"
                    if path.is_file():
                        self.store.set_image_done(set_id, int(item["idx"]), str(path), path.stat().st_size, "")
            else:
                shutil.rmtree(work, ignore_errors=True)
                self.store.clear_image_paths(set_id)
            # F02：缺失超过 40% 时不判 done，落 partial（CBZ 可用，但残缺、可重试补采）。
            final_state = "partial" if (images and missing / len(images) > 0.4) else "done"
            self.store.update_set(
                set_id, state=final_state, pdf_path=str(target), pdf_size=int(result["size"]),
                page_count=pages, downloaded_images=len(ordered),
                error=(f"缺少 {missing} 张图片，已跳过坏图（残缺，可重试补采）" if missing else ""),
                collected_at=now_str(),
            )
            logger.info("写真合并完成 id=%s title=%s pages=%d missing=%d cbz=%s size=%d",
                        set_id, detail["title"], pages, missing, target, result["size"])
            # 旧成品在库已指向新文件之后再删：万一上面写库失败，库仍指向旧的、
            # 仍然存在的文件，不会出现「库指向已删文件」。
            old = str(row.get("pdf_path") or "")
            if old and Path(old) != target and Path(old).is_file():
                try:
                    Path(old).unlink()
                except OSError:
                    logger.warning("删除旧合并文件失败 path=%s", old)
            return str(target)
        finally:
            with self.lock:
                self._merge_targets.discard(str(target))

    def _pdf_target(self, row: dict, detail: dict) -> Path:
        """合并文件的落点。采集器现在产 CBZ；历史 PDF 会在转换时被替换掉。

        注意（F03）：这里只计算目标路径，绝不删除旧成品；旧文件在新成品
        写好并校验通过后，由 _merge_one 负责删除。

        同名不同本：目标已存在**或正被另一本合并占用**时都加 ``[id]`` 后缀，
        避免两本同名套图并发合并写到同一个 .cbz（旧实现只判断 exists，
        并发时两本都看到“不存在”就选了同一个文件名）。
        """
        category = _safe_name(row.get("category_label") or detail.get("category_label") or "未分类", 60)
        title = _safe_name(detail.get("title") or row.get("title") or row.get("site_id"), 110)
        folder = self.root / category
        folder.mkdir(parents=True, exist_ok=True)
        with self.lock:
            old = str(row.get("pdf_path") or "")
            target = folder / f"{title}.cbz"
            if str(target) != old and (target.exists() or str(target) in self._merge_targets):
                target = folder / f"{title} [{row.get('id')}].cbz"
            self._merge_targets.add(str(target))
            return target

    def _save_cover(self, set_id: int, detail: dict, work: Path, scraper=None) -> None:
        url = str(detail.get("cover_url") or "").strip()
        candidates = [url] if url else []
        candidates += [str(item.get("url") or "") for item in (detail.get("images") or [])[:1]]
        target = self.cover_dir / f"{set_id}.jpg"
        scraper = scraper or self.scraper
        for candidate in candidates:
            if not candidate:
                continue
            try:
                content, _ = scraper.get_bytes(candidate)
                if not content:
                    continue
                image = Image.open(io.BytesIO(content))
                image.load()
                # 站点偶尔给带 EXIF Orientation 的封面，不转正的话列表里会横躺。
                image = ImageOps.exif_transpose(image)
                image = image.convert("RGB")
                width = max(300, self.settings.get_int("photo_cover_width", 600, group="photo"))
                image.thumbnail((width, 900), Image.Resampling.BICUBIC)
                image.save(target, "JPEG", quality=84, optimize=False)
                self.store.update_set(set_id, cover_path=str(target))
                return
            except Exception as exc:
                logger.warning("写真封面保存失败 id=%s url=%s：%s", set_id, candidate, exc)
        logger.warning("写真封面不可用 id=%s", set_id)

    def stop_collect(self) -> None:
        # F04：停止只作用于「采集」这一条链路。以前这里顺手把 _merge_epoch
        # 也 +1、清空 merge_queue，用户点「停止采集」会把正在写 CBZ 的那本
        # 一起打断（.part 被清、状态回 partial，CPU/IO 白做）。合并有独立的
        # stop_merge()；停机时由 shutdown_background_services() 两个都调。
        # force 标记在停止时清理，下次采集不再误用旧的强制语义。
        with self.lock:
            self._collect_epoch += 1
            self.force_ids.clear()
            for set_id in self.queue:
                try:
                    self.store.update_set(set_id, state="partial", error="已停止，等待重新采集")
                except Exception:
                    logger.exception("停止写真队列时更新下载状态失败 id=%s", set_id)
            self.queue.clear()
            job = self.collect_job
            if job.get("state") == "running" and int(job.get("active") or 0) > 0:
                job["stopping"] = True
                job["message"] = f"已停止入队，{job.get('active', 0)} 本正在收尾"
            else:
                job["state"] = "canceled"
                job["finished_at"] = now_str()
                job["updated_at"] = now_str()
                job["stopping"] = True
                job["message"] = "已停止写真采集队列（合并任务继续）"
            # 合并任务状态不在这里改：它可能还在正常写 CBZ，不能被误标 canceled。

    def stop_merge(self) -> None:
        """只停合并链路：在跑的 _merge_one 在下一个检查点退出，队列退回 partial。"""
        with self.lock:
            self._merge_epoch += 1
            for set_id in self.merge_queue:
                try:
                    self.store.update_set(set_id, state="partial", error="已停止，等待重新合并")
                except Exception:
                    logger.exception("停止写真合并队列时更新状态失败 id=%s", set_id)
            self.merge_queue.clear()
            merge_job = self.merge_job
            if merge_job.get("state") == "running":
                if int(merge_job.get("active") or 0) > 0:
                    merge_job["stopping"] = True
                    merge_job["message"] = "已停止入队，正在合并的本正在收尾"
                else:
                    merge_job["state"] = "canceled"
                    merge_job["finished_at"] = now_str()
                    merge_job["updated_at"] = now_str()
                    merge_job["stopping"] = True
                    merge_job["message"] = "已停止写真合并队列"

    # ------------------------------------------------------------------ errors
    def collect_status(self) -> dict:
        with self.lock:
            job = attach_progress(copy.deepcopy(self.collect_job), unit="本")
            job["queue"] = len(self.queue)
            return job

    def schedule_message(self) -> str:
        with self.lock:
            if self.scan_job["state"] == "running":
                return self.scan_job.get("message") or "写真扫描中"
            if self.collect_job["state"] == "running":
                return self.collect_job.get("message") or "写真采集中"
            if self.merge_job["state"] == "running":
                return self.merge_job.get("message") or "写真 CBZ 合并中"
            if self.tag_job["state"] == "running":
                return self.tag_job.get("message") or "写真标签同步中"
        return ""

    def run_scheduled(self, details: bool = False, incremental: bool = True) -> tuple[bool, str]:
        if self.busy():
            return False, "写真任务正在执行，稍后再试"
        return self.start_scan(
            categories=[], pages=0, details=details, auto_collect=True, incremental=incremental,
        )
