"""统一任务接口的契约测试（阶段 2）。

防止三件事回归：
1. `/api/jobs` 的 `tasks` 字段结构变了前端却不知道（审计 5.3：没有 API 契约测试）；
2. `/api/task-center` 的 `recent` 丢了，任务中心「重启后仍可查」就失效；
3. 写真四条任务的状态优先级映射退回「只看采集」。
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app import api
from app.db import Database
from app.downloader import DownloadManager
from app.photos import PhotoManager
from app.settings import Settings

TASK_KEYS = {"id", "kind", "key", "group_name", "title", "state", "progress", "payload",
             "created_at", "updated_at", "finished_at"}
PROGRESS_KEYS = {"state", "done", "total", "unit", "failed", "percent", "indeterminate",
                 "terminal", "tone", "message", "finished_at"}


class Stub:
    def __init__(self, data=None, rows=None):
        self.data = data or {"state": "idle"}
        self.rows = rows or []

    def status(self):
        return dict(self.data)

    def list(self, limit=30, kind=""):
        return list(self.rows)


class JobApiContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        root = Path(self.tmp.name)
        self.db = Database(root / "api.db")
        self.settings = Settings(self.db)
        self.settings.update({"download_root": str(root / "lib"), "photo_workers": "1"})
        self.settings.reload()
        self.photos = PhotoManager(self.db, self.settings)
        self.photos.cover_dir = root / "covers"
        self.photos.cover_dir.mkdir(parents=True, exist_ok=True)
        self.downloads = DownloadManager(self.db, self.settings, {})
        self.patches = [
            mock.patch.object(api, "db", self.db),
            mock.patch.object(api, "settings", self.settings),
            mock.patch.object(api, "photos", self.photos),
            mock.patch.object(api, "downloads", self.downloads),
            mock.patch.object(api, "subtitles", Stub({"state": "idle", "counts": {}})),
            mock.patch.object(api, "jobs", Stub(rows=[])),
            mock.patch.object(api, "scan", Stub({"state": "idle"})),
            mock.patch.object(api, "images", Stub({"state": "idle"})),
            mock.patch.object(api, "scheduler", Stub({"backup": {}})),
        ]
        for patcher in self.patches:
            patcher.start()

    def tearDown(self) -> None:
        for patcher in reversed(self.patches):
            patcher.stop()
        self.photos.shutdown()
        self.db.conn.close()
        self.tmp.cleanup()

    def test_jobs_endpoint_returns_unified_tasks(self):
        self.photos.registry.publish(
            "photo", "scan",
            {"state": "running", "phase": "list", "done": 3, "total": None, "unit": "页",
             "failed": 0, "message": "扫描分类", "finished_at": ""},
            title="扫描写真分类", group="photo", payload={"queue": 0}, force=True,
        )
        payload = api.jobs_list(limit=20, kind="", group="")
        self.assertIn("tasks", payload)
        tasks = payload["tasks"]
        self.assertEqual(len(tasks), 1)
        task = tasks[0]
        self.assertTrue(TASK_KEYS.issubset(task.keys()), TASK_KEYS - task.keys())
        self.assertEqual(task["kind"], "photo")
        self.assertEqual(task["key"], "scan")
        self.assertEqual(task["state"], "running")
        self.assertTrue(PROGRESS_KEYS.issubset(task["progress"].keys()),
                        PROGRESS_KEYS - task["progress"].keys())
        self.assertTrue(task["progress"]["indeterminate"])
        self.assertIsNone(task["progress"]["percent"])
        # 旧的维护任务列表还在（前端 /jobs/{id} 依赖）
        self.assertIn("jobs", payload)

    def test_task_center_exposes_recent_and_photo_priority(self):
        self.photos.registry.publish(
            "photo", "tag",
            {"state": "done", "done": 10, "total": 10, "unit": "本", "percent": 100,
             "finished_at": "2026-12-10 10:00:00"},
            title="同步写真标签", group="photo", force=True,
        )
        with self.photos.lock:
            self.photos.scan_job.update(state="running", done=5, total=None, unit="页",
                                        message="扫描分类")
        payload = api.task_center(group="photo")
        self.assertTrue(payload["recent"])
        self.assertTrue({"state", "title", "progress"} .issubset(payload["recent"][0].keys()))
        # P0-4：扫描在跑时，写真卡片必须显示扫描，而不是「采集空闲」
        self.assertEqual(payload["summary"]["photo_state"], "running")
        self.assertEqual(payload["summary"]["photo_kind"], "scan")
        self.assertEqual(payload["summary"]["photo_label"], "扫描")


if __name__ == "__main__":
    unittest.main()
