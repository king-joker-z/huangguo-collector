"""后台维护任务：单剧重采等长操作不再阻塞页面请求。"""
from __future__ import annotations

import logging
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from .covers import recollect_drama
from .db import Database, now_str
from .settings import Settings

logger = logging.getLogger(__name__)


class JobManager:
    """轻量内存任务队列：最多保留 100 条，重启即清空。

    只承载“点一下等很久”的维护动作（目前是单剧重采）；下载/字幕/补图
    仍由各自的管理器负责，任务中心会把它们聚合到一起展示。
    """

    def __init__(self, db: Database, settings: Settings, scrapers) -> None:
        self.db = db
        self.settings = settings
        self.scrapers = scrapers or {}
        self.lock = threading.RLock()
        self.jobs: OrderedDict[int, dict] = OrderedDict()
        self.seq = 0
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="maint-job")

    def _new(self, kind: str, title: str, drama_id: int = 0, **extra: Any) -> dict:
        with self.lock:
            self.seq += 1
            job = {
                "id": self.seq,
                "kind": kind,
                "title": title,
                "drama_id": int(drama_id or 0),
                "state": "queued",
                "progress": 0,
                "message": "排队中",
                "error": "",
                "logs": [],
                "result": {},
                "created_at": now_str(),
                "started_at": "",
                "finished_at": "",
            }
            job.update(extra)
            self.jobs[self.seq] = job
            while len(self.jobs) > 100:
                self.jobs.popitem(last=False)
            return dict(job)

    def _log(self, job_id: int, message: str, level: str = "info") -> None:
        line = f"{time.strftime('%H:%M:%S')} {message}"
        with self.lock:
            job = self.jobs.get(job_id)
            if not job:
                return
            job["logs"].append({"at": now_str(), "level": level, "message": message})
            job["logs"] = job["logs"][-200:]
            job["message"] = message
        (logger.warning if level == "error" else logger.info)("维护任务 #%s %s", job_id, line)

    def _update(self, job_id: int, **fields: Any) -> None:
        with self.lock:
            job = self.jobs.get(job_id)
            if job:
                job.update(fields)

    def get(self, job_id: int) -> dict | None:
        with self.lock:
            job = self.jobs.get(int(job_id))
            return dict(job) if job else None

    def list(self, limit: int = 50, kind: str = "") -> list[dict]:
        with self.lock:
            rows = [dict(job) for job in reversed(self.jobs.values())
                    if not kind or job.get("kind") == kind]
        return rows[: max(1, min(int(limit or 50), 100))]

    def start_recollect(self, drama_id: int, force: bool = True) -> dict:
        row = self.db.get_drama(drama_id)
        if not row:
            raise KeyError("剧集不存在")
        job = self._new("recollect", str(row["title"] or f"剧集 {drama_id}"), drama_id)
        self.pool.submit(self._run_recollect, int(job["id"]), int(drama_id), bool(force))
        return job

    def _run_recollect(self, job_id: int, drama_id: int, force: bool) -> None:
        self._update(job_id, state="running", started_at=now_str(), progress=5)
        self._log(job_id, "开始重采详情、海报与分集封面")
        try:
            self._update(job_id, progress=30)
            result = recollect_drama(self.db, self.settings, self.scrapers, drama_id, force=force)
            if not result.get("ok"):
                self._update(job_id, state="error", error=str(result.get("error") or "重采失败"),
                             finished_at=now_str(), progress=100, result=result)
                self._log(job_id, f"重采失败：{result.get('error')}", "error")
                return
            self._update(job_id, state="done", progress=100, result=result, finished_at=now_str())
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
