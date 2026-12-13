"""Wnacg Cosplay → 写真模块适配器的离线解析测试。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app import ratelimit
from app.adapters.wnacg_cosplay import (
    COSPLAY_URL, SOURCE, WnacgCosplayPhotoScraper,
)
from app.db import Database
from app.photos import PhotoManager
from app.settings import Settings

LISTING_HTML = """
<html><body>
<div class="grid"><ul>
  <li class="gallary_item">
    <div class="title"><a href="/photos-index-aid-111.html" title="测试 Cosplay 一">测试 Cosplay 一</a></div>
    <div class="pic_box"><img src="//t4.test/cover-111.webp"></div>
    <div class="info_col">47張圖片，創建於2026-12-13</div>
  </li>
  <li class="gallary_item">
    <div class="title"><a href="/photos-index-aid-222.html" title="测试 Cosplay 二">测试 Cosplay 二</a></div>
    <div class="pic_box"><img src="//t4.test/cover-222.webp"></div>
    <div class="info_col">29張圖片，創建於2026-12-12</div>
  </li>
</ul></div>
<div class="paginator">
  <a href="/albums-index-page-2-cate-3.html">2</a>
  <a href="/albums-index-page-9-cate-3.html">9</a>
</div>
</body></html>
"""

DETAIL_HTML = """
<html><body>
<div class="bodywrap">
  <div class="info_col">上傳於2026-12-13</div>
  <div class="asTB">
    <div class="uwthumb"><img src="//t4.test/cover-111.webp" alt="测试 Cosplay 一"></div>
    <div class="uwconn">
      <label>分類：寫真 & Cosplay</label>
      <label>頁數：47P</label>
      <p>簡介：测试简介</p>
      <a class="tagshow" href="/albums-index-tag-a.html">巨乳</a>
      <a class="tagshow" href="/albums-index-tag-b.html">比基尼</a>
    </div>
    <div class="uwuinfo"><p>测试作者</p></div>
    <a id="reader-btn" href="/photos-slide-aid-111.html">開始閱讀</a>
  </div>
</div>
</body></html>
"""

READER_HTML = """
<html><body><script>
mReader.initData({"page_url":[
  "https://img5.test/data/111/0001.webp?verify=x",
  "https://img5.test/data/111/0002.webp?verify=y"
],"updatetime":123456});
</script></body></html>
"""


class WnacgCosplayPhotoAdapterTests(unittest.TestCase):
    def setUp(self):
        self.scraper = WnacgCosplayPhotoScraper(None)

    def test_nav_only_exposes_cosplay_category(self):
        nav = self.scraper.fetch_nav()
        self.assertEqual(len(nav), 1)
        self.assertEqual(nav[0]["key"], "wnacg-cosplay")
        self.assertEqual(nav[0]["url"], COSPLAY_URL)
        self.assertEqual(nav[0]["label"], "Cosplay")
        self.assertEqual(nav[0]["kind"], "channel")

    def test_listing_returns_photo_source_and_page_count(self):
        with mock.patch.object(self.scraper, "get_text", return_value=LISTING_HTML):
            cards, total_pages, total_sets = self.scraper.fetch_listing(COSPLAY_URL, 1)
        self.assertEqual(len(cards), 2)
        self.assertEqual(total_pages, 9)
        self.assertEqual(total_sets, 0)
        self.assertEqual(cards[0]["source"], SOURCE)
        self.assertEqual(cards[0]["site_id"], "wnacg_111")
        self.assertEqual(cards[0]["published_at"], "2026-12-13")
        self.assertEqual(cards[0]["page_count"], 47)

    def test_backoff_escalates_and_listing_does_not_reset_it(self):
        ratelimit.reset()
        try:
            self.scraper.scan_interval = 1.5
            self.scraper._slow_down_after_block("www.wnacg.com", "https://www.wnacg.com/test", "HTTP 429")
            self.assertAlmostEqual(self.scraper.scan_interval, 1.9)
            self.scraper._slow_down_after_block("www.wnacg.com", "https://www.wnacg.com/test", "HTTP 429")
            self.assertAlmostEqual(self.scraper.scan_interval, 2.3)
            with mock.patch.object(self.scraper, "get_text", return_value=LISTING_HTML):
                self.scraper.fetch_listing(COSPLAY_URL, 1)
            self.assertAlmostEqual(self.scraper.scan_interval, 2.3)
        finally:
            ratelimit.reset()

    def test_summary_does_not_open_reader_and_detail_returns_images(self):
        calls = []

        def fake_text(url, timeout=30, min_delay=0.0):
            calls.append(str(url))
            if "photos-index-aid-" in str(url):
                return DETAIL_HTML
            return READER_HTML

        with mock.patch.object(self.scraper, "get_text", side_effect=fake_text):
            summary = self.scraper.fetch_summary("https://www.wnacg.com/photos-index-aid-111.html")
            detail = self.scraper.fetch_detail("https://www.wnacg.com/photos-index-aid-111.html")

        self.assertEqual(summary["source"], SOURCE)
        self.assertEqual(summary["published_at"], "2026-12-13")
        self.assertEqual(summary["total_images"], 47)
        self.assertEqual(summary["images"], [])
        self.assertEqual(len(detail["images"]), 2)
        self.assertEqual(detail["images"][0]["idx"], 1)
        self.assertTrue(detail["images"][0]["url"].startswith("https://img5.test/"))
        # 扫描详情读 1 次详情；采集复用缓存，只再读 1 次阅读器。
        self.assertEqual(sum(1 for url in calls if "photos-index" in url), 1)
        self.assertEqual(sum(1 for url in calls if "photos-item-aid-" in url), 1)


class WnacgCosplayPhotoManagerTests(unittest.TestCase):
    def test_refresh_nav_registers_category_under_photo_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "photo.db")
            settings = Settings(db)
            scraper = WnacgCosplayPhotoScraper(settings)
            manager = PhotoManager(db, settings, scrapers={SOURCE: scraper})
            cats = manager.refresh_nav(SOURCE)
            self.assertTrue(cats)
            self.assertEqual(cats[0]["source"], SOURCE)
            self.assertEqual(cats[0]["key"], "wnacg-cosplay")
            self.assertEqual(cats[0]["url"], COSPLAY_URL)
            sources = manager.sources()
            self.assertEqual(sources[0]["key"], SOURCE)
            self.assertEqual(sources[0]["label"], "绅士漫画")
            db.conn.close()


if __name__ == "__main__":
    unittest.main()
