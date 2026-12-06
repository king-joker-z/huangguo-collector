"""下载前数据检查与缺失图片扫描。"""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app import nfo
from app.covers import ImageRepairManager, recollect_drama
from app.downloader import DownloadManager
from app.db import Database
from app.settings import Settings


class FakeScraper:
    def __init__(self, cover_bytes=b"fakejpeg"):
        self.cover_bytes = cover_bytes
        self.detail_calls = 0

    def fetch_detail(self, site_id):
        self.detail_calls += 1
        return {"site_id": site_id, "cover_url": "https://cdn.example.com/a.jpg", "title": "T"}

    def save_cover(self, site_id, cover_url):
        target = Path(self.cover_dir) / f"{site_id}.jpg"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(self.cover_bytes)
        self.db.execute(
            "UPDATE dramas SET cover_path=? WHERE site_id=?", (str(target), str(site_id))
        )
        return str(target)


class RecollectFakeScraper(FakeScraper):
    def __init__(self):
        super().__init__()
        self.episode_calls = []

    def save_episode_covers(self, site_id, force=False):
        self.episode_calls.append((site_id, force))
        return {"saved": 3, "failed": 1}


class RecollectTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = Database(self.root / "test.db")
        self.settings = Settings(self.db)
        self.settings.update({"download_root": str(self.root / "lib")})
        self.settings.reload()
        self.scraper = RecollectFakeScraper()
        self.scraper.db = self.db
        self.scraper.cover_dir = self.root / "covers"
        self.drama_id, _, _ = self.db.upsert_card({
            "site_id": "ph_r1", "module": "ph_creator", "title": "Recollect Me",
            "url": "https://x.example.com/view_video.php?viewkey=r1",
            "total_ep": 2, "tags": [], "badges": [], "source": "ph",
        })
        self.db.apply_detail("ph_r1", {
            "site_id": "ph_r1", "title": "Recollect Me", "cover_url": "https://cdn.example.com/r.jpg",
            "total_ep": 2,
            "episodes": [{"ep": 1, "site_video_id": "v1", "title": "e1", "cover_url": ""}],
        })

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def test_recollect_saves_cover_and_episode_covers(self):
        res = recollect_drama(self.db, self.settings, {"ph": self.scraper}, self.drama_id)
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["cover"])
        self.assertFalse(res["cover_missing"])
        self.assertEqual(res["episodes_saved"], 3)
        self.assertEqual(res["episodes_failed"], 1)
        self.assertTrue(Path(self.db.get_drama(self.drama_id)["cover_path"]).exists())
        self.assertEqual(self.scraper.episode_calls, [("ph_r1", False)])

    def test_recollect_keeps_old_cover_when_refresh_fails(self):
        target = self.root / "covers" / "ph_r1.jpg"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"old-cover")
        self.db.execute("UPDATE dramas SET cover_path=? WHERE id=?", (str(target), self.drama_id))
        with mock.patch.object(self.scraper, "save_cover", return_value=""), \
                mock.patch("app.covers.COVERS_DIR", target.parent):
            res = recollect_drama(self.db, self.settings, {"ph": self.scraper}, self.drama_id)
        self.assertTrue(res["ok"], res)
        self.assertFalse(res["cover"])
        self.assertTrue(res["cover_kept"])
        self.assertFalse(res["cover_missing"])

    def test_recollect_unknown_source_reports_error(self):
        self.scraper2 = RecollectFakeScraper()
        res = recollect_drama(self.db, self.settings, {}, self.drama_id)
        self.assertFalse(res["ok"])
        self.assertIn("采集器", res["error"])

    def test_drama_cover_falls_back_to_remote_when_file_gone(self):
        drama = self.db.get_drama(self.drama_id)
        self.db.execute("UPDATE dramas SET cover_path=? WHERE id=?",
                        (str(self.root / "covers" / "gone.jpg"), self.drama_id))
        detail = self.db.get_drama_detail(self.drama_id)
        self.assertEqual(detail["cover"], "https://cdn.example.com/r.jpg")

    def test_drama_cover_prefers_existing_local_file(self):
        target = self.root / "covers" / "ph_r1.jpg"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"j")
        self.db.execute("UPDATE dramas SET cover_path=? WHERE id=?", (str(target), self.drama_id))
        with mock.patch("app.db.COVERS_DIR", target.parent):
            detail = self.db.get_drama_detail(self.drama_id)
        self.assertEqual(detail["cover"], "/covers/ph_r1.jpg")


class DownloadMetaTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = Database(self.root / "test.db")
        self.settings = Settings(self.db)
        self.settings.update({"download_root": str(self.root / "lib")})
        self.settings.reload()
        self.scraper = FakeScraper()
        self.scraper.db = self.db
        self.scraper.cover_dir = self.root / "covers"
        self.downloads = DownloadManager(self.db, self.settings, {"ph": self.scraper})
        self.drama_id, _, _ = self.db.upsert_card({
            "site_id": "ph_m1", "module": "ph_creator", "title": "No Cover Item",
            "url": "https://x.example.com/view_video.php?viewkey=m1",
            "total_ep": 1, "tags": [], "badges": [], "source": "ph",
        })
        self.db.execute(
            "INSERT INTO episodes(drama_id,ep,state) VALUES(?,1,'done')", (self.drama_id,)
        )

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def test_missing_cover_triggers_rescrape(self):
        drama = self.db.get_drama(self.drama_id)
        self.assertFalse(drama["cover_path"])
        changed = self.downloads._ensure_metadata(dict(drama))
        self.assertTrue(changed)
        self.assertEqual(self.scraper.detail_calls, 1)
        fresh = self.db.get_drama(self.drama_id)
        self.assertTrue(Path(fresh["cover_path"]).exists())

    def test_existing_cover_skips_rescrape(self):
        cover = self.root / "covers" / "ph_m1.jpg"
        cover.parent.mkdir(parents=True, exist_ok=True)
        cover.write_bytes(b"x")
        self.db.execute("UPDATE dramas SET cover_path=? WHERE id=?", (str(cover), self.drama_id))
        drama = self.db.get_drama(self.drama_id)
        self.assertFalse(self.downloads._ensure_metadata(dict(drama)))
        self.assertEqual(self.scraper.detail_calls, 0)


class ImageRepairTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = Database(self.root / "test.db")
        self.settings = Settings(self.db)
        self.settings.update({"download_root": str(self.root / "lib"), "write_fanart": "1"})
        self.settings.reload()
        self.drama_id, _, _ = self.db.upsert_card({
            "site_id": "ph_i1", "module": "ph_creator", "title": "Missing Images",
            "url": "https://x.example.com/view_video.php?viewkey=i1",
            "total_ep": 1, "tags": [], "badges": [], "source": "ph",
        })
        video = self.root / "lib" / "x.mp4"
        video.parent.mkdir(parents=True, exist_ok=True)
        video.write_bytes(b"v")
        self.db.execute(
            "INSERT INTO episodes(drama_id,ep,state,file_path) VALUES(?,1,'done',?)",
            (self.drama_id, str(video)),
        )
        self.scraper = FakeScraper()
        self.scraper.db = self.db
        self.scraper.cover_dir = self.root / "covers"
        self.images = ImageRepairManager(self.db, self.settings, {"ph": self.scraper})

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def test_collect_finds_missing_images(self):
        hits = self.images.collect(group="film")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["id"], self.drama_id)
        self.assertIn("cover", hits[0]["gaps"])
        self.assertIn("poster", hits[0]["gaps"])

    def test_rescue_cover_saves_image(self):
        drama = dict(self.db.get_drama(self.drama_id))
        self.assertTrue(self.images._rescue_cover(drama, {"ph": self.scraper}))
        self.assertTrue(Path(self.db.get_drama(self.drama_id)["cover_path"]).exists())

    def test_collect_includes_undownloaded_drama_missing_cover(self):
        other, _, _ = self.db.upsert_card({
            "site_id": "ph_n1", "module": "ph_creator", "title": "No Download Yet",
            "url": "https://x.example.com/view_video.php?viewkey=n1",
            "total_ep": 1, "tags": [], "badges": [], "source": "ph",
        })
        hits = {h["id"]: h for h in self.images.collect(group="film")}
        self.assertIn(other, hits)
        self.assertEqual(hits[other]["gaps"], ["cover"])

    def test_run_repairs_cover_only_drama(self):
        other, _, _ = self.db.upsert_card({
            "site_id": "ph_n2", "module": "ph_creator", "title": "Cover Only",
            "url": "https://x.example.com/view_video.php?viewkey=n2",
            "total_ep": 1, "tags": [], "badges": [], "source": "ph",
        })
        started, _ = self.images.start(group="film", drama_ids=[other])
        self.assertTrue(started)
        self.images.thread.join(10)
        st = self.images.status()
        self.assertEqual(st["state"], "done")
        self.assertEqual(st["fixed"], 1)
        self.assertEqual(st["failed"], 0)

    def test_collect_empty_when_images_present(self):
        drama = dict(self.db.get_drama(self.drama_id))
        folder = nfo.show_folder(self.settings, drama)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "poster.jpg").write_bytes(b"p")
        (folder / "fanart.jpg").write_bytes(b"f")
        thumb = nfo.episode_thumb_path(self.settings, drama, 1)
        thumb.parent.mkdir(parents=True, exist_ok=True)
        thumb.write_bytes(b"t")
        cover = self.root / "covers" / "ph_i1.jpg"
        cover.parent.mkdir(parents=True, exist_ok=True)
        cover.write_bytes(b"c")
        self.db.execute("UPDATE dramas SET cover_path=? WHERE id=?", (str(cover), self.drama_id))
        self.assertEqual(self.images.collect(group="film"), [])

    def test_collect_lists_cover_dir_once_regardless_of_library_size(self):
        """整库缺图扫描不能按剧数做文件系统调用，否则几千部剧时预览按钮会超时。"""
        from app import covers as covers_mod
        for n in range(2, 61):
            self.db.upsert_card({
                "site_id": f"ph_bulk{n}", "module": "ph_creator", "title": f"Bulk {n}",
                "url": f"https://x.example.com/view_video.php?viewkey=b{n}",
                "total_ep": 1, "tags": [], "badges": [], "source": "ph",
            })
        calls = {"scandir": 0, "stat": 0}
        real_scandir, real_stat = covers_mod.os.scandir, covers_mod.os.stat
        with mock.patch.object(covers_mod.os, "scandir",
                               lambda p: (calls.__setitem__("scandir", calls["scandir"] + 1),
                                          real_scandir(p))[1]), \
             mock.patch.object(covers_mod.os, "stat",
                               lambda p, **kw: (calls.__setitem__("stat", calls["stat"] + 1),
                                                real_stat(p, **kw))[1]):
            hits = self.images.collect(group="film")
        self.assertGreaterEqual(len(hits), 60)
        # 60 部未下载剧：封面目录只列一次，不应按剧数各查一遍
        self.assertEqual(calls["scandir"], 1)
        self.assertLessEqual(calls["stat"], 6)

    def test_collect_detects_missing_poster_and_zero_byte_cover(self):
        """已下载剧仍要按真实文件判断 poster/缩略图；0 字节封面算缺失。"""
        drama = dict(self.db.get_drama(self.drama_id))
        folder = nfo.show_folder(self.settings, drama)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "poster.jpg").write_bytes(b"")
        cover = self.root / "covers" / "ph_i1.jpg"
        cover.parent.mkdir(parents=True, exist_ok=True)
        cover.write_bytes(b"c")
        self.db.execute("UPDATE dramas SET cover_path=? WHERE id=?", (str(cover), self.drama_id))
        hits = {h["id"]: h for h in self.images.collect(group="film")}
        self.assertIn("poster", hits[self.drama_id]["gaps"])
        cover.write_bytes(b"")
        hits = {h["id"]: h for h in self.images.collect(group="film")}
        self.assertIn("cover", hits[self.drama_id]["gaps"])


if __name__ == "__main__":
    unittest.main()
