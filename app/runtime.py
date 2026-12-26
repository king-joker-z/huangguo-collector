"""进程内单例运行时。"""
from __future__ import annotations

import logging
import queue
import threading
import time

from .covers import CoverBackfillManager, ImageRepairManager
from .comics import ComicManager
from .creators import CreatorManager
from .db import Database
from .downloader import DownloadManager
from .hlsproxy import HlsProxy
from .jobs import JobManager
from .photos import PhotoManager
from .providers import build_providers
from .scan import ScanManager
from .scheduler import Scheduler
from .settings import Settings
from .subtitles import SubtitleManager
from .translate import TitleTranslateManager, Translator

logger = logging.getLogger(__name__)

db = Database()
settings = Settings(db)
scrapers = build_providers(db, settings)
scraper = scrapers["huangguo"]
translator = Translator(db, settings)
# I01：字幕队列不要在模块导入时就启动，lifespan 里统一启动。
subtitles = SubtitleManager(db, settings, autostart=False)
downloads = DownloadManager(db, settings, scrapers, subtitles=subtitles)


class DeferredPhotoManager(PhotoManager):
    """写真恢复推迟到 lifespan：构造时不标记中断、不启动采集/合并线程。

    PhotoManager.start_restored() 才会恢复队列并起线程；这里把
    ``_restore_deferred`` 保持到 lifespan，避免导入模块时就开始干活。
    """

    def __init__(self, *args, **kwargs) -> None:
        self._restore_deferred = True
        self._restore_done = False
        super().__init__(*args, **kwargs)

    def _restore_pending(self) -> None:
        if getattr(self, "_restore_deferred", False):
            return
        super()._restore_pending()

    def start_restored(self) -> None:
        """lifespan 里调用：恢复中断标记/快照/队列，并启动 worker。"""
        self._restore_deferred = False
        super().start_restored()


photos = DeferredPhotoManager(db, settings)
comics = ComicManager(db, settings)
scan = ScanManager(db, settings, scrapers, downloads, translator, mark_interrupted=False)
scheduler = Scheduler(db, settings, scan, photos, comics=comics)
covers = CoverBackfillManager(db, settings)
images = ImageRepairManager(db, settings, scrapers)
title_translate = TitleTranslateManager(db, settings, translator)
hls = HlsProxy(db, settings, scrapers)
creators = CreatorManager(db, settings, scrapers, downloads)
jobs = JobManager(db, settings, scrapers, mark_interrupted=False)


# 除写真外的长任务也登记到 jobs 表（审计 B6 / 阶段 2）：封面补全、补图、标题翻译、
# 短剧扫描过去只在内存里，重建容器后前端什么都不知道。这里只做「快照上报表」，
# 不参与调度、不改它们的执行逻辑，出问题也只是任务中心少一条记录。
_TASK_SOURCES: list[tuple[str, str, str]] = [
    ("scan", "短剧扫描", "页"),
    ("covers", "封面补全", "集"),
    ("images", "补图", "本"),
    ("translate", "标题翻译", "条"),
    ("comic_scan", "漫画扫描", "页"),
    ("comic_collect", "漫画采集", "本"),
]
_task_publish_stop = threading.Event()
_task_publish_thread: threading.Thread | None = None


def _task_status(key: str) -> dict:
    if key == "scan":
        return scan.status()
    if key == "covers":
        return covers.status()
    if key == "images":
        return images.status()
    if key == "translate":
        return title_translate.status()
    if key == "comic_scan":
        return dict(comics.scan_job)
    if key == "comic_collect":
        return dict(comics.collect_job)
    return {}


# B3：任务快照落库前先算一次内容摘要，state/progress/message 这些可见字段
# 没变就直接跳过——连 registry.publish 都不进。registry 里还有一层签名去重，
# 但那层要先做 progress_from_job + json.dumps 才比较，这里用最便宜的字符串
# 比较把绝大多数重复快照挡在最外层。done/total/failed 也纳入摘要，避免
# done 在跑而 progress 取整后没变时漏掉更新。
_SNAPSHOT_FIELDS = ("state", "progress", "message", "done", "total", "failed")
_task_snapshot_digest: dict[str, tuple[str, ...]] = {}


def _snapshot_digest(data: dict) -> tuple[str, ...]:
    return tuple(str(data.get(field) or "") for field in _SNAPSHOT_FIELDS)


def publish_task_snapshots() -> None:
    from .domain.progress import progress_from_job

    for key, title, unit in _TASK_SOURCES:
        try:
            data = _task_status(key) or {}
        except Exception:
            logger.debug("读取任务状态失败 key=%s", key, exc_info=True)
            continue
        if not str(data.get("state") or "") or str(data.get("state")) == "idle":
            # 任务回到 idle 就清掉摘要，否则下次重新开始时若正好和上一轮收尾
            # 状态字段相同，会被误判为「没变」而漏发一次快照。
            _task_snapshot_digest.pop(key, None)
            continue
        digest = _snapshot_digest(data)
        if _task_snapshot_digest.get(key) == digest:
            continue
        try:
            photos.registry.publish(
                "task", key, progress_from_job(data, unit=unit).to_dict(),
                title=title, group="task",
            )
        except Exception:
            logger.debug("任务快照落库失败 key=%s", key, exc_info=True)
            continue
        _task_snapshot_digest[key] = digest


def _task_publish_loop() -> None:
    # 任务快照每 2 秒落库一次，对 NAS 上的 SQLite 是纯无谓写入：
    # 进度节点本身就慢于 2 秒，前后两次快照多半完全相同。周期放宽到 5 秒，
    # 配合 registry.publish 的内容去重（内容没变直接跳过），写放大大幅下降。
    while not _task_publish_stop.wait(5.0):
        publish_task_snapshots()


# 调小下载并发时，如果正在下载，只记下目标值；这里在空闲后补执行，
# 否则用户改完设置要等下次保存或重启才生效。
_concurrency_stop = threading.Event()
_concurrency_thread: threading.Thread | None = None


def _concurrency_watch_loop() -> None:
    while not _concurrency_stop.wait(10.0):
        pending = getattr(downloads, "_pending_workers", None)
        if not pending:
            continue
        try:
            if _download_pool_busy(downloads):
                continue
            group = pending[1] if isinstance(pending, tuple) and len(pending) > 1 else None
            result = apply_download_concurrency(downloads, group)
            if result.get("applied"):
                logger.info("下载并发延迟调小已生效：%s", result)
        except Exception:
            logger.debug("延迟调整下载并发失败", exc_info=True)


def start_background_services() -> None:
    """lifespan 启动时统一启动后台服务（代替模块导入时启动）。"""
    # 模块隔离：把「上次中断」标记放到 lifespan，只有真正启动服务时才写库，
    # 避免 import / OpenAPI 导出 / 第二个进程把正在跑的任务误标成中断。
    try:
        jobs.mark_interrupted()
    except Exception:
        logger.exception("标记维护任务中断失败")
    try:
        scan.mark_interrupted()
    except Exception:
        logger.exception("标记扫描中断失败")
    subtitles.start()
    photos.start_restored()
    try:
        comics.start_restored()
    except Exception:
        logger.exception("恢复漫画任务失败")
    global _task_publish_thread, _concurrency_thread
    if not _task_publish_thread or not _task_publish_thread.is_alive():
        _task_publish_stop.clear()
        _task_publish_thread = threading.Thread(
            target=_task_publish_loop, name="task-jobs", daemon=True
        )
        _task_publish_thread.start()
    if not _concurrency_thread or not _concurrency_thread.is_alive():
        _concurrency_stop.clear()
        _concurrency_thread = threading.Thread(
            target=_concurrency_watch_loop, name="dl-concurrency", daemon=True
        )
        _concurrency_thread.start()
    logger.info("后台服务已启动：字幕队列、写真恢复、任务快照")


def stop_task_publisher() -> None:
    """停机：停上报线程，并把最后一次快照写进库。"""
    _task_publish_stop.set()
    thread = _task_publish_thread
    if thread and thread.is_alive():
        thread.join(timeout=1.5)
    try:
        publish_task_snapshots()
    except Exception:
        logger.debug("退出前写任务快照失败", exc_info=True)


def _join_threads(threads, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    for thread in threads:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            thread.join(timeout=max(0.0, remaining))
        except Exception:
            pass


def shutdown_background_services(timeout: float = 5.0) -> None:
    """lifespan 停机时收尾全部后台线程。

    I01 残留补丁：封面补全、补图、标题翻译、artwork 刷新、NFO 重建现在都有
    stop 接口；停机先发停止信号再 join，避免 daemon 线程在进程退出瞬间写库/
    改文件。写真采集与合并也拆成两个 stop，停机时两个都停。
    """
    try:
        scan.cancel()
    except Exception:
        logger.exception("停机取消扫描失败")
    try:
        subtitles.stop(timeout=timeout)
    except Exception:
        logger.exception("停机停止字幕队列失败")
    try:
        photos.stop_collect()
        photos.stop_merge()
        photos.stop_scan()
        photos.stop_tags()
        photos.stop_event.set()
        # 退出前把任务快照写进 jobs 表，下次启动任务中心能看到「上次中断」。
        photos.shutdown()
    except Exception:
        logger.exception("停机停止写真任务失败")
    try:
        comics.shutdown()
    except Exception:
        logger.exception("停机停止漫画任务失败")
    try:
        covers.stop()
    except Exception:
        logger.exception("停机停止封面补全失败")
    try:
        images.stop()
    except Exception:
        logger.exception("停机停止补图失败")
    try:
        title_translate.stop()
    except Exception:
        logger.exception("停机停止标题翻译失败")
    try:
        from .api_routers.art import stop_art_refresh
        stop_art_refresh()
    except Exception:
        logger.exception("停机停止 artwork 刷新失败")
    try:
        from .api_routers.nfo import stop_nfo_rebuild
        stop_nfo_rebuild()
    except Exception:
        logger.exception("停机停止 NFO 重建失败")
    try:
        scheduler.stop()
    except Exception:
        logger.exception("停机停止调度器失败")
    try:
        stop_task_publisher()
    except Exception:
        logger.exception("停机停止任务快照上报失败")
    try:
        _concurrency_stop.set()
        if _concurrency_thread and _concurrency_thread.is_alive():
            _join_threads([_concurrency_thread], timeout=1.5)
    except Exception:
        logger.exception("停机停止下载并发监视失败")
    try:
        downloads.shutdown()
    except Exception:
        logger.exception("停机停止下载失败")
    try:
        jobs.shutdown()
    except Exception:
        logger.exception("停机停止维护任务失败")
    _join_threads(list(getattr(subtitles, "threads", []) or []), timeout=timeout)
    _join_threads(
        [t for t in (scheduler.thread, getattr(scan, "thread", None),
                     getattr(downloads, "_disk_thread", None),
                     getattr(photos, "worker", None),
                     getattr(photos, "merge_worker", None),
                     getattr(comics, "scan_thread", None),
                     getattr(comics, "worker", None),
                     getattr(comics, "merge_worker", None),
                     getattr(covers, "thread", None),
                     getattr(images, "thread", None),
                     getattr(title_translate, "thread", None)) if t is not None],
        timeout=2.0,
    )


# ------------------------------------------------------------------ H06：动态并发
def desired_workers_for_group(group: str | None = None, settings_obj=None) -> int:
    """当前分区应有的下载 worker 数：该分区 → 全局 → 默认 2，不取跨分区最大值。"""
    cfg = settings_obj if settings_obj is not None else settings
    try:
        wanted = cfg.get_scoped_int("concurrency", 1, group=group)
    except Exception:
        wanted = 2
    return max(1, min(DownloadManager.MAX_WORKERS, int(wanted or 2)))


def apply_download_concurrency(manager=None, group: str | None = None) -> dict:
    """设置改动后立即调整下载 worker 数量，不必重启整个应用（H06）。

    - 调大：直接补起新 worker 线程，立即生效。
    - 调小：队列空闲（无下载中任务、无 ffmpeg 进程）时重启 worker 池；
      有下载进行中时不杀正在跑的任务，先记下目标数，等下次保存/空闲
      时再调小——调小绝不能以中断正在下载为代价。
    - worker 还没启动时（应用未进 lifespan）只返回目标数，等 start() 按
      配置起线程。
    """
    manager = downloads if manager is None else manager
    desired = desired_workers_for_group(group, getattr(manager, "settings", None))
    with manager.lock:
        alive = [t for t in list(manager.workers) if t.is_alive()]
        manager.workers = alive
        if not alive:
            return {"applied": False, "workers": 0, "desired": desired,
                    "reason": "下载 worker 尚未启动，start() 时按配置创建"}
        if desired == len(alive):
            manager._pending_workers = None
            return {"applied": True, "workers": len(alive), "desired": desired,
                    "resized": False}
        if desired > len(alive):
            manager._pending_workers = None
            for index in range(desired - len(alive)):
                thread = threading.Thread(
                    target=manager._worker_loop,
                    name=f"dl-{len(alive) + index + 1}",
                    daemon=True,
                )
                thread.start()
                manager.workers.append(thread)
            logger.info("下载并发 %d → %d（%s），已动态补起 worker",
                        len(alive), desired, group or "全局")
            return {"applied": True, "workers": desired, "desired": desired,
                    "resized": True}
        # 调小：只有空闲才能安全重启 worker 池。
        busy = _download_pool_busy(manager)
        if busy:
            manager._pending_workers = (desired, group)
            logger.info("下载并发 %d → %d（%s）已记录，当前有下载进行中，空闲时再生效",
                        len(alive), desired, group or "全局")
            return {"applied": False, "workers": len(alive), "desired": desired,
                    "resized": False,
                    "reason": "有下载进行中，调小将在空闲时生效（不中断正在下载）"}
        old_count = len(alive)
        manager.stop_event.set()
        _join_threads(alive, timeout=3.0)
        still_alive = [t for t in alive if t.is_alive()]
        if still_alive or _download_pool_busy(manager):
            # 有 worker 没能及时退出（竞态里刚接了任务）：恢复运行，不强杀。
            manager.stop_event.clear()
            manager.workers = [t for t in alive if t.is_alive()]
            # 如果 worker 已经退出但任务被放回了队列，不能把池子留成 0 个；
            # 直接补线程（不要调 start()，它会重新扫描 queued 造成重复入队）。
            missing = old_count - len(manager.workers)
            for index in range(max(0, missing)):
                thread = threading.Thread(
                    target=manager._worker_loop,
                    name=f"dl-restore-{index + 1}",
                    daemon=True,
                )
                thread.start()
                manager.workers.append(thread)
            manager._pending_workers = (desired, group)
            logger.warning("下载并发调小已推迟：worker 未及时退出或刚接了新任务")
            return {"applied": False, "workers": len(manager.workers),
                    "desired": desired, "resized": False,
                    "reason": "worker 未及时退出，调小已推迟到下次空闲"}
        manager.stop_event.clear()
        manager.workers = []
        # 旧队列里可能残留「刚取到又放回」的任务；DB 里它仍是 queued，
        # start() 会按 tasks 表重建队列，所以这里换成空队列避免重复入队。
        manager.queue = queue.Queue()
        manager._pending_workers = None
        manager.start(count=desired)
        logger.info("下载并发 %d → %d（%s），空闲时已重启 worker 池",
                    old_count, desired, group or "全局")
        return {"applied": True, "workers": len(manager.workers),
                "desired": desired, "resized": True}


def _download_pool_busy(manager) -> bool:
    """下载池是否正忙：有下载中任务，或有 ffmpeg 进程，或队列里还有任务。"""
    try:
        with manager.lock:
            if manager.procs:
                return True
            if manager.queue.qsize() > 0:
                return True
        row = manager.db.query_one(
            "SELECT COUNT(*) AS n FROM tasks WHERE state='downloading'"
        )
        return bool(row and int(row["n"] or 0) > 0)
    except Exception:
        return True
