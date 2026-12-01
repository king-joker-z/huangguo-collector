"""定时任务增量扫描：没全量过的模块全量扫并记录，之后只扫最新 1 页。"""
import tempfile
import unittest
from pathlib import Path

from app.db import Database
from app.scan import ScanManager
from app.settings import Settings


class FakeScraper:
    def __init__(self, pages=3):
        self.total_pages = pages
        self.fetched: list[int] = []

    def page_count(self, module, tab):
        return self.total_pages

    def fetch_listing_page(self, module, page, tab):
        self.fetched.append(page)
        return [], 0


class ScanIncrementalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = Database(self.root / "test.db")
        self.settings = Settings(self.db)
        self.settings.update({"download_root": str(self.root / "lib"), "write_nfo": "0"})
        self.settings.reload()

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def _run(self, scraper, incremental=True):
        scan = ScanManager(self.db, self.settings, {"huangguo": scraper})
        started, message = scan.start(["original"], details=False, incremental=incremental)
        self.assertTrue(started, message)
        scan.thread.join(timeout=60)
        return scan

    def test_scan_marks_roundtrip(self):
        self.assertFalse(self.db.has_full_scan("duanju"))
        self.db.mark_scan("duanju", 12, "full", full=True)
        self.assertTrue(self.db.has_full_scan("duanju"))
        first_full = self.db.scan_mark("duanju")["full_at"]
        self.db.mark_scan("duanju", 1, "incremental", full=False)
        mark = self.db.scan_mark("duanju")
        self.assertEqual(mark["full_at"], first_full)
        self.assertEqual(mark["last_pages"], 1)
        self.assertEqual(mark["last_mode"], "incremental")

    def test_first_scheduled_run_is_full_then_incremental(self):
        scraper = FakeScraper(pages=3)
        scan = self._run(scraper)
        self.assertEqual(scraper.fetched, [1, 2, 3])
        self.assertEqual(scan.status()["state"], "done")
        self.assertTrue(self.db.has_full_scan("original"))

    def test_second_scheduled_run_only_reads_first_page(self):
        self._run(FakeScraper(pages=3))
        scraper = FakeScraper(pages=3)
        self._run(scraper)
        self.assertEqual(scraper.fetched, [1])

    def test_manual_full_scan_records_and_next_job_is_incremental(self):
        self._run(FakeScraper(pages=3), incremental=False)
        self.assertTrue(self.db.has_full_scan("original"))
        scraper = FakeScraper(pages=3)
        self._run(scraper)
        self.assertEqual(scraper.fetched, [1])

    def test_capped_scan_does_not_count_as_full(self):
        scan = ScanManager(self.db, self.settings, {"huangguo": FakeScraper(pages=5)})
        scan.start(["original"], details=False, max_pages=2, incremental=False)
        scan.thread.join(timeout=60)
        self.assertFalse(self.db.has_full_scan("original"))


if __name__ == "__main__":
    unittest.main()
