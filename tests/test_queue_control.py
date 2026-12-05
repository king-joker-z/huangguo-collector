"""v1.14 新增能力：单任务暂停、队列置顶、资产体检聚合。"""
import tempfile
import unittest
from pathlib import Path

from app.assets import asset_health
from app.db import Database
from app.downloader import DownloadManager
from app.settings import Settings


class QueueControlTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = Database(self.root / "test.db")
        self.settings = Settings(self.db)
        self.settings.update({"download_root": str(self.root / "lib")})
        self.settings.reload()
        self.manager = DownloadManager(self.db, self.settings, {})
        self.drama_id, _, _ = self.db.upsert_card({
            "site_id": "queue_c1", "module": "duanju", "title": "队列测试",
            "url": "https://example/v/1", "cover_url": "", "score": 8.0,
            "total_ep": 3, "views": "", "tags": [], "badges": [],
        })
        self.db.apply_detail("queue_c1", {
            "title": "队列测试", "description": "", "cover_url": "", "score": 8.0,
            "total_ep": 3, "author": "", "status_text": "", "views": "",
            "premiered": "", "duration_text": "", "category_text": "", "tags": [],
            "year": 2026,
            "episodes": [
                {"ep": n, "site_video_id": f"v{n}", "title": f"第{n}集",
                 "synopsis": "", "duration": 60, "cover_url": ""} for n in (1, 2, 3)
            ],
        })

    def tearDown(self):
        self.manager.shutdown()
        self.db.conn.close()
        self.tmp.cleanup()

    def test_pause_queued_task_marks_paused(self):
        task_id = self.db.upsert_task(self.drama_id, 1, "hevc")
        self.assertTrue(self.manager.pause_task(task_id))
        task = self.db.get_task(task_id)
        self.assertEqual(task["state"], "paused")
        self.assertEqual(self.db.get_episode(self.drama_id, 1)["state"], "pending")

    def test_bump_moves_queued_task_to_front(self):
        first = self.db.upsert_task(self.drama_id, 1, "hevc")
        second = self.db.upsert_task(self.drama_id, 2, "hevc")
        self.assertEqual(self.db.get_task(second)["priority"], 0)
        self.assertTrue(self.manager.bump(second))
        self.assertEqual(self.db.get_task(second)["priority"], 100)
        tasks = self.db.list_tasks(["queued"], limit=10)
        self.assertEqual(int(tasks[0]["id"]), second)
        self.assertEqual(int(tasks[1]["id"]), first)

    def test_asset_health_reports_missing_covers(self):
        self.db.set_episode_state(self.drama_id, 1, "done")
        data = asset_health(self.db, self.settings, "duanju", fresh=True)
        self.assertTrue(data["ok"])
        self.assertGreaterEqual(data["summary"]["cover_missing"], 1)
        self.assertGreaterEqual(data["summary"]["episodes_missing"], 1)
        self.assertTrue(any(item["id"] == self.drama_id for item in data["items"]))


if __name__ == "__main__":
    unittest.main()
