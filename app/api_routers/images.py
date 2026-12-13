"""缺图补全路由（拆分第十八步）。

`/api/images/repair` 3 个路由整段搬出。
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Body, Query

from ..api_common import fail, ok

router = APIRouter(tags=["images"])
logger = logging.getLogger(__name__)


def _api():
    from .. import api

    return api


@router.get("/images/repair")
def image_repair_status():
    return ok(images=_api().images.status())


@router.get("/images/repair/pending")
def image_repair_pending(group: str = Query(""), episodes: int = Query(0)):
    """列出缺图的条目（含未下载但有海报缺口的短剧），先预览再决定要不要补。"""
    hits = _api().images.collect(group, episode_covers=bool(episodes))
    return ok(count=len(hits), items=hits[:200])


@router.post("/images/repair")
def image_repair_start(payload: dict | None = Body(None)):
    payload = payload or {}
    group = str(payload.get("group") or "")
    ids = [int(i) for i in (payload.get("ids") or [])]
    started, message = _api().images.start(
        group=group, drama_ids=ids or None,
        episode_covers=bool(payload.get("episodes")),
    )
    if not started:
        fail(message, 409)
    return ok(images=_api().images.status(), message=message)


@router.post("/images/repair/stop")
def image_repair_stop():
    stopped = _api().images.stop()
    return ok(message="正在停止补图" if stopped else "当前没有运行中的补图任务",
              images=_api().images.status())
