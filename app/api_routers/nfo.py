"""NFO / 海报重建路由（拆分第十五步）。

`/api/nfo/rebuild` 的读写与后台线程整段搬出。
"""
from __future__ import annotations

import logging
import threading

from fastapi import APIRouter, Body

from .. import nfo
from ..api_common import fail, ok
from ..config import modules_in_group
from ..db import now_str

router = APIRouter(tags=["nfo"])
logger = logging.getLogger(__name__)


def _api():
    from .. import api

    return api


_nfo_rebuild = {
    "state": "idle",
    "total": 0,
    "done": 0,
    "message": "",
    "errors": [],
    "started_at": "",
    "finished_at": "",
}
_nfo_rebuild_lock = threading.Lock()
_nfo_stop = threading.Event()
_nfo_thread: threading.Thread | None = None


def _run_nfo_rebuild(ids: list[int]) -> None:
    global _nfo_rebuild
    api = _api()
    db = api.db
    settings = api.settings
    rebuilt = 0
    errors: list[str] = []
    stopped = False
    try:
        for index, drama_id in enumerate(ids, start=1):
            if _nfo_stop.is_set():
                stopped = True
                break
            detail = db.get_drama_detail(drama_id)
            if not detail:
                continue
            try:
                episodes = detail.get("episodes") or []
                if not any(ep.get("state") == "done" for ep in episodes):
                    continue
                # 先把目录/视频按当前命名（演员目录、译名）改名到位，再生成刮削文件
                for item in nfo.relayout_title(settings, detail, episodes):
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
                folder = nfo.show_folder(settings, detail)
                folder.mkdir(parents=True, exist_ok=True)
                # 清理旧产物：poster / fanart 全部重生成；电影模式删掉
                # 旧的 movie.nfo（新命名与视频同名）
                for name in ("poster.jpg", "fanart.jpg"):
                    (folder / name).unlink(missing_ok=True)
                if nfo.is_movie(detail):
                    (folder / "movie.nfo").unlink(missing_ok=True)
                nfo.write_art(settings, detail, force=True)
                nfo.write_show_nfo(settings, detail, episodes)
                for episode in episodes:
                    if episode.get("state") == "done":
                        nfo.write_episode_nfo(settings, detail, episode)
                rebuilt += 1
            except Exception as exc:
                errors.append(f"#{drama_id}: {exc}")
            with _nfo_rebuild_lock:
                _nfo_rebuild.update(
                    done=index,
                    message=f"重建刮削文件 {index}/{len(ids)}",
                )
        with _nfo_rebuild_lock:
            _nfo_rebuild.update(
                # 全部失败不能算 done（前端按 state 判定成功），有成功才算完成。
                state="canceled" if stopped else ("error" if errors and not rebuilt else "done"),
                message=(f"已停止：重建 {rebuilt} 部" if stopped else f"完成：重建 {rebuilt} 部")
                + (f"，失败 {len(errors)} 部" if errors else ""),
                errors=errors[-20:],
                finished_at=now_str(),
            )
    except Exception as exc:
        with _nfo_rebuild_lock:
            _nfo_rebuild.update(
                state="error", message=f"重建异常: {exc}", finished_at=now_str()
            )
    finally:
        db.close_thread_read_conn()


def stop_nfo_rebuild() -> bool:
    """停止 NFO/海报重建；供 API 与 shutdown 共用。"""
    global _nfo_thread
    with _nfo_rebuild_lock:
        if _nfo_rebuild.get("state") != "running":
            return False
        _nfo_stop.set()
        _nfo_rebuild["stopping"] = True
        _nfo_rebuild["message"] = "正在停止重建…"
        thread = _nfo_thread
    if thread and thread.is_alive():
        thread.join(timeout=3.0)
    return True


@router.get("/nfo/rebuild")
def nfo_rebuild_status():
    with _nfo_rebuild_lock:
        return ok(rebuild=dict(_nfo_rebuild))


@router.post("/nfo/rebuild/stop")
def nfo_rebuild_stop():
    stopped = stop_nfo_rebuild()
    with _nfo_rebuild_lock:
        return ok(rebuild=dict(_nfo_rebuild),
                  message="正在停止重建" if stopped else "当前没有运行中的重建任务")


@router.post("/nfo/rebuild")
def nfo_rebuild_start(payload: dict | None = Body(None)):
    global _nfo_rebuild, _nfo_thread
    api = _api()
    db = api.db
    payload = payload or {}
    group = str(payload.get("group") or "")
    ids = [int(i) for i in (payload.get("ids") or [])]
    with _nfo_rebuild_lock:
        if _nfo_rebuild.get("state") == "running":
            fail("重建任务正在进行中", 409)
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
            return ok(rebuild=dict(_nfo_rebuild), message="没有已下载的剧集需要重建")
        _nfo_rebuild = {
            "state": "running",
            "total": len(ids),
            "done": 0,
            "message": f"准备重建 {len(ids)} 部",
            "errors": [],
            "started_at": now_str(),
            "finished_at": "",
        }
        _nfo_stop.clear()
        _nfo_thread = threading.Thread(
            target=_run_nfo_rebuild, args=(ids,), name="nfo-rebuild", daemon=True
        )
        _nfo_thread.start()
    return ok(rebuild=dict(_nfo_rebuild), message=f"开始重建 {len(ids)} 部的 NFO 与海报")
