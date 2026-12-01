"""Emby 演员头像：写 .actors/<演员名>.jpg，且 NFO 里的 name 与文件名一致。"""
import tempfile
import unittest
from pathlib import Path

from app import nfo
from app.db import Database
from app.settings import Settings


class ActorArtTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = Database(self.root / "test.db")
        self.settings = Settings(self.db)
        self.settings.update({"download_root": str(self.root / "lib")})
        self.settings.reload()
        self.avatar = self.root / "avatar.jpg"
        self.avatar.write_bytes(b"\xff\xd8\xff" + b"x" * 800)

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def _drama(self):
        drama_id, _, _ = self.db.upsert_card({
            "site_id": "ph_e1", "module": "ph_creator", "title": "Movie One",
            "url": "https://x.example.com/view_video.php?viewkey=e1",
            "total_ep": 1, "tags": [], "badges": [], "source": "ph",
        })
        self.db.execute(
            "UPDATE dramas SET actors_json=? WHERE id=?",
            ('[{"name": "Interracial Pass", "role": "演员", "thumb": "%s"}]'
             % str(self.avatar).replace("\\", "\\\\"), drama_id),
        )
        return self.db.get_drama_detail(drama_id)

    def test_actors_folder_matches_nfo_name(self):
        drama = self._drama()
        folder = nfo.show_folder(self.settings, drama)
        folder.mkdir(parents=True, exist_ok=True)
        nfo.write_show_nfo(self.settings, drama, [])
        actors_dir = folder / ".actors"
        self.assertTrue((actors_dir / "Interracial Pass.jpg").is_file())
        self.assertTrue((actors_dir / "Interracial_Pass.jpg").is_file())
        text = (folder / "movie.nfo").read_text(encoding="utf-8") if (folder / "movie.nfo").exists() else ""
        if not text:
            nfos = list(folder.glob("*.nfo"))
            text = nfos[0].read_text(encoding="utf-8") if nfos else ""
        self.assertIn("<name>Interracial Pass</name>", text)
        self.assertIn(".actors/Interracial Pass.jpg", text)

    def test_illegal_chars_removed_from_filename(self):
        self.assertEqual(nfo._actor_filename("a/b:c*?"), "abc")
        self.assertEqual(nfo._actor_filename("   "), "actor")


if __name__ == "__main__":
    unittest.main()
