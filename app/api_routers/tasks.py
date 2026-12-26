"""下载任务 / 队列路由（拆分第三步）。

`/api/tasks*`、`/api/downloads/*` 原样搬出。任务列表的 SQL 辅助函数
（`_list_tasks_inclusive` 等）还被 api.task_center 复用，暂时留在 api.py，
这里通过运行时访问器调用；`tasks` / `clear_tasks` 在 api.py 里重新导出，
测试直接 `api.tasks(...)` 的写法不受影响。
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Body

from ..api_common import fail, ok
from ..config import modules_in_group

router = APIRouter(tags=["tasks"])
logger = logging.getLogger(__name__)


def _api():
    from .. import api

    return api


def _downloads():
    return _api().downloads


def _db():
    return _api().db


def _invalidate_stats() -> None:
    _api()._invalidate_stats()


_TASK_ORDERS = {
    "auto": "t.priority DESC, CASE WHEN t.state IN ('queued','downloading','paused') "
            "THEN t.id ELSE -t.id END ASC",
    "new": "t.id DESC",
    "title": "d.title COLLATE NOCASE ASC, t.ep",
}


def _inclusive_task_where(states: list[str] | None, group: str, q: str):
    """I03：任务列表不走 visible_dramas 视图，直接连 dramas 表。

    重复条目与标签排除条目的下载任务本身还在跑，但旧查询经视图把它们
    过滤掉了，用户在任务中心找不到正在占带宽的任务，也取消不了。
    这里只按分区（drama_modules）过滤，不按“是否可见”过滤。
    """
    where: list[str] = []
    params: list = []
    if group:
        modules = modules_in_group(group)
        if not modules:
            return None, []
        placeholders = ",".join("?" for _ in modules)
        where.append(f"t.drama_id IN (SELECT drama_id FROM drama_modules WHERE module IN ({placeholders}))")
        params.extend(modules)
    if states:
        where.append(f"t.state IN ({','.join('?' for _ in states)})")
        params.extend(states)
    q = (q or "").strip()
    if q:
        where.append("(d.title LIKE ? OR d.site_id LIKE ?)")
        like = f"%{q}%"
        params.extend([like, like])
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    return clause, params


def _list_tasks_inclusive(states: list[str] | None = None, limit: int = 300,
                          group: str = "", offset: int = 0, q: str = "",
                          sort: str = "auto") -> list[dict]:
    db = _db()
    clause_params = _inclusive_task_where(states, group, q)
    if clause_params[0] is None:
        return []
    clause, params = clause_params
    order = _TASK_ORDERS.get(str(sort or "auto"), _TASK_ORDERS["auto"])
    rows = db.query(
        f"""SELECT t.*, d.title AS drama_title, d.site_id, d.module
            FROM tasks t JOIN dramas d ON d.id=t.drama_id
            {clause} ORDER BY {order} LIMIT ? OFFSET ?""",
        params + [max(1, int(limit)), max(0, int(offset))],
    )
    return [dict(row) for row in rows]


def _count_tasks_inclusive(states: list[str] | None = None, group: str = "",
                           q: str = "") -> int:
    db = _db()
    clause_params = _inclusive_task_where(states, group, q)
    if clause_params[0] is None:
        return 0
    clause, params = clause_params
    row = db.query_one(
        f"SELECT COUNT(*) AS n FROM tasks t JOIN dramas d ON d.id=t.drama_id {clause}",
        params,
    )
    return int(row["n"] or 0) if row else 0


def _task_state_counts_inclusive(group: str = "") -> dict[str, int]:
    db = _db()
    clause_params = _inclusive_task_where(None, group, "")
    if clause_params[0] is None:
        return {"all": 0}
    clause, params = clause_params
    rows = db.query(
        f"SELECT t.state AS state, COUNT(*) AS n FROM tasks t "
        f"JOIN dramas d ON d.id=t.drama_id {clause} GROUP BY t.state",
        params,
    )
    counts = {str(r["state"] or ""): int(r["n"] or 0) for r in rows}
    counts["all"] = sum(counts.values())
    return counts


@router.get("/tasks")
def tasks(state: str = "all", limit: int = 300, group: str = "", offset: int = 0,
          q: str = "", sort: str = "auto", compact: int = 0, include_hidden: int = 1):
    db = _db()
    downloads = _downloads()
    states = None if state == "all" else [s for s in state.split(",") if s]
    limit = max(1, min(int(limit or 50), 1000))
    offset = max(0, int(offset or 0))
    if include_hidden:
        # 默认包含重复/排除条目的任务：正在跑的任务必须看得见、取消得了（I03）。
        items = _list_tasks_inclusive(states, limit, group=group, offset=offset, q=q, sort=sort)
        counts = _task_state_counts_inclusive(group)
        total = _count_tasks_inclusive(states, group=group, q=q)
        summary = downloads.summary(group=group)
        summary["downloading"] = int(counts.get("downloading") or 0)
        summary["queued"] = int(counts.get("queued") or 0)
        summary["done"] = int(counts.get("done") or 0)
        summary["failed"] = int(counts.get("failed") or 0)
        summary["paused_tasks"] = int(counts.get("paused") or 0)
    else:
        items = db.list_tasks(states, limit, group=group, offset=offset, q=q, sort=sort)
        counts = db.task_state_counts(group=group)
        total = db.count_tasks(states, group=group, q=q)
        summary = downloads.summary(group=group)
    fail_summary = db.failure_summary(group) if states and "failed" in states else None
    if compact:
        # 内部切 tab 时只取列表；总数由前端用已有 counts 推算，避免每次全表计数。
        return ok(tasks=items, total=None, counts=None, summary=None, fail_summary=fail_summary,
                  limit=limit, offset=offset, group=group)
    return ok(
        tasks=items,
        total=total,
        counts=counts,
        summary=summary,
        fail_summary=fail_summary,
        limit=limit,
        offset=offset,
        group=group,
    )


@router.post("/tasks/{task_id}/bump")
def bump_task(task_id: int):
    if not _downloads().bump(task_id):
        fail("只有排队中的任务可以置顶")
    return ok(message="已置顶，下一集先下它")


@router.post("/tasks/{task_id}/pause")
def pause_task(task_id: int):
    if not _downloads().pause_task(task_id):
        fail("任务无法暂停")
    _invalidate_stats()
    return ok(message="任务已暂停，可稍后恢复")


@router.post("/tasks/{task_id}/resume")
def resume_task(task_id: int):
    if not _downloads().resume_task(task_id):
        fail("任务无法恢复")
    _invalidate_stats()
    return ok(message="任务已恢复，重新排队")


@router.post("/tasks/{task_id}/cancel")
def cancel_task(task_id: int):
    if not _downloads().cancel(task_id):
        fail("任务无法取消")
    _invalidate_stats()
    return ok(message="已请求取消")


@router.post("/downloads/pause")
def pause_downloads():
    _downloads().pause()
    return ok(paused=True, message="下载队列已暂停，当前正在下载的分集会继续完成")


@router.post("/downloads/resume")
def resume_downloads():
    _downloads().resume()
    return ok(paused=False, message="下载队列已继续")


@router.post("/tasks/retry-failed")
def retry_failed_tasks(group: str = ""):
    result = _downloads().retry_failed(group=group)
    _invalidate_stats()
    return ok(**result, message=f"已重新入队 {result['queued']} 个失败任务")


@router.post("/tasks/clear")
def clear_tasks(payload: dict | None = Body(None)):
    db = _db()
    payload = payload or {}
    raw_states = payload.get("states") or ["done", "canceled"]
    states = [str(s) for s in raw_states]
    allowed = {"done", "canceled", "failed"}
    active_states = {"queued", "downloading", "paused"}
    # H04：进行中的任务（排队/下载/暂停）绝不能被清理接口删掉。
    blocked = sorted({s for s in states if s in active_states})
    if blocked:
        fail(f"不能清理进行中的任务（{', '.join(blocked)}），请先取消或等它们完成", 400)
    unknown = sorted({s for s in states if s not in allowed})
    if unknown:
        fail(f"无效的清理状态：{', '.join(unknown)}，只能清理 done/canceled/failed", 400)
    valid_states = [s for s in states if s in allowed]
    raw_ids = payload.get("ids") or []
    ids: list[int] = []
    for item in raw_ids:
        try:
            ids.append(int(item))
        except (TypeError, ValueError):
            continue
    group = str(payload.get("group") or "")
    if ids:
        # H04：只传 ids、states 为空或全非法时，删除条件不能只剩 ID 列表。
        if not valid_states:
            fail("按 ID 清理时必须同时指定可清理的状态（done/canceled/failed），不能只传 ID", 400)
        rows = db.query(
            f"SELECT id, state, drama_id FROM tasks WHERE id IN ({','.join('?' for _ in ids)})",
            ids,
        )
        in_group: set[int] | None = None
        if group:
            modules = modules_in_group(group)
            if modules:
                placeholders = ",".join("?" for _ in modules)
                in_group = {
                    int(r["drama_id"]) for r in db.query(
                        "SELECT drama_id FROM drama_modules "
                        f"WHERE module IN ({placeholders})",
                        modules,
                    )
                }
            else:
                in_group = set()
        target_ids: list[int] = []
        active_ids: list[int] = []
        for row in rows:
            task_id = int(row["id"])
            state = str(row["state"] or "")
            if state in active_states:
                active_ids.append(task_id)
                continue
            if in_group is not None and int(row["drama_id"]) not in in_group:
                # 传 ids 时也要遵守 group 分区过滤，不跨分区误删。
                continue
            if state in valid_states:
                target_ids.append(task_id)
        if active_ids:
            fail(f"以下任务正在下载/排队/暂停，不能删除：{', '.join(str(i) for i in sorted(active_ids))}", 400)
        if target_ids:
            db.clear_tasks(valid_states, group="", ids=target_ids)
        _invalidate_stats()
        return ok(message="已清理任务记录", cleared=len(target_ids))
    db.clear_tasks(valid_states, group=group, ids=[])
    _invalidate_stats()
    return ok(message="已清理任务记录", cleared=None)


@router.get("/tasks/ids")
def task_ids(state: str = "all", group: str = "", q: str = ""):
    """当前筛选条件下的全部任务 id（前端「全选筛选结果」用）。"""
    db = _db()
    states = None if state == "all" else [s for s in state.split(",") if s]
    clause_params = _inclusive_task_where(states, group, q)
    if clause_params[0] is None:
        return ok(ids=[], total=0)
    clause, params = clause_params
    rows = db.query(
        f"SELECT t.id FROM tasks t JOIN dramas d ON d.id=t.drama_id {clause} ORDER BY t.id",
        params,
    )
    ids = [int(r["id"]) for r in rows]
    return ok(ids=ids, total=len(ids))


@router.post("/tasks/bulk-cancel")
def bulk_cancel_tasks(payload: dict | None = Body(None)):
    """按勾选 ids / drama_ids / 当前筛选条件，批量取消 queued/downloading/paused 任务。

    走的是和单条「取消」相同的 downloads.cancel：下载中的会杀进程，
    状态置 canceled，分集回到 pending（已下载的文件不受影响）。
    """
    db = _db()
    downloads = _downloads()
    payload = payload or {}
    active_states = ("queued", "downloading", "paused")

    def _ints(raw) -> list[int]:
        out: list[int] = []
        for item in raw or []:
            try:
                out.append(int(item))
            except (TypeError, ValueError):
                continue
        return out

    ids = _ints(payload.get("ids"))
    drama_ids = _ints(payload.get("drama_ids"))
    if ids:
        placeholders = ",".join("?" for _ in ids)
        rows = db.query(f"SELECT id, state FROM tasks WHERE id IN ({placeholders})", ids)
        targets = [int(r["id"]) for r in rows if str(r["state"] or "") in active_states]
        skipped = len(ids) - len(targets)
    elif drama_ids:
        placeholders = ",".join("?" for _ in drama_ids)
        rows = db.query(
            f"SELECT id FROM tasks WHERE drama_id IN ({placeholders}) "
            f"AND state IN ('queued','downloading','paused') ORDER BY id",
            drama_ids,
        )
        targets = [int(r["id"]) for r in rows]
        skipped = 0
    else:
        raw_states = payload.get("states")
        if isinstance(raw_states, str):
            raw_states = [s for s in raw_states.split(",") if s]
        states = [s for s in (raw_states or list(active_states)) if s in active_states]
        if not states:
            states = list(active_states)
        clause_params = _inclusive_task_where(
            states, str(payload.get("group") or ""), str(payload.get("q") or "")
        )
        if clause_params[0] is None:
            return ok(cancelled=0, skipped=0, message="没有可取消的任务")
        clause, params = clause_params
        rows = db.query(
            f"SELECT t.id FROM tasks t JOIN dramas d ON d.id=t.drama_id {clause} ORDER BY t.id",
            params,
        )
        targets = [int(r["id"]) for r in rows]
        skipped = 0

    cancelled = 0
    for task_id in targets:
        if downloads.cancel(task_id):
            cancelled += 1
    if cancelled:
        _invalidate_stats()
    message = f"已取消 {cancelled} 个下载任务"
    if skipped:
        message += f"，跳过 {skipped} 个（非进行中任务）"
    return ok(cancelled=cancelled, skipped=skipped, message=message)


@router.get("/history")
def history(group: str = "", limit: int = 40, offset: int = 0, q: str = ""):
    """下载/操作历史（原本和任务路由在同一段，一起搬过来）。"""
    db = _db()
    limit = max(1, min(int(limit or 40), 500))
    offset = max(0, int(offset or 0))
    return ok(
        items=db.recent_activity(limit, group=group, offset=offset, q=q),
        total=db.recent_activity_count(group=group, q=q),
        limit=limit,
        offset=offset,
        group=group,
    )
