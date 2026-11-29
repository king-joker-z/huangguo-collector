"""fanart / 缩略图统一用 poster：生成规则与刷新接口。"""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

from app import nfo
from app.db import Database
from app.settings import Settings


class ArtTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = Database(self.root / "test.db")
        self.settings = Settings(self.db)
        self.settings.update({"download_root": str(self.root / "lib")}, group="film")
        self.settings.update({"download_root": str(self.root / "lib")}, group="duanju")
        self.settings.update({"download_root": str(self.root / "lib")})
        self.settings.reload()
        self.cover = self.root / "cover.jpg"
        Image.new("RGB", (1280, 720), (40, 90, 160)).save(self.cover, "JPEG")
        self.ep_covers = self.root / "ep_covers"
        self.ep_patch = mock.patch.object(nfo, "EPISODE_COVERS_DIR", self.ep_covers)
        self.ep_patch.start()

    def tearDown(self):
        self.ep_patch.stop()
        self.db.conn.close()
        self.tmp.cleanup()

    def _movie(self, site_id="ph_a", title="A Movie", title_zh="中文片名"):
        return {
            "module": "ph_creator",
            "source": "ph",
            "site_id": site_id,
            "title": title,
            "title_zh": title_zh,
            "year": 2025,
            "tags_site": [],
            "actors": [],
            "cover_path": str(self.cover),
        }

    def test_fanart_is_same_image_as_poster(self):
        drama = self._movie()
        nfo.write_art(self.settings, drama)
        folder = nfo.show_folder(self.settings, drama)
        self.assertEqual((folder / "fanart.jpg").read_bytes(),
                         (folder / "poster.jpg").read_bytes())

    def test_episode_thumb_is_poster_copy(self):
        drama = self._movie()
        episode = {"ep": 1, "state": "done", "file_path": "/x/a.mp4"}
        nfo.write_art(self.settings, drama)
        target = nfo.generate_episode_thumb(self.settings, drama, episode)
        folder = nfo.show_folder(self.settings, drama)
        self.assertTrue(target)
        self.assertEqual((folder / "中文片名 (2025)-thumb.jpg").read_bytes(),
                         (folder / "poster.jpg").read_bytes())
        self.assertEqual((self.ep_covers / "ph_a_1.jpg").read_bytes(),
                         (folder / "poster.jpg").read_bytes())

    def test_refresh_only_touches_fanart_and_thumbs(self):
        drama = self._movie(site_id="ph_b", title="B Movie", title_zh="第二部")
        folder = nfo.show_folder(self.settings, drama)
        folder.mkdir(parents=True, exist_ok=True)
        # 已有正常产物：poster 与 NFO 都不该被这个刷新改动
        Image.new("RGB", (1280, 720), (200, 40, 60)).save(folder / "poster.jpg", "JPEG")
        nfo_path = folder / "第二部 (2025).nfo"
        nfo_path.write_text("<movie><title>旧内容</title></movie>", "utf-8")
        (folder / "fanart.jpg").write_bytes(b"blurred-old")
        episodes = [{"ep": 1, "state": "done", "file_path": "/x/a.mp4"}]

        written = nfo.refresh_fanart_thumb(self.settings, drama, episodes)

        self.assertGreaterEqual(written, 2)
        self.assertEqual((folder / "fanart.jpg").read_bytes(),
                         (folder / "poster.jpg").read_bytes())
        thumb = folder / "第二部 (2025)-thumb.jpg"
        self.assertEqual(thumb.read_bytes(), (folder / "poster.jpg").read_bytes())
        self.assertEqual((self.ep_covers / "ph_b_1.jpg").read_bytes(),
                         (folder / "poster.jpg").read_bytes())
        # NFO 原样保留
        self.assertEqual(nfo_path.read_text("utf-8"),
                         "<movie><title>旧内容</title></movie>")

    def test_tv_episode_thumb_in_season_folder(self):
        drama = {
            "module": "duanju",
            "source": "huangguo",
            "site_id": "hg_tv1",
            "title": "TV Show",
            "title_zh": "剧集名",
            "year": 2026,
            "tags_site": [],
            "actors": [],
            "cover_path": str(self.cover),
        }
        nfo.write_art(self.settings, drama)
        nfo.generate_episode_thumb(self.settings, drama, {"ep": 2, "state": "done"})
        season = nfo.season_folder(self.settings, drama)
        thumb = season / "剧集名 - S01E02-thumb.jpg"
        self.assertTrue(thumb.exists())
        self.assertEqual(thumb.read_bytes(),
                         (nfo.show_folder(self.settings, drama) / "poster.jpg").read_bytes())


if __name__ == "__main__":
    unittest.main()
