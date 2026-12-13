"""系统状态与聚合视图路由（拆分第八步）。

`/api/health`、`/api/site-check`、`/api/stats`、`/api/overview`、`/api/activity`、
`/api/task-center`、`/api/assets/health`、封面诊断、日志、维护任务、`/api/jobs`、
`/api/modules`、`/api/providers`。

这一组是「聚合视图」：它同时读下载、扫描、字幕、写真、维护任务多个管理器。
拆分时保持只读语义不变，所有管理器通过运行时访问器取得。
"""
from __future__ import annotations

import logging
import os
import shutil
import threading
import time

from fastapi import APIRouter, Body, Query

from ..api_common import fail, ok
from ..assets import asset_health
from ..config import (
    COVERS_DIR,
    GROUP_ORDER,
    LOG_DIR,
    MODULE_GROUPS,
    MODULES,
    VERSION,
    module_media_type,
    modules_in_group,
)
from ..covers import diagnose_cover
from ..groupctx import group_scope
from ..photos import photo_progress_summary
from ..providers import provider_summary
from ..scraper import ScrapeError

router = APIRouter(tags=["system"])
logger = logging.getLogger(__name__)


def _api():
    from .. import api

    return api


def _db():
    return _api().db


def _settings():
    return _api().settings


def _downloads():
    return _api().downloads


def _scan():
    return _api().scan


def _subtitles():
    return _api().subtitles


def _photos():
    return _api().photos


def _comics():
    return getattr(_api(), "comics", None)


def _jobs():
    return _api().jobs


def _images():
    return _api().images


def _scrapers():
    return _api().scrapers


def _scraper():
    return _api().scraper


# Docker healthcheck 每 30 秒打一次 /api/health；如果每次都往 NAS 磁盘写
# .write_probe，硬盘永远无法休眠，也会在只读卷上反复失败。成功的探测结果
# 缓存 2 分钟；失败不缓存，便于恢复后立刻变绿。
_HEALTH_PROBE_TTL = 120.0
_health_probe_lock = threading.Lock()
_health_probe = {"at": 0.0, "log": False, "covers": False}


def _writable_probes() -> tuple[bool, bool]:
    now = time.monotonic()
    with _health_probe_lock:
        cached = dict(_health_probe)
    if cached["log"] and cached["covers"] and now - cached["at"] < _HEALTH_PROBE_TTL:
        return True, True
    log_writable = False
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with (LOG_DIR / "app.log").open("a", encoding="utf-8"):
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
    if log_writable and cover_writable:
        with _health_probe_lock:
            _health_probe.update(at=now, log=True, covers=True)
    return log_writable, cover_writable


@router.get("/health/live")
def health_live():
    """极轻量存活探针：纯内存返回，不触盘、不查库。

    Docker healthcheck 走这里（每 60 秒一次），避免为了「活着吗」去
    `shutil.which`、`disk_usage` 与写探测文件；完整的 `/api/health` 仍保留
    给前端诊断页使用。
    """
    return ok()


@router.get("/health")
def health(group: str = ""):
    settings = _settings()
    downloads = _downloads()
    ffmpeg = shutil.which("ffmpeg")
    root = settings.root_for(group)
    free = 0
    try:
        free = shutil.disk_usage(str(root)).free
    except OSError:
        pass
    log_path = LOG_DIR / "app.log"
    log_writable, cover_writable = _writable_probes()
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
    site_scraper = _scrapers().get(source) or _scraper()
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
    data = _db().stats(ttl=2, group=group, include_groups=bool(groups))
    data["scan"] = _scan().status()
    data["tasks"] = _downloads().summary(group=group)
    data["subtitles"] = _subtitles().status()
    # 短剧/影视页不需要写真统计；只有写真分区和导航概览才读 photo_sets。
    data["photos"] = _photos().photo_stats(ttl=30) if group in ("", "photo") else {}
    comics = _comics()
    data["comics"] = comics.store.stats() if comics is not None and group in ("", "comic") else {}
    return ok(**data)


@router.get("/overview")
def overview():
    """导航页轻量概览：分区数量、模块数量、写真总数，不扫分集和任务表。"""
    # I05：概览最长只认 60 秒内的快照，过期就地重新计算，不再返回
    # 24 小时前的旧数据、后台慢慢刷。
    data = _db().overview(ttl=60, stale=60)
    photo_stats = _photos().photo_stats(ttl=30)
    data.setdefault("by_group", {})["photo"] = int(photo_stats.get("total") or 0)
    data.setdefault("by_module", {})["xr"] = int(photo_stats.get("total") or 0)
    data["photos"] = photo_stats
    comic_stats = _comics().store.stats() if _comics() is not None else {}
    data.setdefault("by_group", {})["comic"] = int(comic_stats.get("total") or 0)
    data.setdefault("by_module", {})["wnacg"] = int(comic_stats.get("total") or 0)
    data["comics"] = comic_stats
    return ok(**data)


@router.get("/activity")
def activity(group: str = "", include_stats: int = 1, drama_id: int = 0):
    covers = _api().covers
    payload = dict(
        scan=_scan().status(),
        # 只有详情页需要逐集状态；其他页面不拉全库活跃任务，减少轮询负载。
        tasks=_downloads().active(group=group, drama_id=drama_id) if drama_id else [],
        summary=_downloads().summary(group=group),
        covers=covers.status(),
        translate=_api().title_translate.status(),
        group=group,
    )
    if include_stats:
        payload["stats"] = _db().stats(ttl=2, group=group, include_groups=False)
    return ok(**payload)


@router.get("/task-center")
def task_center(group: str = ""):
    """把下载、扫描、补图、字幕和后台维护任务聚合成一个只读视图。"""
    api = _api()
    db = _db()
    downloads = _downloads()
    summary = downloads.summary(group=group)
    # I03：任务中心要能看到重复/排除条目的任务，用不走可见视图的计数覆盖。
    inclusive_counts = api._task_state_counts_inclusive(group)
    summary["downloading"] = int(inclusive_counts.get("downloading") or 0)
    summary["queued"] = int(inclusive_counts.get("queued") or 0)
    summary["done"] = int(inclusive_counts.get("done") or 0)
    summary["failed"] = int(inclusive_counts.get("failed") or 0)
    summary["paused_tasks"] = int(inclusive_counts.get("paused") or 0)
    sub = _subtitles().status()
    sub_counts = sub.get("counts") or {}
    jobs_rows = _jobs().list(limit=30)
    active_jobs = [j for j in jobs_rows if j.get("state") in ("queued", "running")]
    photo_jobs = _photos().status()
    photo_stats = _photos().photo_stats(ttl=10)
    photo_phase = photo_progress_summary(photo_jobs)
    return ok(
        group=group,
        summary={
            "download_active": int(summary.get("downloading") or 0),
            "download_queued": int(summary.get("queued") or 0),
            "download_failed": int(summary.get("failed") or 0),
            "download_paused": int(summary.get("paused_tasks") or 0),
            "scan_state": (_scan().status() or {}).get("state") or "idle",
            "covers_state": (_images().status() or {}).get("state") or "idle",
            "subtitles_failed": int(sub_counts.get("failed") or 0),
            "subtitles_busy": int(sub_counts.get("running") or 0) + int(sub_counts.get("queued") or 0),
            "jobs_active": len(active_jobs),
            # P0-4：状态映射统一由 photos.photo_progress_summary 给出（扫描优先），
            # 不再只看 collect 一个任务。
            **photo_phase,
            "photo_pending": int(photo_stats.get("pending") or 0),
            "photo_failed": int(photo_stats.get("failed") or 0),
            "photo_merging": int(photo_stats.get("merging") or 0),
        },
        downloads=api._list_tasks_inclusive(limit=30, group=group, sort="auto"),
        scan=_scan().status(),
        covers=_images().status(),
        subtitles=sub,
        jobs=jobs_rows,
        photos=photo_jobs,
        # 阶段 2：统一任务注册表。写真 4 个任务 + 扫描/封面/补图/翻译的最近快照，
        # 进程重启后这里仍能看到「上次中断」，前端只读这一份就能画「最近任务」。
        recent=_photos().registry.list(limit=12),
        # C05：数据库备份失败不再只写日志，任务中心可直接看到。
        backup=(_api().scheduler.status() or {}).get("backup") or {},
    )


@router.get("/assets/health")
def assets_health(group: str = Query(""), fresh: int = Query(0)):
    return ok(**asset_health(_db(), _settings(), group, fresh=bool(fresh)))


@router.get("/dramas/{drama_id}/cover/diagnose")
def cover_diagnose(drama_id: int):
    return ok(**diagnose_cover(_db(), _settings(), _scrapers(), drama_id))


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
        job = _jobs().start_recollect(drama_id, force=force)
    except KeyError as exc:
        fail(str(exc), 404)
    return ok(job=job, message="已加入后台任务，可在任务中心查看进度")


@router.get("/jobs")
def jobs_list(limit: int = Query(50), kind: str = Query(""), group: str = Query("")):
    """维护任务 + 统一任务注册表。

    ``jobs`` 是旧的维护任务列表（前端 ``/jobs/{id}`` 还在用）；``tasks`` 是阶段 2
    的统一视图：写真扫描/采集/合并/标签等长任务的最近一次快照，每条自带
    ``progress`` 契约，重启后依然能看到「上次中断」。
    """
    return ok(
        jobs=_jobs().list(limit=limit, kind=kind),
        tasks=_photos().registry.list(group=group, kind=kind, limit=limit),
    )


@router.get("/jobs/{job_id}")
def jobs_detail(job_id: int):
    job = _jobs().get(job_id)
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
    return ok(providers=provider_summary(_scrapers()))
