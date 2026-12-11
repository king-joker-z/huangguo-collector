"""Artwork 刷新路由（拆分第十六步）。

`/api/art/refresh` 的读写与后台线程整段搬出。
"""
from __future__ import annotations

import logging
import threading

from fastapi import APIRouter, Body

from .. import nfo
from ..api_common import fail, ok
from ..config import modules_in_group
from ..db import now_str

router = APIRouter(tags=["art"])
logger = logging.getLogger(__name__)


def _api():
    from .. import api

    return api


_art_refresh = {
    "state": "idle",
    "total": 0,
    "done": 0,
    "images": 0,
    "message": "",
    "errors": [],
    "started_at": "",
    "finished_at": "",
}
_art_refresh_lock = threading.Lock()


def _run_art_refresh(ids: list[int]) -> None:
    global _art_refresh
    api = _api()
    db = api.db
    settings = api.settings
    updated = 0
    images = 0
    errors: list[str] = []
    try:
        for index, drama_id in enumerate(ids, start=1):
            detail = db.get_drama_detail(drama_id)
            try:
                if not detail:
                    continue
                episodes = detail.get("episodes") or []
                if not any(ep.get("state") == "done" for ep in episodes):
                    continue
                written = nfo.refresh_fanart_thumb(settings, detail, episodes)
                if written:
                    updated += 1
                    images += written
            except Exception as exc:
                errors.append(f"#{drama_id}: {exc}")
            with _art_refresh_lock:
                _art_refresh.update(
                    done=index,
                    images=images,
                    message=f"刷新 fanart/thumb {index}/{len(ids)}",
                )
        with _art_refresh_lock:
            _art_refresh.update(
                state="done",
                images=images,
                message=f"完成：{updated} 部、{images} 张图"
                + (f"，失败 {len(errors)} 部" if errors else ""),
                errors=errors[-20:],
                finished_at=now_str(),
            )
    except Exception as exc:
        with _art_refresh_lock:
            _art_refresh.update(
                state="error", message=f"刷新异常: {exc}", finished_at=now_str()
            )


@router.get("/art/refresh")
def art_refresh_status():
    with _art_refresh_lock:
        return ok(art=dict(_art_refresh))


@router.post("/art/refresh")
def art_refresh_start(payload: dict | None = Body(None)):
    global _art_refresh
    api = _api()
    db = api.db
    payload = payload or {}
    group = str(payload.get("group") or "")
    ids = [int(i) for i in (payload.get("ids") or [])]
    with _art_refresh_lock:
        if _art_refresh.get("state") == "running":
            fail("刷新任务正在进行中", 409)
        if not ids:
            rows = db.query(
                "SELECT DISTINCT d.id FROM dramas d JOIN episodes e ON e.drama_id=d.id "
                "WHERE e.state='done' AND d.is_duplicate=0"
            )
            ids = [int(r["id"]) for r in rows]
            if group:
                allowed = set(modules_in_group(group))
                ids = [
                    i for i in ids
                    if str((db.get_drama(i) or {"module": ""})["module"] or "") in allowed
                ]
        if not ids:
            return ok(art=dict(_art_refresh), message="没有已下载的条目需要刷新")
        _art_refresh = {
            "state": "running",
            "total": len(ids),
            "done": 0,
            "images": 0,
            "message": f"准备刷新 {len(ids)} 部",
            "errors": [],
            "started_at": now_str(),
            "finished_at": "",
        }
        threading.Thread(
            target=_run_art_refresh, args=(ids,), name="art-refresh", daemon=True
        ).start()
    return ok(art=dict(_art_refresh), message=f"开始刷新 {len(ids)} 部的 fanart 与缩略图")
