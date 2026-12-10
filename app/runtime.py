"""进程内单例运行时。"""
from __future__ import annotations

import logging
import queue
import threading
import time

from .covers import CoverBackfillManager, ImageRepairManager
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
    """写真恢复推迟到 lifespan：构造时不启动采集/合并线程。

    PhotoManager.__init__ 会在有排队/合并中的套图时直接起线程；
    这里先拦住恢复，等 :func:`start_background_services` 再补跑，
    这样导入模块不会在应用启动前就开始干活。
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
        """lifespan 里调用：把上次留下的写真队列恢复出来并启动 worker。"""
        if self._restore_done:
            return
        self._restore_done = True
        self._restore_deferred = False
        self._restore_pending()


photos = DeferredPhotoManager(db, settings)
scan = ScanManager(db, settings, scrapers, downloads, translator)
scheduler = Scheduler(db, settings, scan, photos)
covers = CoverBackfillManager(db, settings)
images = ImageRepairManager(db, settings, scrapers)
title_translate = TitleTranslateManager(db, settings, translator)
hls = HlsProxy(db, settings, scrapers)
creators = CreatorManager(db, settings, scrapers)
jobs = JobManager(db, settings, scrapers)


def start_background_services() -> None:
    """lifespan 启动时统一启动后台服务（代替模块导入时启动）。"""
    subtitles.start()
    photos.start_restored()
    logger.info("后台服务已启动：字幕队列、写真恢复")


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
    """lifespan 停机时收尾全部后台线程，不只停调度器/下载/维护任务（I01）。

    字幕、写真、扫描、补图、翻译线程都要停；封面补全与补图没有 stop
    接口（属 covers/images 模块），这里只能尽力等它们当前一批跑完，
    停机超时后由守护线程随进程退出——已在汇报里列为残留项。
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
        photos.stop_scan()
        photos.stop_tags()
        photos.stop_event.set()
    except Exception:
        logger.exception("停机停止写真任务失败")
    try:
        scheduler.stop()
    except Exception:
        logger.exception("停机停止调度器失败")
    try:
        downloads.shutdown()
    except Exception:
        logger.exception("停机停止下载失败")
    try:
        jobs.shutdown()
    except Exception:
        logger.exception("停机停止维护任务失败")
    _join_threads(list(getattr(subtitles, "threads", []) or []), timeout=timeout)
    _join_threads([t for t in (scheduler.thread,) if t is not None], timeout=2.0)


# ------------------------------------------------------------------ H06：动态并发
def desired_workers_for_group(group: str | None = None, settings_obj=None) -> int:
    """当前分区应有的下载 worker 数：该分区 → 全局 → 默认 2，不取跨分区最大值。"""
    cfg = settings_obj if settings_obj is not None else settings
    try:
        wanted = cfg.get_scoped_int("concurrency", 2, group=group)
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
            manager._pending_workers = desired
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
            manager._pending_workers = desired
            logger.warning("下载并发调小已推迟：worker 未及时退出或刚接了新任务")
            return {"applied": False, "workers": len(manager.workers),
                    "desired": desired, "resized": False,
                    "reason": "worker 未及时退出，调小已推迟到下次空闲"}
        manager.stop_event.clear()
        manager.workers = []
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
