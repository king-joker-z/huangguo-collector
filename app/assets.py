"""媒体资产体检：缺海报、缺集封面、绝对路径、重复条目。"""
from __future__ import annotations

import re
import threading
import time
from pathlib import Path

from .covers import cover_missing
from .db import Database
from .settings import Settings

_ABS_PATH = re.compile(r"^[A-Za-z]:[\\/]")
_LOCK = threading.Lock()
_CACHE: dict[str, tuple[float, dict]] = {}
_TTL = 30.0


def _build(db: Database, settings: Settings, group: str) -> dict:
    table = db.scope_table(group)
    rows = db.query(
        f"""SELECT d.id,d.title,d.site_id,d.source,d.module,d.cover_path,
                   d.duplicate_of,d.is_duplicate,d.has_update,
                   (SELECT COUNT(*) FROM episodes e WHERE e.drama_id=d.id AND e.state='done') AS done_ep
            FROM dramas d JOIN {table} s ON s.id=d.id
            ORDER BY d.updated_at DESC"""
    )
    missing_eps: dict[int, int] = {}
    for row in db.query(
        "SELECT drama_id, COUNT(*) AS n FROM episodes "
        "WHERE state='done' AND IFNULL(cover_path,'')='' GROUP BY drama_id"
    ):
        missing_eps[int(row["drama_id"])] = int(row["n"])

    items: list[dict] = []
    summary = {
        "total": len(rows),
        "cover_missing": 0,
        "episode_missing_dramas": 0,
        "episodes_missing": 0,
        "path_invalid": 0,
        "duplicates": 0,
        "gaps_total": 0,
        "items_total": 0,
    }
    for raw in rows:
        row = dict(raw)
        gaps: list[str] = []
        if cover_missing(row):
            gaps.append("cover")
            summary["cover_missing"] += 1
        path_text = str(row["cover_path"] or "")
        if path_text and _ABS_PATH.match(path_text) and not Path(path_text).exists():
            gaps.append("path")
            summary["path_invalid"] += 1
        ep_missing = missing_eps.get(int(row["id"]), 0)
        if ep_missing:
            gaps.append("episode_covers")
            summary["episode_missing_dramas"] += 1
            summary["episodes_missing"] += ep_missing
        if int(row["duplicate_of"] or 0) and not int(row["is_duplicate"] or 0):
            gaps.append("duplicate")
            summary["duplicates"] += 1
        if gaps:
            summary["gaps_total"] += len(gaps)
            items.append({
                "id": int(row["id"]),
                "title": row["title"] or "",
                "site_id": row["site_id"] or "",
                "source": row["source"] or "",
                "module": row["module"] or "",
                "gaps": gaps,
                "episodes_missing": ep_missing,
                "done_ep": int(row["done_ep"] or 0),
            })
    items.sort(key=lambda item: (-len(item["gaps"]), item["title"]))
    summary["items_total"] = len(items)
    return {"ok": True, "summary": summary, "items": items[:300],
            "truncated": len(items) > 300, "generated_at": time.strftime("%Y-%m-%d %H:%M:%S")}


def asset_health(db: Database, settings: Settings, group: str = "", fresh: bool = False) -> dict:
    key = group or "all"
    now = time.time()
    if not fresh:
        with _LOCK:
            hit = _CACHE.get(key)
            if hit and now - hit[0] < _TTL:
                return hit[1]
    data = _build(db, settings, group)
    with _LOCK:
        _CACHE[key] = (now, data)
    return data
