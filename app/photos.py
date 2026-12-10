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
from typing import Any

from PIL import Image, ImageOps

from .adapters.danryoku import DanryokuPhotoScraper
from .adapters.xiuren import XiurenError, XiurenPhotoScraper
from .config import COVERS_DIR, PHOTO_SOURCES
from .db import Database, now_str
from .photo_db import PhotoStore
from .photos_cbz import page_count as cbz_page_count
from .photos_cbz import write_cbz
from .photos_pdf import render_pages
from .settings import Settings

logger = logging.getLogger(__name__)

PHOTO_SCRAPERS = {
    "xiuren": XiurenPhotoScraper,
    "danryoku": DanryokuPhotoScraper,
}


def _safe_name(value: str, limit: int = 120) -> str:
    text = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", str(value or "")).strip(" .")
    text = re.sub(r"\s+", " ", text)
    return (text[:limit].rstrip(" .") or "未命名")


class PhotoManager:
    def __init__(self, db: Database, settings: Settings,
                 scraper: XiurenPhotoScraper | None = None,
                 scrapers: dict[str, object] | None = None) -> None:
        self.db = db
        self.settings = settings
        self.store = PhotoStore(db)
        self.store.recover_pending()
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
        # F04：停止代次。stop_collect 时两边 +1；在跑的 _collect_one/_merge_one
        # 按进入时记下的代次比对，代次变了就中断；worker 循环也不再取新任务。
        # start_collect 不清代次——旧 worker 靠代次自行退出，退出时若队列里有
        # 停止后新入队的任务，由 finally 重启一个新 worker 来消费。
        self._collect_epoch = 0
        self._merge_epoch = 0
        self.worker: threading.Thread | None = None
        self.merge_queue: list[int] = []
        self.merge_active: set[int] = set()
        self.merge_worker: threading.Thread | None = None
        self.stop_event = threading.Event()
        self.scan_stop = threading.Event()
        self.tag_stop = threading.Event()
        self.scan_job = self._job("扫描写真分类")
        self.collect_job = self._job("采集写真套图")
        self.merge_job = self._job("合并写真 CBZ")
        self.tag_job = self._job("同步写真标签")
        self.cover_dir = COVERS_DIR / "photos"
        self.cover_dir.mkdir(parents=True, exist_ok=True)
        self._restore_pending()

    def _restore_pending(self) -> None:
        """把上次进程留下的下载/合并队列恢复出来，避免重启后要用户重新添加。"""
        queued = self.store.list_ids_by_state("queued")
        merging = self.store.list_ids_by_state("merging")
        if queued:
            self.queue = queued
            self.collect_job = self._job("采集写真套图")
            self.collect_job.update(
                state="running", total=len(queued), started_at=now_str(),
                current=f"已恢复下载队列：{len(queued)} 本",
            )
            self.worker = threading.Thread(target=self._collect_worker, name="photo-collect", daemon=True)
            self.worker.start()
            logger.info("恢复写真下载队列 %d 本", len(queued))
        if merging:
            self.merge_queue = merging
            self.merge_job = self._job("合并写真 CBZ")
            self.merge_job.update(
                state="running", total=len(merging), started_at=now_str(),
                current=f"已恢复合并队列：{len(merging)} 本",
            )
            self.merge_worker = threading.Thread(target=self._merge_worker, name="photo-merge", daemon=True)
            self.merge_worker.start()
            logger.info("恢复写真合并队列 %d 本", len(merging))

    @staticmethod
    def _job(name: str) -> dict:
        return {
            "name": name, "state": "idle", "message": "", "total": 0, "done": 0,
            "failed": 0, "current": "", "page": 0, "pages": 0, "new": 0,
            "found": 0, "started_at": "", "finished_at": "", "errors": [],
            "active": 0, "stopping": False, "logs": [],
        }

    # ------------------------------------------------------------------ paths
    @property
    def root(self) -> Path:
        """写真独立根目录：优先取 photo 分区的 download_root，未设置才回退全局。"""
        raw = str(self.settings.get("photo_subdir", "写真", group="photo") or "").strip()
        base = self.settings.root_for("photo")
        path = base / _safe_name(raw, 60) if raw else base
        path.mkdir(parents=True, exist_ok=True)
        return path

    # ----------------------------------------------------------------- status
    def status(self) -> dict:
        with self.lock:
            collect = copy.deepcopy(self.collect_job)
            collect["queue"] = len(self.queue)
            merge = copy.deepcopy(self.merge_job)
            merge["queue"] = len(self.merge_queue)
            return {
                "scan": copy.deepcopy(self.scan_job),
                "collect": collect,
                "merge": merge,
                "tag": copy.deepcopy(self.tag_job),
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
        getattr(logger, level if level in ("info", "warning", "error") else "info")(message)

    # ------------------------------------------------------------------- nav
    def scraper_for(self, source: str):
        """按套图/分类所属 source 取适配器；未知 source 回退到第一个源。"""
        key = str(source or "")
        return self.scrapers.get(key) or self.scraper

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
        job = self.scan_job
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
            with self.lock:
                job["total"] = len(leaves)
            if not leaves:
                raise XiurenError("排除分类后没有可扫描的分类")
            if skipped:
                self._log(job, f"已跳过 {skipped} 个排除分类")
            max_pages = int(pages or self.settings.get_int("photo_max_pages", 0, group="photo") or 0)
            if incremental and not max_pages:
                max_pages = 1
            failed_cats = 0
            for cat_index, cat in enumerate(leaves, 1):
                if self.scan_stop.is_set():
                    raise XiurenError("扫描已停止")
                self._log(job, f"扫描分类 {cat_index}/{len(leaves)}：{cat['label']}")
                with self.lock:
                    job["current"] = str(cat["label"])
                try:
                    self._scan_category(cat, max_pages, job, new_ids)
                except Exception as exc:
                    if self.scan_stop.is_set():
                        raise XiurenError("扫描已停止") from exc
                    # 单个站点被限流/验证码拦住时，只跳过这个分类，别让整轮扫描陪葬。
                    logger.warning("写真分类扫描失败 %s：%s", cat.get("label"), exc)
                    message = f"{cat.get('label')}：{str(exc)[:220]}"
                    failed_cats += 1
                    with self.lock:
                        job["errors"] = (job.get("errors") or [])[-9:] + [str(message)]
                        job["done"] = cat_index
                    self._log(job, f"分类扫描失败：{message}", "error")
                    continue
                with self.lock:
                    job["done"] = cat_index
            # F06：全部分类都失败时扫描状态不得判 done（否则定时任务误报完成，
            # 失败页的套图也永远不再补扫）。
            if leaves and failed_cats >= len(leaves):
                with self.lock:
                    job["state"] = "error"
                    job["finished_at"] = now_str()
                self._log(job, f"扫描失败：{failed_cats}/{len(leaves)} 个分类全部失败", "error")
                return
            if details and new_ids:
                self._sync_details_for_ids(new_ids, job)
            with self.lock:
                job["state"] = "done"
                job["finished_at"] = now_str()
            self._log(job, f"扫描完成：{job['found']} 本，新增 {job['new']} 本")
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
                if ids:
                    started, message = self.start_collect(ids=ids)
                    self._log(job, f"扫描完成，自动入队 {len(ids)} 本：{message}")
        except Exception as exc:
            logger.exception("写真扫描失败")
            with self.lock:
                job["state"] = "error"
                job["finished_at"] = now_str()
                job["errors"] = (job.get("errors") or [])[-9:] + [str(exc)[:300]]
            self._log(job, f"扫描失败：{exc}", "error")

    def _scan_category(self, cat: dict, max_pages: int, job: dict, new_ids: list[int]) -> None:
        scraper = self.scraper_for(str(cat.get("source") or ""))
        page = 1
        total_pages = 1
        while page <= total_pages:
            if self.scan_stop.is_set():
                raise XiurenError("扫描已停止")
            cards, total_pages, total_sets = scraper.fetch_listing(str(cat["url"]), page)
            with self.lock:
                job["page"] = page
                job["pages"] = total_pages
                job["current"] = str(cat["label"])
            for card in cards:
                set_id, created = self.store.upsert_set(
                    card, str(cat["key"]), str(cat["label"])
                )
                with self.lock:
                    job["found"] += 1
                    if created:
                        job["new"] += 1
                        new_ids.append(set_id)
            self.store.set_category_stats(str(cat["key"]), total_pages, total_sets)
            if max_pages and page >= max_pages:
                break
            if page >= total_pages:
                break
            page += 1
            time.sleep(0.12)

    def stop_scan(self) -> None:
        self.scan_stop.set()

    # --------------------------------------------------------------- metadata
    def _sync_details_for_ids(self, ids: list[int], job: dict | None = None) -> None:
        for index, set_id in enumerate(ids, 1):
            if self.scan_stop.is_set():
                return
            row = self.store.get_set(set_id)
            if not row:
                continue
            try:
                detail = self.scraper_for(str(row.get("source") or "")).fetch_detail(str(row["url"]))
                images = detail.get("images") or []
                fields: dict = {
                    "title": detail["title"],
                    "cover_url": detail.get("cover_url") or row.get("cover_url") or "",
                    "published_at": detail.get("published_at") or "",
                    "tags": detail.get("tags") or [],
                    "last_scraped_at": now_str(),
                }
                if images:
                    # F06：详情解析出空图片列表时，不替换已有图片记录、不把总图数写成 0。
                    fields["total_images"] = int(detail.get("total_images") or 0) or len(images)
                    self.store.update_set(set_id, **fields)
                    self.store.replace_images(set_id, images)
                else:
                    self.store.update_set(set_id, **fields)
            except Exception as exc:
                logger.warning("写真详情同步失败 id=%s：%s", set_id, exc)
            if job:
                with self.lock:
                    job["current"] = f"同步标签 {index}/{len(ids)}"

    def start_sync_tags(self, filters: dict | None = None, limit: int = 0) -> tuple[bool, str]:
        with self.lock:
            if self.tag_job["state"] == "running":
                return False, "标签同步已在进行中"
            self.tag_stop.clear()
            self.tag_job = self._job("同步写真标签")
            self.tag_job.update(state="running", started_at=now_str())
        thread = threading.Thread(target=self._tag_worker, args=(filters or {}, limit), name="photo-tags", daemon=True)
        thread.start()
        return True, "已开始同步写真标签"

    def _tag_worker(self, filters: dict, limit: int) -> None:
        job = self.tag_job
        try:
            ids = self.store.collect_ids(filters={**filters, "state": filters.get("state") or "all"}, limit=limit)
            with self.lock:
                job["total"] = len(ids)
            for index, set_id in enumerate(ids, 1):
                if self.tag_stop.is_set():
                    raise XiurenError("标签同步已停止")
                row = self.store.get_set(set_id)
                if not row:
                    continue
                with self.lock:
                    job["current"] = str(row.get("title") or set_id)
                try:
                    detail = self.scraper_for(str(row.get("source") or "")).fetch_detail(str(row["url"]))
                    images = detail.get("images") or []
                    fields = {
                        "title": detail["title"],
                        "cover_url": detail.get("cover_url") or row.get("cover_url") or "",
                        "published_at": detail.get("published_at") or "",
                        "tags": detail.get("tags") or [],
                        "last_scraped_at": now_str(),
                    }
                    if images:
                        # F06：空图片列表不替换已有记录、不把总图数写成 0（同详情同步）。
                        fields["total_images"] = int(detail.get("total_images") or 0) or len(images)
                        self.store.update_set(set_id, **fields)
                        self.store.replace_images(set_id, images)
                    else:
                        self.store.update_set(set_id, **fields)
                    with self.lock:
                        job["done"] += 1
                except Exception as exc:
                    logger.warning("写真标签同步失败 id=%s：%s", set_id, exc)
                    with self.lock:
                        job["failed"] += 1
                        job["errors"] = (job.get("errors") or [])[-9:] + [f"{set_id}: {str(exc)[:200]}"]
                time.sleep(0.08)
            with self.lock:
                job["state"] = "done"
                job["finished_at"] = now_str()
            self._log(job, f"标签同步完成：{job['done']} 本，失败 {job['failed']}")
        except Exception as exc:
            logger.exception("写真标签同步失败")
            with self.lock:
                job["state"] = "error"
                job["finished_at"] = now_str()
                job["errors"] = (job.get("errors") or [])[-9:] + [str(exc)[:300]]
            self._log(job, f"标签同步失败：{exc}", "error")

    def stop_tags(self) -> None:
        self.tag_stop.set()

    # ----------------------------------------------------------------- collect
    def start_collect(self, ids: list[int] | None = None, filters: dict | None = None,
                      limit: int = 0, force: bool = False) -> tuple[bool, str]:
        ids = self.store.collect_ids(ids=ids, filters=filters, limit=limit)
        if not ids:
            return False, "没有需要采集的套图"
        with self.lock:
            if force:
                self.force_ids.update(int(item) for item in ids)
            added = 0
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
                row = self.store.get_set(set_id)
                if row and not stopping and str(row.get("state") or "") in ("downloading", "merging"):
                    continue
                if set_id not in self.queue:
                    self.queue.append(int(set_id))
                    self.store.update_set(set_id, state="queued", error="")
                    added += 1
            if not added:
                return False, "这些套图已经在下载或合并队列中"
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
            self.collect_job["current"] = self.collect_job.get("current") or "准备下载"
            if not worker_alive:
                self.worker = threading.Thread(target=self._collect_worker, name="photo-collect", daemon=True)
                self.worker.start()
        return True, f"已加入写真队列，共 {added} 本"

    def _collect_worker(self) -> None:
        job = self.collect_job
        epoch = self._collect_epoch
        set_workers = max(1, min(self.settings.get_int("photo_set_concurrency", 3, group="photo"), 6))
        futures = {}
        pool = ThreadPoolExecutor(max_workers=set_workers, thread_name_prefix="photo-set")
        stopped_early = False
        try:
            while True:
                with self.lock:
                    while (self.queue and len(futures) < set_workers
                           and not job.get("stopping") and self._collect_epoch == epoch):
                        set_id = self.queue.pop(0)
                        futures[pool.submit(self._collect_one, set_id)] = set_id
                    job["active"] = len(futures)
                    if futures:
                        job["current"] = f"{len(futures)} 本并行"
                    # F04：停止（或新一轮停止）后不再取新任务；正在跑的收尾后退出，
                    # 队列里剩下的（停止后新入队的）留给 finally 重启的新 worker。
                    if not futures and (not self.queue or job.get("stopping")
                                        or self._collect_epoch != epoch):
                        stopped_early = bool(self.queue)
                        job["state"] = "done"
                        job["finished_at"] = now_str()
                        job["current"] = ""
                        job["active"] = 0
                        total = job.get("done", 0) + job.get("failed", 0)
                        if job.get("stopping") or self._collect_epoch != epoch:
                            job["message"] = f"写真队列已停止：成功 {job.get('done', 0)}，失败 {job.get('failed', 0)}"
                        else:
                            job["message"] = f"写真队列完成：成功 {job.get('done', 0)}，失败 {job.get('failed', 0)}，共 {total}"
                        if self.worker is threading.current_thread():
                            self.worker = None
                        break
                done, _ = wait(list(futures), timeout=0.5, return_when=FIRST_COMPLETED)
                for future in done:
                    set_id = futures.pop(future)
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
                        if futures:
                            job["current"] = f"{len(futures)} 本并行"
        finally:
            pool.shutdown(wait=False)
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
        try:
            return self._collect_one_inner(set_id, row, epoch)
        finally:
            with self.lock:
                self._collecting.discard(set_id)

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
        detail = scraper.fetch_detail(str(row["url"]))
        self._check_collect_stopped(epoch)
        images = detail.get("images") or []
        if not images:
            raise XiurenError("详情页没有解析到图片")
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
        for item in images:
            idx = int(item["idx"])
            path = work / f"{idx:04d}.img"
            if path.is_file() and path.stat().st_size > 0:
                done += 1
                self.store.set_image_done(set_id, idx, str(path), path.stat().st_size, "")
                continue
            src = already.get(idx)
            if src:
                try:
                    shutil.copyfile(src, path)
                    done += 1
                    self.store.set_image_done(set_id, idx, str(path), path.stat().st_size, "")
                    continue
                except OSError:
                    pass
            todo.append(item)
        if done:
            self.store.update_set(set_id, downloaded_images=done)
            logger.info("写真断点续采 id=%s：复用已下载 %d/%d 张", set_id, done, len(images))
        workers = max(1, min(self.settings.get_int("photo_workers", 4, group="photo"), 8))
        failures: list[str] = []

        def fetch(item: dict) -> tuple[int, Path, int, str]:
            idx = int(item["idx"])
            path = work / f"{idx:04d}.img"
            size, ctype = scraper.download_image(str(item["url"]), path)
            return idx, path, size, ctype

        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="photo-img") as pool:
            futures = [pool.submit(fetch, item) for item in todo]
            for future in as_completed(futures):
                self._check_collect_stopped(epoch)
                try:
                    idx, path, size, ctype = future.result()
                    done += 1
                    self.store.set_image_done(set_id, idx, str(path), size, ctype)
                    with self.lock:
                        if self.collect_job.get("current") == f"套图 #{set_id}":
                            self.collect_job["current_done"] = done
                            self.collect_job["current_total"] = len(images)
                    self.store.update_set(set_id, downloaded_images=done)
                except Exception as exc:
                    if "已停止" in str(exc):
                        raise
                    failures.append(str(exc)[:240])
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
            f"缺少 {missing} 张图片，PDF 已跳过坏图（残缺，可重试补采）"
            if partial_missing else
            (f"缺少 {missing} 张图片，PDF 已跳过坏图" if missing else "")
        )
        self._save_cover(set_id, detail, work, scraper)
        # 图片下载完就释放下载槽，CBZ 打包进入独立队列；下一本可以立刻开始下载。
        with self.lock:
            self.store.update_set(
                set_id, state="merging", total_images=len(images),
                downloaded_images=len(ordered), error=warning,
            )
            self._enqueue_merge_locked(set_id)
            if self.collect_job.get("current") == f"套图 #{set_id}":
                self.collect_job["current"] = f"已下载，等待合并：{detail['title']}"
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
            self.merge_job.update(state="running", started_at=now_str())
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
        workers = max(1, min(self.settings.get_int("photo_merge_concurrency", 1, group="photo"), 2))
        futures = {}
        pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="photo-pdf")
        stopped_early = False
        try:
            while True:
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
                        job["state"] = "done"
                        job["finished_at"] = now_str()
                        job["current"] = ""
                        job["active"] = 0
                        job["message"] = (
                            f"写真 CBZ 合并完成：成功 {job.get('done', 0)}，"
                            f"失败 {job.get('failed', 0)}"
                        )
                        if self.merge_worker is threading.current_thread():
                            self.merge_worker = None
                        break
                done, _ = wait(list(futures), timeout=0.5, return_when=FIRST_COMPLETED)
                for future in done:
                    set_id = futures.pop(future)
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
            with self.lock:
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

    def _merge_progress(self, done: int, total: int) -> None:
        with self.lock:
            self.merge_job["current_done"] = int(done)
            self.merge_job["current_total"] = int(total)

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
        target = self._pdf_target(row, detail)
        if self._merge_epoch != epoch:
            raise XiurenError("已停止")
        with self.lock:
            self.merge_job["current"] = f"合并 CBZ：{detail['title']}"
            self.merge_job["current_done"] = 0
            self.merge_job["current_total"] = len(ordered)
        parts = render_pages(
            ordered,
            quality=self.settings.get_int("photo_pdf_quality", 82, group="photo"),
            dpi=self.settings.get_int("photo_pdf_dpi", 150, group="photo"),
            workers=self.settings.get_int("photo_pdf_workers", 3, group="photo"),
            progress=self._merge_progress,
        )
        if self._merge_epoch != epoch:
            raise XiurenError("已停止")
        entries = [(f"{index:03d}.jpg", part[0]) for index, part in enumerate(parts, 1)]
        # F03：先把新成品写到同目录临时路径并校验，成功后再原子替换旧成品；
        # 合并失败时旧成品必须还在，库中路径不指向已删文件。旧文件只在新成品
        # 落盘成功后才删除（且 _pdf_target 里不再提前删）。
        tmp_target = target.parent / (target.name + f".tmp-{os.getpid()}")
        try:
            result = write_cbz(entries, tmp_target, title=detail["title"])
            pages = cbz_page_count(tmp_target)
            if pages != len(ordered):
                raise XiurenError(f"CBZ 页数校验失败：{pages} != {len(ordered)}")
            tmp_target.replace(target)
        except Exception:
            tmp_target.unlink(missing_ok=True)
            raise
        old = str(row.get("pdf_path") or "")
        if old and Path(old) != target and Path(old).is_file():
            try:
                Path(old).unlink()
            except OSError:
                logger.warning("删除旧合并文件失败 path=%s", old)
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
        return str(target)

    def _pdf_target(self, row: dict, detail: dict) -> Path:
        """合并文件的落点。采集器现在产 CBZ；历史 PDF 会在转换时被替换掉。

        注意（F03）：这里只计算目标路径，绝不删除旧成品；旧文件在新成品
        写好并校验通过后，由 _merge_one 负责删除。
        """
        category = _safe_name(row.get("category_label") or detail.get("category_label") or "未分类", 60)
        title = _safe_name(detail.get("title") or row.get("title") or row.get("site_id"), 110)
        folder = self.root / category
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / f"{title}.cbz"
        old = str(row.get("pdf_path") or "")
        if target.exists() and str(target) != old:
            target = folder / f"{title} [{row.get('id')}].cbz"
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
        # F04：停止要能停掉正在采集/合并的任务——代次 +1 后，在跑的
        # _collect_one/_merge_one 在下一个检查点中断，worker 循环也不再取新任务。
        # force 标记在停止时清理，下次采集不再误用旧的强制语义。
        with self.lock:
            self._collect_epoch += 1
            self._merge_epoch += 1
            self.force_ids.clear()
            for set_id in self.queue:
                try:
                    self.store.update_set(set_id, state="partial", error="已停止，等待重新采集")
                except Exception:
                    logger.exception("停止写真队列时更新下载状态失败 id=%s", set_id)
            self.queue.clear()
            # 未开始合并的套图退回“部分合成”，避免状态永远停在 merging。
            for set_id in self.merge_queue:
                try:
                    self.store.update_set(set_id, state="partial", error="已停止，等待重新合并")
                except Exception:
                    logger.exception("停止写真队列时更新状态失败 id=%s", set_id)
            self.merge_queue.clear()
            job = self.collect_job
            if job.get("state") == "running" and int(job.get("active") or 0) > 0:
                job["stopping"] = True
                job["message"] = f"已停止入队，{job.get('active', 0)} 本正在收尾"
            else:
                job["state"] = "done"
                job["finished_at"] = now_str()
                job["stopping"] = True
                job["message"] = "已停止写真队列"
            merge_job = self.merge_job
            if merge_job.get("state") == "running":
                if int(merge_job.get("active") or 0) > 0:
                    merge_job["stopping"] = True
                    merge_job["message"] = "已停止入队，正在合并的本正在收尾"
                else:
                    merge_job["state"] = "done"
                    merge_job["finished_at"] = now_str()
                    merge_job["stopping"] = True
                    merge_job["message"] = "已停止写真合并队列"

    # ------------------------------------------------------------------ errors
    def collect_status(self) -> dict:
        with self.lock:
            job = copy.deepcopy(self.collect_job)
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
