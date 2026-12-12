"""下载并发与漫剧 HLS 分片并发。"""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app.db import Database
from app.downloader import DownloadManager
from app.scraper import Scraper
from app.settings import Settings


class ConcurrencySettingsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "test.db")
        self.settings = Settings(self.db)

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def test_group_scoped_concurrency_does_not_raise_global_pool(self):
        # H06：下载线程池是全局的，只取全局并发设置；某分区调大不抬高全局池。
        self.settings.update({"concurrency": "2"})
        self.settings.update({"concurrency": "10"}, group="duanju")
        self.assertEqual(self.settings.get_max_int("concurrency", 2), 10)
        manager = DownloadManager(self.db, self.settings, None)
        self.assertEqual(manager.configured_workers, 2)
        self.assertEqual(manager.site_limit, 0)

    def test_concurrency_is_capped_at_16(self):
        self.settings.update({"concurrency": "99"})
        manager = DownloadManager(self.db, self.settings, None)
        self.assertEqual(manager.configured_workers, 16)

    def test_group_concurrency_is_promoted_to_global_on_startup(self):
        # 「在分区页设了 10，重启后又退回默认」的回归：历史分区值启动时提升为全局值。
        self.db.set_setting("concurrency", "2")
        self.db.set_setting("film/concurrency", "10")
        settings = Settings(self.db)
        self.assertEqual(settings.get("concurrency"), "10")
        self.assertEqual(settings.get("concurrency", group="film"), "10")
        self.assertEqual(settings.get_scoped_int("concurrency", 1, group=""), 10)
        manager = DownloadManager(self.db, settings, None)
        self.assertEqual(manager.configured_workers, 10)

    def test_legacy_site_concurrency_one_is_migrated(self):
        self.db.set_setting("site_concurrency_migrated", "0")
        self.db.set_setting("site_concurrency", "1")
        self.db.set_setting("duanju/site_concurrency", "1")
        settings = Settings(self.db)
        self.assertEqual(settings.get_max_int("site_concurrency", 0), 0)
        self.assertEqual(self.db.get_settings().get("site_concurrency"), "0")
        self.assertEqual(self.db.get_settings().get("duanju/site_concurrency"), "0")

        # 迁移只做一次；之后用户主动设回 1 不再被覆盖。
        settings.update({"site_concurrency": "1"}, group="duanju")
        settings.reload()
        self.assertEqual(settings.get_max_int("site_concurrency", 0), 1)


class GenericHlsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = Database(self.root / "test.db")
        self.settings = Settings(self.db)
        self.scraper = Scraper(self.db, self.settings)
        self.scraper.SEGMENT_WORKERS = 2
        self.scraper.SEGMENT_BACKOFF = 0

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def test_aes128_segments_are_downloaded_concurrently(self):
        playlist = """#EXTM3U
#EXT-X-VERSION:3
#EXT-X-KEY:METHOD=AES-128,URI="https://cdn.test/key",IV=0x00112233445566778899aabbccddeeff
#EXT-X-TARGETDURATION:6
#EXTINF:5.0,
seg0.ts
#EXTINF:5.0,
seg1.ts
#EXT-X-ENDLIST
"""
        self.scraper.http.get_text = mock.Mock(return_value=playlist)

        def fake_fetch(url, target, headers, encrypted=False):
            if url.endswith("/key"):
                target.write_bytes(b"k" * 16)
            else:
                target.write_bytes(b"\x47" + b"\x00" * 187)
            return True, ""

        progress = []
        with mock.patch.object(self.scraper, "_fetch_segment", side_effect=fake_fetch):
            info = self.scraper.download_stream(
                {"streams": {"main": "https://cdn.test/index.m3u8"}},
                "manju_test", 1, "h264", self.root / "segs",
                progress=lambda done, total, size: progress.append((done, total)),
            )
        workdir = self.root / "segs"
        local = (workdir / "local.m3u8").read_text(encoding="utf-8")
        self.assertIn('#EXT-X-KEY:METHOD=AES-128,URI="key.ts"', local)
        self.assertIn("seg_00001.ts", local)
        self.assertEqual((workdir / "key.ts").stat().st_size, 16)
        self.assertEqual(info["segments"], 2)
        self.assertEqual(progress[-1], (2, 2))


if __name__ == "__main__":
    unittest.main()
