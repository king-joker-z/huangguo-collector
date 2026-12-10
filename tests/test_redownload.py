"""已完成分集允许强制重下：重新入队、覆盖旧文件，不丢原有数据。"""
import tempfile
import unittest
from pathlib import Path

from app.db import Database
from app.downloader import DownloadManager
from app.settings import Settings


class RedownloadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = Database(self.root / "test.db")
        self.settings = Settings(self.db)
        self.settings.update({"download_root": str(self.root / "lib")}, group="film")
        # 沙箱 /tmp 是 512M 的 tmpfs，低于默认 3GB 磁盘守卫阈值；本文件测的是重下逻辑，
        # 不是磁盘守卫，故把阈值置 0（磁盘守卫本身由 test_download_state_fix.py 覆盖）。
        self.settings.update({"download_root": str(self.root / "lib"), "min_free_gb": 0})
        self.settings.reload()
        self.downloads = DownloadManager(self.db, self.settings, None)
        self.drama_id, _, _ = self.db.upsert_card({
            "site_id": "ph_re1",
            "module": "ph_creator",
            "title": "Redownload Me",
            "url": "https://x.example.com/view_video.php?viewkey=re1",
            "total_ep": 1,
            "tags": [],
            "badges": [],
            "source": "ph",
        })
        self.db.execute(
            "INSERT INTO episodes(drama_id,ep,state) VALUES(?,1,'pending')", (self.drama_id,)
        )
        self.video = self.root / "existing.mp4"
        self.video.write_bytes(b"old-bytes")
        self.db.set_episode_state(self.drama_id, 1, "done", str(self.video), len(b"old-bytes"))

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def test_done_episode_skip_without_force(self):
        result = self.downloads.enqueue(self.drama_id, [1])
        self.assertEqual(result["queued"], 0)
        self.assertEqual(result["skipped"], 1)

    def test_done_episode_requeued_with_force(self):
        result = self.downloads.enqueue(self.drama_id, [1], force=True)
        self.assertEqual(result["queued"], 1)
        task = self.db.query_one(
            "SELECT state FROM tasks WHERE drama_id=? AND ep=1", (self.drama_id,)
        )
        self.assertEqual(task["state"], "queued")
        episode = self.db.get_episode(self.drama_id, 1)
        self.assertEqual(episode["state"], "queued")
        # 旧文件保留到新文件下载成功后才覆盖，避免失败丢文件
        self.assertTrue(self.video.exists())

    def test_all_scope_includes_done_episodes(self):
        from app import api

        original = api.db
        api.db = self.db
        try:
            self.assertEqual(api._episode_numbers(self.drama_id, "all", []), [1])
        finally:
            api.db = original


if __name__ == "__main__":
    unittest.main()
