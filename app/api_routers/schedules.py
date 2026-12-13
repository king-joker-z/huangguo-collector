"""定时任务路由（拆分第七步）。

`/api/schedules*`、`/api/scan-marks/full` 与 `_schedule_payload` 整段搬出。
`list_schedules` 在 api.py 重新导出，测试里的直接调用保持有效。
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Body

from ..api_common import fail, ok
from ..config import MODULES, modules_in_group
from ..scheduler import format_datetime, next_run_at

router = APIRouter(tags=["schedules"])
logger = logging.getLogger(__name__)


def _api():
    from .. import api

    return api


def _db():
    return _api().db


def _scheduler():
    return _api().scheduler


def _scan():
    return _api().scan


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
    if "wnacg" in modules and len(modules) > 1:
        fail("漫画采集需要单独建定时任务，不能和短剧/写真/欧美模块混排")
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
    db = _db()
    return ok(
        items=db.list_schedules(group=group),
        active_schedule_id=_scheduler().active_schedule_id,
        scan=_scan().status(),
        marks=db.scan_marks(),
        group=group,
    )


@router.post("/schedules")
def create_schedule(payload: dict = Body(...)):
    db = _db()
    data = _schedule_payload(payload)
    target = next_run_at(data["time"], data["weekdays"])
    schedule_id = db.create_schedule(
        data["name"], data["time"], data["weekdays"], data["modules"],
        data["details"], data["enabled"], format_datetime(target),
        photo_exclude=data["photo_exclude"] or [],
    )
    _scheduler().refresh(schedule_id)
    return ok(schedule=db.get_schedule(schedule_id), message="定时任务已创建")


@router.put("/schedules/{schedule_id}")
def update_schedule(schedule_id: int, payload: dict = Body(...)):
    db = _db()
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
    _db().delete_schedule(schedule_id)
    # 同步清掉调度器里对该 id 的跟踪，避免 active_schedule_id/tracked 指向幽灵任务。
    try:
        sched = _scheduler()
        if sched is not None:
            sched._untrack(schedule_id)
    except Exception:
        logger.debug("删除定时任务后清理跟踪失败 id=%s", schedule_id, exc_info=True)
    return ok(message="定时任务已删除")


@router.post("/scan-marks/full")
def mark_full_scan(payload: dict = Body(default={})):
    """把指定模块标记成「已经全量翻完」，下一次定时任务就只扫最新页。"""
    modules = payload.get("modules") or list(MODULES.keys())
    marked = []
    for module in modules:
        if module in MODULES:
            _db().mark_scan(str(module), 0, "manual", full=True)
            marked.append(module)
    return ok(marked=marked, marks=_db().scan_marks())


@router.post("/schedules/{schedule_id}/run")
def run_schedule(schedule_id: int):
    started, message = _scheduler().run_now(schedule_id)
    if not started:
        fail(message, 409)
    return ok(message=message, scan=_scan().status())
