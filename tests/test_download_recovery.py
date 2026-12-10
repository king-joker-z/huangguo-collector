"""下载任务的异常兜底：worker 不能把异常吞掉，任务必须落成 failed。"""
import tempfile
import threading
import time
import unittest
from pathlib import Path

from app.db import Database
from app.downloader import DownloadManager
from app.settings import Settings


class WorkerFailureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = Database(self.root / "test.db")
        self.settings = Settings(self.db)
        # 沙箱 /tmp 是 512M 的 tmpfs，低于默认 3GB 磁盘守卫阈值；本文件测的是 worker 兜底，
        # 不是磁盘守卫，故把阈值置 0（磁盘守卫本身由 test_download_state_fix.py 覆盖）。
        self.settings.update({"download_root": str(self.root / "lib"), "min_free_gb": 0})
        self.settings.reload()
        self.manager = DownloadManager(self.db, self.settings, {})
        self.drama_id, _, _ = self.db.upsert_card({
            "site_id": "fail_c1", "module": "duanju", "title": "异常测试",
            "url": "https://example/v/1", "cover_url": "", "score": 8.0,
            "total_ep": 2, "views": "", "tags": [], "badges": [],
        })
        self.db.apply_detail("fail_c1", {
            "title": "异常测试", "description": "", "cover_url": "", "score": 8.0,
            "total_ep": 2, "author": "", "status_text": "", "views": "",
            "premiered": "", "duration_text": "", "category_text": "", "tags": [],
            "year": 2026,
            "episodes": [
                {"ep": 1, "site_video_id": "v1", "title": "第1集",
                 "synopsis": "", "duration": 60, "cover_url": ""},
                {"ep": 2, "site_video_id": "v2", "title": "第2集",
                 "synopsis": "", "duration": 60, "cover_url": ""},
            ],
        })

    def tearDown(self):
        self.manager.shutdown()
        self.db.conn.close()
        self.tmp.cleanup()

    def _running_task(self, ep=1):
        task_id = self.db.upsert_task(self.drama_id, ep, "hevc", force=True)
        self.db.update_task(task_id, state="downloading", progress=42)
        self.db.set_episode_state(self.drama_id, ep, "downloading")
        return task_id

    def test_fail_task_marks_task_and_episode(self):
        task_id = self._running_task()
        self.manager._fail_task(task_id, "内部异常：boom")
        task = self.db.get_task(task_id)
        self.assertEqual(task["state"], "failed")
        self.assertIn("boom", task["error"])
        self.assertEqual(self.db.get_episode(self.drama_id, 1)["state"], "failed")

    def test_worker_catches_process_exception(self):
        task_id = self._running_task(ep=2)

        def boom(_task_id):
            raise RuntimeError("worker burst")

        self.manager._process = boom  # type: ignore[method-assign]
        self.manager.queue.put(task_id)
        thread = threading.Thread(target=self.manager._worker_loop, daemon=True)
        thread.start()
        deadline = time.time() + 3
        while time.time() < deadline:
            if self.db.get_task(task_id)["state"] == "failed":
                break
            time.sleep(0.05)
        self.manager.stop_event.set()
        thread.join(timeout=2)
        task = self.db.get_task(task_id)
        self.assertEqual(task["state"], "failed")
        self.assertIn("worker burst", task["error"])
        self.assertEqual(self.db.get_episode(self.drama_id, 2)["state"], "failed")


if __name__ == "__main__":
    unittest.main()
