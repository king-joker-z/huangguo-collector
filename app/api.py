"""HTTP API：路由装配与共享依赖。

按域拆分的路由都在 app/api_routers/，这里只保留三样东西：

1. outer（/api 前缀）与各域 include_router
2. 跨域共享的查询/文件辅助函数（订阅、重复项、播放、任务中心仍在用）
3. 供测试直接调用的重新导出（Container 落地后删掉）

新增路由请放到对应域的 api_routers/*.py，不要再往这个文件堆。
"""
from __future__ import annotations

import logging
import os
from pathlib import Path

from fastapi import APIRouter

from .actors import ensure_avatars
from .api_common import fail, ok
from .api_routers.art import router as art_router
from .api_routers.covers import router as covers_router
from .api_routers.creator_subs import router as creator_subs_router
from .api_routers.creator_subs import film_video_add  # noqa: F401  测试直接调用
from .api_routers.dramas import router as dramas_router
from .api_routers.dramas import list_drama_ids, list_dramas  # noqa: F401  测试直接调用
from .api_routers.duplicates import router as duplicates_router
from .api_routers.duplicates import duplicates  # noqa: F401  测试直接调用
from .api_routers.images import router as images_router
from .api_routers.comics import router as comics_router
from .api_routers.nfo import router as nfo_router
from .api_routers.photos import router as photos_router
from .api_routers.playback import router as playback_router
from .api_routers.scan import router as scan_router
from .api_routers.scan import scan_history  # noqa: F401  测试直接调用
from .api_routers.schedules import router as schedules_router
from .api_routers.schedules import list_schedules  # noqa: F401  测试直接调用
from .api_routers.settings import router as settings_router
from .api_routers.settings import (  # noqa: F401  测试直接调用
    check_download_path,
    fs_list,
    fs_mkdir,
    get_settings,
    update_settings,
)
from .api_routers.subscriptions import router as subscriptions_router
from .api_routers.subscriptions import subscriptions  # noqa: F401  测试直接调用
from .api_routers.subtitles import router as subtitles_router
from .api_routers.system import router as system_router
from .api_routers.system import (  # noqa: F401  测试直接调用
    activity,
    health,
    jobs_list,
    overview,
    stats,
    task_center,
)
from .api_routers.tags import router as tags_router
from .api_routers.tags import tags  # noqa: F401  测试直接调用
from .api_routers.tasks import router as tasks_router
from .api_routers.tasks import (  # noqa: F401  测试与 task_center 直接调用
    _count_tasks_inclusive,
    _inclusive_task_where,
    _list_tasks_inclusive,
    _task_state_counts_inclusive,
    bulk_cancel_tasks,
    clear_tasks,
    history,
    task_ids,
    tasks,
)
from .api_routers.title_sync import router as title_sync_router
from .api_routers.title_sync import _local_sync_candidates  # noqa: F401  测试直接调用
from .api_routers.title_translate import router as title_translate_router
from .api_routers.title_translate import translate_status  # noqa: F401  测试直接调用
from .api_routers.updates import router as updates_router
from .api_routers.updates import updates  # noqa: F401  测试直接调用
from .config import module_group
from .groupctx import group_scope
from .runtime import (
    comics,
    covers,
    creators,
    db,
    downloads,
    hls,
    images,
    jobs,
    photos,
    scan,
    scheduler,
    scraper,
    scrapers,
    settings,
    subtitles,
    title_translate,
    translator,
)
from .scraper import ScrapeError

router = APIRouter(prefix="/api")
# 按域拆出去的路由（第一阶段先拆写真）：路径与注册顺序保持不变，
# /photos/status 之类静态路由仍然排在 /photos/{set_id} 前面。
router.include_router(photos_router)
router.include_router(comics_router)
router.include_router(subtitles_router)
router.include_router(tasks_router)
router.include_router(dramas_router)
router.include_router(settings_router)
router.include_router(creator_subs_router)
router.include_router(schedules_router)
router.include_router(system_router)
router.include_router(duplicates_router)
router.include_router(updates_router)
router.include_router(subscriptions_router)
router.include_router(tags_router)
router.include_router(scan_router)
router.include_router(covers_router)
router.include_router(nfo_router)
router.include_router(art_router)
router.include_router(title_sync_router)
router.include_router(images_router)
router.include_router(title_translate_router)
router.include_router(playback_router)
logger = logging.getLogger(__name__)

# 粗略码率（bps），用于下载前估算空间
QUALITY_MBPS = {"hevc": 2.36, "h264": 8.30, "720p": 2.20}


def _drama_or_404(drama_id: int) -> dict:
    row = db.get_drama(drama_id)
    if not row:
        fail("剧集不存在", 404)
    return dict(row)


def _ensure_episodes(drama_id: int) -> dict:
    row = _drama_or_404(drama_id)
    episodes = db.get_episodes(drama_id)
    total = int(row.get("total_ep") or 0)
    if episodes and len(episodes) >= total and row.get("detail_scraped_at"):
        return row
    source = str(row.get("source") or "huangguo")
    site_scraper = scrapers.get(source) or scraper
    # I06：分区显式带进 with 块，退出时必恢复，不靠调用方记得 reset。
    with group_scope(module_group(str(row.get("module") or ""))):
        try:
            detail = site_scraper.fetch_detail(str(row["site_id"]))
            ensure_avatars(site_scraper, detail)
            db.apply_detail(str(row["site_id"]), detail)
            if not row.get("cover_path"):
                site_scraper.save_cover(str(row["site_id"]), detail.get("cover_url") or "")
        except ScrapeError as exc:
            fail(f"同步详情失败: {exc}", 502)
    fresh = db.get_drama(drama_id)
    return dict(fresh) if fresh else row


def _episode_numbers(drama_id: int, scope: str, eps: list[int]) -> list[int]:
    rows = db.get_episodes(drama_id)
    if scope == "new":
        return [int(r["ep"]) for r in rows if r["state"] != "done"]
    if scope == "eps":
        valid = {int(r["ep"]) for r in rows}
        return [int(e) for e in eps if int(e) in valid]
    return [int(r["ep"]) for r in rows]


def _estimate(episodes: list[dict], total_ep: int) -> dict:
    duration = sum(int(e.get("duration") or 0) for e in episodes)
    if duration <= 0:
        duration = max(1, total_ep) * 480
    return {
        key: int(duration * mbps * 1_000_000 / 8)
        for key, mbps in QUALITY_MBPS.items()
    }


def _open_folder(folder: Path) -> dict:
    folder.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        return ok(
            folder=str(folder),
            message=f"服务器/容器内无法打开资源管理器，请在宿主机查看：{folder}",
        )
    try:
        os.startfile(str(folder))  # type: ignore[attr-defined]
    except Exception as exc:
        fail(f"无法打开目录: {exc}", 500)
    return ok(folder=str(folder), message="已在资源管理器打开")


def _invalidate_stats() -> None:
    """写入后失效统计/概览缓存：扫描、下载刚完成时首页数字要立即更新（I05）。"""
    try:
        db.invalidate_stats()
    except Exception:
        pass
