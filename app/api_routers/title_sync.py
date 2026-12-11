"""本地译名同步路由（拆分第十七步）。

`GET /api/local/sync`、`GET /api/local/sync/pending`、`POST /api/local/sync`
与候选检测 / 后台线程整段搬出。
"""
from __future__ import annotations

import logging
import threading

from fastapi import APIRouter, Body, Query

from .. import nfo
from ..api_common import fail, ok
from ..config import modules_in_group
from ..db import now_str

router = APIRouter(tags=["title-sync"])
logger = logging.getLogger(__name__)


def _api():
    from .. import api

    return api


# 把「数据库里已经是中文标题、但本地还是旧名」的条目一键改名同步：改过译名（DB 已中文）
# 但当时没开「译名同步本地文件」，或用更早版本翻译过，本地目录/文件名仍是英文。
# 只处理检测到不一致的条目，不动其它已下载内容。
_local_sync = {
    "state": "idle",
    "total": 0,
    "done": 0,
    "renamed": 0,
    "message": "",
    "errors": [],
    "started_at": "",
    "finished_at": "",
}
_local_sync_lock = threading.Lock()


def _local_sync_candidates(group: str = "") -> list[dict]:
    """本地还是旧名（未同步译名）的条目。

    以前是「先查一遍候选剧，再对每一部 get_drama_detail()」，几千部剧就是几千次
    查询，而且每次 detail 都带全部分集。改成两条批量查询：剧一行一条，
    分集一次取回按剧分组，剩下的只是纯字符串比较，不碰文件系统。
    """
    api = _api()
    db = api.db
    settings = api.settings
    allowed = set(modules_in_group(group)) if group else None
    rows = db.query(
        "SELECT d.* FROM dramas d WHERE d.is_duplicate=0 AND EXISTS ("
        "  SELECT 1 FROM episodes e WHERE e.drama_id=d.id AND e.state='done'"
        "  AND e.file_path<>'')"
    )
    episodes: dict[int, list[dict]] = {}
    for row in db.query(
        "SELECT drama_id, ep, file_path, state FROM episodes "
        "WHERE state='done' AND file_path<>''"
    ):
        episodes.setdefault(int(row["drama_id"]), []).append({
            "ep": int(row["ep"] or 0),
            "file_path": str(row["file_path"] or ""),
            "state": "done",
        })
    found: list[dict] = []
    for row in rows:
        drama = dict(row)
        if allowed and str(drama.get("module") or "") not in allowed:
            continue
        state = nfo.local_name_state(settings, drama, episodes.get(int(drama["id"])) or [])
        if state:
            state["module"] = drama.get("module")
            found.append(state)
    return found


def _run_local_sync(ids: list[int]) -> None:
    global _local_sync
    api = _api()
    db = api.db
    settings = api.settings
    renamed = 0
    errors: list[str] = []
    try:
        for index, drama_id in enumerate(ids, start=1):
            detail = db.get_drama_detail(drama_id)
            try:
                if not detail:
                    continue
                episodes = detail.get("episodes") or []
                updates = nfo.sync_local(settings, detail, episodes)
                for item in updates:
                    db.set_episode_state(
                        drama_id, int(item["ep"]), "done", str(item["path"]),
                        int(item["size"] or 0),
                    )
                    episode = next(
                        (ep for ep in episodes if int(ep.get("ep") or 0) == int(item["ep"])),
                        None,
                    )
                    if episode:
                        episode["file_path"] = item["path"]
                if updates:
                    renamed += 1
            except Exception as exc:
                errors.append(f"#{drama_id}: {exc}")
            with _local_sync_lock:
                _local_sync.update(
                    done=index, renamed=renamed,
                    message=f"同步本地译名 {index}/{len(ids)}",
                )
        with _local_sync_lock:
            _local_sync.update(
                state="done",
                renamed=renamed,
                message=f"完成：同步 {renamed} 部"
                + (f"，失败 {len(errors)} 部" if errors else ""),
                errors=errors[-20:],
                finished_at=now_str(),
            )
    except Exception as exc:
        with _local_sync_lock:
            _local_sync.update(
                state="error", message=f"同步异常: {exc}", finished_at=now_str()
            )


@router.get("/local/sync")
def local_sync_status():
    with _local_sync_lock:
        return ok(local=dict(_local_sync))


@router.get("/local/sync/pending")
def local_sync_pending(group: str = Query("")):
    """列出本地还是旧名（未同步译名）的条目，用于按钮上的数量与列表。"""
    items = _local_sync_candidates(group)
    return ok(
        count=len(items),
        items=[item for item in items[:200]],
    )


@router.post("/local/sync")
def local_sync_start(payload: dict | None = Body(None)):
    global _local_sync
    payload = payload or {}
    group = str(payload.get("group") or "")
    ids = [int(i) for i in (payload.get("ids") or [])]
    with _local_sync_lock:
        if _local_sync.get("state") == "running":
            fail("本地同步任务正在进行中", 409)
        if not ids:
            ids = [int(item["id"]) for item in _local_sync_candidates(group)]
        if not ids:
            return ok(local=dict(_local_sync), message="没有需要同步改名的条目")
        _local_sync = {
            "state": "running",
            "total": len(ids),
            "done": 0,
            "renamed": 0,
            "message": f"准备同步 {len(ids)} 部",
            "errors": [],
            "started_at": now_str(),
            "finished_at": "",
        }
        threading.Thread(
            target=_run_local_sync, args=(ids,), name="local-sync", daemon=True
        ).start()
    return ok(local=dict(_local_sync), message=f"开始同步 {len(ids)} 部的本地文件名")
