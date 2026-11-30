"""媒体库「未下载」筛选：正在下载/排队的条目不算未下载。"""
import tempfile
import unittest
from pathlib import Path

from app.db import Database
from app.settings import Settings


class DownloadFilterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "test.db")
        self.settings = Settings(self.db)
        self.idle_id, _, _ = self.db.upsert_card({
            "site_id": "ph_f1", "module": "ph_creator", "title": "Idle One",
            "url": "https://x.example.com/view_video.php?viewkey=f1",
            "total_ep": 1, "tags": [], "badges": [], "source": "ph",
        })
        self.busy_id, _, _ = self.db.upsert_card({
            "site_id": "ph_f2", "module": "ph_creator", "title": "Busy One",
            "url": "https://x.example.com/view_video.php?viewkey=f2",
            "total_ep": 1, "tags": [], "badges": [], "source": "ph",
        })
        self.db.execute(
            "INSERT INTO episodes(drama_id,ep,state) VALUES(?,1,'pending')", (self.busy_id,)
        )
        self.db.upsert_task(self.busy_id, 1, "hevc")

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def _ids(self, status):
        rows = self.db.list_dramas(status=status, group="film")
        items = rows.get("items") if isinstance(rows, dict) else rows
        return {int(item["id"]) for item in items}

    def test_none_excludes_active_tasks(self):
        self.assertEqual(self._ids("none"), {self.idle_id})

    def test_downloading_contains_active(self):
        self.assertEqual(self._ids("downloading"), {self.busy_id})


if __name__ == "__main__":
    unittest.main()
