"""写真多站点调度测试：两个源各自导航、扫描、采集互不串线。"""
from __future__ import annotations

import io
import tempfile
import time
import unittest
from pathlib import Path

from PIL import Image

from app.db import Database
from app.photos import PhotoManager
from app.photos_cbz import page_count
from app.settings import Settings

PNG = io.BytesIO()
Image.new("RGB", (4, 6), (200, 30, 30)).save(PNG, format="PNG")
PNG_BYTES = PNG.getvalue()


class FakeScraper:
    source = "xiuren"
    site_base = "https://fake.test"

    def __init__(self, prefix: str, label: str):
        self.prefix = prefix
        self.label = label
        self.calls = []

    def fetch_nav(self):
        return [
            {"key": f"{self.prefix}-group", "parent_key": "", "label": f"{self.label}组",
             "url": f"https://fake.test/{self.prefix}/group/", "kind": "group", "sort": 10},
            {"key": f"{self.prefix}-cat", "parent_key": f"{self.prefix}-group", "label": f"{self.label}分类",
             "url": f"https://fake.test/{self.prefix}/cat/", "kind": "channel", "sort": 11},
        ]

    def fetch_listing(self, category_url, page=1):
        self.calls.append(("listing", category_url, page))
        cards = [{
            "source": self.source,
            "site_id": f"{self.prefix}-set-1",
            "title": f"{self.label} 套图 1",
            "url": f"https://fake.test/{self.prefix}/set-1/",
            "cover_url": f"https://img.test/{self.prefix}/cover.jpg",
            "published_at": "2026-12-01",
        }]
        return cards, 1, 1

    def fetch_detail(self, url):
        self.calls.append(("detail", url))
        return {
            "source": self.source,
            "site_id": f"{self.prefix}-set-1",
            "title": f"{self.label} 套图 1",
            "url": url,
            "cover_url": f"https://img.test/{self.prefix}/cover.jpg",
            "published_at": "2026-12-01",
            "tags": [f"{self.label}模特"],
            "images": [{"idx": 1, "url": f"https://img.test/{self.prefix}/1.jpg"}],
            "total_images": 1,
        }

    def download_image(self, url, target):
        self.calls.append(("image", url))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(PNG_BYTES)
        return len(PNG_BYTES), "image/png"

    def get_bytes(self, url, timeout=30):
        self.calls.append(("bytes", url))
        return PNG_BYTES, "image/png"


def wait_until(predicate, timeout=20.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


class MultiPhotoSourceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.db = Database(root / "photo.db")
        self.settings = Settings(self.db)
        self.settings.update({
            "download_root": str(root / "lib"),
            "photo_workers": "1",
            "photo_set_concurrency": "1",
            "photo_merge_concurrency": "1",
        })
        self.settings.reload()
        self.xiuren = FakeScraper("xr", "秀人")
        self.xiuren.source = "xiuren"
        self.dan = FakeScraper("dr", "Dan")
        self.dan.source = "danryoku"
        self.manager = PhotoManager(
            self.db, self.settings,
            scrapers={"xiuren": self.xiuren, "danryoku": self.dan},
        )

    def tearDown(self):
        self.manager.scan_stop.set()
        self.db.conn.close()
        self.tmp.cleanup()

    def test_ensure_nav_fills_each_source(self):
        cats = self.manager.ensure_nav()
        sources = {item["source"] for item in cats}
        self.assertEqual(sources, {"xiuren", "danryoku"})
        self.assertEqual(len(cats), 4)

    def test_refresh_single_source_keeps_other_rows(self):
        self.manager.ensure_nav()
        items = self.manager.refresh_nav("danryoku")
        keys = {item["key"] for item in items}
        self.assertIn("dr-cat", keys)
        self.assertIn("xr-cat", {item["key"] for item in self.manager.store.categories()})

    def test_scan_and_collect_use_own_scraper(self):
        self.manager.ensure_nav()
        started, _ = self.manager.start_scan(categories=["dr-cat"], pages=1)
        self.assertTrue(started)
        self.assertTrue(wait_until(
            lambda: self.manager.status()["scan"]["state"] in ("done", "error")
        ))
        items = self.manager.store.list_sets(source="danryoku")["items"]
        self.assertEqual(len(items), 1)
        row = items[0]
        self.assertEqual(row["source"], "danryoku")
        self.assertEqual(self.manager.store.list_sets(source="xiuren")["items"], [])

        started, _ = self.manager.start_collect(ids=[row["id"]])
        self.assertTrue(started)
        self.assertTrue(wait_until(
            lambda: self.manager.status()["collect"]["state"] == "done"
            and self.manager.status()["merge"]["state"] == "done"
        ))
        row = self.manager.store.get_set(row["id"])
        self.assertEqual(row["state"], "done")
        self.assertEqual(row["page_count"], 1)
        self.assertTrue(Path(row["pdf_path"]).is_file())
        self.assertEqual(page_count(row["pdf_path"]), 1)
        # 详情、图片都走 danryoku 的适配器，秀人网那套一次都没被调用。
        detail_calls = [call for call in self.dan.calls if call[0] == "detail"]
        self.assertEqual(len(detail_calls), 1)
        self.assertFalse([call for call in self.xiuren.calls if call[0] in ("detail", "image")])

    def test_scan_continues_after_one_category_fails(self):
        self.manager.ensure_nav()
        self.dan.fetch_listing = lambda url, page=1: (_ for _ in ()).throw(RuntimeError("cloudflare blocked"))
        started, _ = self.manager.start_scan(categories=["dr-cat", "xr-cat"], pages=1)
        self.assertTrue(started)
        self.assertTrue(wait_until(
            lambda: self.manager.status()["scan"]["state"] in ("done", "error")
        ))
        scan = self.manager.status()["scan"]
        self.assertEqual(scan["state"], "done")
        self.assertTrue(scan["errors"])
        self.assertIn("cloudflare blocked", " ".join(scan["errors"]))
        # 秀人网分类照常扫到，不会因为 Danryoku 挂了整轮失败。
        self.assertEqual(len(self.manager.store.list_sets(source="xiuren")["items"]), 1)

    def test_stats_tags_filter_by_source(self):
        self.manager.ensure_nav()
        self.manager.start_scan(categories=["dr-cat"], pages=1, details=True)
        wait_until(lambda: self.manager.status()["scan"]["state"] in ("done", "error"))
        scan = self.manager.status()["scan"]
        self.assertEqual(scan["state"], "done")
        self.assertEqual(scan["detail_total"], 1)
        self.assertEqual(scan["detail_done"], 1)
        self.assertEqual(scan["detail_failed"], 0)
        self.assertEqual(self.manager.photo_stats(source="danryoku")["total"], 1)
        self.assertEqual(self.manager.photo_stats(source="xiuren")["total"], 0)
        self.assertEqual([tag["name"] for tag in self.manager.store.tags(source="danryoku")], ["Dan模特"])
        self.assertEqual(self.manager.store.tags(source="xiuren"), [])


if __name__ == "__main__":
    unittest.main()
