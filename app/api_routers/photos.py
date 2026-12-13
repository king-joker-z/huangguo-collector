"""写真分区路由（从 api.py 拆出的第一个试点）。

拆的时候只做搬运：路径、参数、返回结构、404/409 文案一个都没改，
`/api/photos*` 的 22 个路由原样搬过来。管理器通过 `_api()` 懒取，
测试里 `mock.patch.object(api, "photos")` 仍然生效。
"""
from __future__ import annotations

import logging
import sqlite3
import threading
import time
from pathlib import Path

from fastapi import APIRouter, Body, Query
from fastapi.responses import FileResponse

from ..api_common import fail, ok
from ..config import COVERS_DIR, DB_PATH
from ..covers import cover_names as cover_file_names
from ..db import now_str
from ..photos import photo_progress_summary

router = APIRouter(tags=["photos"])
logger = logging.getLogger(__name__)


def _api():
    """拿 `app.api` 的全局对象。

    过渡写法：routers 还没有自己的 Container，直接 `from ..api import photos`
    会在 import 阶段绑定旧对象，测试的 mock.patch 就失效了；这里每次调用时
    再取一次，行为与拆分前完全一致。
    """
    from .. import api

    return api


def _photos():
    return _api().photos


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
    photos = _photos()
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
    photos = _photos()
    status = photos.status()
    hidden = photos.hidden_categories()
    stats = status.get("stats") if not source else photos.photo_stats(ttl=10, source=source)
    stats = stats or photos.photo_stats(ttl=10, source=source)
    return ok(
        jobs=status,
        # 与任务中心同源的状态映射（扫描 > 采集 > 合并 > 标签）。
        **photo_progress_summary(status),
        stats=stats,
        tags=photos.store.tags(ttl=60, source=source, exclude_categories=hidden),
        sources=status.get("sources") or photos.source_summary(),
        categories=int(stats.get("categories") or 0),
        hidden=sorted(hidden),
        root=str(photos.root),
    )


@router.post("/photos/nav/refresh")
def photo_nav_refresh(payload: dict | None = Body(None)):
    photos = _photos()
    source = str((payload or {}).get("source") or "")
    try:
        items = photos.refresh_nav(source=source)
    except Exception as exc:
        fail(f"刷新写真分类失败：{exc}", 502)
    return ok(items=items, tree=_photo_tree(items), sources=photos.source_summary(),
              message=f"已更新 {len(items)} 个分类")


@router.post("/photos/scan")
def photo_scan(payload: dict = Body(default={})):
    photos = _photos()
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
    _photos().stop_scan()
    return ok(message="已请求停止写真扫描")


@router.post("/photos/tags/sync")
def photo_tags_sync(payload: dict = Body(default={})):
    photos = _photos()
    started, message = photos.start_sync_tags(
        filters=payload.get("filters") or {},
        limit=int(payload.get("limit") or 0),
    )
    if not started:
        fail(message, 409)
    return ok(message=message, jobs=photos.status())


@router.get("/photos/tags")
def photo_tags(source: str = Query("")):
    photos = _photos()
    return ok(items=photos.store.tags(ttl=10, source=source, exclude_categories=photos.hidden_categories()))


@router.post("/photos/collect")
def photo_collect(payload: dict = Body(default={})):
    photos = _photos()
    ids = payload.get("ids") or []
    if not ids:
        # 显式传 0 表示“当前筛选全部”，不能再被 or 吞成默认 30。
        raw_limit = payload.get("limit")
        if raw_limit is None:
            limit = _api().settings.get_int("photo_batch_limit", 30, group="photo") or 30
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
    _photos().stop_collect()
    return ok(message="已停止写真采集队列，正在合并的 CBZ 会继续完成")


@router.post("/photos/merge/stop")
def photo_merge_stop():
    _photos().stop_merge()
    return ok(message="已停止写真合并队列，正在合并的这一本会收尾")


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
    photos = _photos()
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
    from ..repair_photo_titles import run as run_repair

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


@router.post("/photos/{set_id}/favorite")
def photo_favorite(set_id: int, payload: dict = Body(default={})):
    photos = _photos()
    row = photos.store.get_set(set_id)
    if not row:
        fail("写真套图不存在", 404)
    value = payload.get("favorite")
    favorite = (1 if not row.get("favorite") else 0) if value is None else (1 if value else 0)
    photos.store.update_set(set_id, favorite=favorite)
    return ok(favorite=bool(favorite), message="已收藏" if favorite else "已取消收藏")


@router.post("/photos/{set_id}/collect")
def photo_collect_one(set_id: int, payload: dict = Body(default={})):
    photos = _photos()
    if not photos.store.get_set(set_id):
        fail("写真套图不存在", 404)
    started, message = photos.start_collect(ids=[set_id], force=bool(payload.get("force")))
    if not started:
        fail(message, 409)
    return ok(message=message, jobs=photos.status())


@router.get("/photos/{set_id}")
def photo_detail(set_id: int):
    row = _photos().store.get_set(set_id)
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
    row = _photos().store.get_set(set_id)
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
