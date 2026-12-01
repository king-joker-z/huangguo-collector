"""下载前数据检查与缺失图片扫描。"""
import tempfile
import unittest
from pathlib import Path

from app import nfo
from app.covers import ImageRepairManager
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


if __name__ == "__main__":
    unittest.main()
