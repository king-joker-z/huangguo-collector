"""漫画分区测试：不联网，用假站点验证扫描断点、增量、采集、CBZ 与隔离目录。"""
from __future__ import annotations

import io
import re
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from PIL import Image

from app import api
from app.api_routers import comics as comics_api

from app.comic_db import ComicStore
from app.comics import ComicManager
from app.db import Database
from app.settings import Settings
from app.adapters import wnacg as wnacg_module
from app.adapters.wnacg import WnacgError, WnacgScraper


class FakeWnacg:
    source = "wnacg"
    site_base = "https://www.wnacg.com"
    check_url = site_base + "/"

    def __init__(self, total_pages=(4, 4, 4)) -> None:
        self.total_pages = tuple(int(n) for n in total_pages)
        self.calls: list[tuple] = []
        self.downloads: list[str] = []
        self.fail_pages: set[tuple[int, int]] = set()
        self.fail_once: set[tuple[int, int]] = set()
        self.page_retries = 0
        self.page_retry_delay = 0.0

    def fetch_categories(self):
        self.calls.append(("categories",))
        return [
            {
                "key": f"wnacg_cate_{index + 1}",
                "cate_id": index + 1,
                "label": f"汉化分类 {index + 1}",
                "url": f"https://www.wnacg.com/albums-index-cate-{index + 1}.html",
                "sort": index + 1,
            }
            for index in range(3)
        ]

    def fetch_listing(self, category_url: str, page: int = 1):
        self.calls.append(("list", category_url, int(page)))
        match = re.search(r"cate-(\d+)", category_url)
        cate = int(match.group(1)) if match else 1
        total = self.total_pages[min(cate - 1, len(self.total_pages) - 1)]
        if (cate, int(page)) in self.fail_pages:
            raise RuntimeError(f"模拟第 {page} 页限流")
        if (cate, int(page)) in self.fail_once:
            self.fail_once.discard((cate, int(page)))
            raise RuntimeError(f"模拟第 {page} 页瞬时失败")
        if page > total:
            return [], total
        aid = cate * 10000 + page
        return [{
            "source": "wnacg",
            "site_id": f"wnacg_{aid}",
            "aid": aid,
            "title": f"测试漫画 {cate}-{page}",
            "url": f"https://www.wnacg.com/photos-index-aid-{aid}.html",
            "cover_url": f"https://t4.qy0.ru/{aid}.jpg",
            "published_at": "2026-12-13",
            "page_count": 2,
            "chapter_count": 1,
            "badge": "",
        }], total

    def fetch_detail(self, url: str) -> dict:
        self.calls.append(("detail", url))
        aid = int(re.search(r"aid-(\d+)", url).group(1))
        return {
            "source": "wnacg", "site_id": f"wnacg_{aid}", "aid": aid,
            "title": f"测试漫画 {aid}", "url": url,
            "cover_url": f"https://t4.qy0.ru/{aid}.jpg",
            "author": "测试作者", "description": "用于验证详情与标签",
            "tags": ["汉化", "测试"], "page_count": 2, "chapter_count": 1,
            "chapters": [{
                "idx": 1, "aid": aid, "sid": aid, "title": "第1話",
                "url": f"https://www.wnacg.com/photos-slide-aid-{aid}-sid-{aid}.html",
                "page_count": 2,
            }],
        }

    def fetch_album_pages(self, detail: dict, max_workers: int = 1) -> dict:
        aid = int(detail["aid"])
        pages = [
            f"https://img5.qy0.ru/{aid}/0001.jpg",
            f"https://img5.qy0.ru/{aid}/0002.jpg",
        ]
        return {
            "chapters": [{"aid": aid, "sid": aid, "title": "第1話", "page_count": 2,
                          "pages": pages, "start_index": 1}],
            "pages": pages,
            "total_pages": len(pages),
        }

    @staticmethod
    def _jpeg(color=(80, 120, 160)) -> bytes:
        image = Image.new("RGB", (320, 480), color)
        buf = io.BytesIO()
        image.save(buf, "JPEG", quality=80)
        return buf.getvalue()

    def download_image(self, url: str, target: Path):
        self.downloads.append(url)
        content = self._jpeg((100 + len(self.downloads), 90, 140))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        return len(content), "image/jpeg"

    def save_cover(self, site_id: str, cover_url: str, target: Path) -> str:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(self._jpeg((160, 100, 90)))
        return str(target)


class FlakyPageFakeWnacg(FakeWnacg):
    """第 4 页第一次返回空图，刷新阅读器页表后恢复。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.album_calls = 0

    def fetch_detail(self, url: str) -> dict:
        detail = super().fetch_detail(url)
        detail["page_count"] = 4
        detail["chapters"][0]["page_count"] = 4
        return detail

    def fetch_album_pages(self, detail: dict, max_workers: int = 1) -> dict:
        self.album_calls += 1
        aid = int(detail["aid"])
        if self.album_calls == 1:
            pages = [
                f"https://img5.qy0.ru/{aid}/0001.jpg",
                f"https://img5.qy0.ru/{aid}/empty-0002.jpg",
                f"https://img5.qy0.ru/{aid}/0003.jpg",
                f"https://img5.qy0.ru/{aid}/0004.jpg",
            ]
        else:
            pages = [
                f"https://img5.qy0.ru/{aid}/0001.jpg",
                f"https://img5.qy0.ru/{aid}/fixed-0002.jpg",
                f"https://img5.qy0.ru/{aid}/0003.jpg",
                f"https://img5.qy0.ru/{aid}/0004.jpg",
            ]
        return {
            "chapters": [{"aid": aid, "sid": aid, "title": "第1話", "page_count": 4,
                          "pages": pages, "start_index": 1}],
            "pages": pages, "total_pages": len(pages),
        }

    def download_image(self, url: str, target: Path):
        if "empty-" in url:
            raise RuntimeError("图片为空")
        return super().download_image(url, target)


class BrokenPageFakeWnacg(FlakyPageFakeWnacg):
    """源站第 2 页永久损坏，刷新页表也拿不到。"""

    def fetch_album_pages(self, detail: dict, max_workers: int = 1) -> dict:
        self.album_calls += 1
        aid = int(detail["aid"])
        pages = [
            f"https://img5.qy0.ru/{aid}/0001.jpg",
            f"https://img5.qy0.ru/{aid}/empty-0002.jpg",
            f"https://img5.qy0.ru/{aid}/0003.jpg",
            f"https://img5.qy0.ru/{aid}/0004.jpg",
        ]
        return {
            "chapters": [{"aid": aid, "sid": aid, "title": "第1話", "page_count": 4,
                          "pages": pages, "start_index": 1}],
            "pages": pages, "total_pages": len(pages),
        }


class RefreshFailsFakeWnacg(BrokenPageFakeWnacg):
    """首轮有 1 个坏页，但刷新阅读器页表本身失败；应保留首轮并打包。"""

    def fetch_album_pages(self, detail: dict, max_workers: int = 1) -> dict:
        self.album_calls += 1
        if self.album_calls > 1:
            raise RuntimeError("模拟刷新页表失败")
        return super().fetch_album_pages(detail, max_workers)


class RecoverableBrokenPageFakeWnacg(BrokenPageFakeWnacg):
    """第一次采集第 2 页坏图，之后源站修复；用于验证只补缺页。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fixed = False

    def fetch_album_pages(self, detail: dict, max_workers: int = 1) -> dict:
        if not self.fixed:
            return super().fetch_album_pages(detail, max_workers)
        self.album_calls += 1
        aid = int(detail["aid"])
        pages = [f"https://img5.qy0.ru/{aid}/{index:04d}.jpg" for index in range(1, 5)]
        return {
            "chapters": [{"aid": aid, "sid": aid, "title": "第1話", "page_count": 4,
                          "pages": pages, "start_index": 1}],
            "pages": pages, "total_pages": len(pages),
        }


def wait_until(predicate, timeout=12.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


class ComicStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "test.db")
        self.store = ComicStore(self.db)

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def test_categories_and_upsert(self):
        self.store.replace_categories([
            {"key": "wnacg_cate_1", "label": "同人誌・漢化", "url": "u1", "cate_id": 1, "sort": 1},
            {"key": "wnacg_cate_9", "label": "單行本・漢化", "url": "u9", "cate_id": 9, "sort": 2},
        ])
        self.assertEqual(len(self.store.categories()), 2)
        self.store.set_scan_progress("wnacg_cate_1", total_pages=12, next_page=5)
        # 刷新导航不能覆盖扫描断点。
        self.store.replace_categories([
            {"key": "wnacg_cate_1", "label": "同人誌・漢化", "url": "u1-new", "cate_id": 1, "sort": 1},
            {"key": "wnacg_cate_9", "label": "單行本・漢化", "url": "u9", "cate_id": 9, "sort": 2},
        ])
        cat = self.store.category("wnacg_cate_1")
        self.assertEqual(cat["next_page"], 5)
        self.assertEqual(cat["total_pages"], 12)

        self.assertEqual(self.store.upsert_listing([{
            "source": "wnacg", "site_id": "wnacg_1", "title": "标题 1",
            "url": "https://example/1", "cover_url": "c1", "published_at": "2026-01-01",
            "page_count": 2, "chapter_count": 1,
        }], "wnacg_cate_1", "同人誌・漢化"), (1, 0))
        self.assertEqual(self.store.upsert_listing([{
            "source": "wnacg", "site_id": "wnacg_1", "title": "标题 1 改",
            "url": "https://example/1", "cover_url": "c2", "published_at": "2026-01-01",
            "page_count": 2, "chapter_count": 1,
        }], "wnacg_cate_1", "同人誌・漢化"), (0, 1))
        book = self.store.get_book(1)
        self.assertEqual(book["title"], "标题 1 改")
        self.assertEqual(book["cover_url"], "c2")

        self.store.update_detail(1, {
            "title": "详情标题", "cover_url": "https://cdn/cover.jpg",
            "author": "作者", "description": "简介", "tags": ["A", "B"],
            "chapters": [{"idx": 1, "title": "第1話"}],
            "page_count": 2, "chapter_count": 1,
        })
        book = self.store.get_book(1)
        self.assertEqual(book["author"], "作者")
        self.assertEqual(book["tags"], ["A", "B"])
        self.assertEqual(book["page_count"], 2)

        self.store.set_state(1, "done")
        self.store.mark_done(1, "C:/x.cbz", 123, 2)
        stats = self.store.stats()
        self.assertEqual(stats["done"], 1)
        self.assertEqual(stats["cbz_bytes"], 123)

    def test_collect_ids_filters_by_category_and_state(self):
        for index, category in enumerate(("cat_a", "cat_a", "cat_a", "cat_b"), 1):
            self.store.upsert_listing([{
                "source": "wnacg", "site_id": f"wnacg_{index}", "title": f"书 {index}",
                "url": f"https://example/{index}", "cover_url": "", "published_at": "2026-01-01",
                "page_count": 2, "chapter_count": 1,
            }], category, category)
        self.store.set_state(1, "done")
        self.store.set_state(2, "failed")
        self.store.set_state(3, "partial")
        ids = self.store.collect_ids(filters={"category": "cat_a", "state": "undone"})
        self.assertEqual(set(ids), {2, 3})
        self.assertEqual(len(self.store.collect_ids(
            filters={"category": "cat_a", "state": "undone"}, limit=1)), 1)
        self.assertEqual(self.store.collect_ids(ids=[1, 2, 2, 0]), [1, 2])

    def test_reader_parser_handles_trailing_comma(self):
        text = '''<script>mReader.initData({"page_url": ["https://img/1.jpg", "https://img/2.jpg", ], "updatetime": 1, });</script>'''
        data = WnacgScraper.parse_reader_data(text)
        self.assertEqual(data["page_url"], ["https://img/1.jpg", "https://img/2.jpg"])
        self.assertEqual(data["updatetime"], 1)

    def test_reader_parser_keeps_brackets_in_strings(self):
        text = '''<script>mReader.initData({"page_url": ["https://img/a.jpg"], "name": "a}b", });</script>'''
        data = WnacgScraper.parse_reader_data(text)
        self.assertEqual(data["name"], "a}b")


class ComicManagerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.global_root = self.root / "global"
        self.global_root.mkdir(parents=True)
        self.db = Database(self.root / "test.db")
        self.settings = Settings(self.db)
        self.settings.update({"download_root": str(self.global_root)})
        self.settings.update({
            "download_root": str(self.root / "comic-root"),
            "comic_subdir": "漫画",
            "comic_cbz_transcode": "1",
            "comic_cbz_shrink": "0",
        }, group="comic")
        self.scraper = FakeWnacg()
        self.manager = ComicManager(self.db, self.settings, scraper=self.scraper)

    def tearDown(self):
        self.manager.shutdown()
        self.db.conn.close()
        self.tmp.cleanup()

    def _scan(self, mode="auto", max_pages=0):
        started, _ = self.manager.start_scan(mode=mode, max_pages=max_pages, auto_collect=False)
        self.assertTrue(started)
        self.assertTrue(wait_until(lambda: self.manager.status()["scan"]["state"] not in ("running", "idle"), 20))
        self.assertTrue(wait_until(lambda: not self.manager.busy(), 5))
        return self.manager.status()

    def test_full_then_incremental_scan(self):
        status = self._scan("auto")
        self.assertEqual(status["scan"]["state"], "done")
        self.assertEqual(len(self.manager.store.list_books(per_page=100)[0]), 12)
        self.assertEqual(status["scan"]["new_count"], 12)
        self.assertTrue(all(cat["complete"] for cat in self.manager.store.categories()))
        first_calls = len([call for call in self.scraper.calls if call[0] == "list"])
        # 首次三类 × 4 页；第 1 页被预取复用，各多一次，共 12 次请求。
        self.assertEqual(first_calls, 12)
        self.assertNotIn("还需续扫", status["scan"]["message"])

        self.scraper.calls = []
        status = self._scan("auto")
        self.assertEqual(status["scan"]["state"], "done")
        # 已全量后只扫前三页：三类 × 3 页，加上每类第 1 页预取复用。
        self.assertEqual(len([call for call in self.scraper.calls if call[0] == "list"]), 9)
        self.assertEqual(status["scan"]["new_count"], 0)

        self.scraper.calls = []
        status = self._scan("incremental")
        self.assertEqual(status["scan"]["state"], "done")
        self.assertEqual(len([call for call in self.scraper.calls if call[0] == "list"]), 9)

    def test_scan_max_pages_caps_and_resumes(self):
        status = self._scan("auto", max_pages=1)
        self.assertEqual(status["scan"]["state"], "done")
        first = self.manager.store.category("wnacg_cate_1")
        self.assertEqual(first["next_page"], 2)
        self.assertEqual(first["total_pages"], 4)
        self.assertFalse(first["complete"])
        self.assertIn("还需续扫", status["scan"]["message"])
        # 三类各只扫第 1 页，且第 1 页只请求一次。
        self.assertEqual(len([c for c in self.scraper.calls if c[0] == "list"]), 3)

        self.scraper.calls = []
        status = self._scan("auto")
        self.assertEqual(status["scan"]["state"], "done")
        self.assertTrue(all(cat["complete"] for cat in self.manager.store.categories()))
        list_calls = [(call[1], call[2]) for call in self.scraper.calls if call[0] == "list"]
        self.assertNotIn(("https://www.wnacg.com/albums-index-cate-1.html", 1), list_calls)
        self.assertIn(("https://www.wnacg.com/albums-index-cate-1.html", 2), list_calls)
        self.assertNotIn("还需续扫", status["scan"]["message"])

    def test_scan_retries_transient_page_failure(self):
        self.scraper.page_retries = 2
        self.scraper.page_retry_delay = 0.01
        self.scraper.fail_once = {(1, 2)}
        status = self._scan("auto")
        self.assertEqual(status["scan"]["state"], "done")
        self.assertTrue(all(cat["complete"] for cat in self.manager.store.categories()))
        calls = [
            c for c in self.scraper.calls
            if c[0] == "list" and c[2] == 2
            and c[1] == "https://www.wnacg.com/albums-index-cate-1.html"
        ]
        self.assertEqual(len(calls), 2)

    def test_scan_failure_resumes_from_breakpoint(self):
        self.scraper.fail_pages = {(1, 2)}
        status = self._scan("auto")
        self.assertEqual(status["scan"]["state"], "partial")
        cat = self.manager.store.category("wnacg_cate_1")
        self.assertEqual(cat["next_page"], 2)
        self.assertFalse(cat["complete"])

        self.scraper.fail_pages.clear()
        self.scraper.calls = []
        status = self._scan("auto")
        self.assertEqual(status["scan"]["state"], "done")
        list_calls = [(call[1], call[2]) for call in self.scraper.calls if call[0] == "list"]
        # 断点从第 2 页开始，不能再回头扫第 1 页。
        self.assertNotIn(("https://www.wnacg.com/albums-index-cate-1.html", 1), list_calls)
        self.assertIn(("https://www.wnacg.com/albums-index-cate-1.html", 2), list_calls)
        self.assertTrue(all(cat["complete"] for cat in self.manager.store.categories()))

    def test_auto_collect_only_queues_books_from_this_scan(self):
        self.manager.ensure_categories()
        old_id, _ = self.manager.store.upsert_listing([{
            "source": "wnacg", "site_id": "wnacg_old", "title": "旧积压",
            "url": "https://www.wnacg.com/photos-index-aid-99999.html",
        }], "wnacg_cate_1", "汉化分类 1")
        self.settings.update({"comic_auto_collect_limit": "2"}, group="comic")
        self.scraper.total_pages = (1, 1, 1)
        started, _ = self.manager.start_scan(mode="full", auto_collect=True)
        self.assertTrue(started)
        self.assertTrue(wait_until(
            lambda: self.manager.status()["scan"]["state"] in ("done", "partial", "error"), 20,
        ))
        # 自动入队只取本次扫描新增的前 2 本，不能把旧积压重新塞回队列。
        self.assertEqual(self.manager.store.get_book(old_id)["state"], "new")
        self.assertEqual(self.manager.status()["scan"]["auto_queued"], 2)

    def test_auto_collect_limit_zero_disables_queue(self):
        self.settings.update({"comic_auto_collect_limit": "0"}, group="comic")
        self.scraper.total_pages = (1, 1, 1)
        started, _ = self.manager.start_scan(mode="full", auto_collect=True)
        self.assertTrue(started)
        self.assertTrue(wait_until(
            lambda: self.manager.status()["scan"]["state"] in ("done", "partial", "error"), 20,
        ))
        # UI 明确 0 = 不自动采集；不能被 `or 30` 偷偷恢复成 30。
        self.assertEqual(self.manager.status()["scan"].get("auto_queued") or 0, 0)
        self.assertEqual(self.manager.store.stats()["undone"], 3)

    def test_refreshes_reader_pages_when_one_image_is_empty(self):
        flaky = FlakyPageFakeWnacg()
        self.manager.scraper = flaky
        self._scan("auto")
        items, _total, _pages = self.manager.store.list_books(per_page=1)
        book_id = int(items[0]["id"])
        started, _ = self.manager.start_collect(ids=[book_id], force=True)
        self.assertTrue(started)
        self.assertTrue(wait_until(lambda: self.manager.store.get_book(book_id)["state"] == "done", 20))
        book = self.manager.store.get_book(book_id)
        self.assertEqual(book["page_count"], 4)
        self.assertTrue(Path(book["cbz_path"]).is_file())
        # 第一次页表第 2 页是空图；刷新后拿到 fixed 地址，只补下这一页。
        self.assertGreaterEqual(flaky.album_calls, 2)
        self.assertTrue(any("fixed-0002" in url for url in flaky.downloads))
        with zipfile.ZipFile(book["cbz_path"]) as zf:
            pages = [n for n in zf.namelist() if n.lower().endswith((".jpg", ".jpeg", ".png", ".webp"))]
        self.assertEqual(len(pages), 4)

    def test_tolerates_one_permanently_broken_page_and_marks_partial(self):
        self.settings.update({"comic_missing_page_tolerance": "1"}, group="comic")
        self.manager.scraper = BrokenPageFakeWnacg()
        self._scan("auto")
        items, _total, _pages = self.manager.store.list_books(per_page=1)
        book_id = int(items[0]["id"])
        started, _ = self.manager.start_collect(ids=[book_id], force=True)
        self.assertTrue(started)
        self.assertTrue(wait_until(
            lambda: self.manager.store.get_book(book_id)["state"] == "partial", 20,
        ))
        book = self.manager.store.get_book(book_id)
        self.assertTrue(book["cbz_path"] and Path(book["cbz_path"]).is_file())
        self.assertEqual(book["page_count"], 3)
        self.assertIn("缺页 1/4", book["error"])
        self.assertIn("第2页", book["error"])
        # 缺页打包保留工作目录，后续点重试只补坏页，不用重下另外 3 页。
        self.assertTrue(self.manager._detail_work(book_id).is_dir())
        with zipfile.ZipFile(book["cbz_path"]) as zf:
            pages = [n for n in zf.namelist() if n.lower().endswith((".jpg", ".jpeg", ".png", ".webp"))]
        self.assertEqual(len(pages), 3)

    def test_partial_retry_only_downloads_missing_page(self):
        self.settings.update({"comic_missing_page_tolerance": "1"}, group="comic")
        fake = RecoverableBrokenPageFakeWnacg()
        self.manager.scraper = fake
        self._scan("auto")
        items, _total, _pages = self.manager.store.list_books(per_page=1)
        book_id = int(items[0]["id"])
        aid = int(str(items[0]["site_id"]).rsplit("_", 1)[-1])
        self.assertTrue(self.manager.start_collect(ids=[book_id], force=True)[0])
        self.assertTrue(wait_until(
            lambda: self.manager.store.get_book(book_id)["state"] == "partial", 20,
        ))
        self.assertTrue(self.manager._detail_work(book_id).is_dir())

        fake.fixed = True
        fake.downloads.clear()
        # 模拟 UI 点「补缺页」：即使 force=true，partial 也必须保留已下载页。
        self.assertTrue(self.manager.start_collect(ids=[book_id], force=True)[0])
        self.assertTrue(wait_until(
            lambda: self.manager.store.get_book(book_id)["state"] == "done", 20,
        ))
        self.assertEqual(fake.downloads, [f"https://img5.qy0.ru/{aid}/0002.jpg"])
        self.assertFalse(self.manager._detail_work(book_id).exists())
        self.assertEqual(self.manager.store.get_book(book_id)["page_count"], 4)

    def test_missing_limit_scales_with_book_size(self):
        self.settings.update({
            "comic_missing_page_tolerance": "1",
            "comic_missing_page_ratio": "1",
        }, group="comic")
        self.assertEqual(self.manager._missing_limit(19), 1)
        self.assertEqual(self.manager._missing_limit(185), 2)
        self.assertEqual(self.manager._missing_limit(193), 2)
        self.assertEqual(self.manager._missing_limit(211), 3)
        self.assertEqual(self.manager._missing_limit(1000), 10)
        self.settings.update({"comic_missing_page_ratio": "0"}, group="comic")
        self.assertEqual(self.manager._missing_limit(211), 1)
        self.settings.update({"comic_missing_page_tolerance": "0"}, group="comic")
        self.assertEqual(self.manager._missing_limit(211), 0)

    def test_packs_when_refresh_page_table_fails(self):
        self.settings.update({"comic_missing_page_tolerance": "1"}, group="comic")
        self.manager.scraper = RefreshFailsFakeWnacg()
        self._scan("auto")
        items, _total, _pages = self.manager.store.list_books(per_page=1)
        book_id = int(items[0]["id"])
        self.assertTrue(self.manager.start_collect(ids=[book_id], force=True)[0])
        self.assertTrue(wait_until(
            lambda: self.manager.store.get_book(book_id)["state"] == "partial", 20,
        ))
        book = self.manager.store.get_book(book_id)
        self.assertTrue(book["cbz_path"] and Path(book["cbz_path"]).is_file())
        self.assertEqual(book["page_count"], 3)
        self.assertIn("缺页 1/4", book["error"])

    def test_collect_filter_category_queues_only_that_category(self):
        self._scan("auto")
        started, message = self.manager.start_collect(
            filters={"category": "wnacg_cate_1", "state": "undone"}, limit=0,
        )
        self.assertTrue(started, message)
        self.assertIn("4 本", message)
        self.assertTrue(wait_until(lambda: not self.manager.busy(), 20))

    def test_collect_writes_isolated_cbz(self):
        self._scan("auto")
        items, _total, _pages = self.manager.store.list_books(per_page=1)
        book_id = int(items[0]["id"])
        started, _ = self.manager.start_collect(ids=[book_id], force=True)
        self.assertTrue(started)
        self.assertTrue(wait_until(lambda: self.manager.store.get_book(book_id)["state"] == "done", 15))
        book = self.manager.store.get_book(book_id)
        path = Path(book["cbz_path"])
        self.assertTrue(path.is_file())
        self.assertTrue(str(path).startswith(str(self.root / "comic-root" / "漫画")))
        self.assertTrue(str(path).startswith(str(self.root / "comic-root")))
        self.assertIn("测试漫画", path.name)
        self.assertEqual(path.suffix, ".cbz")
        with zipfile.ZipFile(path) as zf:
            names = [name for name in zf.namelist() if name.lower().endswith((".jpg", ".jpeg", ".png", ".webp"))]
            info = zf.read("ComicInfo.xml").decode("utf-8")
        self.assertEqual(len(names), 2)
        self.assertEqual(names, ["001.jpg", "002.jpg"])
        self.assertIn("<Writer>测试作者</Writer>", info)
        self.assertIn("<Genre>汉化, 测试</Genre>", info)
        self.assertIn("<Summary>用于验证详情与标签</Summary>", info)
        self.assertEqual(len(book["chapters"]), 1)
        self.assertEqual(book["page_count"], 2)
        self.assertFalse((self.root / "comic-root" / "漫画" / ".work" / str(book_id)).exists())

    def test_categories_isolated_from_photo_root(self):
        self._scan("auto")
        self.assertEqual(str(self.manager.root), str(self.root / "comic-root" / "漫画"))

    def test_comic_root_overrides_subdir(self):
        self.settings.update({"comic_root": str(self.root / "漫画最终目录")}, group="comic")
        self.manager.invalidate_paths()
        self.assertEqual(str(self.manager.root), str(self.root / "漫画最终目录"))
        self.assertFalse(str(self.manager.root).endswith("漫画最终目录/漫画"))

    def test_download_root_ending_with_subdir_is_not_duplicated(self):
        self.settings.update({"download_root": str(self.root / "漫画"), "comic_root": ""}, group="comic")
        self.manager.invalidate_paths()
        self.assertEqual(str(self.manager.root), str(self.root / "漫画"))

    def test_mounted_manga_dir_is_auto_detected(self):
        # 容器里 /漫画 是独立挂载点时，即使全局根是 /downloads，漫画也应写 /漫画。
        # 只替换挂载探测，不 mock os.name：os.name 一改，pathlib 会尝试造 PosixPath 直接报错。
        mount = Path("/漫画")
        with mock.patch.object(ComicManager, "_mounted_manga_dir", staticmethod(lambda: mount)):
            self.manager.invalidate_paths()
            self.assertEqual(self.manager.root.as_posix(), "/漫画")

    def test_no_mount_falls_back_to_download_root(self):
        # 本机（Windows）或容器里没有 /漫画 挂载时，仍按根目录 + 子目录落盘。
        with mock.patch.object(ComicManager, "_mounted_manga_dir", staticmethod(lambda: None)):
            self.manager.invalidate_paths()
            self.assertEqual(str(self.manager.root), str(self.root / "comic-root" / "漫画"))

    def test_api_list_detail_and_favorite(self):
        self._scan("auto")
        items, _total, _pages = self.manager.store.list_books(per_page=1)
        book_id = int(items[0]["id"])
        with mock.patch.object(api, "comics", self.manager):
            listing = comics_api.comics(page=1, per_page=30, sort="updated")
            self.assertGreaterEqual(listing["total"], 1)
            first = listing["items"][0]
            self.assertFalse(first["has_cbz"])
            self.assertNotIn("cover_path", first)
            detail = comics_api.comic_detail(book_id)
            self.assertEqual(detail["book"]["id"], book_id)
            fav = comics_api.comic_favorite(book_id)
            self.assertTrue(fav["favorite"])
            fav = comics_api.comic_favorite(book_id)
            self.assertFalse(fav["favorite"])
            with self.assertRaises(Exception):
                comics_api.comic_cbz(book_id)


class ComicSchedulerTests(unittest.TestCase):
    def test_run_now_uses_auto_mode_and_auto_collect(self):
        from app.scheduler import Scheduler

        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "app.db")
            settings = Settings(db)
            schedule_id = db.create_schedule(
                "漫画任务", "03:00", [0, 1, 2, 3, 4, 5, 6], ["wnacg"],
                True, True, "",
            )

            class FakeComics:
                def __init__(self):
                    self.kwargs = None
                    self.jobs = {
                        "scan": {"state": "idle", "message": "", "total": 0, "done": 0,
                                 "failed": 0, "new_count": 0, "errors": [], "started_at": ""},
                        "collect": {"state": "idle", "message": "", "total": 0, "done": 0,
                                    "failed": 0, "errors": [], "started_at": ""},
                        "merge": {"state": "idle", "message": "", "total": 0, "done": 0,
                                  "failed": 0, "errors": [], "started_at": ""},
                    }

                def busy(self):
                    return False

                def status(self):
                    return {"jobs": self.jobs, "stats": {}, "categories": []}

                def start_scan(self, **kwargs):
                    self.kwargs = kwargs
                    self.jobs["scan"] = dict(self.jobs["scan"], state="running",
                                             message="漫画扫描中", started_at="2026-12-13 10:00:00")
                    return True, "started"

            fake = FakeComics()
            scheduler = Scheduler(db, settings, scan=None, photos=None, comics=fake)
            started, _ = scheduler.run_now(schedule_id)
            self.assertTrue(started)
            self.assertEqual(fake.kwargs.get("mode"), "auto")
            self.assertTrue(fake.kwargs.get("auto_collect"))
            db.conn.close()


class WnacgPacingTests(unittest.TestCase):
    def test_listing_uses_scan_interval_as_min_delay(self):
        scraper = WnacgScraper()
        scraper.scan_interval = 0.65
        scraper.get_text = mock.Mock(return_value="<html><body></body></html>")
        scraper.fetch_listing("https://www.wnacg.com/albums-index-cate-1.html", 2)
        kwargs = scraper.get_text.call_args.kwargs
        self.assertAlmostEqual(kwargs["min_delay"], 0.65)

    def test_403_penalizes_host_and_slows_next_pages(self):
        class FakeResponse:
            status_code = 403

        class FakeSession:
            def get(self, *args, **kwargs):
                return FakeResponse()

        scraper = WnacgScraper()
        scraper.scan_interval = 0.65
        scraper._thread_session = lambda: FakeSession()
        with mock.patch.object(wnacg_module, "rate_wait"), \
                mock.patch.object(wnacg_module, "rate_penalty") as penalty:
            with self.assertRaises(WnacgError):
                scraper.get_text("https://www.wnacg.com/albums-index-page-2-cate-1.html")
            penalty.assert_called_once()
            self.assertGreaterEqual(scraper.scan_interval, 1.0)


    def test_200_cloudflare_challenge_is_treated_as_block(self):
        class FakeResponse:
            status_code = 200
            content = b"<html><title>Just a moment...</title><body>cf-chl</body></html>"

        class FakeSession:
            def get(self, *args, **kwargs):
                return FakeResponse()

        scraper = WnacgScraper()
        scraper.scan_interval = 0.65
        scraper._thread_session = lambda: FakeSession()
        with mock.patch.object(wnacg_module, "rate_wait"), \
                mock.patch.object(wnacg_module, "rate_penalty") as penalty:
            with self.assertRaises(WnacgError):
                scraper.get_text("https://www.wnacg.com/albums-index-page-2-cate-1.html")
            penalty.assert_called_once()
            self.assertGreaterEqual(scraper.scan_interval, 1.0)


class ComicScanTuningMigrationTests(unittest.TestCase):
    def test_old_defaults_migrate_once_and_respect_later_user_value(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "comic-tuning.db")
            db.set_setting("comic_scan_interval", "0.65")
            db.set_setting("comic/comic_scan_workers", "6")
            settings = Settings(db)
            self.assertAlmostEqual(
                settings.get_float("comic_scan_interval", 0.0, group="comic"), 1.5
            )
            self.assertEqual(
                settings.get_int("comic_scan_workers", 0, group="comic"), 3
            )
            # 迁移只做一次：用户升级后主动改回 0.65，下次启动不再覆盖。
            settings.update({"comic_scan_interval": "0.65"})
            settings2 = Settings(db)
            self.assertAlmostEqual(
                settings2.get_float("comic_scan_interval", 0.0, group="comic"), 0.65
            )
            db.conn.close()


if __name__ == "__main__":
    unittest.main()
