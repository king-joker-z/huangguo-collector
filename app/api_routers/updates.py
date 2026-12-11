"""更新列表路由（拆分第十步）。"""
from __future__ import annotations

import logging

from fastapi import APIRouter

from ..api_common import ok

router = APIRouter(tags=["updates"])
logger = logging.getLogger(__name__)


def _api():
    from .. import api

    return api


@router.get("/updates")
def updates(limit: int = 120, group: str = ""):
    items = _api().db.updates(limit, group=group)
    return ok(items=items, total=len(items))
