"""Danryoku 适配器的离线解析测试：不联网，用固定 HTML 验证字段。"""
from __future__ import annotations

import unittest
from unittest import mock

from app.adapters.danryoku import DanryokuPhotoScraper

NAV_HTML = """
<html><body>
<nav id="site-navigation" class="main-navigation">
  <ul id="menu-menu-bottom" class="menu sf-menu">
    <li><a href="https://danryoku.com/category/nsfw/">NSFW</a></li>
    <li><a href="https://danryoku.com/category/cosplay/">COSPLAY</a></li>
    <li><a href="https://danryoku.com/video/">VIDEO</a></li>
    <li><a href="https://danryoku.com/article/">BLOG</a></li>
    <li><a href="https://danryoku.com/category/country/japan/">Japan</a></li>
    <li><a href="https://danryoku.com/category/country/china/">China</a></li>
    <li><a href="https://danryoku.com/category/ai/">AI</a></li>
    <li><a href="https://theporndude.com/zh">ThePornDude</a></li>
  </ul>
</nav>
</body></html>
"""

LISTING_HTML = """
<html><body>
<main>
<article class="post">
  <figure><a href="https://danryoku.com/arty-huang-kashino/">
    <img data-lazy-src="https://img.danryoku.com/2026/12/21-aaa.webp"
         src="data:image/svg+xml,%3Csvg%20xmlns='http://www.w3.org/2000/svg'%3E%3C/svg%3E" alt="Arty Huang – Kashino">
  </a></figure>
  <h2><a href="https://danryoku.com/arty-huang-kashino/">Arty Huang – Kashino</a></h2>
</article>
<article class="post">
  <figure><a href="https://danryoku.com/fangqiao-yepo-cheshire-bride/">
    <img data-lazy-src="https://img.danryoku.com/2026/12/32-bbb.webp"
         src="data:image/svg+xml,%3Csvg%20xmlns='http://www.w3.org/2000/svg'%3E%3C/svg%3E">
  </a></figure>
  <h2><a href="https://danryoku.com/fangqiao-yepo-cheshire-bride/">Fangqiao Yepo – Cheshire bride</a></h2>
</article>
</main>
<nav class="paging-navigation">
  <a class="page-numbers" href="https://danryoku.com/category/cosplay/page/2/">Page 2</a>
  <a class="page-numbers" href="https://danryoku.com/category/cosplay/page/1341/">Page 1,341</a>
</nav>
</body></html>
"""

DETAIL_HTML = """
<html><head>
<meta property="og:image" content="https://img.danryoku.com/2026/12/1-ddd.webp">
</head><body>
<h1 class="gb-headline post-title-danryoku">Arty Huang – Kashino</h1>
<time datetime="2026-12-08T00:59:07+07:00">December 8, 2026</time>
<div id="post-content" class="entry-content">
  <a href="https://danryoku.com/tag/arty-huang/">Arty Huang</a>
  <a href="https://danryoku.com/tag/arty-huang/">Arty Huang</a>
  <img data-lazy-src="https://img.danryoku.com/2026/12/1-ddd.webp"
       src="data:image/svg+xml,%3Csvg%20xmlns='http://www.w3.org/2000/svg'%3E%3C/svg%3E">
  <noscript><img src="https://img.danryoku.com/2026/12/1-ddd.webp"></noscript>
  <img src="https://img.danryoku.com/2026/12/2-eee.webp">
  <img src="data:image/svg+xml,%3Csvg%20xmlns='http://www.w3.org/2000/svg'%3E%3C/svg%3E">
  <img src="https://img.danryoku.com/2026/12/2-eee.webp">
</div>
</body></html>
"""


class DanryokuAdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.scraper = DanryokuPhotoScraper(None)

    def test_nav_parses_groups_and_drops_non_gallery(self):
        with mock.patch.object(self.scraper, "get_text", return_value=NAV_HTML):
            items = self.scraper.fetch_nav()
        by_key = {item["key"]: item for item in items}
        self.assertEqual(len(items), 6)
        self.assertEqual(by_key["dr-nsfw"]["kind"], "channel")
        self.assertEqual(by_key["dr-cosplay"]["label"], "COSPLAY")
        self.assertNotIn("dr-video", by_key)
        self.assertNotIn("dr-article", by_key)
        self.assertFalse([key for key in by_key if key.startswith("dr-external-")])
        self.assertEqual(by_key["dr-country"]["kind"], "group")
        self.assertEqual(by_key["dr-country-japan"]["parent_key"], "dr-country")
        self.assertEqual(by_key["dr-country-china"]["parent_key"], "dr-country")

    def test_listing_parses_cards_and_pages(self):
        with mock.patch.object(self.scraper, "get_text", return_value=LISTING_HTML):
            cards, pages, _total = self.scraper.fetch_listing(
                "https://danryoku.com/category/cosplay/", 1
            )
        self.assertEqual(len(cards), 2)
        self.assertEqual(pages, 1341)
        first = cards[0]
        self.assertEqual(first["source"], "danryoku")
        self.assertEqual(first["site_id"], "arty-huang-kashino")
        self.assertEqual(first["title"], "Arty Huang – Kashino")
        self.assertEqual(first["cover_url"], "https://img.danryoku.com/2026/12/21-aaa.webp")

    def test_listing_page_url(self):
        self.assertEqual(
            self.scraper.page_url("https://danryoku.com/category/cosplay/", 1),
            "https://danryoku.com/category/cosplay/",
        )
        self.assertEqual(
            self.scraper.page_url("https://danryoku.com/category/cosplay/", 3),
            "https://danryoku.com/category/cosplay/page/3/",
        )

    def test_detail_dedupes_images_and_reads_date_tags(self):
        with mock.patch.object(self.scraper, "get_text", return_value=DETAIL_HTML):
            detail = self.scraper.fetch_detail("https://danryoku.com/arty-huang-kashino/")
        self.assertEqual(detail["title"], "Arty Huang – Kashino")
        self.assertEqual(detail["published_at"], "2026-12-08")
        self.assertEqual(detail["tags"], ["Arty Huang"])
        self.assertEqual(detail["total_images"], 2)
        self.assertEqual(
            [image["url"] for image in detail["images"]],
            ["https://img.danryoku.com/2026/12/1-ddd.webp",
             "https://img.danryoku.com/2026/12/2-eee.webp"],
        )
        self.assertEqual(detail["cover_url"], "https://img.danryoku.com/2026/12/1-ddd.webp")
        self.assertEqual(detail["source"], "danryoku")


if __name__ == "__main__":
    unittest.main()
