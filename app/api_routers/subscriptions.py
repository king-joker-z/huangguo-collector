"""订阅路由（拆分第十一步）。

`/api/subscriptions*`、`/api/dramas/{id}/subscribe` 整段搬出。
`_drama_or_404` 仍在 api.py，通过运行时访问器调用。
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Body

from ..api_common import fail, ok
from ..config import module_group

router = APIRouter(tags=["subscriptions"])
logger = logging.getLogger(__name__)


def _api():
    from .. import api

    return api


def _db():
    return _api().db


def _settings():
    return _api().settings


def _scan():
    return _api().scan


def _invalidate_stats() -> None:
    _api()._invalidate_stats()


@router.get("/subscriptions")
def subscriptions(group: str = "", page: int = 1, per_page: int = 50, q: str = ""):
    db = _db()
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
    db = _db()
    payload = payload or {}
    row = _api()._drama_or_404(drama_id)
    drama_group = module_group(str(row.get("module") or ""))
    quality = str(payload.get("quality") or _settings().get("quality", group=drama_group))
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
        result = _scan().download_subscription_now(drama_id, quality)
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
    _api()._drama_or_404(drama_id)
    _db().delete_subscription(drama_id)
    _invalidate_stats()
    return ok(message="已取消订阅")


@router.post("/subscriptions/download")
def subscriptions_download(payload: dict | None = Body(None)):
    payload = payload or {}
    ids = [int(i) for i in (payload.get("ids") or [])]
    group = str(payload.get("group") or "")
    # B05：分页取全部订阅（不只第一页 50 部），失败计入汇总。
    result = _scan().download_subscriptions(group=group, ids=ids or None)
    _invalidate_stats()
    return ok(**result)


@router.post("/subscriptions/auto")
def subscriptions_auto(payload: dict = Body(...)):
    db = _db()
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
