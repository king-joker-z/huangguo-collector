"""后台维护任务：单剧重采等长操作不再阻塞页面请求。"""
from __future__ import annotations

import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from .covers import recollect_drama
from .db import Database, now_str
from .settings import Settings

logger = logging.getLogger(__name__)

# 维护任务只存内存时，满 100 条会按先进先出挤掉运行中的任务，任务中心
# 里正在跑的任务凭空消失，重启后也全部丢失（I02）。改为存在数据库里：
# 运行中 / 排队中的任务永不淘汰；超过上限时只删最旧的已完成/已失败记录。
MAX_JOBS = 100
_ACTIVE_STATES = ("queued", "running")


class JobManager:
    """持久化维护任务队列：记录落库，重启后仍在，运行中的任务不会被淘汰。

    只承载“点一下等很久”的维护动作（目前是单剧重采）；下载/字幕/补图
    仍由各自的管理器负责，任务中心会把它们聚合到一起展示。
    """

    def __init__(self, db: Database, settings: Settings, scrapers,
                 mark_interrupted: bool = True) -> None:
        self.db = db
        self.settings = settings
        self.scrapers = scrapers or {}
        self.lock = threading.RLock()
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="maint-job")
        self._ensure_table()
        # 模块隔离：import 阶段不写库（否则 openapi 导出/测试/第二个进程都会把
        # 正在跑的任务标成中断）。运行期由 lifespan 显式调用 mark_interrupted()。
        if mark_interrupted:
            self._mark_interrupted()

    def mark_interrupted(self) -> None:
        """把上次进程没跑完的任务标中断；由 lifespan 在启动时调用。"""
        self._mark_interrupted()

    # ------------------------------------------------------------ persistence
    def _ensure_table(self) -> None:
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS maint_jobs("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, "
            "title TEXT NOT NULL DEFAULT '', drama_id INTEGER NOT NULL DEFAULT 0, "
            "state TEXT NOT NULL DEFAULT 'queued', progress INTEGER NOT NULL DEFAULT 0, "
            "message TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '', "
            "logs TEXT NOT NULL DEFAULT '[]', result TEXT NOT NULL DEFAULT '{}', "
            "created_at TEXT NOT NULL DEFAULT '', started_at TEXT NOT NULL DEFAULT '', "
            "finished_at TEXT NOT NULL DEFAULT '')"
        )

    @staticmethod
    def _row_to_job(row) -> dict:
        job = dict(row)
        try:
            job["logs"] = json.loads(row["logs"] or "[]")
        except (ValueError, TypeError):
            job["logs"] = []
        try:
            job["result"] = json.loads(row["result"] or "{}")
        except (ValueError, TypeError):
            job["result"] = {}
        return job

    def _mark_interrupted(self) -> None:
        """上次进程没跑完的任务：状态停在 running 是假象，记成 error 留档，
        而不是悄悄消失或下次启动被当成还在跑。"""
        rows = self.db.query(
            "SELECT id FROM maint_jobs WHERE state IN ('queued','running')"
        )
        for row in rows:
            self.db.execute(
                "UPDATE maint_jobs SET state='error', error='进程重启前未完成', "
                "message='进程重启前未完成', finished_at=? WHERE id=?",
                (now_str(), int(row["id"])),
            )
        if rows:
            logger.warning("维护任务 %d 条在进程重启前未完成，已标记中断", len(rows))

    def _new(self, kind: str, title: str, drama_id: int = 0, **extra: Any) -> dict:
        with self.lock:
            cursor = self.db.execute(
                "INSERT INTO maint_jobs(kind,title,drama_id,state,progress,message,"
                "error,logs,result,created_at,started_at,finished_at) "
                "VALUES(?,?,?,?,0,'排队中','','[]','{}',?,'','')",
                (kind, title, int(drama_id or 0), "queued", now_str()),
            )
            job_id = int(cursor.lastrowid)
            job = self.get(job_id) or {
                "id": job_id, "kind": kind, "title": title,
                "drama_id": int(drama_id or 0), "state": "queued", "progress": 0,
                "message": "排队中", "error": "", "logs": [], "result": {},
                "created_at": now_str(), "started_at": "", "finished_at": "",
            }
            job.update(extra)
            self._prune()
            return dict(job)

    def _prune(self) -> None:
        """只淘汰已完成/已失败的旧记录；运行中与排队中的任务永不淘汰，
        哪怕总数超过上限——任务中心正在跑的任务不能消失。"""
        with self.lock:
            row = self.db.query_one("SELECT COUNT(*) AS n FROM maint_jobs")
            total = int(row["n"] or 0) if row else 0
            if total <= MAX_JOBS:
                return
            over = total - MAX_JOBS
            stale = self.db.query(
                "SELECT id FROM maint_jobs WHERE state IN ('done','error') "
                "ORDER BY id ASC LIMIT ?",
                (over,),
            )
            if not stale:
                return
            ids = [int(r["id"]) for r in stale]
            placeholders = ",".join("?" for _ in ids)
            self.db.execute(
                f"DELETE FROM maint_jobs WHERE id IN ({placeholders})", ids
            )

    def _log(self, job_id: int, message: str, level: str = "info") -> None:
        line = f"{time.strftime('%H:%M:%S')} {message}"
        with self.lock:
            job = self.get(job_id)
            if not job:
                return
            logs = list(job.get("logs") or [])
            logs.append({"at": now_str(), "level": level, "message": message})
            self.db.execute(
                "UPDATE maint_jobs SET logs=?, message=? WHERE id=?",
                (json.dumps(logs[-200:], ensure_ascii=False), message, int(job_id)),
            )
        (logger.warning if level == "error" else logger.info)("维护任务 #%s %s", job_id, line)

    def _update(self, job_id: int, **fields: Any) -> None:
        if not fields:
            return
        columns = {
            "state", "progress", "message", "error", "started_at", "finished_at",
        }
        sets: list[str] = []
        params: list[Any] = []
        result = fields.pop("result", None)
        if result is not None:
            sets.append("result=?")
            params.append(json.dumps(result, ensure_ascii=False))
        for key, value in fields.items():
            if key in columns:
                sets.append(f"{key}=?")
                params.append(value)
        if not sets:
            return
        with self.lock:
            params.append(int(job_id))
            self.db.execute(
                f"UPDATE maint_jobs SET {', '.join(sets)} WHERE id=?", params
            )
            self._prune()

    def get(self, job_id: int) -> dict | None:
        row = self.db.query_one("SELECT * FROM maint_jobs WHERE id=?", (int(job_id),))
        return self._row_to_job(row) if row else None

    def list(self, limit: int = 50, kind: str = "") -> list[dict]:
        limit = max(1, min(int(limit or 50), 100))
        if kind:
            rows = self.db.query(
                "SELECT * FROM maint_jobs WHERE kind=? ORDER BY id DESC LIMIT ?",
                (kind, limit),
            )
        else:
            rows = self.db.query(
                "SELECT * FROM maint_jobs ORDER BY id DESC LIMIT ?", (limit,)
            )
        return [self._row_to_job(row) for row in rows]

    def active(self) -> list[dict]:
        """正在跑/排队的任务：任务中心用它判断“有没有进行中的维护任务”。"""
        rows = self.db.query(
            "SELECT * FROM maint_jobs WHERE state IN ('queued','running') ORDER BY id DESC"
        )
        return [self._row_to_job(row) for row in rows]

    def start_recollect(self, drama_id: int, force: bool = True) -> dict:
        row = self.db.get_drama(drama_id)
        if not row:
            raise KeyError("剧集不存在")
        # 同一剧已在排队/重采时直接复用那条任务，避免双击/多标签并发重采同一剧
        # （会重复抓详情、重复写封面文件产生竞态）。
        existing = self.db.query_one(
            "SELECT id FROM maint_jobs WHERE kind='recollect' AND drama_id=? "
            "AND state IN ('queued','running') ORDER BY id DESC LIMIT 1",
            (int(drama_id),),
        )
        if existing:
            job = self.get(int(existing["id"]))
            if job:
                return job
        job = self._new("recollect", str(row["title"] or f"剧集 {drama_id}"), drama_id)
        self.pool.submit(self._run_recollect, int(job["id"]), int(drama_id), bool(force))
        return job

    def _run_recollect(self, job_id: int, drama_id: int, force: bool) -> None:
        self._update(job_id, state="running", started_at=now_str(), progress=5)
        self._log(job_id, "开始重采详情、海报与分集封面")

        def progress(percent: int, message: str) -> None:
            # P0-5：阶段变成可读的文案，前端任务中心能显示进度条而不是三步跳。
            self._update(job_id, progress=max(5, min(99, int(percent))), message=str(message)[:160])
            self._log(job_id, str(message))

        try:
            result = recollect_drama(
                self.db, self.settings, self.scrapers, drama_id,
                force=force, progress=progress,
            )
            if not result.get("ok"):
                self._update(job_id, state="error", error=str(result.get("error") or "重采失败"),
                             finished_at=now_str(), progress=100, result=result)
                self._log(job_id, f"重采失败：{result.get('error')}", "error")
                return
            self._update(job_id, state="done", progress=100, result=result, finished_at=now_str(),
                         message="重采完成")
            self._log(
                job_id,
                f"重采完成：海报{'已更新' if result.get('cover') else '未更新'}，"
                f"集封面 +{result.get('episodes_saved') or 0}，失败 {result.get('episodes_failed') or 0}",
            )
        except Exception as exc:
            logger.exception("维护任务 #%s 异常", job_id)
            self._update(job_id, state="error", error=str(exc)[:300], finished_at=now_str(), progress=100)
            self._log(job_id, f"重采异常：{exc}", "error")

    def shutdown(self) -> None:
        self.pool.shutdown(wait=False, cancel_futures=True)
