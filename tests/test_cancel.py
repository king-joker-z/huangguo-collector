"""取消下载任务：必须立刻生效，且不会被 worker 改回「下载中」。"""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app.db import Database
from app.downloader import CanceledError, DownloadManager
from app.settings import Settings


class FakeScraper:
    def __init__(self, manager_ref=None):
        self.manager = manager_ref

    def get_playback(self, site_id, ep):
        return {"streams": {"main": "https://x.example.com/i.m3u8"}}

    def cdn_headers(self, payload):
        return {}

    def download_stream(self, payload, site_id, ep, quality, workdir, progress=None,
                        should_cancel=None):
        # 模拟「分片下载途中用户点了取消」
        if self.manager:
            self.manager.cancel(self.task_id)
        workdir = Path(workdir)
        workdir.mkdir(parents=True, exist_ok=True)
        playlist = workdir / "local.m3u8"
        playlist.write_text("#EXTM3U\n#EXT-X-ENDLIST\n", encoding="utf-8")
        return {"playlist": str(playlist), "segments": 1, "duration": 1.0}


class CancelTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = Database(self.root / "test.db")
        self.settings = Settings(self.db)
        self.settings.update({"download_root": str(self.root / "lib")})
        self.settings.reload()
        self.scraper = FakeScraper()
        self.manager = DownloadManager(self.db, self.settings, {"ph": self.scraper})
        self.drama_id, _, _ = self.db.upsert_card({
            "site_id": "ph_c1", "module": "ph_creator", "title": "Cancel Me",
            "url": "https://x.example.com/view_video.php?viewkey=c1",
            "total_ep": 1, "tags": [], "badges": [], "source": "ph",
        })
        self.db.execute(
            "INSERT INTO episodes(drama_id,ep,state) VALUES(?,1,'pending')", (self.drama_id,)
        )

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def _task(self):
        task_id = self.db.upsert_task(self.drama_id, 1, "hevc")
        self.assertIsNotNone(task_id)
        return task_id

    def _episode_state(self):
        return str(self.db.get_episode(self.drama_id, 1)["state"])

    def test_cancel_queued_is_immediate(self):
        task_id = self._task()
        self.assertTrue(self.manager.cancel(task_id))
        self.assertEqual(self.db.get_task(task_id)["state"], "canceled")
        self.assertEqual(self._episode_state(), "pending")

    def test_cancel_downloading_without_ffmpeg_process_is_immediate(self):
        """分片下载阶段没有 ffmpeg 进程，界面也必须马上变成已取消。"""
        task_id = self._task()
        self.db.update_task(task_id, state="downloading")
        self.db.set_episode_state(self.drama_id, 1, "downloading")
        self.assertTrue(self.manager.cancel(task_id))
        self.assertEqual(self.db.get_task(task_id)["state"], "canceled")
        self.assertEqual(self._episode_state(), "pending")

    def test_cancel_twice_is_ok_but_done_task_cannot(self):
        task_id = self._task()
        self.manager.cancel(task_id)
        self.assertTrue(self.manager.cancel(task_id))  # 重复点不算错
        done_id = self._task()
        self.db.update_task(done_id, state="done")
        self.assertFalse(self.manager.cancel(done_id))

    def test_cancel_during_metadata_does_not_resurrect(self):
        """补采详情期间点取消：worker 不能把状态改回 downloading 继续下。"""
        task_id = self._task()

        def slow_metadata(_drama):
            self.manager.cancel(task_id)  # 用户在这段时间点了取消
            return False

        def must_not_download(*args, **kwargs):
            raise AssertionError("已取消的任务不应该进入下载")

        task = self.db.get_task(task_id)
        drama = dict(self.db.get_drama(self.drama_id))
        with mock.patch.object(self.manager, "_ensure_metadata", side_effect=slow_metadata), \
             mock.patch.object(self.manager, "_download_once", side_effect=must_not_download):
            self.manager._process_drama(task_id, task, drama)
        self.assertEqual(self.db.get_task(task_id)["state"], "canceled")
        self.assertEqual(self._episode_state(), "pending")

    def test_cancel_after_stream_download_stops_before_ffmpeg(self):
        task_id = self._task()
        self.db.update_task(task_id, state="downloading")
        self.scraper.manager = self.manager
        self.scraper.task_id = task_id
        drama = dict(self.db.get_drama(self.drama_id))
        episode = dict(self.db.get_episode(self.drama_id, 1))
        with self.assertRaises(CanceledError):
            self.manager._download_once(task_id, drama, episode, "hevc")
        self.assertEqual(self.db.get_task(task_id)["state"], "canceled")


if __name__ == "__main__":
    unittest.main()
