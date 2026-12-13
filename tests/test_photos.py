"""写真模块端到端测试：不联网，用假站点验证扫描 → 下载 → CBZ → 清理原图。"""
from __future__ import annotations

import io
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

from app import photos_cbz
from app.db import Database
from app.photos import PhotoManager
from app.photos_cbz import page_count as cbz_page_count
from app.settings import Settings


class FakeXiuren:
    source = "xiuren"
    site_base = "https://example.test"

    def __init__(self) -> None:
        self.calls = []

    def fetch_nav(self):
        return [
            {"key": "jigou", "parent_key": "", "label": "秀人旗下", "url": "/jigou", "kind": "group", "sort": 0},
            {"key": "jigou-xingyan", "parent_key": "jigou", "label": "星颜社", "url": "/jigou/xingyan", "kind": "channel", "sort": 1},
            {"key": "jigou-other", "parent_key": "jigou", "label": "其他机构", "url": "/jigou/other", "kind": "channel", "sort": 2},
            {"key": "girls", "parent_key": "", "label": "网络美女", "url": "/girls", "kind": "channel", "sort": 3},
        ]

    def fetch_listing(self, url: str, page: int = 1):
        self.calls.append(("list", url, page))
        return [{
            "source": "xiuren", "site_id": "jigou/xingyan/1",
            "title": "测试套图 01", "url": "https://example.test/set/1",
            "cover_url": "https://example.test/cover.jpg", "published_at": "2026-12-01",
            "tags": [], "total_images": 0,
        }], 1, 1

    def fetch_detail(self, url: str):
        self.calls.append(("detail", url))
        return {
            "source": "xiuren", "site_id": "jigou/xingyan/1", "title": "测试套图 01",
            "url": url, "cover_url": "https://example.test/cover.jpg",
            "published_at": "2026-12-01", "tags": ["测试", "写真"],
            "total_images": 3,
            "images": [
                {"idx": 1, "url": "https://example.test/1.jpg"},
                {"idx": 2, "url": "https://example.test/2.jpg"},
                {"idx": 3, "url": "https://example.test/3.jpg"},
            ],
        }

    @staticmethod
    def _jpeg(width: int = 320, height: int = 480) -> bytes:
        image = Image.new("RGB", (width, height), (120, 80, 90))
        buf = io.BytesIO()
        image.save(buf, "JPEG", quality=80)
        return buf.getvalue()

    def get_bytes(self, url: str, timeout: int = 30):
        return self._jpeg(), "image/jpeg"

    def download_image(self, url: str, target: Path):
        content = self._jpeg()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        return len(content), "image/jpeg"


class PartialFakeXiuren(FakeXiuren):
    """第 2 张图固定 404，模拟站点坏图。"""

    def download_image(self, url: str, target: Path):
        if url.endswith("/2.jpg"):
            raise RuntimeError("图片 HTTP 404: https://example.test/2.jpg")
        return super().download_image(url, target)


class SlowFakeXiuren(FakeXiuren):
    """记录同时进入详情页的套图数量，用于验证多本并行。"""

    def __init__(self) -> None:
        super().__init__()
        self.active = 0
        self.max_active = 0
        self._counter_lock = threading.Lock()

    def fetch_detail(self, url: str):
        with self._counter_lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            time.sleep(0.15)
            detail = super().fetch_detail(url)
            suffix = url.rstrip("/").rsplit("/", 1)[-1]
            detail["title"] = f"测试套图 {suffix}"
            detail["site_id"] = f"set/{suffix}"
            return detail
        finally:
            with self._counter_lock:
                self.active -= 1


def wait_until(predicate, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


class MultiPageFakeXiuren(FakeXiuren):
    """5 页 ×20 本，用来验证详情队列不会等列表扫完才启动。"""

    def fetch_listing(self, url: str, page: int = 1):
        self.calls.append(("list", url, page))
        cards = [{
            "source": "xiuren", "site_id": f"jigou/xingyan/{page}-{index}",
            "title": f"测试套图 {page}-{index}",
            "url": f"https://example.test/set/{page}-{index}",
            "cover_url": "https://example.test/cover.jpg", "published_at": "2026-12-01",
            "tags": [], "total_images": 0,
        } for index in range(20)]
        return cards, 5, 100

    def fetch_detail(self, url: str):
        time.sleep(0.01)
        suffix = url.rstrip("/").rsplit("/", 1)[-1]
        return {
            "source": "xiuren", "site_id": f"jigou/xingyan/{suffix}",
            "title": f"测试套图 {suffix}", "url": url,
            "cover_url": "https://example.test/cover.jpg",
            "published_at": "2026-12-01", "tags": ["批量"],
            "total_images": 3,
            "images": [
                {"idx": 1, "url": "https://example.test/1.jpg"},
                {"idx": 2, "url": "https://example.test/2.jpg"},
                {"idx": 3, "url": "https://example.test/3.jpg"},
            ],
        }


class PhotoManagerTests(unittest.TestCase):
    def test_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = Database(root / "photo.db")
            settings = Settings(db)
            settings.update({"download_root": str(root / "lib"), "photo_workers": "2"})
            settings.reload()
            fake = FakeXiuren()
            manager = PhotoManager(db, settings, scraper=fake)
            manager.cover_dir = root / "covers"
            manager.cover_dir.mkdir(parents=True, exist_ok=True)

            started, _ = manager.start_scan(categories=["jigou-xingyan"], pages=1, details=False)
            self.assertTrue(started)
            self.assertTrue(wait_until(lambda: manager.status()["scan"]["state"] == "done"))
            items = manager.store.list_sets(category="jigou-xingyan")["items"]
            self.assertEqual(len(items), 1)
            set_id = int(items[0]["id"])

            started, _ = manager.start_collect(ids=[set_id])
            self.assertTrue(started)
            self.assertTrue(wait_until(lambda: manager.status()["collect"]["state"] == "done", timeout=20))
            self.assertTrue(wait_until(lambda: manager.status()["merge"]["state"] == "done", timeout=20))

            row = manager.store.get_set(set_id)
            self.assertEqual(row["state"], "done")
            self.assertEqual(row["page_count"], 3)
            self.assertEqual(row["downloaded_images"], 3)
            self.assertTrue(row["pdf_path"] and Path(row["pdf_path"]).is_file())
            self.assertEqual(cbz_page_count(row["pdf_path"]), 3)
            self.assertTrue(row["cover_path"] and Path(row["cover_path"]).is_file())
            self.assertFalse((manager.root / ".work" / str(set_id)).exists())
            self.assertEqual(row["tags"], ["测试", "写真"])
            self.assertGreater(row["pdf_size"], 0)
            db.conn.close()

    def test_collect_reuses_images_from_scan_details(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = Database(root / "photo.db")
            settings = Settings(db)
            settings.update({"download_root": str(root / "lib"), "photo_workers": "2"})
            settings.reload()
            fake = FakeXiuren()
            manager = PhotoManager(db, settings, scraper=fake)
            manager.cover_dir = root / "covers"
            manager.cover_dir.mkdir(parents=True, exist_ok=True)
            started, _ = manager.start_scan(
                categories=["jigou-xingyan"], pages=1, details=True,
            )
            self.assertTrue(started)
            self.assertTrue(wait_until(lambda: manager.status()["scan"]["state"] == "done"))
            row = manager.store.list_sets(category="jigou-xingyan")["items"][0]
            self.assertEqual(len(fake.calls), 2)  # 1 列表 + 1 详情
            started, _ = manager.start_collect(ids=[int(row["id"])])
            self.assertTrue(started)
            self.assertTrue(wait_until(
                lambda: manager.status()["collect"]["state"] == "done", timeout=20,
            ))
            self.assertTrue(wait_until(
                lambda: manager.status()["merge"]["state"] == "done", timeout=20,
            ))
            # 详情已由扫描写入完整图片 URL，采集不应再打开第二次详情。
            self.assertEqual(len([call for call in fake.calls if call[0] == "detail"]), 1)
            self.assertEqual(manager.store.get_set(int(row["id"]))["state"], "done")
            db.conn.close()

    def test_scan_auto_collect_limit_zero_disables_queue(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = Database(root / "photo.db")
            settings = Settings(db)
            settings.update({
                "download_root": str(root / "lib"),
                "photo_workers": "2",
                "photo_auto_collect_limit": "0",
            }, group="photo")
            settings.reload()
            fake = FakeXiuren()
            manager = PhotoManager(db, settings, scraper=fake)
            manager.cover_dir = root / "covers"
            manager.cover_dir.mkdir(parents=True, exist_ok=True)
            with mock.patch.object(manager, "start_collect", wraps=manager.start_collect) as start_collect:
                started, _ = manager.start_scan(
                    categories=["jigou-xingyan"], pages=1, details=False, auto_collect=True,
                )
                self.assertTrue(started)
                self.assertTrue(wait_until(
                    lambda: manager.status()["scan"]["state"] in ("done", "error", "canceled"), 20,
                ))
                # UI 明确 0 = 不自动入队；旧代码会继续把整批新增塞进队列。
                start_collect.assert_not_called()
            self.assertEqual(manager.queue, [])
            db.conn.close()

    def test_partial_broken_image_still_builds_pdf(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = Database(root / "photo.db")
            settings = Settings(db)
            settings.update({"download_root": str(root / "lib"), "photo_workers": "2"})
            settings.reload()
            manager = PhotoManager(db, settings, scraper=PartialFakeXiuren())
            manager.cover_dir = root / "covers"
            manager.cover_dir.mkdir(parents=True, exist_ok=True)
            started, _ = manager.start_scan(categories=["jigou-xingyan"], pages=1, details=False)
            self.assertTrue(started)
            self.assertTrue(wait_until(lambda: manager.status()["scan"]["state"] == "done"))
            set_id = int(manager.store.list_sets(category="jigou-xingyan")["items"][0]["id"])
            started, _ = manager.start_collect(ids=[set_id])
            self.assertTrue(started)
            self.assertTrue(wait_until(lambda: manager.status()["merge"]["state"] == "done", timeout=20))
            row = manager.store.get_set(set_id)
            self.assertEqual(row["state"], "done")
            self.assertEqual(row["page_count"], 2)
            self.assertIn("缺少 1 张", row["error"])
            self.assertTrue(Path(row["pdf_path"]).is_file())
            db.conn.close()

    def test_store_filters_and_favorite(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "photo.db")
            manager = PhotoManager(db, Settings(db), scraper=FakeXiuren())
            for index in range(3):
                set_id, _ = manager.store.upsert_set({
                    "site_id": f"set/{index}", "title": f"套图 {index}", "url": f"https://example.test/{index}",
                    "published_at": f"2026-12-0{index + 1}", "tags": ["A"] if index < 2 else ["B"],
                }, "jigou-xingyan", "星颜社")
                if index == 0:
                    manager.store.update_set(set_id, state="done", favorite=1)
            data = manager.store.list_sets(category="jigou-xingyan", tag="A", per_page=1)
            self.assertEqual(data["total"], 2)
            self.assertEqual(data["pages"], 2)
            favorite = manager.store.list_sets(state="all", favorite=True)
            self.assertEqual(favorite["total"], 1)
            self.assertEqual(manager.store.list_sets(state="undone")["total"], 2)
            self.assertEqual(manager.store.stats()["undone"], 2)
            ids = manager.store.collect_ids(filters={"state": "pending"}, limit=10)
            self.assertEqual(len(ids), 2)
            ids = manager.store.collect_ids(filters={"state": "undone"}, limit=0)
            self.assertEqual(len(ids), 2)
            db.conn.close()

    def test_refresh_categories_keeps_scanned_page_stats(self):
        # 导航刷新不带 total_pages/total_sets，不能用 0 覆盖扫描记录的真实值。
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "photo.db")
            manager = PhotoManager(db, Settings(db), scraper=FakeXiuren())
            manager.store.replace_categories([{
                "key": "cat", "label": "分类", "url": "/cat", "kind": "leaf",
                "total_pages": 7, "total_sets": 120,
            }])
            # 模拟 /photos/nav/refresh：导航项没有分页统计
            manager.store.replace_categories([{
                "key": "cat", "label": "分类", "url": "/cat", "kind": "leaf",
            }])
            cat = manager.store.category("cat")
            self.assertEqual(cat["total_pages"], 7)
            self.assertEqual(cat["total_sets"], 120)
            db.conn.close()

    def test_hidden_categories_filter_tree_list_tags_and_stats(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "photo.db")
            settings = Settings(db)
            manager = PhotoManager(db, settings, scraper=FakeXiuren())
            manager.store.replace_categories([
                {"key": "grp", "label": "组", "kind": "group", "sort": 1},
                {"key": "grp-a", "label": "A", "parent_key": "grp", "kind": "leaf", "sort": 2},
                {"key": "grp-b", "label": "B", "parent_key": "grp", "kind": "leaf", "sort": 3},
                {"key": "other", "label": "其他", "kind": "leaf", "sort": 4},
            ])
            for index, key in enumerate(["grp-a", "grp-b", "other"]):
                manager.store.upsert_set({
                    "site_id": f"set/{key}", "title": key, "url": f"https://example.test/{key}",
                    "tags": ["标签"] if key == "grp-a" else ["别的"],
                }, key, key)
            settings.update({"photo_hide_categories": "grp"}, group="photo")
            hidden = manager.hidden_categories()
            self.assertEqual(hidden, {"grp", "grp-a", "grp-b"})
            visible = [item for item in manager.store.categories() if item["key"] not in hidden]
            self.assertEqual([item["key"] for item in visible], ["other"])
            data = manager.store.list_sets(exclude_categories=hidden)
            self.assertEqual(data["total"], 1)
            self.assertEqual(data["items"][0]["category_key"], "other")
            self.assertEqual([item["name"] for item in manager.store.tags(exclude_categories=hidden)], ["别的"])
            stats = manager.photo_stats()
            self.assertEqual(stats["total"], 1)
            self.assertEqual(stats["categories"], 1)
            db.conn.close()

    def test_full_scan_respects_excluded_categories(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = Database(root / "photo.db")
            settings = Settings(db)
            settings.update({"photo_scan_exclude": "jigou-other"}, group="photo")
            fake = FakeXiuren()
            manager = PhotoManager(db, settings, scraper=fake)
            manager.cover_dir = root / "covers"
            manager.cover_dir.mkdir(parents=True, exist_ok=True)

            started, _ = manager.start_scan(categories=[], pages=1, details=False)
            self.assertTrue(started)
            self.assertTrue(wait_until(lambda: manager.status()["scan"]["state"] == "done"))
            listed = [call[1] for call in fake.calls if call[0] == "list"]
            self.assertEqual(listed, ["/jigou/xingyan", "/girls"])

            # 手动明确选中的分类优先，不被排除设置挡住。
            fake.calls.clear()
            started, _ = manager.start_scan(categories=["jigou-other"], pages=1, details=False)
            self.assertTrue(started)
            self.assertTrue(wait_until(lambda: manager.status()["scan"]["state"] == "done"))
            listed = [call[1] for call in fake.calls if call[0] == "list"]
            self.assertEqual(listed, ["/jigou/other"])
            db.conn.close()

    def test_full_scan_can_exclude_group(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = Database(root / "photo.db")
            settings = Settings(db)
            settings.update({"photo_scan_exclude": "jigou"}, group="photo")
            fake = FakeXiuren()
            manager = PhotoManager(db, settings, scraper=fake)
            manager.cover_dir = root / "covers"
            manager.cover_dir.mkdir(parents=True, exist_ok=True)

            started, _ = manager.start_scan(categories=[], pages=1, details=False)
            self.assertTrue(started)
            self.assertTrue(wait_until(lambda: manager.status()["scan"]["state"] == "done"))
            listed = [call[1] for call in fake.calls if call[0] == "list"]
            self.assertEqual(listed, ["/girls"])
            expanded = manager._scan_excluded(["jigou"], expand_groups=True)
            self.assertIn("jigou-xingyan", expanded)
            self.assertIn("jigou-other", expanded)
            db.conn.close()

    def test_collect_multiple_sets_concurrently(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = Database(root / "photo.db")
            settings = Settings(db)
            settings.update({
                "download_root": str(root / "lib"),
                "photo_workers": "1",
                "photo_set_concurrency": "3",
            })
            settings.reload()
            fake = SlowFakeXiuren()
            manager = PhotoManager(db, settings, scraper=fake)
            manager.cover_dir = root / "covers"
            manager.cover_dir.mkdir(parents=True, exist_ok=True)
            ids = []
            for i in range(3):
                set_id, _ = manager.store.upsert_set({
                    "site_id": f"set/{i}", "title": f"测试套图 {i}",
                    "url": f"https://example.test/set/{i}",
                    "cover_url": "https://example.test/cover.jpg",
                    "published_at": "2026-12-01", "tags": [], "total_images": 3,
                }, "jigou-xingyan", "星颜社")
                ids.append(set_id)
            started, _ = manager.start_collect(ids=ids)
            self.assertTrue(started)
            self.assertTrue(wait_until(lambda: manager.status()["collect"]["state"] == "done", timeout=30))
            self.assertTrue(wait_until(lambda: manager.status()["merge"]["state"] == "done", timeout=30))
            self.assertGreaterEqual(fake.max_active, 2)
            for set_id in ids:
                self.assertEqual(manager.store.get_set(set_id)["state"], "done")
            db.conn.close()

    def test_queued_downloads_survive_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = Database(root / "photo.db")
            settings = Settings(db)
            settings.update({"download_root": str(root / "lib"), "photo_set_concurrency": "1"})
            settings.reload()
            fake = FakeXiuren()
            manager = PhotoManager(db, settings, scraper=fake)
            manager.cover_dir = root / "covers"
            manager.cover_dir.mkdir(parents=True, exist_ok=True)
            ids = []
            for i in range(2):
                set_id, _ = manager.store.upsert_set({
                    "site_id": f"set/{i}", "title": f"测试套图 {i}",
                    "url": f"https://example.test/set/{i}",
                    "cover_url": "https://example.test/cover.jpg",
                    "published_at": "2026-12-01", "tags": [], "total_images": 3,
                }, "jigou-xingyan", "星颜社")
                manager.store.update_set(set_id, state="queued")
                ids.append(set_id)

            restarted = PhotoManager(db, settings, scraper=fake)
            restarted.cover_dir = root / "covers"
            restarted.start_restored()
            self.assertEqual(restarted.status()["collect"]["state"], "running")
            self.assertTrue(wait_until(lambda: restarted.status()["merge"]["state"] == "done", timeout=20))
            for set_id in ids:
                self.assertEqual(restarted.store.get_set(set_id)["state"], "done")
            time.sleep(0.2)
            db.conn.close()

    def test_scan_exclude_merges_global_and_task_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "photo.db")
            settings = Settings(db)
            settings.update({"photo_scan_exclude": "jigou-other"}, group="photo")
            manager = PhotoManager(db, settings, scraper=FakeXiuren())
            keys = manager._scan_excluded(["girls"])
            self.assertIn("jigou-other", keys)
            self.assertIn("girls", keys)
            db.conn.close()

    def test_download_slot_releases_before_pdf_merge(self):
        with tempfile.TemporaryDirectory() as tmp:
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
            fake = FakeXiuren()
            manager = PhotoManager(db, settings, scraper=fake)
            manager.cover_dir = root / "covers"
            manager.cover_dir.mkdir(parents=True, exist_ok=True)
            ids = []
            for i in range(2):
                set_id, _ = manager.store.upsert_set({
                    "site_id": f"set/{i}", "title": f"测试套图 {i}",
                    "url": f"https://example.test/set/{i}",
                    "cover_url": "https://example.test/cover.jpg",
                    "published_at": "2026-12-01", "tags": [], "total_images": 3,
                }, "jigou-xingyan", "星颜社")
                ids.append(set_id)

            merge_started = threading.Event()
            release_merge = threading.Event()
            real_write_cbz = photos_cbz.write_cbz_from_files

            def slow_write(*args, **kwargs):
                merge_started.set()
                release_merge.wait(10)
                return real_write_cbz(*args, **kwargs)

            with mock.patch("app.photos.write_cbz_from_files", side_effect=slow_write):
                started, _ = manager.start_collect(ids=ids)
                self.assertTrue(started)
                # 第一本进入合并并卡住；下载槽已经释放，第二本应该开始抓详情。
                self.assertTrue(merge_started.wait(5))
                self.assertTrue(wait_until(
                    lambda: len([c for c in fake.calls if c[0] == "detail"]) >= 2, timeout=5
                ))
                release_merge.set()
                self.assertTrue(wait_until(lambda: manager.status()["merge"]["state"] == "done", timeout=20))
            db.conn.close()

    def test_collect_ids_can_exclude_categories(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "photo.db")
            manager = PhotoManager(db, Settings(db), scraper=FakeXiuren())
            first, _ = manager.store.upsert_set({"site_id": "set/a", "title": "保留分类"}, "jigou-xingyan", "星颜社")
            manager.store.upsert_set({"site_id": "set/b", "title": "排除分类"}, "jigou-other", "其他机构")
            ids = manager.store.collect_ids(
                filters={"state": "new", "exclude_categories": ["jigou-other"]}, limit=0
            )
            self.assertEqual(ids, [first])
            db.conn.close()

    def test_scan_details_pipeline_consumes_queue_before_done(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = Database(root / "photo.db")
            settings = Settings(db)
            settings.update({
                "photo_scan_workers": "3",
                "photo_detail_workers": "4",
            }, group="photo")
            manager = PhotoManager(db, settings, scraper=MultiPageFakeXiuren())
            manager.cover_dir = root / "covers"
            manager.cover_dir.mkdir(parents=True, exist_ok=True)
            started, _ = manager.start_scan(
                categories=["jigou-xingyan"], pages=5, details=True,
            )
            self.assertTrue(started)
            self.assertTrue(wait_until(
                lambda: manager.status()["scan"]["state"] == "done", timeout=20,
            ))
            scan = manager.status()["scan"]
            self.assertEqual(scan["new"], 100)
            self.assertEqual(scan["detail_total"], 100)
            self.assertEqual(scan["detail_done"], 100)
            self.assertEqual(scan["detail_failed"], 0)
            self.assertEqual(manager.store.list_sets(category="jigou-xingyan")["total"], 100)
            db.conn.close()

    def test_photo_root_is_group_scoped(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            db = Database(base / "photo.db")
            settings = Settings(db)
            settings.update({"download_root": str(base / "short")}, group="duanju")
            settings.update({
                "download_root": str(base / "photo"),
                "photo_subdir": "套图",
            }, group="photo")
            manager = PhotoManager(db, settings, scraper=FakeXiuren())
            self.assertEqual(manager.root, base / "photo" / "套图")
            self.assertEqual(settings.root_for("duanju"), base / "short")

            settings.update({"photo_subdir": ""}, group="photo")
            self.assertEqual(manager.root, base / "photo")
            db.conn.close()


if __name__ == "__main__":
    unittest.main()
