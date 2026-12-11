"""标签路由（拆分第十二步）。

`/api/tags*`、`/api/excluded-tags*` 整段搬出。
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Body, Query

from ..api_common import fail, ok

router = APIRouter(tags=["tags"])
logger = logging.getLogger(__name__)


def _api():
    from .. import api

    return api


def _db():
    return _api().db


def _invalidate_stats() -> None:
    _api()._invalidate_stats()


@router.get("/tags")
def tags(group: str = ""):
    return ok(tags=_db().list_tags(group=group), excluded=_db().list_excluded_tags(), group=group)


@router.post("/tags")
def create_tag(payload: dict = Body(...)):
    name = str(payload.get("name") or "").strip()
    if not name:
        fail("标签名不能为空")
    color = str(payload.get("color") or "#e5484d")
    group = str(payload.get("group") or "")
    _db().ensure_tag(name, color, "custom", group=group)
    _invalidate_stats()
    return ok(tags=_db().list_tags(group=group))


@router.delete("/tags/{tag_id}")
def delete_tag(tag_id: int, group: str = ""):
    _db().delete_tag(tag_id)
    _invalidate_stats()
    return ok(tags=_db().list_tags(group=group))


@router.get("/excluded-tags")
def excluded_tags():
    return ok(excluded=_db().list_excluded_tags())


@router.post("/excluded-tags")
def add_excluded_tag(payload: dict = Body(...)):
    name = str(payload.get("name") or "").strip()
    if not name:
        fail("标签名不能为空")
    try:
        _db().add_excluded_tag(name)
    except ValueError as exc:
        fail(str(exc))
    _invalidate_stats()
    return ok(excluded=_db().list_excluded_tags(), message=f"已排除标签「{name}」")


@router.delete("/excluded-tags")
def remove_excluded_tag(name: str = Query(...)):
    _db().remove_excluded_tag(name)
    _invalidate_stats()
    return ok(excluded=_db().list_excluded_tags(), message=f"已恢复标签「{name}」")
