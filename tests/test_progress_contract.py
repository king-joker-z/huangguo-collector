"""进度契约与四个 P0 修复的回归测试（不联网）。

覆盖：
1. 契约本身：running 永远 < 100%、failed 单独计数、未知总量 → indeterminate；
2. P0-1：扫描总量未知时条是 indeterminate，且「已扫页数」随翻页上涨；
3. P0-2：采集时 current 会随套图变化，当前本图片张数递增；
4. P0-3：标签有失败时 done 只计成功、failed 单独计、终态 partial；
5. P0-4：任务中心状态映射按 scan > collect > merge > tag 取值。
"""
from __future__ import annotations

import io
import tempfile
import threading
import time
import unittest
from pathlib import Path

from PIL import Image

from app.db import Database
from app.domain.progress import Progress, progress_from_job
from app.photos import PhotoManager, photo_progress_summary
from app.settings import Settings


def wait_until(predicate, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.03)
    return False


def _jpeg() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (160, 240), (90, 120, 140)).save(buf, "JPEG", quality=80)
    return buf.getvalue()


class GatedListing:
    """两个分类页：第 2 页卡在 gate 上，方便在「扫描进行中」断言进度。"""

    source = "xiuren"
    site_base = "https://example.test"

    def __init__(self) -> None:
        self.gate = threading.Event()
        self.page2_started = threading.Event()

    def fetch_nav(self):
        return [{"key": "cat", "parent_key": "", "label": "测试分类",
                 "url": "/cat", "kind": "channel", "sort": 0}]

    def fetch_listing(self, url: str, page: int = 1):
        if page == 1:
            return ([{"source": "xiuren", "site_id": "set/a", "title": "套图 A",
                      "url": "https://example.test/set/a", "cover_url": "",
                      "published_at": "2026-12-01", "tags": [], "total_images": 0}], 2, 2)
        self.page2_started.set()
        self.gate.wait(10)
        return ([{"source": "xiuren", "site_id": "set/b", "title": "套图 B",
                  "url": "https://example.test/set/b", "cover_url": "",
                  "published_at": "2026-12-01", "tags": [], "total_images": 0}], 2, 2)

    def fetch_detail(self, url: str):
        return {"source": "xiuren", "site_id": url.rsplit("/", 1)[-1], "title": "套图",
                "url": url, "cover_url": "", "published_at": "", "tags": [], "total_images": 0,
                "images": []}


class SlowDownload:
    """下载很慢，方便在「采集中」断言 current / current_done。"""

    source = "xiuren"
    site_base = "https://example.test"

    def fetch_nav(self):
        return [{"key": "cat", "parent_key": "", "label": "测试分类",
                 "url": "/cat", "kind": "channel", "sort": 0}]

    def fetch_listing(self, url: str, page: int = 1):
        return ([{"source": "xiuren", "site_id": "set/slow", "title": "慢套图",
                  "url": "https://example.test/set/slow", "cover_url": "",
                  "published_at": "2026-12-01", "tags": [], "total_images": 3}], 1, 1)

    def fetch_detail(self, url: str):
        return {"source": "xiuren", "site_id": "set/slow", "title": "慢套图",
                "url": url, "cover_url": "", "published_at": "", "tags": ["t"],
                "total_images": 6,
                "images": [{"idx": i, "url": f"https://example.test/{i}.jpg"} for i in range(1, 7)]}

    def get_bytes(self, url: str, timeout: int = 30):
        return _jpeg(), "image/jpeg"

    def download_image(self, url: str, target: Path):
        time.sleep(0.3)
        content = _jpeg()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        return len(content), "image/jpeg"


class TagFailsSecond:
    """第二本详情必失败，用于验证标签任务的失败计数与终态。"""

    source = "xiuren"
    site_base = "https://example.test"

    def fetch_nav(self):
        return [{"key": "cat", "parent_key": "", "label": "测试分类",
                 "url": "/cat", "kind": "channel", "sort": 0}]

    def fetch_listing(self, url: str, page: int = 1):
        cards = [
            {"source": "xiuren", "site_id": "set/ok", "title": "正常套图",
             "url": "https://example.test/set/ok", "cover_url": "",
             "published_at": "", "tags": [], "total_images": 0},
            {"source": "xiuren", "site_id": "set/bad", "title": "坏套图",
             "url": "https://example.test/set/bad", "cover_url": "",
             "published_at": "", "tags": [], "total_images": 0},
        ]
        return cards, 1, 2

    def fetch_detail(self, url: str):
        if url.endswith("/bad"):
            raise RuntimeError("详情页 503")
        return {"source": "xiuren", "site_id": "set/ok", "title": "正常套图",
                "url": url, "cover_url": "", "published_at": "", "tags": ["x"],
                "total_images": 0, "images": []}


class ProgressContractTests(unittest.TestCase):
    def test_running_never_reaches_100(self):
        progress = Progress(state="running", done=30, total=30)
        self.assertEqual(progress.percent, 99)
        self.assertFalse(progress.terminal)

    def test_unknown_total_is_indeterminate(self):
        progress = Progress(state="running", done=12, total=None, unit="页")
        self.assertIsNone(progress.percent)
        self.assertTrue(progress.indeterminate)
        self.assertEqual(progress.to_dict()["percent"], None)

    def test_failed_counted_separately_and_terminal_reaches_100(self):
        progress = Progress(state="partial", done=97, failed=3, total=100)
        self.assertEqual(progress.done, 97)
        self.assertEqual(progress.failed, 3)
        self.assertEqual(progress.percent, 100)
        self.assertTrue(progress.terminal)
        self.assertEqual(progress.tone, "warn")

    def test_numerator_clamped_to_total(self):
        progress = Progress(state="partial", done=7, failed=5, total=10)
        # 分母权威：done 是真实完成数，多出来的 failed 不能把它顶到 100 以上
        self.assertEqual(progress.done, 7)
        self.assertEqual(progress.failed, 3)
        self.assertEqual(progress.percent, 100)

    def test_adapter_keeps_current_item_as_sub_progress(self):
        progress = progress_from_job({
            "state": "running", "done": 3, "total": 10, "unit": "本",
            "current": "合并 CBZ：某某套图",
            "sub_done": 12, "sub_total": 40, "sub_unit": "页",
        })
        self.assertEqual(progress.percent, 30)
        self.assertEqual(progress.sub_percent, 30)
        self.assertEqual(progress.sub_unit, "页")
        self.assertIn("合并 CBZ", progress.message)

    def test_adapter_accepts_legacy_current_total(self):
        progress = progress_from_job({
            "state": "running", "done": 2, "total": 10,
            "current_done": 5, "current_total": 20,
        })
        self.assertEqual((progress.sub_done, progress.sub_total), (5, 20))


class PhotoScanProgressTests(unittest.TestCase):
    def _manager(self, fake, tmp: str) -> PhotoManager:
        root = Path(tmp)
        db = Database(root / "photo.db")
        settings = Settings(db)
        settings.update({
            "download_root": str(root / "lib"),
            "photo_workers": "1",
            "photo_set_concurrency": "1",
        })
        settings.reload()
        manager = PhotoManager(db, settings, scraper=fake)
        manager.cover_dir = root / "covers"
        manager.cover_dir.mkdir(parents=True, exist_ok=True)
        self.addCleanup(db.conn.close)
        return manager

    def test_unknown_total_stays_indeterminate_and_counts_pages(self):
        fake = GatedListing()
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            manager = self._manager(fake, tmp)
            started, _ = manager.start_scan(categories=["cat"], pages=0, details=False)
            self.assertTrue(started)
            self.assertTrue(fake.page2_started.wait(5), "第 2 页应已开始拉取")
            scan = manager.status()["scan"]
            progress = scan["progress"]
            self.assertEqual(progress["state"], "running")
            # 从没扫过这个分类 → 总页数未知 → 不画假百分比
            self.assertIsNone(progress["total"])
            self.assertIsNone(progress["percent"])
            self.assertTrue(progress["indeterminate"])
            self.assertEqual(progress["done"], 1)  # 第 1 页已完成
            self.assertEqual(progress["sub_total"], 2)  # 当前分类共 2 页
            self.assertTrue(progress["unit"] == "页")
            # 页数也确实在涨：第 2 页拉完后 done=2
            fake.gate.set()
            self.assertTrue(wait_until(lambda: manager.status()["scan"]["state"] == "done"))
            self.assertEqual(manager.status()["scan"]["progress"]["done"], 2)

    def test_known_total_is_determinate(self):
        fake = GatedListing()
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            manager = self._manager(fake, tmp)
            # 先扫一轮，把分类页数记进库里（第二次扫描的总量就是已知的）
            fake.gate.set()
            manager.start_scan(categories=["cat"], pages=0, details=False)
            self.assertTrue(wait_until(lambda: manager.status()["scan"]["state"] == "done"))
            fake.page2_started.clear()
            fake.gate.clear()
            manager.start_scan(categories=["cat"], pages=0, details=False)
            self.assertTrue(fake.page2_started.wait(5))
            progress = manager.status()["scan"]["progress"]
            self.assertEqual(progress["total"], 2)
            self.assertIsNotNone(progress["percent"])
            self.assertFalse(progress["indeterminate"])
            self.assertLess(progress["percent"], 100)
            fake.gate.set()
            self.assertTrue(wait_until(lambda: manager.status()["scan"]["state"] == "done"))


class PhotoCollectProgressTests(unittest.TestCase):
    def test_current_and_image_count_move(self):
        fake = SlowDownload()
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            db = Database(root / "photo.db")
            settings = Settings(db)
            settings.update({
                "download_root": str(root / "lib"),
                "photo_workers": "1",
                "photo_set_concurrency": "1",
                "photo_merge_concurrency": "1",
            })
            settings.reload()
            manager = PhotoManager(db, settings, scraper=fake)
            manager.cover_dir = root / "covers"
            manager.cover_dir.mkdir(parents=True, exist_ok=True)
            self.addCleanup(db.conn.close)
            manager.start_scan(categories=["cat"], pages=1, details=False)
            self.assertTrue(wait_until(lambda: manager.status()["scan"]["state"] == "done"))
            set_id = int(manager.store.list_sets()["items"][0]["id"])

            manager.start_collect(ids=[set_id])
            # 采集中：current 必须指向这本套图，而不是一直停在「准备下载」
            self.assertTrue(wait_until(
                lambda: manager.status()["collect"]["current"].startswith(f"套图 #{set_id}"),
                timeout=10,
            ))
            self.assertTrue(wait_until(
                lambda: bool(manager.status()["collect"]["sets"]), timeout=10,
            ))
            # P0-2：详情页解析出来才写 total，current 文本会先指向该本；
            # 这里必须等 total 落定，否则会读到 total 仍为 0 的中间态。
            self.assertTrue(wait_until(
                lambda: manager.status()["collect"]["current_total"] == 6, timeout=10,
            ))
            self.assertTrue(wait_until(
                lambda: ({str(key): value for key, value in
                          manager.status()["collect"]["sets"].items()}.get(str(set_id)) or {})
                .get("total") == 6,
                timeout=10,
            ))
            collect = manager.status()["collect"]
            self.assertEqual(collect["current_total"], 6)
            self.assertEqual(collect["progress"]["sub_total"], 6)
            self.assertTrue(collect["sets"], "并行采集时每本都要有自己的进度")
            # 内存里 key 是 int，过 JSON 后变字符串；两种都认
            sets = {str(key): value for key, value in collect["sets"].items()}
            self.assertEqual(sets[str(set_id)]["total"], 6)
            # 当前本已下张数在涨
            self.assertTrue(wait_until(
                lambda: int(manager.status()["collect"]["progress"].get("sub_done") or 0) >= 1,
                timeout=10,
            ))

            self.assertTrue(wait_until(
                lambda: manager.status()["collect"]["state"] == "done", timeout=20))
            self.assertTrue(wait_until(
                lambda: manager.status()["merge"]["state"] == "done", timeout=20))

    def test_merge_uses_sub_progress_not_queue_progress(self):
        fake = SlowDownload()
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            db = Database(root / "photo.db")
            settings = Settings(db)
            settings.update({"download_root": str(root / "lib")})
            settings.reload()
            manager = PhotoManager(db, settings, scraper=fake)
            manager.cover_dir = root / "covers"
            manager.cover_dir.mkdir(parents=True, exist_ok=True)
            with manager.lock:
                manager.merge_job.update(state="running", total=10, done=3, unit="本", sub_unit="页")
            # 当前这本合并到第 12/40 页：只能动 sub_*，队列级 done/total 不变
            manager._merge_progress(12, 40)
            merge = manager.status()["merge"]
            self.assertEqual((merge["done"], merge["total"]), (3, 10))
            self.assertEqual((merge["sub_done"], merge["sub_total"]), (12, 40))
            self.assertEqual(merge["progress"]["percent"], 30)
            self.assertEqual(merge["progress"]["sub_percent"], 30)
            db.conn.close()


class TagTerminalStateTests(unittest.TestCase):
    def test_failed_tag_reports_partial(self):
        fake = TagFailsSecond()
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            db = Database(root / "photo.db")
            settings = Settings(db)
            settings.update({"download_root": str(root / "lib")})
            settings.reload()
            manager = PhotoManager(db, settings, scraper=fake)
            manager.cover_dir = root / "covers"
            manager.cover_dir.mkdir(parents=True, exist_ok=True)
            self.addCleanup(db.conn.close)
            manager.start_scan(categories=["cat"], pages=1, details=False)
            self.assertTrue(wait_until(lambda: manager.status()["scan"]["state"] == "done"))
            manager.start_sync_tags()
            self.assertTrue(wait_until(
                lambda: manager.status()["tag"]["state"] in ("done", "partial", "error"),
                timeout=15))
            tag = manager.status()["tag"]
            self.assertEqual(tag["state"], "partial")
            self.assertEqual(tag["done"], 1)
            self.assertEqual(tag["failed"], 1)
            self.assertEqual(tag["progress"]["percent"], 100)
            self.assertEqual(tag["progress"]["tone"], "warn")


class TaskCenterMappingTests(unittest.TestCase):
    def _job(self, state: str, finished: str = "", phase: str = "") -> dict:
        return {"state": state, "phase": phase, "finished_at": finished,
                "progress": {"state": state}}

    def test_scan_running_is_reported_even_if_collect_idle(self):
        summary = photo_progress_summary({
            "scan": self._job("running", phase="list"),
            "collect": self._job("idle"),
            "merge": self._job("idle"),
            "tag": self._job("idle"),
            "queue": 0, "merge_queue": 0,
        })
        self.assertEqual(summary["photo_kind"], "scan")
        self.assertEqual(summary["photo_state"], "running")
        self.assertEqual(summary["photo_phase"], "list")

    def test_priority_order_prefers_scan(self):
        summary = photo_progress_summary({
            "scan": self._job("running"),
            "collect": self._job("running"),
            "merge": self._job("running"),
            "tag": self._job("running"),
        })
        self.assertEqual(summary["photo_kind"], "scan")

    def test_falls_back_to_latest_terminal_job(self):
        summary = photo_progress_summary({
            "scan": self._job("done", finished="2026-12-10 10:00:00"),
            "collect": self._job("partial", finished="2026-12-10 11:00:00"),
            "merge": self._job("done", finished="2026-12-10 09:00:00"),
            "tag": self._job("idle"),
        })
        self.assertEqual(summary["photo_kind"], "collect")
        self.assertEqual(summary["photo_state"], "partial")


if __name__ == "__main__":
    unittest.main()
