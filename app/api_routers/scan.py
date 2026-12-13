"""扫描路由（拆分第十三步）。

`/api/scans*`、`/api/scan` 4 个路由整段搬出。
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Body

from ..api_common import fail, ok
from ..config import MODULES, modules_in_group

router = APIRouter(tags=["scan"])
logger = logging.getLogger(__name__)


def _api():
    from .. import api

    return api


def _db():
    return _api().db


def _scan():
    return _api().scan


@router.get("/scans")
def scan_history(limit: int = 60, group: str = ""):
    return ok(items=_db().list_scan_runs(limit, group=group), group=group)


@router.post("/scans/{run_id}/resume")
def resume_scan(run_id: int):
    started, message = _scan().resume(run_id)
    if not started:
        fail(message, 409)
    return ok(message=message, scan=_scan().status())


@router.get("/scan")
def scan_status():
    return ok(scan=_scan().status())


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
    max_pages = int(pages) if pages else None
    if max_pages is not None and max_pages < 0:
        # 负数会让 scan 里 min(page_count,-1) 直接一页都不扫却报 done，
        # 这里按「未限制」处理（0 也是未限制）。
        max_pages = None
    started, message = _scan().start(
        modules,
        details=details,
        max_pages=max_pages,
        refresh=refresh,
        tab=tab,
    )
    if not started:
        fail(message, 409)
    return ok(scan=_scan().status(), message=message)


@router.post("/scan/cancel")
def cancel_scan():
    _scan().cancel()
    return ok(message="正在停止扫描")
