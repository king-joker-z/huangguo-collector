"""封面路由（拆分第十四步）。

`/api/covers`（状态）与 `/api/covers/backfill`（补全）放回同一处。
补全路由在 2.2.0 拆字幕时被误删过一次，这里补回并加进冒烟清单。
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Body

from ..api_common import fail, ok

router = APIRouter(tags=["covers"])
logger = logging.getLogger(__name__)


def _api():
    from .. import api

    return api


@router.get("/covers")
def cover_status():
    return ok(covers=_api().covers.status())


@router.post("/covers/backfill")
def backfill_covers(payload: dict | None = Body(None)):
    payload = payload or {}
    ids = [int(i) for i in (payload.get("drama_ids") or [])]
    all_flag = bool(payload.get("all"))
    group = str(payload.get("group") or "")
    if not ids and not all_flag:
        fail("请选择剧集，或选择补全全部已下载")
    started, message = _api().covers.start(
        ids or None, force=bool(payload.get("force")), group=group
    )
    if not started:
        fail(message, 409)
    return ok(message=message, covers=_api().covers.status())


@router.post("/covers/backfill/stop")
def backfill_covers_stop():
    stopped = _api().covers.stop()
    return ok(message="正在停止封面补全" if stopped else "当前没有运行中的封面补全",
              covers=_api().covers.status())
