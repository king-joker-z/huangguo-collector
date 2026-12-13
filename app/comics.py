"""Wnacg 汉化漫画采集管理器。

与写真 `PhotoManager` 分开一套：独立表、独立队列、独立工作目录、独立
CBZ 合并线程。漫画的扫描只走一次列表页，列表页已经带标题/封面/时间/
页数/话数，不再为每本打开详情；只有真正采集时才打开详情页拿标签和章节。
"""
from __future__ import annotations

import io
import logging
import math
import os
import re
import shutil
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait
from pathlib import Path

from PIL import Image, ImageOps

from .comic_db import ComicStore
from .config import COVERS_DIR
from .db import Database, now_str
from .photos_cbz import write_cbz_from_files
from .settings import Settings

logger = logging.getLogger(__name__)

_SAFE_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_TERMINAL_TTL = 10 * 60


def _safe_name(value: str, limit: int = 110) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    text = _SAFE_RE.sub("_", text).strip(" .")
    return (text[:limit].rstrip() or "未命名")


def _as_int(value, default: int = 0) -> int:
    try:
        return int(float(str(value)))
    except (TypeError, ValueError):
        return default


class ComicManager:
    def __init__(self, db: Database, settings: Settings, scraper=None) -> None:
        self.db = db
        self.settings = settings
        self._store: ComicStore | None = None
        if scraper is None:
            from .adapters.wnacg import WnacgScraper

            scraper = WnacgScraper(settings)
        self.scraper = scraper
        self.lock = threading.RLock()
        self.scan_stop = threading.Event()
        self.collect_stop = threading.Event()
        self.merge_stop = threading.Event()
        self.scan_thread: threading.Thread | None = None
        self.worker: threading.Thread | None = None
        self.merge_worker: threading.Thread | None = None
        self.queue: list[int] = []
        self.merge_queue: list[int] = []
        self._collecting: set[int] = set()
        self._force_ids: set[int] = set()
        # partial 是「源站坏页已跳过、CBZ 已生成」；强制重试也必须保留工作目录，
        # 只补缺页，不能把已下载的 18 页全部重下。
        self._resume_ids: set[int] = set()
        self.scan_job = self._job("扫描漫画列表")
        self.collect_job = self._job("采集漫画")
        self.merge_job = self._job("合并漫画 CBZ")
        self._restore_done = False
        self.cover_dir = COVERS_DIR / "comics"
        self.cover_dir.mkdir(parents=True, exist_ok=True)
        self._root_cache: tuple[str, float, Path] | None = None

    @property
    def store(self) -> ComicStore:
        if self._store is None:
            self._store = ComicStore(self.db)
        return self._store

    def start_restored(self) -> None:
        if self._restore_done:
            return
        self._restore_done = True
        queued = self.store.list_ids_by_state(["queued", "downloading", "merging"])
        if queued:
            self.store.set_states(queued, "queued", "程序重启，重新排队")
            with self.lock:
                self.queue = list(queued)
                self.collect_job.update(
                    state="running", total=len(queued), started_at=now_str(), unit="本",
                    current=f"已恢复漫画下载队列：{len(queued)} 本",
                )
            self._start_collect_worker()
        logger.info("漫画任务已恢复：%d 本", len(queued))

    # ---------------------------------------------------------------- job
    @staticmethod
    def _job(name: str) -> dict:
        return {
            "name": name, "state": "idle", "phase": "", "message": "",
            "done": 0, "total": 0, "failed": 0, "unit": "",
            "sub_done": 0, "sub_total": 0, "sub_unit": "",
            "current": "", "errors": [], "started_at": "", "finished_at": "",
        }

    def _log(self, job: dict, message: str) -> None:
        with self.lock:
            errors = list(job.get("errors") or [])
            errors.append(message[:300])
            job["errors"] = errors[-30:]
            job["message"] = message[:300]

    def _touch(self, job: dict, **fields) -> None:
        with self.lock:
            job.update(fields)
            job["updated_at"] = now_str()

    def _fetch_listing_page(self, url: str, page: int):
        """取一页列表；Wnacg 支持页级重试，避免一次 403/429 就把整类中断。"""
        retries = max(0, int(getattr(self.scraper, "page_retries", 0) or 0))
        base_delay = max(0.0, float(getattr(self.scraper, "page_retry_delay", 0.0) or 0.0))
        attempts = retries + 1
        for attempt in range(attempts):
            try:
                return self.scraper.fetch_listing(url, page)
            except Exception as exc:
                if attempt >= attempts - 1:
                    raise
                text = str(exc)
                blocked = "403" in text or "429" in text
                delay = (base_delay * 4 if blocked else base_delay) * (attempt + 1)
                logger.warning(
                    "漫画列表第 %s 页失败（第 %s/%s 次），%s 秒后重试：%s",
                    page, attempt + 1, attempts, round(delay, 1), exc,
                )
                remaining = max(0.5, delay)
                while remaining > 0:
                    if self.scan_stop.is_set():
                        raise RuntimeError("漫画扫描已停止")
                    chunk = min(1.0, remaining)
                    time.sleep(chunk)
                    remaining -= chunk
        raise RuntimeError("漫画列表重试次数耗尽")

    @property
    def root(self) -> Path:
        explicit = (
            self.settings.get("comic_root", "", group="comic")
            or os.environ.get("HUANGGUO_COMIC_ROOT", "")
        ).strip()
        raw = self.settings.get("download_root", "", group="comic") or self.settings.get("download_root", "")
        subdir = self.settings.get("comic_subdir", "漫画", group="comic") or ""
        cache_key = f"{explicit}|{raw}|{subdir}"
        cached = self._root_cache
        if cached and cached[0] == cache_key and time.monotonic() - cached[1] < 30:
            return cached[2]
        if explicit:
            # 最终目录：用户明确填 /漫画 或 HUANGGUO_COMIC_ROOT=/漫画 时，
            # 直接落在 /漫画，不再额外拼一层 comic_subdir。
            target = Path(explicit).expanduser()
        elif self._mounted_manga_dir() is not None:
            # docker-compose 常见的挂载：/downloads 给短剧，漫画单独挂 /漫画。
            # 只要容器里存在这个目录，漫画就优先写它，避免误写进 /downloads/漫画。
            target = self._mounted_manga_dir()
        else:
            base = Path(raw).expanduser() if str(raw).strip() else self.settings.root_for("comic")
            clean_subdir = str(subdir).strip(" /\\")
            # 兼容旧配置：根目录本身已经以「漫画」结尾时，不再重复拼成 /漫画/漫画。
            if clean_subdir and base.name != clean_subdir:
                target = base / clean_subdir
            else:
                target = base
        self._root_cache = (cache_key, time.monotonic(), target)
        return target

    @staticmethod
    def _mounted_manga_dir() -> Path | None:
        """容器内单独挂载的 /漫画 目录；不存在（含 Windows 本机）返回 None。

        抽成静态方法是为了让「挂载存在」可被单测替换，而不是去 mock os.name ——
        mock os.name 会连带改变 pathlib 的工厂行为，测试里会直接炸掉。
        """
        candidate = Path("/漫画")
        try:
            return candidate if candidate.is_dir() else None
        except OSError:
            return None

    def invalidate_paths(self) -> None:
        """设置页保存下载根/子目录后立即丢掉 30 秒路径缓存。"""
        with self.lock:
            self._root_cache = None

    def _style_path(self, row: dict) -> Path:
        category = _safe_name(row.get("category_label") or row.get("category_key") or "未分类", 60)
        title = _safe_name(row.get("title") or row.get("site_id") or "未命名")
        return self.root / category / f"{title} [{row.get('site_id') or row.get('id')}].cbz"

    def _detail_work(self, book_id: int) -> Path:
        return self.root / ".work" / str(int(book_id))

    def status(self) -> dict:
        with self.lock:
            snapshots = {
                "scan": dict(self.scan_job),
                "collect": dict(self.collect_job),
                "merge": dict(self.merge_job),
            }
            queue_size = len(self.queue) + len(self._collecting)
            merge_size = len(self.merge_queue)
        try:
            stats = self.store.stats()
        except Exception:
            stats = {}
        try:
            categories = self.store.categories()
        except Exception:
            categories = []
        return {
            "jobs": snapshots,
            **snapshots,
            "stats": stats,
            "categories": categories,
            "root": str(self.root),
            "queue": queue_size,
            "merge_queue": merge_size,
            "active": bool(self.busy()),
        }

    def busy(self) -> bool:
        return bool(
            (self.scan_thread and self.scan_thread.is_alive())
            or (self.worker and self.worker.is_alive())
            or (self.merge_worker and self.merge_worker.is_alive())
            or self.queue or self.merge_queue
        )

    def schedule_message(self) -> str:
        if self.scan_job.get("state") == "running":
            return str(self.scan_job.get("message") or "漫画扫描中")
        if self.collect_job.get("state") == "running":
            return str(self.collect_job.get("message") or "漫画采集中")
        if self.merge_job.get("state") == "running":
            return str(self.merge_job.get("message") or "漫画合并中")
        return ""

    # ---------------------------------------------------------------- 分类
    def refresh_categories(self) -> list[dict]:
        items = self.scraper.fetch_categories()
        self.store.replace_categories(items)
        return self.store.categories()

    def ensure_categories(self) -> list[dict]:
        items = self.store.categories()
        if items:
            return items
        try:
            return self.refresh_categories()
        except Exception as exc:
            logger.warning("漫画分类初始化失败，使用内置三个汉化入口：%s", exc)
            from .adapters.wnacg import DEFAULT_CATEGORIES

            self.store.replace_categories(DEFAULT_CATEGORIES)
            return self.store.categories()

    # ---------------------------------------------------------------- 扫描
    def start_scan(self, categories: list[str] | None = None, mode: str = "auto",
                   max_pages: int = 0, auto_collect: bool = False,
                   reset: bool = False) -> tuple[bool, str]:
        # 分类初始化可能要访问站点；不要在持有管理器锁时做网络请求，
        # 否则这几十秒里 /comics/status 和停止按钮都会被锁住。
        cats = self.ensure_categories()
        with self.lock:
            if self.scan_thread and self.scan_thread.is_alive():
                return False, "已有漫画扫描在进行中"
            self.scan_stop.clear()
            keys = [c["key"] for c in cats]
            selected = [k for k in (categories or []) if k in keys] or keys
            if reset or mode == "full":
                self.store.reset_full_scan(selected)
            self.scan_job = self._job("扫描漫画列表")
            self.scan_job.update(
                state="running", started_at=now_str(), unit="页",
                message="准备扫描漫画列表", current="准备读取分类分页",
                engine="全量" if mode == "full" else ("增量" if mode == "incremental" else "自动"),
                updated_at=now_str(),
            )
            self.scan_thread = threading.Thread(
                target=self._scan_run,
                args=(selected, str(mode or "auto"), int(max_pages or 0), bool(auto_collect)),
                name="comic-scan", daemon=True,
            )
            self.scan_thread.start()
        return True, "漫画扫描已开始（首次全量，完成后只扫前三页）"

    def stop_scan(self) -> None:
        self.scan_stop.set()
        with self.lock:
            if self.scan_job.get("state") == "running":
                self.scan_job["message"] = "正在停止漫画扫描…"
                self.scan_job["updated_at"] = now_str()

    def _scan_run(self, keys: list[str], mode: str, max_pages: int,
                  auto_collect: bool) -> None:
        job = self.scan_job
        errors: list[str] = []
        new_total = 0
        found_total = 0
        heartbeat_stop = threading.Event()

        def _heartbeat_loop() -> None:
            # 页面请求偶尔会卡在 Cloudflare/网络上，心跳只写日志，不伪装进度；
            # UI 仍会根据 updated_at 显示「上游可能较慢」，但 docker logs 能看出还活着。
            while not heartbeat_stop.wait(20):
                with self.lock:
                    if job.get("state") != "running":
                        return
                    current = str(job.get("current") or job.get("message") or "")
                    done = int(job.get("done") or 0)
                    total = int(job.get("total") or 0)
                    new_count = int(job.get("new_count") or 0)
                logger.info(
                    "漫画扫描心跳：%s（%s/%s 页，新增 %s 本，任务仍在运行）",
                    current, done, total, new_count,
                )

        heartbeat = threading.Thread(
            target=_heartbeat_loop, name="comic-scan-heartbeat", daemon=True,
        )
        heartbeat.start()
        try:
            # 每次扫描按当前设置重置列表页最小间隔；扫描中被 403/429 时
            # WnacgScraper 会自适应再拉大，但下一次手动扫描从设置值起步。
            scraper = self.scraper
            if hasattr(scraper, "scan_interval"):
                base = self.settings.get_float("comic_scan_interval", 1.5, group="comic")
                scraper.scan_interval = max(0.0, min(3.0, float(base or 0.0)))
            cats = [c for c in self.store.categories() if c["key"] in set(keys)]
            plan: list[tuple[dict, int, int, bool]] = []
            for cat in cats:
                total = int(cat.get("total_pages") or 0)
                next_page = int(cat.get("next_page") or 1)
                complete = bool(cat.get("complete"))
                if mode == "incremental":
                    start, end, full = 1, min(3, total or 3), False
                elif mode == "full":
                    start, end, full = 1, max(1, total or 1), True
                elif complete:
                    start, end, full = 1, min(3, max(1, total)), False
                else:
                    start, end, full = max(1, next_page), max(1, total or next_page), True
                plan.append((cat, start, end, full))
            # 总页数未知的分类先读第 1 页拿尾页；这一页如果本来就在计划里，
            # 直接复用，避免同一页抓两次。
            first_cache: dict[str, tuple[list[dict], int]] = {}
            for cat, start, _end, _full in plan:
                if int(cat.get("total_pages") or 0) <= 0 or start == 1:
                    cards, total = self._fetch_listing_page(cat["url"], 1)
                    first_cache[cat["key"]] = (cards, total)
                    self.store.set_scan_progress(cat["key"], total_pages=total)
                    cat["total_pages"] = total
            # 上面的 first_cache 只更新了 cat 的总页数；计划元组是不可变的，
            # 必须按最新总页数重建，否则首次全量只会扫到第 1 页。
            plan = []
            total_pages = 0
            for cat in cats:
                total = int(cat.get("total_pages") or 0)
                next_page = int(cat.get("next_page") or 1)
                complete = bool(cat.get("complete"))
                if mode == "incremental":
                    start, end, full = 1, min(3, total or 3), False
                elif mode == "full":
                    start, end, full = 1, max(1, total or 1), True
                elif complete:
                    start, end, full = 1, min(3, max(1, total)), False
                else:
                    start, end, full = max(1, next_page), max(1, total or next_page), True
                cap = max_pages if max_pages > 0 else 0
                if cap:
                    end = min(end, start + cap - 1)
                plan.append((cat, start, end, full))
                total_pages += max(0, end - start + 1)
            with self.lock:
                job["total"] = total_pages
                job["phase"] = "列表"
                job["updated_at"] = now_str()
            logger.info(
                "漫画扫描开始：模式=%s，分类=%s，计划 %s 页",
                mode, len(plan), total_pages,
            )
            done_pages = 0
            new_ids: list[int] = []
            scan_workers = max(1, min(12, self.settings.get_int("comic_scan_workers", 3, group="comic") or 3))
            for cat, start, end, full in plan:
                if self.scan_stop.is_set():
                    break
                if end < start:
                    continue
                label = str(cat.get("label") or cat["key"])
                with self.lock:
                    job["current"] = label
                    job["message"] = f"扫描 {label}：第 {start}-{end} 页"
                    job["updated_at"] = now_str()
                logger.info("漫画扫描分类开始：%s 第 %s-%s 页", label, start, end)
                cat_new = 0
                cat_found = 0
                failed_page = 0
                last_page = start - 1
                pages = list(range(start, end + 1))
                batch = max(1, scan_workers * 3)
                pool = ThreadPoolExecutor(max_workers=scan_workers, thread_name_prefix="comic-scan-page")
                try:
                    for offset in range(0, len(pages), batch):
                        if self.scan_stop.is_set():
                            break
                        chunk = pages[offset:offset + batch]
                        futures = {}
                        for page in chunk:
                            if page == 1 and cat["key"] in first_cache:
                                future = None
                                result = first_cache[cat["key"]]
                            else:
                                future = pool.submit(self._fetch_listing_page, cat["url"], page)
                                result = None
                            futures[page] = (future, result)
                        for page in chunk:
                            if self.scan_stop.is_set():
                                break
                            future, cached = futures[page]
                            try:
                                cards, total = cached if future is None else future.result()
                            except Exception as exc:
                                failed_page = page
                                errors.append(f"{label} 第{page}页失败：{exc}")
                                logger.warning("漫画列表扫描失败 %s 第%s页：%s", label, page, exc)
                                break
                            if total and total != int(cat.get("total_pages") or 0):
                                cat["total_pages"] = total
                                self.store.set_scan_progress(cat["key"], total_pages=total)
                            new_count, updated_count, page_new_ids = self.store.upsert_listing(
                                cards, cat["key"], label, return_ids=True
                            )
                            if page_new_ids:
                                new_ids.extend(page_new_ids)
                            cat_new += new_count
                            cat_found += len(cards)
                            last_page = page
                            done_pages += 1
                            with self.lock:
                                job["done"] = done_pages
                                job["new_count"] = int(job.get("new_count") or 0) + new_count
                                job["updated_count"] = int(job.get("updated_count") or 0) + updated_count
                                job["current"] = f"{label} 第{page}页"
                                job["message"] = f"{label}：第 {page}/{end} 页"
                                job["updated_at"] = now_str()
                            if done_pages == 1 or done_pages % 20 == 0:
                                logger.info(
                                    "漫画扫描进度：%s 第%s页，总 %s/%s 页，新增 %s 本",
                                    label, page, done_pages, total_pages,
                                    int(job.get("new_count") or 0),
                                )
                            if full:
                                complete = page >= int(cat.get("total_pages") or end)
                                cat["complete"] = complete
                                cat["next_page"] = page + 1
                                self.store.set_scan_progress(
                                    cat["key"], next_page=page + 1,
                                    complete=complete, last_scan_at=now_str(),
                                )
                            else:
                                self.store.set_scan_progress(cat["key"], last_scan_at=now_str())
                        if failed_page:
                            break
                finally:
                    pool.shutdown(wait=False, cancel_futures=True)
                if failed_page:
                    errors.append(f"{label} 从第 {failed_page} 页中断，下次从该页继续")
                    logger.warning("漫画扫描分类中断：%s 第 %s 页", label, failed_page)
                else:
                    self.store.set_scan_progress(cat["key"], last_scan_at=now_str())
                    if full and last_page >= int(cat.get("total_pages") or end):
                        cat["complete"] = True
                        cat["next_page"] = last_page + 1
                        self.store.set_scan_progress(cat["key"], complete=True, next_page=last_page + 1)
                    logger.info(
                        "漫画扫描分类完成：%s 最后第 %s 页，本类新增 %s 本",
                        label, last_page, cat_new,
                    )
                # 分类计数只在每类结束时算一次，避免每页都 COUNT 全表。
                try:
                    self.store.update_category_count(cat["key"])
                except Exception:
                    logger.debug("更新漫画分类计数失败", exc_info=True)
                new_total += cat_new
                found_total += cat_found
            # 自动入队：只入本次扫描新增的 id，不再按 state=new 从全库取头部；
            # 否则用户刚清完旧积压，一次增量扫描又把旧书塞回队列。最多 N 本。
            if auto_collect and not self.scan_stop.is_set() and new_ids:
                limit = max(0, self.settings.get_int("comic_auto_collect_limit", 30, group="comic"))
                selected_ids = new_ids[:limit] if limit else []
                if selected_ids:
                    started, _msg = self.start_collect(ids=selected_ids)
                    if started:
                        with self.lock:
                            job["auto_queued"] = len(selected_ids)
                            job["updated_at"] = now_str()
            state = "canceled" if self.scan_stop.is_set() else ("partial" if errors else "done")
            incomplete = [cat for cat in cats if not cat.get("complete")]
            message = (
                "漫画扫描已停止，下次从未完成页继续"
                if state == "canceled"
                else (
                    f"漫画扫描完成：新增 {new_total} 本"
                    if not errors and not incomplete
                    else (
                        f"漫画扫描中断：新增 {new_total} 本，{len(errors)} 条失败记录；断点已保留，下次扫描从失败页继续"
                        if errors
                        else f"漫画扫描完成：新增 {new_total} 本，{len(incomplete)} 个分类还需续扫"
                    )
                )
            )
            with self.lock:
                job.update(
                    state=state, message=message, finished_at=now_str(),
                    found=found_total, new_count=new_total, errors=errors[-30:],
                    updated_at=now_str(),
                )
            logger.info("漫画扫描结束：%s", message)
        except Exception as exc:
            logger.exception("漫画扫描失败")
            with self.lock:
                job.update(
                    state="error", message=f"漫画扫描失败：{exc}", finished_at=now_str(),
                    errors=(list(job.get("errors") or []) + [str(exc)])[-30:],
                    updated_at=now_str(),
                )
        finally:
            heartbeat_stop.set()
            heartbeat.join(timeout=2)

    # ---------------------------------------------------------------- 采集
    def start_collect(self, ids: list[int] | None = None, state: str = "",
                      limit: int = 0, force: bool = False,
                      filters: dict | None = None) -> tuple[bool, str]:
        if not self.store.categories():
            self.ensure_categories()
        selected: list[int] = []
        if ids:
            selected = [int(i) for i in ids if _as_int(i) > 0]
        elif filters:
            # 分类/筛选批量：limit=0 表示取完当前筛选全部，不再套 30 本兜底。
            merged = dict(filters)
            if state and not merged.get("state"):
                merged["state"] = state
            selected = self.store.collect_ids(filters=merged, limit=max(0, int(limit or 0)))
        else:
            per_page = max(1, int(limit or self.settings.get_int("comic_batch_limit", 30, group="comic") or 30))
            items, _total, _pages = self.store.list_books(state=state or "undone", per_page=per_page)
            selected = [int(item["id"]) for item in items]
        if not selected:
            return False, "没有可采集的漫画"
        selected = list(dict.fromkeys(selected))
        states = self.store.states_for_ids(selected)
        with self.lock:
            # 上一轮停止事件还没被 worker 消费完时，不能复用同一条队列：
            # worker 会在循环顶部 break，新任务会留在队列里没人跑。
            if self.worker and self.worker.is_alive() and self.collect_stop.is_set():
                return False, "上一轮漫画采集正在停止，请稍后再试"
            active = [i for i in selected if i in self._collecting]
            if force and active:
                return False, f"有 {len(active)} 本漫画正在采集，不能强制重采"
            queue_set = set(self.queue) | self._collecting | set(self.merge_queue)
            if force:
                # 已在队列里的本先摘掉，避免强制重采同一本排两遍。
                self.queue = [i for i in self.queue if i not in set(selected)]
                selected = [
                    i for i in selected
                    if i not in active and states.get(i) not in ("downloading", "merging")
                ]
            else:
                # 分类批量可能包含正在合并的书；必须跳过，否则会和合并线程抢同一本。
                selected = [
                    i for i in selected
                    if i not in queue_set and states.get(i) not in ("downloading", "merging")
                ]
            if not selected:
                return False, "选中的漫画已在采集队列中"
            if force:
                self._force_ids.update(selected)
                # 强制重采时清掉旧工作目录，避免残留页混进新 CBZ。
                # 例外：partial 本已有「缺页 CBZ」，保留已下载页，只补缺页。
                for book_id in selected:
                    if states.get(book_id) == "partial":
                        self._resume_ids.add(book_id)
                        continue
                    shutil.rmtree(self._detail_work(book_id), ignore_errors=True)
            self.store.set_states(selected, "queued", "")
            self.queue.extend(selected)
            if not self.collect_job.get("state") == "running":
                self.collect_job = self._job("采集漫画")
                self.collect_job.update(
                    state="running", total=len(self.queue), started_at=now_str(),
                    unit="本", message="漫画采集队列已启动",
                )
            else:
                self.collect_job["total"] = int(self.collect_job.get("total") or 0) + len(selected)
            self.collect_stop.clear()
            self._start_collect_worker()
        return True, f"已加入漫画采集队列：{len(selected)} 本"

    def _start_collect_worker(self) -> None:
        with self.lock:
            if self.worker and self.worker.is_alive():
                return
            self.worker = threading.Thread(target=self._collect_worker, name="comic-collect", daemon=True)
            self.worker.start()

    def _collect_worker(self) -> None:
        job = self.collect_job
        concurrency = max(1, min(4, self.settings.get_int("comic_book_concurrency", 2, group="comic") or 2))
        pool = ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="comic-book")
        futures: dict = {}
        try:
            while True:
                if self.collect_stop.is_set():
                    break
                with self.lock:
                    while self.queue and len(futures) < concurrency:
                        book_id = self.queue.pop(0)
                        self._collecting.add(book_id)
                        futures[pool.submit(self._collect_one, book_id)] = book_id
                    if not futures and not self.queue:
                        break
                done, _ = wait(list(futures), timeout=1.0, return_when=FIRST_COMPLETED)
                for future in done:
                    book_id = futures.pop(future)
                    try:
                        result = future.result()
                    except Exception as exc:
                        logger.exception("漫画采集异常 id=%s", book_id)
                        self.store.set_state(book_id, "failed", str(exc)[:500])
                        result = "failed"
                    with self.lock:
                        self._collecting.discard(book_id)
                        if result == "done":
                            job["done"] = int(job.get("done") or 0) + 1
                        elif result == "failed":
                            job["failed"] = int(job.get("failed") or 0) + 1
                        job["sub_done"] = int(job.get("done") or 0) + int(job.get("failed") or 0)
                with self.lock:
                    job["total"] = int(job.get("done") or 0) + int(job.get("failed") or 0) + len(futures) + len(self.queue)
                    job["message"] = f"漫画采集：完成 {job.get('done') or 0}，失败 {job.get('failed') or 0}，剩余 {len(futures) + len(self.queue)}"
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
            with self.lock:
                # 停止时队列会被清空，但已经提交/正在下载的本仍留在
                # _collecting；不摘掉的话页面会一直显示「采集队列中」，
                # 之后的强制重采也会被误判为同一本正在跑。
                for book_id in futures.values():
                    self._collecting.discard(book_id)
                if self.worker is threading.current_thread():
                    self.worker = None
                if self.collect_stop.is_set():
                    job.update(state="canceled", message="漫画采集已停止，未完成的会保留工作目录", finished_at=now_str())
                elif job.get("state") == "running":
                    job.update(state="done", message="漫画采集队列完成", finished_at=now_str())
                # start_collect 可能在 worker 准备退出的瞬间又往队列里塞了本，
                # 此时 _start_collect_worker 会因为「worker 还活着」直接返回；
                # 这里在把 worker 置空后再补一脚，避免队列悬空。
                pending = bool(self.queue) and not self.collect_stop.is_set()
            if pending:
                self._start_collect_worker()

    def stop_collect(self) -> None:
        with self.lock:
            self.collect_stop.set()
            queued = list(self.queue)
            self.queue.clear()
            if queued:
                self.store.set_states(queued, "new", "")
            if self.collect_job.get("state") == "running":
                self.collect_job["message"] = "正在停止漫画采集；已下载的页会保留"

    def stop_merge(self) -> None:
        with self.lock:
            self.merge_stop.set()
            queued = list(self.merge_queue)
            self.merge_queue.clear()
            if queued:
                self.store.set_states(queued, "queued", "已停止合并，等待重新合并")
            if self.merge_job.get("state") == "running":
                self.merge_job["message"] = "正在停止漫画 CBZ 合并"

    def _collect_one(self, book_id: int) -> str:
        row = self.store.get_book(book_id)
        if not row:
            return "skipped"
        self.root.mkdir(parents=True, exist_ok=True)
        free = shutil.disk_usage(self.root).free
        min_free = self.settings.get_float("min_free_gb", 3, group="comic") * 1024 ** 3
        if free < min_free:
            raise RuntimeError(
                f"磁盘剩余 {free / 1024 ** 3:.1f}GB，低于漫画分区保留值 {min_free / 1024 ** 3:.1f}GB"
            )
        self.store.set_state(book_id, "downloading", "")
        force = book_id in self._force_ids
        try:
            detail = self._collect_detail(row)
            row = self.store.get_book(book_id) or row
            album = self.scraper.fetch_album_pages(
                detail, max_workers=max(1, self.settings.get_int("comic_chapter_workers", 3, group="comic") or 3)
            )
            summaries = [
                {
                    "idx": index + 1, "aid": item.get("aid"), "sid": item.get("sid"),
                    "title": item.get("title") or f"第{index + 1}话",
                    "url": f"https://www.wnacg.com/photos-slide-aid-{item.get('aid')}.html",
                    "page_count": int(item.get("page_count") or 0),
                }
                for index, item in enumerate(album.get("chapters") or [])
            ]
            self.store.update_pages(book_id, summaries, int(album.get("total_pages") or 0))
            if self.collect_stop.is_set():
                self.store.set_state(book_id, "partial", "已停止，等待重新采集")
                return "partial"
            work = self._detail_work(book_id)
            if force and book_id not in self._resume_ids:
                shutil.rmtree(work, ignore_errors=True)
            work.mkdir(parents=True, exist_ok=True)
            chapter_workers = max(1, self.settings.get_int(
                "comic_chapter_workers", 3, group="comic") or 3)
            allowed = self._missing_limit(len(album["pages"]))
            result_total = len(album["pages"])
            page_errors: list[str] = []
            try:
                # 第一次就带上容忍值：坏页在容错范围内时不要先抛异常，
                # 否则「刷新页表失败」会把本来可以打包的书直接判失败。
                files, page_errors = self._download_pages(
                    book_id, album["pages"], work, allow_missing=allowed,
                )
            except Exception as exc:
                if self.collect_stop.is_set() or "已停止" in str(exc):
                    raise
                # 缺页超过容忍值或页表过期：重新读一次阅读器拿最新 page_url，
                # 再只补下载缺失页（已下的文件会跳过）。
                logger.warning(
                    "漫画图片下载失败，刷新阅读器页表后重试 id=%s：%s",
                    book_id, str(exc)[:200],
                )
                try:
                    album = self._refresh_album(detail, chapter_workers, book_id)
                except Exception as refresh_exc:
                    raise exc from refresh_exc
                allowed = self._missing_limit(len(album["pages"]))
                result_total = len(album["pages"])
                files, page_errors = self._download_pages(
                    book_id, album["pages"], work, allow_missing=allowed,
                )
            else:
                # 首轮有坏页但还在容忍范围内：仍尝试刷新一次页表，能修好就
                # 补齐，修不好就保留首轮结果按缺页打包。
                if page_errors:
                    first_files, first_errors = files, page_errors
                    first_total = result_total
                    logger.warning(
                        "漫画存在坏页，尝试刷新阅读器页表 id=%s：%s",
                        book_id, "；".join(page_errors[:3]),
                    )
                    try:
                        album = self._refresh_album(detail, chapter_workers, book_id)
                    except Exception as refresh_exc:
                        if self.collect_stop.is_set() or "已停止" in str(refresh_exc):
                            raise
                        logger.warning(
                            "刷新阅读器页表失败，按首轮缺页结果打包 id=%s：%s",
                            book_id, str(refresh_exc)[:200],
                        )
                    else:
                        allowed = self._missing_limit(len(album["pages"]))
                        result_total = len(album["pages"])
                        try:
                            files, page_errors = self._download_pages(
                                book_id, album["pages"], work, allow_missing=allowed,
                            )
                        except Exception as refresh_exc:
                            if self.collect_stop.is_set() or "已停止" in str(refresh_exc):
                                raise
                            logger.warning(
                                "刷新后仍无法补齐，按首轮缺页结果打包 id=%s：%s",
                                book_id, str(refresh_exc)[:200],
                            )
                            files, page_errors = first_files, first_errors
                            result_total = first_total
            if self.collect_stop.is_set():
                self.store.set_state(book_id, "partial", "已停止，等待重新采集")
                return "partial"
            missing_note = ""
            if page_errors:
                total_pages = result_total
                missing_note = (
                    f"缺页 {len(page_errors)}/{total_pages}："
                    + "；".join(page_errors[:3])
                    + f"；已按剩余 {len(files)} 页打包"
                )[:500]
                logger.warning("漫画缺页容忍打包 id=%s：%s", book_id, missing_note)
            self.store.set_state(book_id, "merging", missing_note)
            with self.lock:
                self.merge_queue.append(book_id)
                self.merge_job["total"] = int(self.merge_job.get("total") or 0) + 1
            self._start_merge_worker()
            return "done"
        except Exception as exc:
            logger.exception("漫画采集失败 id=%s", book_id)
            stopped = self.collect_stop.is_set() or "已停止" in str(exc)
            self.store.set_state(book_id, "partial" if stopped else "failed",
                                 "已停止，等待重新采集" if stopped else str(exc)[:500])
            return "partial" if stopped else "failed"
        finally:
            # force 只作用于本轮；不清掉的话，下次普通重试还会误删工作目录。
            with self.lock:
                self._force_ids.discard(book_id)
                self._resume_ids.discard(book_id)

    def _collect_detail(self, row: dict) -> dict:
        detail = self.scraper.fetch_detail(row.get("url") or row.get("site_id") or "")
        self.store.update_detail(int(row["id"]), detail)
        self._save_cover(row, detail)
        return detail

    def _refresh_album(self, detail: dict, chapter_workers: int, book_id: int) -> dict:
        """重读阅读器页表并同步章节页数；返回最新 album。"""
        album = self.scraper.fetch_album_pages(detail, max_workers=chapter_workers)
        summaries = [
            {
                "idx": index + 1, "aid": item.get("aid"), "sid": item.get("sid"),
                "title": item.get("title") or f"第{index + 1}话",
                "url": f"https://www.wnacg.com/photos-slide-aid-{item.get('aid')}.html",
                "page_count": int(item.get("page_count") or 0),
            }
            for index, item in enumerate(album.get("chapters") or [])
        ]
        self.store.update_pages(book_id, summaries, int(album.get("total_pages") or 0))
        return album

    def _missing_limit(self, total: int) -> int:
        """允许缺页 = max(绝对下限, 总页数×比例)，并封顶 20 页。

        百分比只在上限大于 0 时生效；上限设 0 就是严格模式。
        """
        absolute = max(0, self.settings.get_int(
            "comic_missing_page_tolerance", 1, group="comic"))
        if absolute <= 0:
            return 0
        ratio = max(0.0, self.settings.get_float(
            "comic_missing_page_ratio", 1.0, group="comic"))
        if ratio <= 0 or total <= 0:
            return absolute
        by_ratio = int(math.ceil(total * ratio / 100.0))
        return max(absolute, min(20, by_ratio))

    def _save_cover(self, row: dict, detail: dict) -> None:
        url = str(detail.get("cover_url") or row.get("cover_url") or "")
        if not url:
            return
        target = self.cover_dir / f"{int(row['id'])}.jpg"
        try:
            self.scraper.save_cover(row.get("site_id") or "", url, target)
            self.store.update_cover(int(row["id"]), str(target))
        except Exception as exc:
            logger.warning("漫画封面保存失败 id=%s: %s", row.get("id"), exc)

    def _download_pages(self, book_id: int, pages: list[str], work: Path,
                        allow_missing: int = 0) -> tuple[list[Path], list[str]]:
        total = len(pages)
        workers = max(1, min(8, self.settings.get_int("comic_page_workers", 4, group="comic") or 4))
        files: list[Path | None] = [None] * total
        errors: list[str] = []
        last_update = time.monotonic()

        def one(index: int, url: str):
            if self.collect_stop.is_set():
                return index, None, "已停止"
            target = work / f"{index + 1:05d}{self._ext_for(url)}"
            if target.is_file() and target.stat().st_size > 0:
                return index, target, ""
            try:
                self.scraper.download_image(url, target)
                return index, target, ""
            except Exception as exc:
                return index, None, str(exc)

        pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="comic-page")
        try:
            futures = {pool.submit(one, index, url): index for index, url in enumerate(pages)}
            for future in as_completed(futures):
                if self.collect_stop.is_set():
                    break
                index, path, error = future.result()
                if error:
                    errors.append(f"第{index + 1}页：{error}")
                files[index] = path
                now = time.monotonic()
                if now - last_update > 0.5:
                    done = sum(1 for item in files if item)
                    self.store.update_progress(book_id, done, "downloading")
                    with self.lock:
                        self.collect_job["sub_done"] = done
                        self.collect_job["sub_total"] = total
                        self.collect_job["sub_unit"] = "页"
                        self.collect_job["current"] = f"下载第 {done}/{total} 页"
                    last_update = now
            done = sum(1 for item in files if item)
            self.store.update_progress(book_id, done, "downloading")
            with self.lock:
                self.collect_job["sub_done"] = done
                self.collect_job["sub_total"] = total
                self.collect_job["sub_unit"] = "页"
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        if self.collect_stop.is_set():
            raise RuntimeError("已停止")
        out = [path for path in files if path]
        if errors:
            if len(errors) > max(0, int(allow_missing or 0)):
                raise RuntimeError("图片下载失败：" + "；".join(errors[:5]))
            if not out:
                raise RuntimeError("没有可打包的图片")
            if len(out) + len(errors) != total:
                raise RuntimeError(f"图片缺页：{len(out)}/{total}")
            # 缺页在容忍范围内：调用方会打包剩余页，并把错误写进漫画记录。
            return out, errors
        if len(out) != total:
            raise RuntimeError(f"图片缺页：{len(out)}/{total}")
        return out, []

    @staticmethod
    def _ext_for(url: str) -> str:
        path = str(url or "").split("?")[0]
        suffix = Path(path).suffix.lower()
        return suffix if suffix in (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".avif") else ".jpg"

    def _start_merge_worker(self) -> None:
        with self.lock:
            if self.merge_worker and self.merge_worker.is_alive():
                return
            self.merge_stop.clear()
            if not self.merge_queue:
                return
            self.merge_job = self._job("合并漫画 CBZ")
            self.merge_job.update(
                state="running", total=len(self.merge_queue), started_at=now_str(),
                unit="本", message="开始合并漫画 CBZ",
            )
            self.merge_worker = threading.Thread(target=self._merge_worker_run, name="comic-merge", daemon=True)
            self.merge_worker.start()

    def _merge_worker_run(self) -> None:
        job = self.merge_job
        try:
            while True:
                if self.merge_stop.is_set():
                    break
                with self.lock:
                    if not self.merge_queue:
                        break
                    book_id = self.merge_queue.pop(0)
                try:
                    self._merge_one(book_id)
                    with self.lock:
                        job["done"] = int(job.get("done") or 0) + 1
                        job["message"] = f"漫画 CBZ 合并：完成 {job.get('done') or 0}"
                except Exception as exc:
                    logger.exception("漫画 CBZ 合并失败 id=%s", book_id)
                    stopped = self.merge_stop.is_set() or "已停止" in str(exc)
                    self.store.set_state(book_id, "partial" if stopped else "failed",
                                         "已停止合并" if stopped else str(exc)[:500])
                    with self.lock:
                        job["failed"] = int(job.get("failed") or 0) + 1
        finally:
            with self.lock:
                if self.merge_worker is threading.current_thread():
                    self.merge_worker = None
                if self.merge_stop.is_set():
                    job.update(state="canceled", message="漫画合并已停止", finished_at=now_str())
                elif self.merge_queue:
                    self.merge_job = self._job("合并漫画 CBZ")
                    self.merge_job.update(state="running", total=len(self.merge_queue), started_at=now_str(), unit="本")
                    self.merge_worker = threading.Thread(
                        target=self._merge_worker_run, name="comic-merge", daemon=True
                    )
                    self.merge_worker.start()
                elif job.get("state") == "running":
                    job.update(state="done", message="漫画 CBZ 合并完成", finished_at=now_str())

    def _merge_one(self, book_id: int) -> str:
        row = self.store.get_book(book_id)
        if not row:
            raise RuntimeError("漫画不存在")
        work = self._detail_work(book_id)
        files = sorted(
            path for path in work.iterdir()
            if path.is_file() and path.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".avif")
        ) if work.is_dir() else []
        if not files:
            raise RuntimeError("没有可打包的图片")
        target = self._style_path(row)
        target.parent.mkdir(parents=True, exist_ok=True)
        result = write_cbz_from_files(
            files, target, title=str(row.get("title") or ""),
            progress=lambda done, total: self._merge_progress(done, total),
            transcode=self._transcode_page if self.settings.get_bool("comic_cbz_transcode", True, group="comic") else None,
            shrink=self._shrink_page if self.settings.get_bool("comic_cbz_shrink", False, group="comic") else None,
            max_workers=max(1, min(8, self.settings.get_int("comic_pdf_workers", 2, group="comic") or 2)),
            cancel=lambda: self.merge_stop.is_set(),
            meta={
                "writer": row.get("author") or "",
                "summary": row.get("description") or "",
                "tags": row.get("tags") or [],
                "web": row.get("url") or "",
            },
        )
        # 先清理工作目录再置 done：否则 UI 看到「已完成」时临时目录可能还在，重采判断会读到残留。
        # 缺页容忍打包时保留工作目录，用户点重试只需补缺页；补齐成功后再清。
        missing_note = str(row.get("error") or "").strip()
        if not self.settings.get_bool("comic_keep_images", False, group="comic") and not missing_note:
            shutil.rmtree(work, ignore_errors=True)
        self.store.mark_done(
            book_id, str(result["path"]), int(result["size"]), int(result["pages"]),
            error=missing_note, state="partial" if missing_note else "done",
        )
        return str(result["path"])

    def _merge_progress(self, done: int, total: int) -> None:
        with self.lock:
            self.merge_job["sub_done"] = int(done)
            self.merge_job["sub_total"] = int(total)
            if self.merge_job.get("state") == "idle":
                self.merge_job.update(state="running", unit="本", started_at=now_str())

    def _transcode_page(self, path: Path, ext: str) -> tuple[str, bytes]:
        with Image.open(path) as image:
            image.load()
            image = ImageOps.exif_transpose(image)
            if image.mode not in ("RGB", "L"):
                image = image.convert("RGB")
            quality = max(60, min(98, self.settings.get_int("comic_cbz_quality", 88, group="comic") or 88))
            buf = io.BytesIO()
            image.save(buf, "JPEG", quality=quality, optimize=False)
        return ".jpg", buf.getvalue()

    def _shrink_page(self, path: Path, ext: str, data: bytes | None) -> tuple[str, bytes] | None:
        max_side = max(0, self.settings.get_int("comic_cbz_max_side", 1800, group="comic") or 0)
        if max_side <= 0:
            return None
        try:
            size = path.stat().st_size if data is None else len(data)
        except OSError:
            return None
        if size < 400 * 1024:
            return None
        with Image.open(path) as image:
            image.load()
            image = ImageOps.exif_transpose(image)
            if image.mode not in ("RGB", "L"):
                image = image.convert("RGB")
            if max(image.size) <= max_side:
                return None
            ratio = max_side / max(image.size)
            image = image.resize(
                (max(1, int(image.width * ratio)), max(1, int(image.height * ratio))),
                Image.Resampling.LANCZOS,
            )
            quality = max(60, min(98, self.settings.get_int("comic_cbz_quality", 85, group="comic") or 85))
            buf = io.BytesIO()
            image.save(buf, "JPEG", quality=quality, optimize=True)
            if buf.tell() >= size:
                return None
            return ".jpg", buf.getvalue()

    def shutdown(self) -> None:
        self.scan_stop.set()
        self.collect_stop.set()
        self.merge_stop.set()
        threads = [self.scan_thread, self.worker, self.merge_worker]
        for thread in threads:
            if thread and thread.is_alive():
                try:
                    thread.join(timeout=2.0)
                except Exception:
                    pass

    # ---------------------------------------------------------------- 详情
    def sync_detail(self, book_id: int) -> dict:
        row = self.store.get_book(book_id)
        if not row:
            raise RuntimeError("漫画不存在")
        detail = self.scraper.fetch_detail(row.get("url") or row.get("site_id") or "")
        self.store.update_detail(book_id, detail)
        self._save_cover(row, detail)
        return detail

    def set_favorite(self, book_id: int) -> int:
        return self.store.set_favorite(book_id)
