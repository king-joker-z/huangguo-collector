"""长任务注册表：把任务状态写进 `jobs` 表，进程重启后还能看到「上次中断」。

审计里的阶段 2：写真/扫描这类任务过去只活在内存里，容器一重建，任务中心就空了，
用户不知道上次是跑完了还是被打断。这里给所有长任务一张统一的表：

- `kind`：任务类别（photo / scan / subtitle / maint），`key`：同类里的子任务（scan / collect …）
- `state` + `progress_json`：统一进度契约的完整快照
- `payload_json`：任务自己的附加信息（队列长度、剧集 id 等）
- 只保留每个 (kind, key) 的最近一次，历史不累积，表最多几十行

写库策略：`publish()` 带节流（默认 1 秒）且状态没变化就不写，避免下载线程
每张图都 commit 一次 SQLite。
"""
from __future__ import annotations

import json
import logging
import threading
import time
from typing import Any, Mapping

from .db import Database, now_str
from .domain.progress import progress_from_job

logger = logging.getLogger(__name__)

ACTIVE_STATES = ("queued", "running")
TABLE_SQL = (
    "CREATE TABLE IF NOT EXISTS jobs("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "kind TEXT NOT NULL, key TEXT NOT NULL, "
    "group_name TEXT NOT NULL DEFAULT '', title TEXT NOT NULL DEFAULT '', "
    "state TEXT NOT NULL DEFAULT 'idle', "
    "progress_json TEXT NOT NULL DEFAULT '{}', payload_json TEXT NOT NULL DEFAULT '{}', "
    "created_at TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT '', "
    "finished_at TEXT NOT NULL DEFAULT '')"
)
INDEX_SQL = "CREATE UNIQUE INDEX IF NOT EXISTS idx_jobs_kind_key ON jobs(kind, key)"


def _parse_json(text: Any, default: Any) -> Any:
    try:
        value = json.loads(text or "")
    except (TypeError, ValueError):
        return default
    return value if isinstance(value, type(default)) else default


class JobRegistry:
    """`jobs` 表的唯一读写入口。所有方法线程安全。"""

    def __init__(self, db: Database) -> None:
        self.db = db
        self.lock = threading.RLock()
        self._last_write: dict[tuple[str, str], float] = {}
        self._last_signature: dict[tuple[str, str], tuple] = {}
        self._ensure()

    def _ensure(self) -> None:
        self.db.execute(TABLE_SQL)
        self.db.execute(INDEX_SQL)

    # ------------------------------------------------------------------ write
    def publish(self, kind: str, key: str, progress: Mapping[str, Any], *,
                title: str = "", group: str = "",
                payload: Mapping[str, Any] | None = None,
                force: bool = False, min_interval: float = 1.0) -> None:
        """写入/更新一条任务快照。相同签名不写，running 期间最多每秒一次。"""
        kind, key = str(kind or "task"), str(key or "default")
        # 统一在入口处过一遍契约：percent/indeterminate/tone/terminal 一律由
        # progress_from_job 重新推导，调用方传半成品也不会写进不一致的进度。
        data = progress_from_job(dict(progress or {})).to_dict()
        state = str(data.get("state") or "idle")
        # B4：签名把「会落库的全部内容」都算进去（state + progress + message +
        # payload）。只要和上次写进去的一模一样就直接短路，避免任务快照每轮
        # 都做一次 INSERT..ON CONFLICT 把 NAS 上的 SQLite 写满。
        payload_json = json.dumps(dict(payload or {}), ensure_ascii=False, sort_keys=True)
        signature = (
            state, data.get("phase"), data.get("done"), data.get("total"),
            data.get("failed"), data.get("percent"), data.get("message"),
            data.get("finished_at"), payload_json,
        )
        stamp = time.monotonic()
        with self.lock:
            if not force and self._last_signature.get((kind, key)) == signature:
                return
            last = self._last_write.get((kind, key), 0.0)
            # 终态必须落库；运行中的高频变化按 min_interval 合并。
            if not force and state in ACTIVE_STATES and stamp - last < min_interval:
                return
            now = now_str()
            finished = str(data.get("finished_at") or ("" if state in ACTIVE_STATES else now))
            self.db.execute(
                "INSERT INTO jobs(kind,key,group_name,title,state,progress_json,payload_json,"
                "created_at,updated_at,finished_at) VALUES(?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(kind,key) DO UPDATE SET "
                "group_name=excluded.group_name, title=excluded.title, state=excluded.state, "
                "progress_json=excluded.progress_json, payload_json=excluded.payload_json, "
                "updated_at=excluded.updated_at, finished_at=excluded.finished_at",
                (
                    kind, key, str(group or ""), str(title or "")[:200], state,
                    json.dumps(data, ensure_ascii=False),
                    payload_json,
                    now, now, finished,
                ),
            )
            self._last_write[(kind, key)] = stamp
            self._last_signature[(kind, key)] = signature

    def mark_interrupted(self, message: str = "进程重启前未完成，已中断") -> int:
        """把上次没跑完的任务标成中断，而不是让它永远停在 running。"""
        rows = self.db.query(
            "SELECT id, kind, key, progress_json FROM jobs WHERE state IN ('queued','running')"
        )
        for row in rows:
            progress = progress_from_job(_parse_json(row["progress_json"], {})).to_dict()
            progress.update(
                state="error", message=message, indeterminate=False, terminal=True,
                tone="bad", finished_at=now_str(),
            )
            self.db.execute(
                "UPDATE jobs SET state='error', progress_json=?, updated_at=?, finished_at=? "
                "WHERE id=?",
                (json.dumps(progress, ensure_ascii=False), now_str(), progress["finished_at"],
                 int(row["id"])),
            )
        if rows:
            logger.warning("任务注册表：%d 条任务在进程重启前未完成，已标记中断", len(rows))
        return len(rows)

    # ------------------------------------------------------------------- read
    @staticmethod
    def _row(row: Any) -> dict:
        job = dict(row)
        job["progress"] = _parse_json(row["progress_json"], {})
        job["payload"] = _parse_json(row["payload_json"], {})
        job.pop("progress_json", None)
        job.pop("payload_json", None)
        return job

    def get(self, kind: str, key: str) -> dict | None:
        row = self.db.query_one(
            "SELECT * FROM jobs WHERE kind=? AND key=?", (str(kind), str(key))
        )
        return self._row(row) if row else None

    def list(self, group: str = "", kind: str = "", limit: int = 50) -> list[dict]:
        limit = max(1, min(int(limit or 50), 200))
        # idle 只是「这个任务还没跑过」的占位，不该出现在「最近任务」里；
        # 否则首次启动/每次正常退出都会留下 4 条空任务，把真正的历史挤掉。
        where: list[str] = ["state<>'idle'"]
        params: list[Any] = []
        if group:
            where.append("group_name=?")
            params.append(str(group))
        if kind:
            where.append("kind=?")
            params.append(str(kind))
        sql = "SELECT * FROM jobs WHERE " + " AND ".join(where)
        sql += " ORDER BY CASE state WHEN 'running' THEN 0 WHEN 'queued' THEN 1 ELSE 2 END, updated_at DESC LIMIT ?"
        params.append(limit)
        return [self._row(row) for row in self.db.query(sql, params)]
