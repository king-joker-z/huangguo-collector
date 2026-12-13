"""漫画分区 API（Wnacg 汉化漫画）。

与写真的 `/photos/*` 完全分开：漫画列表、扫描、采集、CBZ 都走自己的
`ComicManager`。前端只通过 `/comics/*` 访问，不会触发短剧/写真的全局扫描。
"""
from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Body, Query
from fastapi.responses import FileResponse

from ..api_common import fail, ok

router = APIRouter(tags=["comics"])


def _api():
    from .. import api

    return api


def _comics():
    return _api().comics


def _decorate(item: dict) -> dict:
    data = dict(item)
    cover_path = Path(str(data.get("cover_path") or ""))
    if cover_path.is_file():
        data["cover_url"] = f"/covers/comics/{int(data['id'])}.jpg"
    data["has_cbz"] = bool(data.get("cbz_path")) and Path(str(data.get("cbz_path"))).is_file()
    data.pop("chapters_json", None)
    data.pop("tags_json", None)
    data.pop("cover_path", None)
    return data


@router.get("/comics/status")
def comic_status():
    return ok(**_comics().status())


@router.get("/comics/categories")
def comic_categories():
    manager = _comics()
    return ok(
        categories=manager.store.categories(),
        stats=manager.store.stats(),
        root=str(manager.root),
    )


@router.post("/comics/categories/refresh")
def comic_categories_refresh():
    try:
        categories = _comics().refresh_categories()
    except Exception as exc:
        fail(f"刷新漫画分类失败：{exc}", 502)
    return ok(categories=categories, message="漫画分类已刷新")


@router.post("/comics/scan")
def comic_scan(payload: dict = Body(default={})):
    manager = _comics()
    categories = payload.get("categories") or []
    if isinstance(categories, str):
        categories = [part.strip() for part in categories.split(",") if part.strip()]
    mode = str(payload.get("mode") or "auto").strip().lower()
    if mode not in {"auto", "full", "incremental"}:
        fail("漫画扫描模式只能是 auto/full/incremental")
    try:
        max_pages = int(payload.get("max_pages") or 0)
    except (TypeError, ValueError):
        fail("max_pages 应为整数")
    if max_pages < 0:
        fail("max_pages 不能为负数")
    started, message = manager.start_scan(
        categories=[str(key) for key in categories] if categories else [],
        mode=mode,
        max_pages=max_pages,
        auto_collect=bool(payload.get("auto_collect", False)),
        reset=bool(payload.get("reset", False)),
    )
    if not started:
        fail(message, 409)
    return ok(message=message, status=manager.status())


@router.post("/comics/scan/stop")
def comic_scan_stop():
    _comics().stop_scan()
    return ok(message="已请求停止漫画扫描")


@router.post("/comics/collect")
def comic_collect(payload: dict = Body(default={})):
    manager = _comics()
    ids = payload.get("ids") or []
    if isinstance(ids, (str, int)):
        ids = [ids] if not isinstance(ids, str) else [part.strip() for part in ids.split(",") if part.strip()]
    try:
        ids = [int(item) for item in ids if int(item or 0) > 0]
    except (TypeError, ValueError):
        fail("ids 应为漫画 id 列表")
    try:
        limit = int(payload.get("limit") or 0)
    except (TypeError, ValueError):
        fail("limit 应为整数")
    if limit < 0:
        fail("limit 不能为负数")
    raw_filters = payload.get("filters") or {}
    if not isinstance(raw_filters, dict):
        fail("filters 应为对象")
    started, message = manager.start_collect(
        ids=ids,
        state=str(payload.get("state") or ""),
        limit=limit,
        force=bool(payload.get("force", False)),
        filters=raw_filters,
    )
    if not started:
        fail(message, 409)
    return ok(message=message, status=manager.status())


@router.post("/comics/{book_id}/collect")
def comic_collect_one(book_id: int, payload: dict = Body(default={})):
    started, message = _comics().start_collect(
        ids=[book_id], force=bool(payload.get("force", False)),
    )
    if not started:
        fail(message, 409)
    return ok(message=message, status=_comics().status())


@router.post("/comics/collect/stop")
def comic_collect_stop():
    _comics().stop_collect()
    return ok(message="已停止漫画采集；正在合并的 CBZ 会继续完成")


@router.post("/comics/merge/stop")
def comic_merge_stop():
    _comics().stop_merge()
    return ok(message="已停止漫画 CBZ 合并")


@router.get("/comics/tags")
def comic_tags(limit: int = Query(100, ge=1, le=1000)):
    items = _comics().store.tags()
    return ok(tags=items[:limit], total=len(items))


@router.get("/comics")
def comics(
    category: str = "",
    q: str = "",
    state: str = "all",
    favorite: int = 0,
    sort: str = "updated",
    page: int = Query(1, ge=1),
    per_page: int = Query(30, ge=1, le=100),
):
    manager = _comics()
    items, total, pages = manager.store.list_books(
        category=category, q=q, state=state, favorite=favorite,
        sort=sort, page=page, per_page=per_page,
    )
    return ok(
        items=[_decorate(item) for item in items],
        total=total, page=page, pages=pages,
        categories=manager.store.categories(), stats=manager.store.stats(),
        root=str(manager.root),
    )


@router.get("/comics/{book_id}")
def comic_detail(book_id: int):
    book = _comics().store.get_book(book_id)
    if not book:
        fail("漫画不存在", 404)
    return ok(book=_decorate(book), root=str(_comics().root))


@router.post("/comics/{book_id}/detail")
def comic_sync_detail(book_id: int):
    try:
        detail = _comics().sync_detail(book_id)
    except Exception as exc:
        fail(f"读取漫画详情失败：{exc}", 502)
    book = _comics().store.get_book(book_id)
    return ok(book=_decorate(book or {}), detail=detail, message="漫画详情已更新")


@router.post("/comics/{book_id}/favorite")
def comic_favorite(book_id: int):
    value = _comics().set_favorite(book_id)
    if not _comics().store.get_book(book_id):
        fail("漫画不存在", 404)
    return ok(favorite=value, message="已收藏" if value else "已取消收藏")


@router.get("/comics/{book_id}/cbz")
def comic_cbz(book_id: int):
    book = _comics().store.get_book(book_id)
    if not book:
        fail("漫画不存在", 404)
    path = Path(str(book.get("cbz_path") or ""))
    if not path.is_file():
        fail("这本漫画还没有生成 CBZ", 404)
    filename = f"{book.get('title') or '漫画'} [{book.get('site_id') or book_id}].cbz"
    return FileResponse(
        str(path), filename=filename,
        media_type="application/vnd.comicbook+zip",
    )
