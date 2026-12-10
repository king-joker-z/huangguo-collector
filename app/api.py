"""HTTP API。"""
from __future__ import annotations

import os
import logging
import shutil
import sqlite3
import threading
import time
from pathlib import Path

from fastapi import APIRouter, Body, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response

from . import covers, nfo
from .actors import ensure_avatars
from .assets import asset_health
from .config import (
    COVERS_DIR,
    DATA_DIR,
    DB_PATH,
    GROUP_ORDER,
    LOG_DIR,
    MODULE_GROUPS,
    MODULES,
    VERSION,
    module_group,
    module_media_type,
    modules_in_group,
)
from .covers import cover_names as cover_file_names, diagnose_cover, recollect_drama
from .creators import CreatorManager, skip_short_video
from .db import now_str
from .groupctx import group_scope
from .providers import provider_summary
from .runtime import (
    apply_download_concurrency,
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
from .settings import is_sensitive_key
from .scheduler import format_datetime, next_run_at
from .scraper import ScrapeError
from .subtitles import LOCAL_MODEL_CHOICES, LOCAL_MODEL_HINT

router = APIRouter(prefix="/api")
logger = logging.getLogger(__name__)

# 粗略码率（bps），用于下载前估算空间
QUALITY_MBPS = {"hevc": 2.36, "h264": 8.30, "720p": 2.20}


def ok(**kwargs):
    return {"ok": True, **kwargs}


def fail(message: str, status: int = 400):
    raise HTTPException(status_code=status, detail=message)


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


# --------------------------------------------------------------------- health
@router.get("/health")
def health(group: str = ""):
    ffmpeg = shutil.which("ffmpeg")
    root = settings.root_for(group)
    free = 0
    try:
        free = shutil.disk_usage(str(root)).free
    except OSError:
        pass
    log_path = LOG_DIR / "app.log"
    log_writable = False
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8"):
            log_writable = True
    except OSError:
        pass
    cover_writable = False
    try:
        COVERS_DIR.mkdir(parents=True, exist_ok=True)
        probe = COVERS_DIR / ".write_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        cover_writable = True
    except OSError:
        pass
    return ok(
        ffmpeg=bool(ffmpeg),
        ffmpeg_path=ffmpeg or "",
        disk_free=free,
        download_root=str(root),
        log_path=str(log_path),
        log_writable=log_writable,
        covers_dir=str(COVERS_DIR),
        covers_writable=cover_writable,
        workers=downloads.worker_count,
        concurrency=downloads.worker_count,
        configured_concurrency=downloads.configured_workers,
        site_concurrency=downloads.site_limit,
        effective_concurrency=downloads.effective_concurrency,
        version=VERSION,
        group=group,
    )


@router.get("/site-check")
def site_check(source: str = "huangguo", group: str = ""):
    site_scraper = scrapers.get(source) or scraper
    if not str(getattr(site_scraper, "site_base", "") or "").strip():
        fail("欧美站点地址未配置：请到「欧美影视 → 设置」填写站点根地址", 400)
    started = time.perf_counter()
    with group_scope(group):
        try:
            kwargs = {"timeout": 12}
            site_scraper.http.get_bytes(site_scraper.check_url, **kwargs)
        except ScrapeError as exc:
            fail(f"站点连接失败: {exc}", 502)
        except Exception as exc:
            fail(f"站点连接失败: {exc}", 502)
    latency = int((time.perf_counter() - started) * 1000)
    return ok(latency_ms=latency, source=source, message=f"站点连接正常 · {latency}ms")


@router.get("/stats")
def stats(group: str = "", groups: int = 1):
    # I05：统计最多只缓存 2 秒，写入路径还会主动失效缓存，首页数字不再长期滞后。
    data = db.stats(ttl=2, group=group, include_groups=bool(groups))
    data["scan"] = scan.status()
    data["tasks"] = downloads.summary(group=group)
    data["subtitles"] = subtitles.status()
    # 短剧/影视页不需要写真统计；只有写真分区和导航概览才读 photo_sets。
    data["photos"] = photos.photo_stats(ttl=30) if group in ("", "photo") else {}
    return ok(**data)


@router.get("/overview")
def overview():
    """导航页轻量概览：分区数量、模块数量、写真总数，不扫分集和任务表。"""
    # I05：概览最长只认 60 秒内的快照，过期就地重新计算，不再返回
    # 24 小时前的旧数据、后台慢慢刷。
    data = db.overview(ttl=60, stale=60)
    photo_stats = photos.photo_stats(ttl=30)
    data.setdefault("by_group", {})["photo"] = int(photo_stats.get("total") or 0)
    data.setdefault("by_module", {})["xr"] = int(photo_stats.get("total") or 0)
    data["photos"] = photo_stats
    return ok(**data)


@router.get("/activity")
def activity(group: str = "", include_stats: int = 1, drama_id: int = 0):
    payload = dict(
        scan=scan.status(),
        # 只有详情页需要逐集状态；其他页面不拉全库活跃任务，减少轮询负载。
        tasks=downloads.active(group=group, drama_id=drama_id) if drama_id else [],
        summary=downloads.summary(group=group),
        covers=covers.status(),
        translate=title_translate.status(),
        group=group,
    )
    if include_stats:
        payload["stats"] = db.stats(ttl=2, group=group, include_groups=False)
    return ok(**payload)


@router.get("/task-center")
def task_center(group: str = ""):
    """把下载、扫描、补图、字幕和后台维护任务聚合成一个只读视图。"""
    summary = downloads.summary(group=group)
    # I03：任务中心要能看到重复/排除条目的任务，用不走可见视图的计数覆盖。
    inclusive_counts = _task_state_counts_inclusive(group)
    summary["downloading"] = int(inclusive_counts.get("downloading") or 0)
    summary["queued"] = int(inclusive_counts.get("queued") or 0)
    summary["done"] = int(inclusive_counts.get("done") or 0)
    summary["failed"] = int(inclusive_counts.get("failed") or 0)
    summary["paused_tasks"] = int(inclusive_counts.get("paused") or 0)
    sub = subtitles.status()
    sub_counts = sub.get("counts") or {}
    jobs_rows = jobs.list(limit=30)
    active_jobs = [j for j in jobs_rows if j.get("state") in ("queued", "running")]
    photo_jobs = photos.status()
    photo_stats = photos.photo_stats(ttl=10)
    return ok(
        group=group,
        summary={
            "download_active": int(summary.get("downloading") or 0),
            "download_queued": int(summary.get("queued") or 0),
            "download_failed": int(summary.get("failed") or 0),
            "download_paused": int(summary.get("paused_tasks") or 0),
            "scan_state": (scan.status() or {}).get("state") or "idle",
            "covers_state": (images.status() or {}).get("state") or "idle",
            "subtitles_failed": int(sub_counts.get("failed") or 0),
            "subtitles_busy": int(sub_counts.get("running") or 0) + int(sub_counts.get("queued") or 0),
            "jobs_active": len(active_jobs),
            "photo_state": (photo_jobs.get("collect") or {}).get("state") or "idle",
            "photo_merge_state": (photo_jobs.get("merge") or {}).get("state") or "idle",
            "photo_pending": int(photo_stats.get("pending") or 0),
            "photo_failed": int(photo_stats.get("failed") or 0),
            "photo_queue": int(photo_jobs.get("queue") or 0),
            "photo_merge_queue": int(photo_jobs.get("merge_queue") or 0),
            "photo_merging": int(photo_stats.get("merging") or 0),
        },
        downloads=_list_tasks_inclusive(limit=30, group=group, sort="auto"),
        scan=scan.status(),
        covers=images.status(),
        subtitles=sub,
        jobs=jobs_rows,
        photos=photo_jobs,
        # C05：数据库备份失败不再只写日志，任务中心可直接看到。
        backup=(scheduler.status() or {}).get("backup") or {},
    )


@router.get("/assets/health")
def assets_health(group: str = Query(""), fresh: int = Query(0)):
    return ok(**asset_health(db, settings, group, fresh=bool(fresh)))


@router.get("/dramas/{drama_id}/cover/diagnose")
def cover_diagnose(drama_id: int):
    return ok(**diagnose_cover(db, settings, scrapers, drama_id))


@router.get("/logs/tail")
def logs_tail(limit: int = Query(300), q: str = Query(""), level: str = Query("")):
    """读取 app.log 末尾，供「任务中心 → 日志」排查部署环境问题。"""
    limit = max(1, min(int(limit or 300), 800))
    path = LOG_DIR / "app.log"
    if not path.is_file():
        return ok(lines=[], path=str(path), size=0)
    with path.open("rb") as fh:
        fh.seek(0, os.SEEK_END)
        size = fh.tell()
        fh.seek(max(0, size - 256 * 1024))
        raw = fh.read().decode("utf-8", errors="replace")
    lines = [line for line in raw.splitlines() if line.strip()]
    if q:
        needle = q.strip().lower()
        lines = [line for line in lines if needle in line.lower()]
    if level:
        lines = [line for line in lines if f" {level.upper()} " in line]
    return ok(lines=lines[-limit:], path=str(path), size=size, total=len(lines))


@router.post("/dramas/{drama_id}/recollect-job")
def recollect_job(drama_id: int, payload: dict | None = Body(None)):
    force = bool((payload or {}).get("force", True))
    try:
        job = jobs.start_recollect(drama_id, force=force)
    except KeyError as exc:
        fail(str(exc), 404)
    return ok(job=job, message="已加入后台任务，可在任务中心查看进度")


@router.get("/jobs")
def jobs_list(limit: int = Query(50), kind: str = Query("")):
    return ok(jobs=jobs.list(limit=limit, kind=kind))


@router.get("/jobs/{job_id}")
def jobs_detail(job_id: int):
    job = jobs.get(job_id)
    if not job:
        fail("任务不存在或已过期", 404)
    return ok(job=job)


@router.get("/modules")
def modules():
    groups = []
    for key in GROUP_ORDER:
        meta = MODULE_GROUPS.get(key, {})
        groups.append(
            {
                "key": key,
                "label": meta.get("label", key),
                "icon": meta.get("icon", ""),
                "desc": meta.get("desc", ""),
                "modules": modules_in_group(key),
            }
        )
    return ok(
        modules=[
            {
                "key": k,
                "label": v["label"],
                "icon": v.get("icon", ""),
                "desc": v["desc"],
                "group": v.get("group", "duanju"),
                "media_type": module_media_type(k),
            }
            for k, v in MODULES.items()
        ],
        groups=groups,
    )


@router.get("/providers")
def providers():
    return ok(providers=provider_summary(scrapers))


# --------------------------------------------------------------------- dramas
@router.get("/dramas")
def list_dramas(
    module: str = "all",
    q: str = "",
    status: str = "all",
    tag: str = "",
    sort: str = "updated",
    page: int = 1,
    per_page: int = 40,
    score_min: float = 0,
    year: int = 0,
    site_tag: str = "",
    source: str = "",
    include_duplicates: bool = False,
    group: str = "",
    creator: str = "",
):
    return ok(**db.list_dramas(
        module, q, status, tag, sort, page, per_page, score_min, year, site_tag,
        source, include_duplicates, group, creator,
    ))


@router.get("/actor-options")
def actor_options(group: str = ""):
    """演员筛选下拉：博主订阅 + 详情页演员名。"""
    return ok(items=db.actor_options(group))


@router.get("/drama-ids")
def list_drama_ids(
    module: str = "all",
    q: str = "",
    status: str = "all",
    tag: str = "",
    sort: str = "updated",
    score_min: float = 0,
    year: int = 0,
    site_tag: str = "",
    source: str = "",
    include_duplicates: bool = False,
    group: str = "",
    creator: str = "",
):
    ids = db.list_drama_ids(
        module, q, status, tag, sort, score_min, year, site_tag, source,
        include_duplicates, group, creator,
    )
    return ok(ids=ids, total=len(ids))


@router.get("/dramas/{drama_id}")
def drama_detail(drama_id: int):
    data = db.get_drama_detail(drama_id)
    if not data:
        fail("剧集不存在", 404)
    data["estimate"] = _estimate(data.get("episodes", []), int(data.get("total_ep") or 0))
    data["folder"] = str(nfo.show_folder(settings, data))
    data["quality_label"] = {
        "hevc": "HEVC 原画 · 体积小，默认",
        "h264": "H264 原画 · 兼容性最好",
        "720p": "720P 压缩 · 转码较慢",
    }
    return ok(drama=data)


@router.post("/dramas/{drama_id}/scan")
def scan_drama(drama_id: int):
    row = _drama_or_404(drama_id)
    source = str(row.get("source") or "huangguo")
    site_scraper = scrapers.get(source) or scraper
    with group_scope(module_group(str(row.get("module") or ""))):
        try:
            detail = site_scraper.fetch_detail(str(row["site_id"]))
            ensure_avatars(site_scraper, detail)
            db.apply_detail(str(row["site_id"]), detail)
            site_scraper.save_cover(str(row["site_id"]), detail.get("cover_url") or "")
            scan.auto_download(drama_id)
        except ScrapeError as exc:
            fail(f"同步失败: {exc}", 502)
    data = db.get_drama_detail(drama_id)
    return ok(drama=data, message="详情已更新")


@router.post("/dramas/{drama_id}/recollect")
def recollect_drama_api(drama_id: int, payload: dict | None = Body(None)):
    """单剧重采：重新抓详情、海报、分集封面，并重建已下载剧集的图片与 NFO。"""
    force = bool((payload or {}).get("force"))
    result = recollect_drama(db, settings, scrapers, drama_id, force=force)
    if not result.get("ok"):
        fail(str(result.get("error") or "重采失败"), 502)
    data = db.get_drama_detail(drama_id)
    bits: list[str] = []
    if result.get("cover"):
        bits.append("海报已更新")
    elif result.get("cover_kept"):
        bits.append("海报下载失败，已保留旧图")
    elif result.get("cover_missing"):
        bits.append("海报仍缺失（站点未返回原图）")
    saved = int(result.get("episodes_saved") or 0)
    failed = int(result.get("episodes_failed") or 0)
    if saved:
        bits.append(f"集封面 +{saved}")
    if failed:
        bits.append(f"集封面失败 {failed}")
    message = "重采完成：" + ("，".join(bits) if bits else "详情已更新")
    return ok(drama=data, message=message, **result)


@router.post("/dramas/{drama_id}/download")
def download_drama(drama_id: int, payload: dict | None = Body(None)):
    payload = payload or {}
    row = _ensure_episodes(drama_id)
    scope = str(payload.get("scope") or "all")
    eps = payload.get("eps") or []
    drama_group = module_group(str(row.get("module") or ""))
    quality = str(payload.get("quality") or settings.get("quality", group=drama_group))
    force = bool(payload.get("force"))
    numbers = _episode_numbers(drama_id, scope, [int(e) for e in eps])
    if not numbers:
        return ok(queued=0, skipped=0, message="没有需要下载的分集")
    result = downloads.enqueue(drama_id, numbers, quality, force=force)
    if result.get("error"):
        fail(str(result["error"]), 409)
    _invalidate_stats()
    return ok(
        **result,
        message=f"已加入队列 {result['queued']} 集，跳过 {result['skipped']} 集",
        total_ep=int(row.get("total_ep") or 0),
    )


@router.post("/dramas/{drama_id}/cancel")
def cancel_drama(drama_id: int):
    count = downloads.cancel_drama(drama_id)
    _invalidate_stats()
    return ok(canceled=count, message=f"已取消 {count} 个下载任务")


@router.post("/dramas/{drama_id}/tags")
def set_tags(drama_id: int, payload: dict = Body(...)):
    row = _drama_or_404(drama_id)
    group = module_group(str(row.get("module") or ""))
    db.set_drama_tags(
        drama_id,
        [str(t) for t in payload.get("add", [])],
        [str(t) for t in payload.get("remove", [])],
        group=group,
    )
    _invalidate_stats()
    return ok(tags=db.tags_for_drama(drama_id))


@router.post("/dramas/{drama_id}/favorite")
def favorite(drama_id: int, payload: dict | None = Body(None)):
    row = _drama_or_404(drama_id)
    value = int((payload or {}).get("value", 0 if row["favorite"] else 1))
    db.set_drama_fields(drama_id, favorite=1 if value else 0)
    _invalidate_stats()
    return ok(favorite=bool(value))


@router.post("/dramas/{drama_id}/clear-update")
def clear_update(drama_id: int):
    _drama_or_404(drama_id)
    db.clear_update(drama_id)
    _invalidate_stats()
    return ok(message="已标记更新为已处理")


@router.post("/dramas/{drama_id}/nfo")
def build_nfo(drama_id: int):
    data = db.get_drama_detail(drama_id)
    if not data:
        fail("剧集不存在", 404)
    episodes = data.get("episodes", [])
    folder = nfo.prepare_show(settings, data, episodes)
    for ep in episodes:
        if ep.get("state") == "done":
            nfo.write_episode_nfo(settings, data, ep)
    return ok(folder=str(folder), message="NFO 与海报已生成")


@router.post("/dramas/{drama_id}/open-folder")
def open_folder(drama_id: int):
    data = db.get_drama_detail(drama_id)
    if not data:
        fail("剧集不存在", 404)
    folder = nfo.show_folder(settings, data)
    return _open_folder(folder)


@router.post("/open-root")
def open_root(group: str = ""):
    return _open_folder(settings.root_for(group))


@router.post("/dramas/batch")
def batch(payload: dict = Body(...)):
    ids = [int(i) for i in payload.get("ids", [])]
    action = str(payload.get("action") or "")
    if not ids:
        fail("没有选择剧集")
    quality = str(payload.get("quality") or "")
    force = bool(payload.get("force"))

    def quality_for(drama_id: int) -> str:
        if quality in ("hevc", "h264", "720p"):
            return quality
        row = db.get_drama(drama_id)
        group = module_group(str(row["module"] or "")) if row else ""
        return settings.get("quality", group=group)

    if action in ("download", "download_new"):
        # B06：批量下载逐部计失败，汇总数字与实际一致。
        result = scan.download_batch(
            ids, action=action,
            quality=quality if quality in ("hevc", "h264", "720p") else None,
            force=force,
        )
        _invalidate_stats()
        return ok(**result)

    if action == "scan":
        # B06：批量同步详情复用 ScanManager 的任务记录/进度/取消，
        # 已有任务在跑时拒绝，重复点击不并发跑多份。
        started, message = scan.start_batch_detail(ids)
        if not started:
            fail(message, 409)
        return ok(scan=scan.status(), message=message)

    if action in ("subscribe", "unsubscribe"):
        auto = bool(payload.get("auto_download", True))
        download_now = bool(payload.get("download_now"))
        changed = skipped = queued = failed = 0
        for drama_id in ids:
            row = db.get_drama(drama_id)
            if not row or int(row["is_duplicate"] or 0) or db.is_tag_excluded(drama_id):
                skipped += 1
                continue
            if action == "unsubscribe":
                if db.get_subscription(drama_id):
                    db.delete_subscription(drama_id)
                    changed += 1
                else:
                    skipped += 1
                continue
            drama_quality = quality_for(drama_id)
            db.set_subscription(drama_id, True, drama_quality, auto)
            changed += 1
            if download_now:
                try:
                    _ensure_episodes(drama_id)
                    result = downloads.enqueue_new(drama_id, drama_quality)
                    queued += int(result.get("queued") or 0)
                except Exception:
                    failed += 1
        if action == "unsubscribe":
            _invalidate_stats()
            return ok(changed=changed, skipped=skipped,
                      message=f"已取消 {changed} 部订阅，跳过 {skipped} 部")
        _invalidate_stats()
        return ok(
            changed=changed, skipped=skipped, queued=queued, failed=failed,
            quality=quality or "按分区默认", auto_download=auto,
            message=f"已订阅 {changed} 部，跳过 {skipped} 部" + (f"，入队 {queued} 集" if queued else ""),
        )

    if action == "tag":
        add = [str(t) for t in payload.get("add", [])]
        remove = [str(t) for t in payload.get("remove", [])]
        for drama_id in ids:
            row = db.get_drama(drama_id)
            drama_group = module_group(str(row["module"] or "")) if row else ""
            db.set_drama_tags(drama_id, add, remove, group=drama_group)
        _invalidate_stats()
        return ok(message=f"已更新 {len(ids)} 部剧集的标签")

    if action == "favorite":
        value = int(payload.get("value", 1))
        for drama_id in ids:
            db.set_drama_fields(drama_id, favorite=1 if value else 0)
        _invalidate_stats()
        return ok(message="已更新收藏")

    if action == "clear_update":
        for drama_id in ids:
            db.clear_update(drama_id)
        _invalidate_stats()
        return ok(message="已处理更新标记")

    fail("未知的批量操作")


# -------------------------------------------------------------------- duplicates
def _duplicate_page(group: str, page: int, per_page: int, q: str) -> dict:
    return db.duplicate_groups_page(scope=group, page=page, per_page=per_page, q=q)


@router.get("/duplicates")
def duplicates(group: str = "", page: int = 1, per_page: int = 30, q: str = ""):
    return ok(**_duplicate_page(group, page, per_page, q), group=group)


@router.post("/duplicates/batch")
def batch_duplicates(payload: dict = Body(...)):
    ids = [int(i) for i in payload.get("ids", [])]
    action = str(payload.get("action") or "")
    if not ids:
        fail("没有选择版本")
    if action not in ("keep", "unkeep", "subscribe", "download"):
        fail("未知的批量操作")
    scope = str(payload.get("group") or "")
    quality = str(payload.get("quality") or "")
    auto = bool(payload.get("auto_download", True))
    changed = skipped = queued = failed = 0
    for drama_id in ids:
        row = db.get_drama(drama_id)
        if not row or db.is_tag_excluded(drama_id):
            skipped += 1
            continue
        drama_group = module_group(str(row["module"] or ""))
        drama_quality = quality if quality in ("hevc", "h264", "720p") else settings.get(
            "quality", group=drama_group
        )
        try:
            if action in ("keep", "unkeep"):
                db.set_duplicate_keep(drama_id, action == "keep")
                changed += 1
            elif action == "subscribe":
                if int(row["is_duplicate"] or 0):
                    db.set_duplicate_keep(drama_id, True)
                db.set_subscription(drama_id, True, drama_quality, auto)
                changed += 1
            elif action == "download":
                if int(row["is_duplicate"] or 0):
                    db.set_duplicate_keep(drama_id, True)
                _ensure_episodes(drama_id)
                result = downloads.enqueue_all(drama_id, drama_quality)
                queued += int(result.get("queued") or 0)
                changed += 1
        except Exception:
            failed += 1
    if action == "keep":
        message = f"已独立保留 {changed} 个版本，跳过 {skipped} 个"
    elif action == "unkeep":
        message = f"已取消独立 {changed} 个版本，跳过 {skipped} 个"
    elif action == "subscribe":
        message = f"已订阅 {changed} 个版本，跳过 {skipped} 个"
    else:
        message = f"已入队 {queued} 集，处理 {changed} 个版本" + (f"，失败 {failed} 个" if failed else "")
    return ok(
        changed=changed, skipped=skipped, queued=queued, failed=failed,
        message=message,
    )


@router.post("/duplicates/{drama_id}/prefer")
def prefer_duplicate(drama_id: int, payload: dict | None = Body(None)):
    payload = payload or {}
    scope = str(payload.get("group") or "")
    try:
        db.prefer_duplicate(drama_id, merge_metadata=bool(payload.get("merge_metadata", True)))
    except KeyError as exc:
        fail(str(exc), 404)
    except ValueError as exc:
        fail(str(exc))
    return ok(message="已设为主版本")


@router.post("/duplicates/{drama_id}/keep")
def keep_duplicate(drama_id: int, payload: dict | None = Body(None)):
    payload = payload or {}
    scope = str(payload.get("group") or "")
    try:
        db.set_duplicate_keep(drama_id, keep=bool(payload.get("keep", True)))
    except KeyError as exc:
        fail(str(exc), 404)
    except ValueError as exc:
        fail(str(exc))
    return ok(message="已更新独立保留状态")


@router.post("/duplicates/{drama_id}/auto")
def reset_duplicate(drama_id: int, payload: dict | None = Body(None)):
    payload = payload or {}
    scope = str(payload.get("group") or "")
    try:
        db.reset_duplicate_preference(drama_id)
    except KeyError as exc:
        fail(str(exc), 404)
    except ValueError as exc:
        fail(str(exc))
    return ok(message="已恢复自动选择")


# -------------------------------------------------------------------- updates
@router.get("/updates")
def updates(limit: int = 120, group: str = ""):
    items = db.updates(limit, group=group)
    return ok(items=items, total=len(items))


# --------------------------------------------------------------- subscriptions
@router.get("/subscriptions")
def subscriptions(group: str = "", page: int = 1, per_page: int = 50, q: str = ""):
    page = max(1, int(page or 1))
    per_page = max(1, min(100, int(per_page or 50)))
    items = db.list_subscriptions(group=group, page=page, per_page=per_page, q=q)
    stats = db.subscription_stats(group=group, q=q)
    return ok(
        items=items,
        total=stats["total"],
        pages=(stats["total"] + per_page - 1) // per_page if stats["total"] else 0,
        page=page,
        per_page=per_page,
        updates=stats["updates"],
        auto=stats["auto"],
        group=group,
    )


@router.post("/dramas/{drama_id}/subscribe")
def subscribe(drama_id: int, payload: dict | None = Body(None)):
    payload = payload or {}
    row = _drama_or_404(drama_id)
    drama_group = module_group(str(row.get("module") or ""))
    quality = str(payload.get("quality") or settings.get("quality", group=drama_group))
    if quality not in ("hevc", "h264", "720p"):
        quality = "hevc"
    auto = bool(payload.get("auto_download", True))
    enabled = bool(payload.get("enabled", True))
    if enabled:
        db.set_subscription(drama_id, True, quality, auto)
    else:
        db.delete_subscription(drama_id)
    queued = 0
    if enabled and payload.get("download_now"):
        # B05：单部订阅“立即下载”先补分集再入队，分集为空时明确提示。
        result = scan.download_subscription_now(drama_id, quality)
        queued = int(result.get("queued") or 0)
    _invalidate_stats()
    return ok(
        subscribed=enabled,
        quality=quality,
        auto_download=auto,
        queued=queued,
        message=("已订阅，扫库发现更新会自动下载" if enabled else "已取消订阅"),
    )


@router.delete("/subscriptions/{drama_id}")
def unsubscribe(drama_id: int):
    _drama_or_404(drama_id)
    db.delete_subscription(drama_id)
    _invalidate_stats()
    return ok(message="已取消订阅")


@router.post("/subscriptions/download")
def subscriptions_download(payload: dict | None = Body(None)):
    payload = payload or {}
    ids = [int(i) for i in (payload.get("ids") or [])]
    group = str(payload.get("group") or "")
    # B05：分页取全部订阅（不只第一页 50 部），失败计入汇总。
    result = scan.download_subscriptions(group=group, ids=ids or None)
    _invalidate_stats()
    return ok(**result)


@router.post("/subscriptions/auto")
def subscriptions_auto(payload: dict = Body(...)):
    drama_id = int(payload.get("drama_id") or 0)
    if not drama_id:
        fail("缺少剧集 ID")
    row = db.get_subscription(drama_id)
    if not row:
        fail("尚未订阅", 404)
    auto = bool(payload.get("auto_download", True))
    quality = str(payload.get("quality") or row["quality"] or "hevc")
    db.set_subscription(drama_id, True, quality, auto)
    _invalidate_stats()
    return ok(auto_download=auto, quality=quality)


# ---------------------------------------------------------------- creator subs
@router.get("/creator-subs")
def creator_subs(group: str = ""):
    items = creators.list()
    # 每位演员名下还有多少标题真正需要翻译（纯中文标题不计入）。
    # 一次取全部待译候选再按 creator_key 汇总，避免 74 次逐演员查询。
    lang = translator.target_for("film")
    pending: dict[str, int] = {}
    for row in db.query(
        "SELECT creator_key, title FROM dramas WHERE source='ph' AND COALESCE(title_zh,'')=''"
    ):
        title = str(row["title"] or "")
        if translator.title_needs_translation(title, lang):
            key = str(row["creator_key"] or "")
            pending[key] = pending.get(key, 0) + 1
    for item in items:
        item["translate_pending"] = pending.get(str(item.get("creator_key") or ""), 0)
    return ok(
        items=items,
        total=len(items),
        enabled=sum(1 for item in items if item.get("enabled")),
        auto=sum(1 for item in items if item.get("auto_download")),
        translate_pending=sum(int(item.get("translate_pending") or 0) for item in items),
        base=str((scrapers.get("ph").site_base if scrapers.get("ph") else "") or ""),
        group=group,
    )


@router.post("/creator-subs")
def creator_sub_add(payload: dict = Body(...)):
    url = str(payload.get("url") or "").strip()
    if not url:
        fail("请填写博主页地址")
    try:
        item, warning = creators.add(
            url,
            auto_download=bool(payload.get("auto_download", True)),
            quality=str(payload.get("quality") or ""),
            max_pages=int(payload.get("max_pages") or 0),
            enabled=bool(payload.get("enabled", True)),
        )
    except ScrapeError as exc:
        fail(str(exc), 502)
    except Exception as exc:
        fail(f"添加演员订阅失败: {exc}", 502)
    message = f"已订阅博主「{item.get('name') or item.get('creator_key')}」"
    if warning:
        message += f"；{warning}"
    return ok(creator=item, message=message, warning=warning)


@router.put("/creator-subs/{creator_id}")
def creator_sub_update(creator_id: int, payload: dict = Body(...)):
    try:
        item = creators.update(creator_id, **(payload or {}))
    except KeyError:
        fail("演员订阅不存在", 404)
    except ScrapeError as exc:
        fail(str(exc), 502)
    return ok(creator=item, message="演员订阅已更新")


@router.delete("/creator-subs/{creator_id}")
def creator_sub_delete(creator_id: int):
    try:
        creators.delete(creator_id)
    except KeyError:
        fail("演员订阅不存在", 404)
    return ok(message="已删除演员订阅")


@router.post("/creator-subs/{creator_id}/refresh")
def creator_sub_refresh(creator_id: int):
    try:
        item, message = creators.refresh(creator_id)
    except KeyError:
        fail("演员订阅不存在", 404)
    except ScrapeError as exc:
        fail(str(exc), 502)
    return ok(creator=item, message=message)


@router.post("/creator-subs/{creator_id}/scan")
def creator_sub_scan(creator_id: int):
    item = db.get_creator_sub(creator_id)
    if not item:
        fail("演员订阅不存在", 404)
    started, message = scan.start(
        ["ph_creator"], details=True, tab=f"sub:{int(creator_id)}"
    )
    if not started:
        fail(message, 409)
    return ok(scan=scan.status(), message=f"开始采集「{item.get('name') or item.get('creator_key')}」")


@router.get("/creator-subs/{creator_id}/probe")
def creator_sub_probe(creator_id: int, page: int = Query(1)):
    """抓一页博主页并返回解析统计，用于排查「视频很多但只入库几条」。"""
    item = db.get_creator_sub(creator_id)
    if not item:
        fail("演员订阅不存在", 404)
    adapter = scrapers.get("ph")
    if adapter is None:
        fail("欧美影视采集器未就绪", 500)
    tab = f"sub:{int(creator_id)}"
    with group_scope("film"):
        return _creator_sub_probe_body(adapter, creator_id, page, tab)


def _creator_sub_probe_body(adapter, creator_id: int, page: int, tab: str):
    try:
        import re

        from bs4 import BeautifulSoup

        url = adapter.list_url(tab, int(page))
        html = adapter._get_text(url)  # noqa: SLF001 诊断用，直接看原始页面
        soup = BeautifulSoup(html, "lxml")
        all_viewkeys = {
            m.group(1) for a in soup.find_all("a", href=True)
            if (m := re.search(r"viewkey=([A-Za-z0-9_-]+)", a.get("href", "")))
        }
        scope = adapter._scope_main_list(soup)  # noqa: SLF001
        scope_viewkeys = adapter._viewkey_count(scope)
        cards = adapter.parse_listing(html, "ph_creator", page_url=url)
        pages = adapter.parse_pages(html)
    except ScrapeError as exc:
        fail(str(exc), 502)
    return ok(
        url=url,
        html_bytes=len(html),
        page_viewkeys=len(all_viewkeys),
        main_list_viewkeys=scope_viewkeys,
        parsed=len(cards),
        pages=pages,
        titles=[str(card.get("title") or "")[:40] for card in cards[:12]],
        message=f"第{page}页：整页 {len(all_viewkeys)} 个视频链接，主列表 {scope_viewkeys} 个，解析 {len(cards)} 条",
    )


@router.post("/creator-subs/download")
def creator_subs_download(payload: dict = None):
    """把演员订阅博主的全部未下载影片加入队列（跳过低于最短时长的影片）。"""
    payload = payload or {}
    ids = [int(i) for i in (payload.get("ids") or [])]
    items = creators.list()
    if ids:
        items = [item for item in items if int(item["id"]) in ids]
    queued = skipped_short = 0
    for item in items:
        if not item.get("enabled"):
            continue
        creator_key = str(item.get("creator_key") or "")
        rows = db.query(
            "SELECT id,duration FROM dramas WHERE source='ph' AND creator_key=? AND is_duplicate=0",
            (creator_key,),
        )
        quality = str(item.get("quality") or "") or settings.get("quality", group="film")
        for row in rows:
            if skip_short_video(settings, int(row["duration"] or 0)):
                skipped_short += 1
                continue
            queued += downloads.enqueue_new(int(row["id"]), quality)["queued"]
    _invalidate_stats()
    message = f"已加入队列 {queued} 部"
    if skipped_short:
        message += f"，跳过 {skipped_short} 部低于最短时长"
    return ok(queued=queued, skipped_short=skipped_short, message=message)


@router.post("/film/video")
def film_video_add(payload: dict = Body(...)):
    """欧美影视：粘贴视频详情页地址，添加单个影片（无需订阅博主）。"""
    url = str(payload.get("url") or "").strip()
    if not url:
        fail("请填写影片地址")
    try:
        drama_id, created, message = creators.add_video(url)
    except ScrapeError as exc:
        fail(str(exc), 502)
    except Exception as exc:
        fail(f"添加影片失败: {exc}", 502)
    if created:
        try:
            translator.maybe_translate_drama(drama_id)
        except Exception:
            pass
    return ok(drama_id=drama_id, created=created, message=message)


# ----------------------------------------------------------------------- tags
@router.get("/tags")
def tags(group: str = ""):
    return ok(tags=db.list_tags(group=group), excluded=db.list_excluded_tags(), group=group)


@router.post("/tags")
def create_tag(payload: dict = Body(...)):
    name = str(payload.get("name") or "").strip()
    if not name:
        fail("标签名不能为空")
    color = str(payload.get("color") or "#e5484d")
    group = str(payload.get("group") or "")
    db.ensure_tag(name, color, "custom", group=group)
    _invalidate_stats()
    return ok(tags=db.list_tags(group=group))


@router.delete("/tags/{tag_id}")
def delete_tag(tag_id: int, group: str = ""):
    db.delete_tag(tag_id)
    _invalidate_stats()
    return ok(tags=db.list_tags(group=group))


@router.get("/excluded-tags")
def excluded_tags():
    return ok(excluded=db.list_excluded_tags())


@router.post("/excluded-tags")
def add_excluded_tag(payload: dict = Body(...)):
    name = str(payload.get("name") or "").strip()
    if not name:
        fail("标签名不能为空")
    try:
        db.add_excluded_tag(name)
    except ValueError as exc:
        fail(str(exc))
    _invalidate_stats()
    return ok(excluded=db.list_excluded_tags(), message=f"已排除标签「{name}」")


@router.delete("/excluded-tags")
def remove_excluded_tag(name: str = Query(...)):
    db.remove_excluded_tag(name)
    _invalidate_stats()
    return ok(excluded=db.list_excluded_tags(), message=f"已恢复标签「{name}」")


# ------------------------------------------------------------------- settings
def _invalidate_stats() -> None:
    """写入后失效统计/概览缓存：扫描、下载刚完成时首页数字要立即更新（I05）。"""
    try:
        db.invalidate_stats()
    except Exception:
        pass


def _fs_roots(group: str = "") -> list[Path]:
    """文件浏览允许的根：当前分区下载根、全局下载根、数据目录（H01）。"""
    roots: list[Path] = []
    for candidate in (settings.root_for(group), settings.root_for(""), DATA_DIR):
        try:
            resolved = Path(candidate).resolve()
        except OSError:
            continue
        if resolved not in roots:
            roots.append(resolved)
    return roots


def _fs_within(path: Path, roots: list[Path]) -> bool:
    try:
        resolved = path.resolve()
    except OSError:
        return False
    return any(resolved == root or root in resolved.parents for root in roots)


def _fs_resolve(raw: str, group: str = "") -> Path:
    """把用户给的路径解析进允许的根内；跑出根的直接 403，不静默回退。"""
    roots = _fs_roots(group)
    target = Path(raw).expanduser()
    try:
        resolved = target.resolve()
    except OSError:
        fail("路径无法解析", 400)
    if not _fs_within(resolved, roots):
        fail("只能在下载目录与数据目录内操作", 403)
    return resolved


@router.get("/settings")
def get_settings(group: str = ""):
    # H01：敏感值（Cookie / 各 API Key / 代理口令）只返回是否已配置，不回显原值。
    return ok(
        settings=settings.all_redacted(group=group),
        settings_configured=settings.configured_keys(group=group),
        download_root_source=settings.download_root_source,
        download_root_note=(
            "下载根优先级：界面保存的值 > 环境变量 HUANGGUO_DOWNLOAD_ROOT（初始默认值）> 默认目录。"
            "界面保存过下载根后，环境变量不再覆盖它。"
        ),
        modules=list(MODULES.keys()),
        ffmpeg=bool(shutil.which("ffmpeg")),
        group=group,
    )


@router.post("/settings/check-path")
def check_download_path(payload: dict = Body(...)):
    text = str(payload.get("path") or "").strip()
    if not text:
        fail("路径不能为空")
    group = str(payload.get("group") or "")
    roots = _fs_roots(group)
    path = Path(text).expanduser()
    try:
        resolved = path.resolve()
    except OSError:
        fail("路径无法解析", 400)
    if _fs_within(resolved, roots):
        try:
            resolved.mkdir(parents=True, exist_ok=True)
            probe = resolved / ".huangguo_write_test"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink(missing_ok=True)
        except OSError as exc:
            fail(f"目录不可写: {exc}", 400)
        try:
            free = shutil.disk_usage(str(resolved)).free
        except OSError:
            free = 0
        return ok(path=str(resolved), free=free, message="目录可用")
    # H01：新下载根可能在现有根之外，允许手动输入路径，但只做只读检查，
    # 不建目录、不写探针文件，绝不向任意目录写文件。
    if resolved.exists() and resolved.is_dir():
        if not os.access(str(resolved), os.W_OK):
            fail("目录不可写", 400)
        try:
            free = shutil.disk_usage(str(resolved)).free
        except OSError:
            free = 0
        return ok(path=str(resolved), free=free, message="目录可用", outside_roots=True)
    parent = resolved.parent
    if not parent.exists() or not os.access(str(parent), os.W_OK):
        fail("目录不存在，且父目录不可写", 400)
    try:
        free = shutil.disk_usage(str(parent)).free
    except OSError:
        free = 0
    return ok(path=str(resolved), free=free,
              message="目录可用（父目录可写，保存后将创建）", outside_roots=True)


@router.get("/fs/list")
def fs_list(path: str = "", group: str = ""):
    # H01：只能浏览下载根 / 数据目录内的目录，不能浏览任意目录。
    roots = _fs_roots(group)
    if path.strip():
        target = _fs_resolve(path.strip(), group)
    else:
        target = settings.root_for(group).resolve()
    if not target.exists() or not target.is_dir():
        fail("目录不存在", 404)
    dirs = []
    try:
        with os.scandir(target) as iterator:
            for entry in iterator:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        dirs.append({
                            "name": entry.name,
                            "path": str(Path(entry.path)),
                            "writable": os.access(entry.path, os.W_OK),
                        })
                except OSError:
                    continue
    except OSError as exc:
        fail(f"无法读取目录: {exc}", 400)
    dirs.sort(key=lambda item: item["name"].lower())
    parent = target.parent if _fs_within(target.parent, roots) else Path("")
    return ok(
        current=str(target),
        parent=str(parent) if str(parent) else "",
        dirs=dirs,
        drives=[],
        home="",
        writable=os.access(str(target), os.W_OK),
        separator=os.sep,
        roots=[str(root) for root in roots],
    )


@router.post("/fs/mkdir")
def fs_mkdir(payload: dict = Body(...)):
    parent = Path(str(payload.get("parent") or "")).expanduser()
    name = str(payload.get("name") or "").strip()
    if not name or any(ch in name for ch in '\\/:*?"<>|'):
        fail("文件夹名不合法")
    group = str(payload.get("group") or "")
    _fs_resolve(str(parent), group)
    target = parent / name
    if not _fs_within(target, _fs_roots(group)):
        fail("只能在下载目录与数据目录内创建文件夹", 403)
    try:
        target.mkdir(parents=False, exist_ok=False)
    except FileExistsError:
        fail("文件夹已存在")
    except OSError as exc:
        fail(f"创建失败: {exc}", 400)
    return ok(path=str(target.resolve()), message="文件夹已创建")


@router.put("/settings")
def update_settings(payload: dict = Body(...), group: str = ""):
    payload = dict(payload or {})
    # H01 脱敏后的回写保护：GET 不再返回敏感值，前端保存时敏感字段是空串；
    # 空串表示“保持原值”，不要把它存成空而把 Cookie/Key 清掉。
    # 真想清空敏感值时，显式传 "__CLEAR__"。
    for key in list(payload):
        if is_sensitive_key(str(key)):
            if payload[key] == "":
                payload.pop(key)
            elif payload[key] == "__CLEAR__":
                payload[key] = ""
    try:
        settings.update(payload, group=group)
    except ValueError as exc:
        fail(str(exc), 400)
    concurrency_result = None
    if "concurrency" in payload:
        # H06：并发改了立即生效（调大立即补 worker；调小空闲时重启 worker 池）。
        concurrency_result = apply_download_concurrency(downloads, group=group or None)
    _invalidate_stats()
    return ok(
        settings=settings.all_redacted(group=group),
        settings_configured=settings.configured_keys(group=group),
        download_root_source=settings.download_root_source,
        concurrency=concurrency_result,
        message="设置已保存",
        group=group,
    )


# ---------------------------------------------------------------------- tasks
_TASK_ORDERS = {
    "auto": "t.priority DESC, CASE WHEN t.state IN ('queued','downloading','paused') "
            "THEN t.id ELSE -t.id END ASC",
    "new": "t.id DESC",
    "title": "d.title COLLATE NOCASE ASC, t.ep ASC",
}


def _inclusive_task_where(states: list[str] | None, group: str, q: str):
    """I03：任务列表不走 visible_dramas 视图，直接连 dramas 表。

    重复条目与标签排除条目的下载任务本身还在跑，但旧查询经视图把它们
    过滤掉了，用户在任务中心找不到正在占带宽的任务，也取消不了。
    这里只按分区（drama_modules）过滤，不按“是否可见”过滤。
    """
    where: list[str] = []
    params: list = []
    if group:
        modules = modules_in_group(group)
        if not modules:
            return None, []
        placeholders = ",".join("?" for _ in modules)
        where.append(f"t.drama_id IN (SELECT drama_id FROM drama_modules WHERE module IN ({placeholders}))")
        params.extend(modules)
    if states:
        where.append(f"t.state IN ({','.join('?' for _ in states)})")
        params.extend(states)
    q = (q or "").strip()
    if q:
        where.append("(d.title LIKE ? OR d.site_id LIKE ?)")
        like = f"%{q}%"
        params.extend([like, like])
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    return clause, params


def _list_tasks_inclusive(states: list[str] | None = None, limit: int = 300,
                          group: str = "", offset: int = 0, q: str = "",
                          sort: str = "auto") -> list[dict]:
    clause_params = _inclusive_task_where(states, group, q)
    if clause_params[0] is None:
        return []
    clause, params = clause_params
    order = _TASK_ORDERS.get(str(sort or "auto"), _TASK_ORDERS["auto"])
    rows = db.query(
        f"""SELECT t.*, d.title AS drama_title, d.site_id, d.module
            FROM tasks t JOIN dramas d ON d.id=t.drama_id
            {clause} ORDER BY {order} LIMIT ? OFFSET ?""",
        params + [max(1, int(limit)), max(0, int(offset))],
    )
    return [dict(row) for row in rows]


def _count_tasks_inclusive(states: list[str] | None = None, group: str = "",
                           q: str = "") -> int:
    clause_params = _inclusive_task_where(states, group, q)
    if clause_params[0] is None:
        return 0
    clause, params = clause_params
    row = db.query_one(
        f"SELECT COUNT(*) AS n FROM tasks t JOIN dramas d ON d.id=t.drama_id {clause}",
        params,
    )
    return int(row["n"] or 0) if row else 0


def _task_state_counts_inclusive(group: str = "") -> dict[str, int]:
    clause_params = _inclusive_task_where(None, group, "")
    if clause_params[0] is None:
        return {"all": 0}
    clause, params = clause_params
    rows = db.query(
        f"SELECT t.state AS state, COUNT(*) AS n FROM tasks t "
        f"JOIN dramas d ON d.id=t.drama_id {clause} GROUP BY t.state",
        params,
    )
    counts = {str(r["state"] or ""): int(r["n"] or 0) for r in rows}
    counts["all"] = sum(counts.values())
    return counts


@router.get("/tasks")
def tasks(state: str = "all", limit: int = 300, group: str = "", offset: int = 0,
          q: str = "", sort: str = "auto", compact: int = 0, include_hidden: int = 1):
    states = None if state == "all" else [s for s in state.split(",") if s]
    limit = max(1, min(int(limit or 50), 1000))
    offset = max(0, int(offset or 0))
    if include_hidden:
        # 默认包含重复/排除条目的任务：正在跑的任务必须看得见、取消得了（I03）。
        items = _list_tasks_inclusive(states, limit, group=group, offset=offset, q=q, sort=sort)
        counts = _task_state_counts_inclusive(group)
        total = _count_tasks_inclusive(states, group=group, q=q)
        summary = downloads.summary(group=group)
        summary["downloading"] = int(counts.get("downloading") or 0)
        summary["queued"] = int(counts.get("queued") or 0)
        summary["done"] = int(counts.get("done") or 0)
        summary["failed"] = int(counts.get("failed") or 0)
        summary["paused_tasks"] = int(counts.get("paused") or 0)
    else:
        items = db.list_tasks(states, limit, group=group, offset=offset, q=q, sort=sort)
        counts = db.task_state_counts(group=group)
        total = db.count_tasks(states, group=group, q=q)
        summary = downloads.summary(group=group)
    fail_summary = db.failure_summary(group) if states and "failed" in states else None
    if compact:
        # 内部切 tab 时只取列表；总数由前端用已有 counts 推算，避免每次全表计数。
        return ok(tasks=items, total=None, counts=None, summary=None, fail_summary=fail_summary,
                  limit=limit, offset=offset, group=group)
    return ok(
        tasks=items,
        total=total,
        counts=counts,
        summary=summary,
        fail_summary=fail_summary,
        limit=limit,
        offset=offset,
        group=group,
    )


@router.post("/tasks/{task_id}/bump")
def bump_task(task_id: int):
    if not downloads.bump(task_id):
        fail("只有排队中的任务可以置顶")
    return ok(message="已置顶，下一集先下它")


@router.post("/tasks/{task_id}/pause")
def pause_task(task_id: int):
    if not downloads.pause_task(task_id):
        fail("任务无法暂停")
    _invalidate_stats()
    return ok(message="任务已暂停，可稍后恢复")


@router.post("/tasks/{task_id}/resume")
def resume_task(task_id: int):
    if not downloads.resume_task(task_id):
        fail("任务无法恢复")
    _invalidate_stats()
    return ok(message="任务已恢复，重新排队")


@router.post("/tasks/{task_id}/cancel")
def cancel_task(task_id: int):
    if not downloads.cancel(task_id):
        fail("任务无法取消")
    _invalidate_stats()
    return ok(message="已请求取消")


@router.post("/downloads/pause")
def pause_downloads():
    downloads.pause()
    return ok(paused=True, message="下载队列已暂停，当前正在下载的分集会继续完成")


@router.post("/downloads/resume")
def resume_downloads():
    downloads.resume()
    return ok(paused=False, message="下载队列已继续")


@router.post("/tasks/retry-failed")
def retry_failed_tasks(group: str = ""):
    result = downloads.retry_failed(group=group)
    _invalidate_stats()
    return ok(**result, message=f"已重新入队 {result['queued']} 个失败任务")


@router.post("/tasks/clear")
def clear_tasks(payload: dict | None = Body(None)):
    payload = payload or {}
    raw_states = payload.get("states") or ["done", "canceled"]
    states = [str(s) for s in raw_states]
    allowed = {"done", "canceled", "failed"}
    active_states = {"queued", "downloading", "paused"}
    # H04：进行中的任务（排队/下载/暂停）绝不能被清理接口删掉。
    blocked = sorted({s for s in states if s in active_states})
    if blocked:
        fail(f"不能清理进行中的任务（{', '.join(blocked)}），请先取消或等它们完成", 400)
    unknown = sorted({s for s in states if s not in allowed})
    if unknown:
        fail(f"无效的清理状态：{', '.join(unknown)}，只能清理 done/canceled/failed", 400)
    valid_states = [s for s in states if s in allowed]
    raw_ids = payload.get("ids") or []
    ids: list[int] = []
    for item in raw_ids:
        try:
            ids.append(int(item))
        except (TypeError, ValueError):
            continue
    group = str(payload.get("group") or "")
    if ids:
        # H04：只传 ids、states 为空或全非法时，删除条件不能只剩 ID 列表。
        if not valid_states:
            fail("按 ID 清理时必须同时指定可清理的状态（done/canceled/failed），不能只传 ID", 400)
        rows = db.query(
            f"SELECT id, state, drama_id FROM tasks WHERE id IN ({','.join('?' for _ in ids)})",
            ids,
        )
        in_group: set[int] | None = None
        if group:
            modules = modules_in_group(group)
            if modules:
                placeholders = ",".join("?" for _ in modules)
                in_group = {
                    int(r["drama_id"]) for r in db.query(
                        "SELECT drama_id FROM drama_modules "
                        f"WHERE module IN ({placeholders})",
                        modules,
                    )
                }
            else:
                in_group = set()
        target_ids: list[int] = []
        active_ids: list[int] = []
        for row in rows:
            task_id = int(row["id"])
            state = str(row["state"] or "")
            if state in active_states:
                active_ids.append(task_id)
                continue
            if in_group is not None and int(row["drama_id"]) not in in_group:
                # 传 ids 时也要遵守 group 分区过滤，不跨分区误删。
                continue
            if state in valid_states:
                target_ids.append(task_id)
        if active_ids:
            fail(f"以下任务正在下载/排队/暂停，不能删除：{', '.join(str(i) for i in sorted(active_ids))}", 400)
        if target_ids:
            db.clear_tasks(valid_states, group="", ids=target_ids)
        _invalidate_stats()
        return ok(message="已清理任务记录", cleared=len(target_ids))
    db.clear_tasks(valid_states, group=group, ids=[])
    _invalidate_stats()
    return ok(message="已清理任务记录", cleared=None)


@router.get("/history")
def history(group: str = "", limit: int = 40, offset: int = 0, q: str = ""):
    limit = max(1, min(int(limit or 40), 500))
    offset = max(0, int(offset or 0))
    return ok(
        items=db.recent_activity(limit, group=group, offset=offset, q=q),
        total=db.recent_activity_count(group=group, q=q),
        limit=limit,
        offset=offset,
        group=group,
    )


# ----------------------------------------------------------------------- scan
@router.get("/scans")
def scan_history(limit: int = 60, group: str = ""):
    return ok(items=db.list_scan_runs(limit, group=group), group=group)


@router.post("/scans/{run_id}/resume")
def resume_scan(run_id: int):
    started, message = scan.resume(run_id)
    if not started:
        fail(message, 409)
    return ok(message=message, scan=scan.status())


@router.get("/scan")
def scan_status():
    return ok(scan=scan.status())


@router.post("/scan")
def start_scan(payload: dict | None = Body(None)):
    payload = payload or {}
    modules = payload.get("modules") or [payload.get("module") or "all"]
    if isinstance(modules, str):
        modules = [modules]
    group = str(payload.get("group") or "")
    if "all" in modules:
        modules = modules_in_group(group) if group else list(MODULES.keys())
    pages = payload.get("pages")
    details = bool(payload.get("details", True))
    refresh = bool(payload.get("refresh", False))
    tab = str(payload.get("tab") or "")
    started, message = scan.start(
        modules,
        details=details,
        max_pages=int(pages) if pages else None,
        refresh=refresh,
        tab=tab,
    )
    if not started:
        fail(message, 409)
    return ok(scan=scan.status(), message=message)


@router.post("/scan/cancel")
def cancel_scan():
    scan.cancel()
    return ok(message="正在停止扫描")


# ------------------------------------------------------------------ schedules
def _schedule_payload(payload: dict) -> dict:
    name = str(payload.get("name") or "全量扫库").strip()[:60]
    time_text = str(payload.get("time") or "03:00").strip()
    try:
        hour, minute = [int(x) for x in time_text.split(":", 1)]
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError
    except (ValueError, TypeError):
        fail("时间格式应为 HH:MM")
    weekdays = []
    for value in payload.get("weekdays", [0, 1, 2, 3, 4, 5, 6]):
        try:
            day = int(value)
        except (TypeError, ValueError):
            continue
        if 0 <= day <= 6:
            weekdays.append(day)
    if not weekdays:
        fail("至少选择一天")
    group = str(payload.get("group") or "")
    default_modules = modules_in_group(group) if group else [m for m in MODULES if m != "xr"]
    modules = [m for m in (payload.get("modules") or default_modules) if m in MODULES]
    if group:
        allowed = set(default_modules)
        modules = [m for m in modules if m in allowed]
    if not modules:
        fail("至少选择一个模块")
    if "xr" in modules and len(modules) > 1:
        fail("写真采集需要单独建定时任务，不能和短剧/欧美模块混排")
    photo_exclude = None
    if modules == ["xr"] and "photo_exclude" in payload:
        raw = payload.get("photo_exclude") or []
        if isinstance(raw, str):
            raw = raw.replace("\n", ",").replace("，", ",").split(",")
        if isinstance(raw, (list, tuple, set)):
            photo_exclude = sorted({
                str(item).strip() for item in raw if str(item).strip()
            })[:500]
    return {
        "name": name,
        "time": f"{hour:02d}:{minute:02d}",
        "weekdays": sorted(set(weekdays)),
        "modules": modules,
        "photo_exclude": photo_exclude,
        "details": bool(payload.get("details", True)),
        "enabled": bool(payload.get("enabled", True)),
    }


@router.get("/schedules")
def list_schedules(group: str = ""):
    return ok(
        items=db.list_schedules(group=group),
        active_schedule_id=scheduler.active_schedule_id,
        scan=scan.status(),
        marks=db.scan_marks(),
        group=group,
    )


@router.post("/schedules")
def create_schedule(payload: dict = Body(...)):
    data = _schedule_payload(payload)
    target = next_run_at(data["time"], data["weekdays"])
    schedule_id = db.create_schedule(
        data["name"], data["time"], data["weekdays"], data["modules"],
        data["details"], data["enabled"], format_datetime(target),
        photo_exclude=data["photo_exclude"] or [],
    )
    scheduler.refresh(schedule_id)
    return ok(schedule=db.get_schedule(schedule_id), message="定时任务已创建")


@router.put("/schedules/{schedule_id}")
def update_schedule(schedule_id: int, payload: dict = Body(...)):
    if not db.get_schedule(schedule_id):
        fail("定时任务不存在", 404)
    data = _schedule_payload(payload)
    target = next_run_at(data["time"], data["weekdays"])
    db.update_schedule(
        schedule_id,
        name=data["name"],
        time=data["time"],
        weekdays=data["weekdays"],
        modules=data["modules"],
        details=data["details"],
        enabled=data["enabled"],
        next_run_at=format_datetime(target),
        **({"photo_exclude": data["photo_exclude"]} if data["photo_exclude"] is not None else {}),
    )
    return ok(schedule=db.get_schedule(schedule_id), message="定时任务已更新")


@router.delete("/schedules/{schedule_id}")
def delete_schedule(schedule_id: int):
    db.delete_schedule(schedule_id)
    return ok(message="定时任务已删除")


@router.post("/scan-marks/full")
def mark_full_scan(payload: dict = Body(default={})):
    """把指定模块标记成「已经全量翻完」，下一次定时任务就只扫最新页。"""
    modules = payload.get("modules") or list(MODULES.keys())
    marked = []
    for module in modules:
        if module in MODULES:
            db.mark_scan(str(module), 0, "manual", full=True)
            marked.append(module)
    return ok(marked=marked, marks=db.scan_marks())


@router.post("/schedules/{schedule_id}/run")
def run_schedule(schedule_id: int):
    started, message = scheduler.run_now(schedule_id)
    if not started:
        fail(message, 409)
    return ok(message=message, scan=scan.status())


# --------------------------------------------------------------- cover backfill
@router.get("/covers")
def cover_status():
    return ok(covers=covers.status())


# --------------------------------------------------------------------- photos
def _photo_item(item: dict, cover_names: set[str] | None = None) -> dict:
    """写真条目补上可访问的封面 / PDF 地址。

    ``cover_names`` 是封面目录的文件名集合：列表页传进来，一页 36 张只列一次目录。
    """
    data = dict(item)
    data["tags"] = item.get("tags") or []
    cover_path = Path(str(item.get("cover_path") or ""))
    if cover_names is not None:
        has_cover = cover_path.name in cover_names
    else:
        has_cover = cover_path.is_file()
    data["cover"] = f"/covers/photos/{item['id']}.jpg" if has_cover else str(item.get("cover_url") or "")
    pdf_path = Path(str(item.get("pdf_path") or ""))
    data["pdf_url"] = f"/api/photos/{item['id']}/pdf" if pdf_path.is_file() else ""
    data["pdf_ready"] = bool(data["pdf_url"])
    return data


def _photo_tree(items: list[dict]) -> list[dict]:
    roots = [dict(item) for item in items if not item.get("parent_key")]
    by_parent: dict[str, list[dict]] = {}
    for item in items:
        parent = str(item.get("parent_key") or "")
        if parent:
            by_parent.setdefault(parent, []).append(dict(item))
    for root in roots:
        root["children"] = by_parent.get(str(root.get("key")), [])
    return roots


@router.get("/photos/categories")
def photo_categories(include_hidden: int = Query(0), source: str = Query("")):
    try:
        photos.ensure_nav()
    except Exception:
        pass
    hidden = set() if include_hidden else photos.hidden_categories()
    items = [
        item for item in photos.store.categories(source=source)
        if str(item.get("key")) not in hidden
    ]
    source_items = photos.sources()
    sites = {str(item["key"]): item for item in source_items}
    site = str((sites.get(source) or {}).get("base") or (source_items[0].get("base") if source_items else ""))
    return ok(
        items=items,
        tree=_photo_tree(items),
        tags=photos.store.tags(ttl=60, source=source, exclude_categories=hidden),
        stats=photos.photo_stats(ttl=10, source=source),
        sources=photos.source_summary(),
        hidden=sorted(hidden),
        source=source,
        site=site,
    )


@router.get("/photos/status")
def photo_status(source: str = Query("")):
    status = photos.status()
    hidden = photos.hidden_categories()
    stats = status.get("stats") if not source else photos.photo_stats(ttl=10, source=source)
    stats = stats or photos.photo_stats(ttl=10, source=source)
    return ok(
        jobs=status,
        stats=stats,
        tags=photos.store.tags(ttl=60, source=source, exclude_categories=hidden),
        sources=status.get("sources") or photos.source_summary(),
        categories=int(stats.get("categories") or 0),
        hidden=sorted(hidden),
        root=str(photos.root),
    )


@router.post("/photos/nav/refresh")
def photo_nav_refresh(payload: dict | None = Body(None)):
    source = str((payload or {}).get("source") or "")
    try:
        items = photos.refresh_nav(source=source)
    except Exception as exc:
        fail(f"刷新写真分类失败：{exc}", 502)
    return ok(items=items, tree=_photo_tree(items), sources=photos.source_summary(),
              message=f"已更新 {len(items)} 个分类")


@router.post("/photos/scan")
def photo_scan(payload: dict = Body(default={})):
    categories = [str(c) for c in (payload.get("categories") or []) if str(c).strip()]
    started, message = photos.start_scan(
        categories=categories,
        pages=int(payload.get("pages") or 0),
        details=bool(payload.get("details", False)),
        auto_collect=bool(payload.get("auto_collect", False)),
        incremental=bool(payload.get("incremental", False)),
    )
    if not started:
        fail(message, 409)
    return ok(message=message, jobs=photos.status())


@router.post("/photos/scan/stop")
def photo_scan_stop():
    photos.stop_scan()
    return ok(message="已请求停止写真扫描")


@router.post("/photos/tags/sync")
def photo_tags_sync(payload: dict = Body(default={})):
    started, message = photos.start_sync_tags(
        filters=payload.get("filters") or {},
        limit=int(payload.get("limit") or 0),
    )
    if not started:
        fail(message, 409)
    return ok(message=message, jobs=photos.status())


@router.get("/photos/tags")
def photo_tags(source: str = Query("")):
    return ok(items=photos.store.tags(ttl=10, source=source, exclude_categories=photos.hidden_categories()))


@router.post("/photos/collect")
def photo_collect(payload: dict = Body(default={})):
    ids = payload.get("ids") or []
    if not ids:
        # 显式传 0 表示“当前筛选全部”，不能再被 or 吞成默认 30。
        raw_limit = payload.get("limit")
        if raw_limit is None:
            limit = settings.get_int("photo_batch_limit", 30, group="photo") or 30
        else:
            limit = max(0, int(raw_limit or 0))
        started, message = photos.start_collect(
            filters=payload.get("filters") or {"state": "pending"}, limit=limit,
        )
    else:
        started, message = photos.start_collect(ids=ids, force=bool(payload.get("force")))
    if not started:
        fail(message, 409)
    return ok(message=message, jobs=photos.status())


@router.post("/photos/collect/stop")
def photo_collect_stop():
    photos.stop_collect()
    return ok(message="已停止写真队列，当前这一本会完成")


@router.get("/photos")
def photo_list(
    category: str = Query(""),
    tag: str = Query(""),
    q: str = Query(""),
    state: str = Query("all"),
    favorite: int = Query(0),
    sort: str = Query("updated"),
    page: int = Query(1),
    per_page: int = Query(36),
    source: str = Query(""),
):
    data = photos.store.list_sets(
        category=category, tag=tag, q=q, state=state,
        favorite=bool(favorite), sort=sort, page=page, per_page=per_page,
        exclude_categories=list(photos.hidden_categories()), source=source,
    )
    cover_names = cover_file_names(COVERS_DIR / "photos")
    data["items"] = [_photo_item(item, cover_names) for item in data["items"]]
    data["stats"] = photos.photo_stats(ttl=10, source=source)
    data["sources"] = photos.source_summary()
    return ok(**data)


_photo_title_job: dict = {"state": "idle"}
_photo_title_lock = threading.Lock()
_PHOTO_JOB_FIELDS = (
    "state", "started_at", "finished_at", "total", "scanned", "suspect", "repaired",
    "renamed", "fetch_used", "fetch_skipped", "needs_fetch", "unresolved", "errors",
    "message", "samples", "updated_at", "elapsed",
)


def _photo_job_update(**fields) -> None:
    with _photo_title_lock:
        _photo_title_job.update(fields)


def _photo_job_snapshot() -> dict:
    with _photo_title_lock:
        return {key: _photo_title_job.get(key) for key in _PHOTO_JOB_FIELDS}


def _photo_title_repair(*, apply: bool, limit: int = 0, ids: set[int] | None = None,
                        include_tags: bool = False,
                        include_categories: bool = False,
                        fetch: bool = False,
                        fetch_limit: int = 100,
                        check_files: bool = True,
                        progress=None) -> dict:
    """写真标题乱码修复。单独开一条连接：写库时机和主连接无关，避免长事务互锁。"""
    from .repair_photo_titles import run as run_repair

    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        return run_repair(
            conn, apply=apply, limit=limit, ids=ids,
            include_tags=include_tags, include_categories=include_categories,
            fetch=fetch, fetch_limit=fetch_limit,
            check_files=check_files, progress=progress,
        )
    finally:
        conn.close()


def _photo_title_repair_worker(params: dict) -> None:
    def on_progress(stats: dict) -> None:
        started = _photo_title_job.get("_started_ts")
        _photo_job_update(
            scanned=stats.get("scanned"), total=stats.get("total"),
            repaired=stats.get("repaired"), renamed=stats.get("renamed"),
            suspect=stats.get("suspect"), fetch_used=stats.get("fetch_used"),
            updated_at=time.time(),
            elapsed=round(time.time() - started, 1) if started else None,
        )

    try:
        logger.info("写真标题乱码修复开始：%s", params)
        stats = _photo_title_repair(apply=True, check_files=True,
                                    progress=on_progress, **params)
    except Exception as exc:  # noqa: BLE001 - 后台线程必须把异常落到日志和状态里
        logger.exception("写真标题乱码修复失败")
        _photo_job_update(state="error", finished_at=now_str(), updated_at=time.time(),
                          message=f"修复失败：{type(exc).__name__}: {exc}")
        return

    parts = []
    if stats["repaired"]:
        parts.append(f"修复 {stats['repaired']} 条")
    if stats["renamed"]:
        parts.append(f"改名 {stats['renamed']} 个")
    if stats["fetch_used"]:
        parts.append(f"回源 {stats['fetch_used']} 条")
    if stats["errors"]:
        parts.append(f"{stats['errors']} 条写库失败")
    if stats["fetch_skipped"]:
        parts.append(f"还有 {stats['fetch_skipped']} 条待回源，可再点一次")
    message = "，".join(parts) or "没有可修复的乱码"
    logger.info("写真标题乱码修复完成：%s | %s", message,
                {k: stats[k] for k in ("scanned", "suspect", "repaired", "renamed",
                                       "fetch_used", "fetch_skipped", "errors")})
    _photo_job_update(
        state="done", finished_at=now_str(), message=message,
        total=stats.get("total"), scanned=stats.get("scanned"),
        suspect=stats.get("suspect"), repaired=stats.get("repaired"),
        renamed=stats.get("renamed"), fetch_used=stats.get("fetch_used"),
        fetch_skipped=stats.get("fetch_skipped"),
        needs_fetch=stats.get("needs_fetch"), unresolved=stats.get("unresolved"),
        errors=stats.get("errors"), samples=stats.get("samples")[:6],
        updated_at=time.time(),
        elapsed=round(time.time() - _photo_title_job.get("_started_ts", time.time()), 1),
    )


@router.get("/photos/title-repair")
def photo_title_repair_preview(limit: int = Query(0)):
    """预览乱码标题（只读、不碰文件系统）。

    必须注册在 /photos/{set_id} 之前，否则会被当成 set_id。
    """
    return ok(**_photo_title_repair(apply=False, limit=limit, check_files=False))


@router.get("/photos/title-repair/status")
def photo_title_repair_status():
    return ok(**_photo_job_snapshot())


@router.post("/photos/title-repair")
def photo_title_repair_apply(payload: dict | None = Body(None)):
    payload = payload or {}
    with _photo_title_lock:
        if _photo_title_job.get("state") == "running":
            fail("正在修复中，等这一轮结束再点", 409)
        _photo_title_job.clear()
        _photo_title_job.update(
            state="running", started_at=now_str(), finished_at=None,
            scanned=0, total=0, repaired=0, renamed=0,
            fetch_used=0, fetch_skipped=0, errors=0, message="",
            _started_ts=time.time(), updated_at=time.time(), elapsed=0,
        )
    params = {
        "limit": int(payload.get("limit") or 0),
        "ids": {int(i) for i in (payload.get("ids") or [])},
        "include_tags": bool(payload.get("tags")),
        "include_categories": bool(payload.get("categories")),
        "fetch": bool(payload.get("fetch")),
        "fetch_limit": int(payload.get("fetch_limit") or 100),
    }
    threading.Thread(target=_photo_title_repair_worker, args=(params,),
                     name="photo-title-repair", daemon=True).start()
    snapshot = _photo_job_snapshot()
    snapshot["message"] = "已开始修复，进度会自动刷新"
    return ok(**snapshot)


_photo_pdf_job: dict = {"state": "idle"}
_photo_pdf_lock = threading.Lock()
_PDF_JOB_FIELDS = (
    "state", "started_at", "finished_at", "phase", "total", "scanned", "bad_files",
    "bad_pages", "dim_files", "dim_pages", "repaired", "rotated_files", "rotated_pages",
    "errors", "message", "samples", "updated_at", "elapsed",
)


def _photo_pdf_update(**fields) -> None:
    with _photo_pdf_lock:
        _photo_pdf_job.update(fields)


def _photo_pdf_snapshot() -> dict:
    with _photo_pdf_lock:
        return {key: _photo_pdf_job.get(key) for key in _PDF_JOB_FIELDS}


def _photo_pdf_repair_worker(params: dict) -> None:
    from .repair_photo_pdf import run as run_pdf_repair

    def on_progress(stats: dict) -> None:
        started = _photo_pdf_job.get("_started_ts")
        _photo_pdf_update(
            phase=stats.get("phase"), scanned=stats.get("scanned"), total=stats.get("total"),
            bad_files=stats.get("bad_files"), bad_pages=stats.get("bad_pages"),
            dim_files=stats.get("dim_files"), dim_pages=stats.get("dim_pages"),
            repaired=stats.get("repaired"), rotated_files=stats.get("rotated_files"),
            rotated_pages=stats.get("rotated_pages"), errors=stats.get("errors"),
            updated_at=time.time(),
            elapsed=round(time.time() - started, 1) if started else None,
        )

    try:
        logger.info("写真 PDF 叠图修复开始：%s", params)
        stats = run_pdf_repair(root=str(photos.root), apply=True,
                               limit=int(params.get("limit") or 0),
                               workers=int(params.get("workers") or 4),
                               progress=on_progress)
    except Exception as exc:  # noqa: BLE001 - 后台线程必须把异常落到日志和状态里
        logger.exception("写真 PDF 叠图修复失败")
        _photo_pdf_update(state="error", finished_at=now_str(), updated_at=time.time(),
                          message=f"修复失败：{type(exc).__name__}: {exc}")
        return
    logger.info("写真 PDF 叠图修复完成：%s", stats.get("message"))
    _photo_pdf_update(
        state="done", finished_at=now_str(), message=stats.get("message") or "扫描完成",
        total=stats.get("total"), scanned=stats.get("scanned"),
        bad_files=stats.get("bad_files"), bad_pages=stats.get("bad_pages"),
        dim_files=stats.get("dim_files"), dim_pages=stats.get("dim_pages"),
        repaired=stats.get("repaired"), rotated_files=stats.get("rotated_files"),
        rotated_pages=stats.get("rotated_pages"), errors=stats.get("errors"),
        samples=stats.get("samples", [])[:6], updated_at=time.time(),
        elapsed=round(time.time() - _photo_pdf_job.get("_started_ts", time.time()), 1),
    )


@router.get("/photos/pdf-repair/status")
def photo_pdf_repair_status():
    return ok(**_photo_pdf_snapshot())


@router.post("/photos/pdf-repair")
def photo_pdf_repair_apply(payload: dict | None = Body(None)):
    payload = payload or {}
    with _photo_pdf_lock:
        if _photo_pdf_job.get("state") == "running":
            fail("正在扫描修复中，等这一轮结束再点", 409)
        _photo_pdf_job.clear()
        _photo_pdf_job.update(
            state="running", phase="scan", started_at=now_str(), finished_at=None,
            total=0, scanned=0, bad_files=0, bad_pages=0, dim_files=0, dim_pages=0,
            repaired=0, rotated_files=0, rotated_pages=0, errors=0, message="准备扫描…",
            samples=[], _started_ts=time.time(), updated_at=time.time(), elapsed=0,
        )
    params = {"limit": int(payload.get("limit") or 0), "workers": int(payload.get("workers") or 4)}
    threading.Thread(target=_photo_pdf_repair_worker, args=(params,),
                     name="photo-pdf-repair", daemon=True).start()
    snapshot = _photo_pdf_snapshot()
    snapshot["message"] = "已开始扫描，进度会自动刷新"
    return ok(**snapshot)


# --------------------------------------------------------------- PDF → CBZ
_cbz_job: dict = {"state": "idle"}
_cbz_lock = threading.Lock()
_CBZ_FIELDS = (
    "state", "started_at", "finished_at", "total", "scanned", "converted", "skipped",
    "failed", "pages", "bytes", "message", "errors", "updated_at", "elapsed",
)


def _cbz_update(**fields) -> None:
    with _cbz_lock:
        _cbz_job.update(fields)


def _cbz_snapshot() -> dict:
    with _cbz_lock:
        return {key: _cbz_job.get(key) for key in _CBZ_FIELDS}


def _cbz_worker(params: dict) -> None:
    from .convert_photo_cbz import run as run_cbz

    def on_progress(stats: dict) -> None:
        started = _cbz_job.get("_started_ts")
        _cbz_update(
            scanned=stats.get("scanned"), total=stats.get("total"),
            converted=stats.get("converted"), skipped=stats.get("skipped"),
            failed=stats.get("failed"), pages=stats.get("pages"), bytes=stats.get("bytes"),
            errors=stats.get("errors") or [], updated_at=time.time(),
            elapsed=round(time.time() - started, 1) if started else None,
        )

    try:
        logger.info("写真 PDF→CBZ 开始：%s", params)
        stats = run_cbz(root=str(photos.root), apply=True,
                        limit=int(params.get("limit") or 0),
                        workers=int(params.get("workers") or 4),
                        progress=on_progress)
        relinked = photos.store.relink_cbz_paths()
        logger.info("写真 PDF→CBZ 完成：%s · 回写记录 %d 条", stats.get("message"), relinked)
    except Exception as exc:  # noqa: BLE001 - 后台线程必须把异常落到状态里
        logger.exception("写真 PDF→CBZ 失败")
        _cbz_update(state="error", finished_at=now_str(), updated_at=time.time(),
                    message=f"转换失败：{type(exc).__name__}: {exc}")
        return
    message = stats.get("message") or "转换完成"
    if relinked:
        message += f"；已更新 {relinked} 条记录指向 CBZ"
    _cbz_update(
        state="done", finished_at=now_str(), message=message,
        total=stats.get("total"), scanned=stats.get("scanned"),
        converted=stats.get("converted"), skipped=stats.get("skipped"),
        failed=stats.get("failed"), pages=stats.get("pages"), bytes=stats.get("bytes"),
        errors=stats.get("errors") or [], updated_at=time.time(),
        elapsed=round(time.time() - _cbz_job.get("_started_ts", time.time()), 1),
    )


@router.get("/photos/cbz/status")
def photo_cbz_status():
    return ok(**_cbz_snapshot())


@router.post("/photos/cbz/convert")
def photo_cbz_convert(payload: dict | None = Body(None)):
    payload = payload or {}
    with _cbz_lock:
        if _cbz_job.get("state") == "running":
            fail("正在转换中，等这一轮结束再点", 409)
        _cbz_job.clear()
        _cbz_job.update(
            state="running", started_at=now_str(), finished_at=None,
            total=0, scanned=0, converted=0, skipped=0, failed=0, pages=0, bytes=0,
            message="准备转换…", errors=[], _started_ts=time.time(),
            updated_at=time.time(), elapsed=0,
        )
    params = {"limit": int(payload.get("limit") or 0), "workers": int(payload.get("workers") or 4)}
    threading.Thread(target=_cbz_worker, args=(params,), name="pdf-to-cbz", daemon=True).start()
    snapshot = _cbz_snapshot()
    snapshot["message"] = "已开始转换，进度会自动刷新"
    return ok(**snapshot)


@router.post("/photos/{set_id}/favorite")
def photo_favorite(set_id: int, payload: dict = Body(default={})):
    row = photos.store.get_set(set_id)
    if not row:
        fail("写真套图不存在", 404)
    value = payload.get("favorite")
    favorite = (1 if not row.get("favorite") else 0) if value is None else (1 if value else 0)
    photos.store.update_set(set_id, favorite=favorite)
    return ok(favorite=bool(favorite), message="已收藏" if favorite else "已取消收藏")


@router.post("/photos/{set_id}/collect")
def photo_collect_one(set_id: int, payload: dict = Body(default={})):
    if not photos.store.get_set(set_id):
        fail("写真套图不存在", 404)
    started, message = photos.start_collect(ids=[set_id], force=bool(payload.get("force")))
    if not started:
        fail(message, 409)
    return ok(message=message, jobs=photos.status())


@router.get("/photos/{set_id}")
def photo_detail(set_id: int):
    row = photos.store.get_set(set_id)
    if not row:
        fail("写真套图不存在", 404)
    data = _photo_item(row)
    data["images"] = [
        {
            "idx": int(image.get("idx") or 0),
            "url": image.get("url") or "",
            "bytes": int(image.get("bytes") or 0),
            "content_type": image.get("content_type") or "",
        }
        for image in (row.get("images") or [])
    ]
    return ok(item=data)


@router.get("/photos/{set_id}/pdf")
def photo_pdf(set_id: int):
    row = photos.store.get_set(set_id)
    if not row:
        fail("写真套图不存在", 404)
    path = Path(str(row.get("pdf_path") or ""))
    if not path.is_file():
        fail("这本写真还没有生成文件", 404)
    title = row.get('title') or path.stem
    if path.suffix.lower() == ".cbz":
        return FileResponse(path, media_type="application/vnd.comicbook+zip",
                            filename=f"{title}.cbz")
    return FileResponse(path, media_type="application/pdf", filename=f"{title}.pdf")


# --------------------------------------------------------------- nfo rebuild
_nfo_rebuild = {
    "state": "idle",
    "total": 0,
    "done": 0,
    "message": "",
    "errors": [],
    "started_at": "",
    "finished_at": "",
}
_nfo_rebuild_lock = threading.Lock()


def _run_nfo_rebuild(ids: list[int]) -> None:
    global _nfo_rebuild
    rebuilt = 0
    errors: list[str] = []
    try:
        for index, drama_id in enumerate(ids, start=1):
            detail = db.get_drama_detail(drama_id)
            if not detail:
                continue
            try:
                episodes = detail.get("episodes") or []
                if not any(ep.get("state") == "done" for ep in episodes):
                    continue
                # 先把目录/视频按当前命名（演员目录、译名）改名到位，再生成刮削文件
                for item in nfo.relayout_title(settings, detail, episodes):
                    db.set_episode_state(
                        drama_id, int(item["ep"]), "done", str(item["path"]),
                        int(item["size"] or 0),
                    )
                    episode = next(
                        (ep for ep in episodes if int(ep.get("ep") or 0) == int(item["ep"])),
                        None,
                    )
                    if episode:
                        episode["file_path"] = item["path"]
                folder = nfo.show_folder(settings, detail)
                folder.mkdir(parents=True, exist_ok=True)
                # 清理旧产物：poster / fanart 全部重生成；电影模式删掉
                # 旧的 movie.nfo（新命名与视频同名）
                for name in ("poster.jpg", "fanart.jpg"):
                    (folder / name).unlink(missing_ok=True)
                if nfo.is_movie(detail):
                    (folder / "movie.nfo").unlink(missing_ok=True)
                nfo.write_art(settings, detail, force=True)
                nfo.write_show_nfo(settings, detail, episodes)
                for episode in episodes:
                    if episode.get("state") == "done":
                        nfo.write_episode_nfo(settings, detail, episode)
                rebuilt += 1
            except Exception as exc:
                errors.append(f"#{drama_id}: {exc}")
            with _nfo_rebuild_lock:
                _nfo_rebuild.update(
                    done=index,
                    message=f"重建刮削文件 {index}/{len(ids)}",
                )
        with _nfo_rebuild_lock:
            _nfo_rebuild.update(
                state="done",
                message=f"完成：重建 {rebuilt} 部"
                + (f"，失败 {len(errors)} 部" if errors else ""),
                errors=errors[-20:],
                finished_at=now_str(),
            )
    except Exception as exc:
        with _nfo_rebuild_lock:
            _nfo_rebuild.update(
                state="error", message=f"重建异常: {exc}", finished_at=now_str()
            )


@router.get("/nfo/rebuild")
def nfo_rebuild_status():
    with _nfo_rebuild_lock:
        return ok(rebuild=dict(_nfo_rebuild))


@router.post("/nfo/rebuild")
def nfo_rebuild_start(payload: dict | None = Body(None)):
    global _nfo_rebuild
    payload = payload or {}
    group = str(payload.get("group") or "")
    ids = [int(i) for i in (payload.get("ids") or [])]
    with _nfo_rebuild_lock:
        if _nfo_rebuild.get("state") == "running":
            fail("重建任务正在进行中", 409)
        if not ids:
            rows = db.query(
                "SELECT DISTINCT d.id FROM dramas d JOIN episodes e ON e.drama_id=d.id "
                "WHERE e.state='done' AND d.is_duplicate=0"
            )
            ids = [int(r["id"]) for r in rows]
            if group:
                allowed = set(modules_in_group(group))
                ids = [
                    i for i in ids
                    if str((db.get_drama(i) or {"module": ""})["module"] or "") in allowed
                ]
        if not ids:
            return ok(rebuild=dict(_nfo_rebuild), message="没有已下载的剧集需要重建")
        _nfo_rebuild = {
            "state": "running",
            "total": len(ids),
            "done": 0,
            "message": f"准备重建 {len(ids)} 部",
            "errors": [],
            "started_at": now_str(),
            "finished_at": "",
        }
        threading.Thread(
            target=_run_nfo_rebuild, args=(ids,), name="nfo-rebuild", daemon=True
        ).start()
    return ok(rebuild=dict(_nfo_rebuild), message=f"开始重建 {len(ids)} 部的 NFO 与海报")


# ------------------------------------------------------------ art refresh
_art_refresh = {
    "state": "idle",
    "total": 0,
    "done": 0,
    "images": 0,
    "message": "",
    "errors": [],
    "started_at": "",
    "finished_at": "",
}
_art_refresh_lock = threading.Lock()


def _run_art_refresh(ids: list[int]) -> None:
    global _art_refresh
    updated = 0
    images = 0
    errors: list[str] = []
    try:
        for index, drama_id in enumerate(ids, start=1):
            detail = db.get_drama_detail(drama_id)
            try:
                if not detail:
                    continue
                episodes = detail.get("episodes") or []
                if not any(ep.get("state") == "done" for ep in episodes):
                    continue
                written = nfo.refresh_fanart_thumb(settings, detail, episodes)
                if written:
                    updated += 1
                    images += written
            except Exception as exc:
                errors.append(f"#{drama_id}: {exc}")
            with _art_refresh_lock:
                _art_refresh.update(
                    done=index,
                    images=images,
                    message=f"刷新 fanart/thumb {index}/{len(ids)}",
                )
        with _art_refresh_lock:
            _art_refresh.update(
                state="done",
                images=images,
                message=f"完成：{updated} 部、{images} 张图"
                + (f"，失败 {len(errors)} 部" if errors else ""),
                errors=errors[-20:],
                finished_at=now_str(),
            )
    except Exception as exc:
        with _art_refresh_lock:
            _art_refresh.update(
                state="error", message=f"刷新异常: {exc}", finished_at=now_str()
            )


@router.get("/art/refresh")
def art_refresh_status():
    with _art_refresh_lock:
        return ok(art=dict(_art_refresh))


@router.post("/art/refresh")
def art_refresh_start(payload: dict | None = Body(None)):
    global _art_refresh
    payload = payload or {}
    group = str(payload.get("group") or "")
    ids = [int(i) for i in (payload.get("ids") or [])]
    with _art_refresh_lock:
        if _art_refresh.get("state") == "running":
            fail("刷新任务正在进行中", 409)
        if not ids:
            rows = db.query(
                "SELECT DISTINCT d.id FROM dramas d JOIN episodes e ON e.drama_id=d.id "
                "WHERE e.state='done' AND d.is_duplicate=0"
            )
            ids = [int(r["id"]) for r in rows]
            if group:
                allowed = set(modules_in_group(group))
                ids = [
                    i for i in ids
                    if str((db.get_drama(i) or {"module": ""})["module"] or "") in allowed
                ]
        if not ids:
            return ok(art=dict(_art_refresh), message="没有已下载的条目需要刷新")
        _art_refresh = {
            "state": "running",
            "total": len(ids),
            "done": 0,
            "images": 0,
            "message": f"准备刷新 {len(ids)} 部",
            "errors": [],
            "started_at": now_str(),
            "finished_at": "",
        }
        threading.Thread(
            target=_run_art_refresh, args=(ids,), name="art-refresh", daemon=True
        ).start()
    return ok(art=dict(_art_refresh), message=f"开始刷新 {len(ids)} 部的 fanart 与缩略图")


# ------------------------------------------------------- local title sync
# 把「数据库里已经是中文标题、但本地还是旧名」的条目一键改名同步：改过译名（DB 已中文）
# 但当时没开「译名同步本地文件」，或用更早版本翻译过，本地目录/文件名仍是英文。
# 只处理检测到不一致的条目，不动其它已下载内容。
_local_sync = {
    "state": "idle",
    "total": 0,
    "done": 0,
    "renamed": 0,
    "message": "",
    "errors": [],
    "started_at": "",
    "finished_at": "",
}
_local_sync_lock = threading.Lock()


def _local_sync_candidates(group: str = "") -> list[dict]:
    """本地还是旧名（未同步译名）的条目。

    以前是「先查一遍候选剧，再对每一部 get_drama_detail()」，几千部剧就是几千次
    查询，而且每次 detail 都带上全部分集。改成两条批量查询：剧一行一条，
    分集一次取回按剧分组，剩下的只是纯字符串比较，不碰文件系统。
    """
    allowed = set(modules_in_group(group)) if group else None
    rows = db.query(
        "SELECT d.* FROM dramas d WHERE d.is_duplicate=0 AND EXISTS ("
        "  SELECT 1 FROM episodes e WHERE e.drama_id=d.id AND e.state='done'"
        "  AND e.file_path<>'')"
    )
    episodes: dict[int, list[dict]] = {}
    for row in db.query(
        "SELECT drama_id, ep, file_path, state FROM episodes "
        "WHERE state='done' AND file_path<>''"
    ):
        episodes.setdefault(int(row["drama_id"]), []).append({
            "ep": int(row["ep"] or 0),
            "file_path": str(row["file_path"] or ""),
            "state": "done",
        })
    found: list[dict] = []
    for row in rows:
        drama = dict(row)
        if allowed and str(drama.get("module") or "") not in allowed:
            continue
        state = nfo.local_name_state(settings, drama, episodes.get(int(drama["id"])) or [])
        if state:
            state["module"] = drama.get("module")
            found.append(state)
    return found


def _run_local_sync(ids: list[int]) -> None:
    global _local_sync
    renamed = 0
    errors: list[str] = []
    try:
        for index, drama_id in enumerate(ids, start=1):
            detail = db.get_drama_detail(drama_id)
            try:
                if not detail:
                    continue
                episodes = detail.get("episodes") or []
                updates = nfo.sync_local(settings, detail, episodes)
                for item in updates:
                    db.set_episode_state(
                        drama_id, int(item["ep"]), "done", str(item["path"]),
                        int(item["size"] or 0),
                    )
                    episode = next(
                        (ep for ep in episodes if int(ep.get("ep") or 0) == int(item["ep"])),
                        None,
                    )
                    if episode:
                        episode["file_path"] = item["path"]
                if updates:
                    renamed += 1
            except Exception as exc:
                errors.append(f"#{drama_id}: {exc}")
            with _local_sync_lock:
                _local_sync.update(
                    done=index, renamed=renamed,
                    message=f"同步本地译名 {index}/{len(ids)}",
                )
        with _local_sync_lock:
            _local_sync.update(
                state="done",
                renamed=renamed,
                message=f"完成：同步 {renamed} 部"
                + (f"，失败 {len(errors)} 部" if errors else ""),
                errors=errors[-20:],
                finished_at=now_str(),
            )
    except Exception as exc:
        with _local_sync_lock:
            _local_sync.update(
                state="error", message=f"同步异常: {exc}", finished_at=now_str()
            )


@router.get("/local/sync")
def local_sync_status():
    with _local_sync_lock:
        return ok(local=dict(_local_sync))


@router.get("/local/sync/pending")
def local_sync_pending(group: str = Query("")):
    """列出本地还是旧名（未同步译名）的条目，用于按钮上的数量与列表。"""
    items = _local_sync_candidates(group)
    return ok(
        count=len(items),
        items=[item for item in items[:200]],
    )


@router.post("/local/sync")
def local_sync_start(payload: dict | None = Body(None)):
    global _local_sync
    payload = payload or {}
    group = str(payload.get("group") or "")
    ids = [int(i) for i in (payload.get("ids") or [])]
    with _local_sync_lock:
        if _local_sync.get("state") == "running":
            fail("本地同步任务正在进行中", 409)
        if not ids:
            ids = [int(item["id"]) for item in _local_sync_candidates(group)]
        if not ids:
            return ok(local=dict(_local_sync), message="没有需要同步改名的条目")
        _local_sync = {
            "state": "running",
            "total": len(ids),
            "done": 0,
            "renamed": 0,
            "message": f"准备同步 {len(ids)} 部",
            "errors": [],
            "started_at": now_str(),
            "finished_at": "",
        }
        threading.Thread(
            target=_run_local_sync, args=(ids,), name="local-sync", daemon=True
        ).start()
    return ok(local=dict(_local_sync), message=f"开始同步 {len(ids)} 部的本地文件名")


# ------------------------------------------------------- image repair (缺失图片)
@router.get("/images/repair")
def image_repair_status():
    return ok(images=images.status())


@router.get("/images/repair/pending")
def image_repair_pending(group: str = Query(""), episodes: int = Query(0)):
    """列出缺图的条目（含未下载但有海报缺口的短剧），先预览再决定要不要补。"""
    hits = images.collect(group, episode_covers=bool(episodes))
    return ok(count=len(hits), items=hits[:200])


@router.post("/images/repair")
def image_repair_start(payload: dict | None = Body(None)):
    payload = payload or {}
    group = str(payload.get("group") or "")
    ids = [int(i) for i in (payload.get("ids") or [])]
    started, message = images.start(
        group=group, drama_ids=ids or None,
        episode_covers=bool(payload.get("episodes")),
    )
    if not started:
        fail(message, 409)
    return ok(images=images.status(), message=message)


# ------------------------------------------------------- subtitles (字幕翻译)
@router.get("/subtitles")
def subtitle_status(group: str = Query(""), state: str = Query(""), q: str = Query(""),
                    limit: int = Query(50), offset: int = Query(0)):
    status = subtitles.status()
    return ok(
        subtitles=status,
        jobs=db.subtitle_jobs_page(state=state, q=q, limit=limit, offset=offset),
        total=db.subtitle_jobs_count(state=state, q=q),
        # 计数走纯 SQL。以前这里取 len(pending_episodes())，每次都把全部已下载集
        # 查出来再逐集做两次文件系统检查，几千集时这个 2 秒轮询会直接超时。
        pending=db.subtitle_pending_count(group=group),
        group=group,
    )


@router.post("/subtitles/clear")
def subtitle_clear(payload: dict | None = Body(None)):
    payload = payload or {}
    states = [str(s) for s in (payload.get("states") or ["done", "canceled", "skipped"])]
    count = db.clear_subtitle_jobs(states)
    return ok(count=count, message=f"已清掉 {count} 条记录", subtitles=subtitles.status())


@router.get("/subtitles/pending")
def subtitle_pending(group: str = Query(""), drama_id: int = Query(0)):
    rows = subtitles.pending_episodes(drama_ids=[drama_id] if drama_id else None, group=group)
    return ok(count=len(rows), items=rows[:300])


@router.post("/subtitles/queue")
def subtitle_queue(payload: dict | None = Body(None)):
    payload = payload or {}
    group = str(payload.get("group") or "")
    drama_id = int(payload.get("drama_id") or 0)
    ids = [int(i) for i in (payload.get("ids") or [])]
    if drama_id:
        ids = [drama_id]
    queued, message = subtitles.enqueue(
        drama_ids=ids or None, group=group,
        force=bool(payload.get("force")), limit=int(payload.get("limit") or 0),
    )
    if not queued:
        fail(message, 409)
    return ok(queued=queued, message=message, subtitles=subtitles.status())


@router.post("/subtitles/{job_id}/cancel")
def subtitle_cancel(job_id: int):
    if not subtitles.cancel(job_id):
        fail("任务不存在或已结束", 409)
    return ok(message="已取消", subtitles=subtitles.status())


@router.post("/subtitles/retry")
def subtitle_retry(payload: dict | None = Body(None)):
    payload = payload or {}
    job_id = int(payload.get("job_id") or 0)
    count = subtitles.retry(job_id or None)
    subtitles.resume()
    return ok(count=count, message=f"重新排队 {count} 条", subtitles=subtitles.status())


@router.post("/subtitles/pause")
def subtitle_pause():
    reason = subtitles.pause("手动暂停")
    return ok(message=reason, subtitles=subtitles.status())


@router.post("/subtitles/resume")
def subtitle_resume():
    subtitles.resume()
    return ok(message="已继续", subtitles=subtitles.status())


@router.get("/subtitles/config")
def subtitle_config():
    """字幕模块自己的配置（跨分区生效，独立的字幕页用）。"""
    conf = subtitles.translator.config()
    asr = subtitles.translator.asr_config()
    translator = subtitles.translator
    kind = translator.engine_kind(asr)
    return ok(
        llm_base=conf["base"], llm_model=conf["model"], llm_key="",
        llm_key_configured=bool(conf["key"]),
        llm_ready=translator.ready(),
        asr_engine=asr["engine"], asr_kind=kind,
        asr_base=asr["base"], asr_model=asr["model"], asr_key="",
        asr_key_configured=bool(asr["key"]),
        asr_lang=asr["lang"], asr_ready=translator.asr_ready(),
        asr_local_model=asr["local_model"], asr_hf_mirror=asr["hf_mirror"],
        asr_threads=asr["local_threads"], asr_workers=asr["local_workers"],
        local_installed=translator.local_installed(),
        local_model_present=translator.local_model_present(asr["local_model"]),
        local_models=list(LOCAL_MODEL_CHOICES), local_model_hint=LOCAL_MODEL_HINT,
        batch_lines=str(settings.get_effective("sub_batch_lines")),
        batch_chars=str(settings.get_effective("sub_batch_chars")),
        workers=str(settings.get_effective("sub_workers")),
        trans_engine=translator.trans_conf()["engine"],
        trans_review=translator.trans_conf()["review"],
        trans_workers=str(translator.trans_conf()["workers"]),
        google_available=translator.google_available(),
        glossary=str(settings.get_effective("sub_glossary") or ""),
        auto=str(settings.get_effective("sub_auto") or "1"),
    )


@router.post("/subtitles/test-asr")
def subtitle_test_asr(payload: dict | None = Body(None)):
    """实测语音识别：拿库里已下载视频的一小段真跑一遍，返回引擎/耗时/识别文本。"""
    payload = payload or {}
    translator = subtitles.translator
    kind = translator.engine_kind()
    info = {"engine": kind, "ok": False}
    if not translator.asr_ready():
        info["error"] = ("本地引擎未安装（缺 faster-whisper）" if kind == "local"
                         else "未配置语音识别地址/Key")
        return ok(**info)
    video = ""
    if str(payload.get("video") or "").strip():
        video = str(payload["video"])
    else:
        group = str(payload.get("group") or "")
        rows = subtitles.pending_episodes(group=group)
        for row in rows:
            path = Path(str(row["file_path"]))
            if path.is_file():
                video = str(path)
                break
        if not video:
            rows = subtitles.db.query(
                "SELECT e.file_path FROM episodes e WHERE e.state='done' AND e.file_path<>'' "
                "ORDER BY e.id DESC LIMIT 20")
            for row in rows:
                path = Path(str(row["file_path"]))
                if path.is_file():
                    video = str(path)
                    break
    if not video:
        info["error"] = "库里还没有已下载的视频可用来试识别"
        return ok(**info)
    try:
        result = translator.probe_asr(Path(video), seconds=20.0, start=15.0)
    except Exception as exc:
        info.update(error=str(exc)[:400], video=video)
        return ok(**info)
    info.update(result, video=video)
    return ok(**info)


@router.post("/subtitles/test")
def subtitle_test():
    """实测大模型：把地址/模型/HTTP 状态都摊开，失败时能直接看出卡在哪一步。"""
    translator = subtitles.translator
    conf = translator.config()
    info = {
        "base": conf["base"], "model": conf["model"],
        "key_set": bool(conf["key"]), "asr": translator.asr_ready(),
    }
    if not conf["base"] or not conf["key"]:
        info.update(ok=False, error="未配置大模型地址或 API Key")
        return ok(**info)
    url = conf["base"] if conf["base"].endswith("/chat/completions") else f"{conf['base']}/chat/completions"
    info["url"] = url
    try:
        text, finish = translator._chat([
            {"role": "system", "content": "把用户这句话翻译成简体中文，只输出译文。"},
            {"role": "user", "content": "Good morning, detective."},
        ], 120)
    except Exception as exc:
        info.update(ok=False, error=str(exc)[:400], finish="")
        return ok(**info)
    info.update(ok=bool(text), sample=text[:200], finish=finish)
    return ok(**info)


@router.get("/subtitles/logs")
def subtitle_logs(lines: int = Query(80)):
    path = LOG_DIR / "app.log"
    if not path.exists():
        return ok(lines=[])
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        fail(f"读取日志失败: {exc}", 500)
    keep = max(1, min(int(lines or 80), 500))
    rows = [row for row in text.splitlines() if "app.subtitles" in row][-keep:]
    return ok(lines=rows)


@router.post("/covers/backfill")
def backfill_covers(payload: dict | None = Body(None)):
    payload = payload or {}
    ids = [int(i) for i in (payload.get("drama_ids") or [])]
    all_flag = bool(payload.get("all"))
    group = str(payload.get("group") or "")
    if not ids and not all_flag:
        fail("请选择剧集，或选择补全全部已下载")
    started, message = covers.start(
        ids or None, force=bool(payload.get("force")), group=group
    )
    if not started:
        fail(message, 409)
    return ok(message=message, covers=covers.status())


# --------------------------------------------------------------- title translate
@router.get("/translate")
def translate_status(group: str = ""):
    return ok(
        translate=title_translate.status(),
        enabled=translator.enabled_for(group),
        target=translator.target_for(group),
        group=group,
    )


@router.post("/translate")
def translate_titles(payload: dict | None = Body(None)):
    payload = payload or {}
    ids = [int(i) for i in (payload.get("ids") or [])]
    group = str(payload.get("group") or "")
    creator_keys: list[str] = []
    for creator_id in payload.get("creator_ids") or []:
        row = db.get_creator_sub(int(creator_id))
        key = str((row or {}).get("creator_key") or "").strip()
        if key:
            creator_keys.append(key)
    if "creator_key" in payload and str(payload.get("creator_key") or "").strip():
        creator_keys.append(str(payload["creator_key"]).strip())
    started, message = title_translate.start(
        ids or None, force=bool(payload.get("force")), group=group,
        creator_keys=creator_keys,
    )
    if not started:
        fail(message, 409)
    return ok(translate=title_translate.status(), message=message)


@router.post("/dramas/{drama_id}/translate")
def translate_one(drama_id: int):
    row = _drama_or_404(drama_id)
    with group_scope(module_group(str(row.get("module") or ""))):
        try:
            value = translator.translate_drama(drama_id, force=True)
        except Exception as exc:
            fail(f"翻译失败: {exc}", 502)
    if not value:
        return ok(title_zh="", message="该标题无需翻译")
    return ok(title_zh=value, drama=db.get_drama_detail(drama_id), message="标题已翻译")


@router.post("/translate/test")
def translate_test(payload: dict | None = Body(None)):
    """设置页「测试翻译源」：走一遍完整链路，告诉用户当前哪个源能出译文。"""
    text = str((payload or {}).get("text") or "Amateur Blonde Video").strip()
    with group_scope("film"):
        try:
            value = translator.translate(text)
        except Exception as exc:
            return ok(available=False, value="", error=str(exc)[:400])
    return ok(
        available=bool(value),
        value=value or "",
        error="" if value else "没有返回译文（标题可能已被判定为无需翻译）",
    )


# -------------------------------------------------------------------- playback
@router.get("/watch/{drama_id}/{ep}")
def watch(drama_id: int, ep: int, quality: str = ""):
    try:
        return hls.manifest_response(drama_id, ep, quality=quality)
    except (ScrapeError, Exception) as exc:
        return Response(status_code=502, content=f"# playback error: {exc}\n",
                        media_type="application/vnd.apple.mpegurl")


@router.get("/stream")
def stream(request: Request, u: str = Query(...), t: str = Query(...)):
    return hls.stream(u, t, request.headers.get("range", ""))






