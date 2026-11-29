"""本地标题一致性检测：只挑出「DB 已是译名、本地还是旧名」的条目。"""
import tempfile
import unittest
from pathlib import Path

from app import nfo
from app.db import Database
from app.settings import Settings


class LocalNameStateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = Database(self.root / "test.db")
        self.settings = Settings(self.db)
        self.settings.update({"download_root": str(self.root / "lib")}, group="film")
        self.settings.update({"download_root": str(self.root / "lib")})
        self.settings.reload()

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def _movie(self, title, old_name):
        """造一部已下载电影：本地目录与文件仍是旧的英文名。"""
        folder = self.root / "lib" / "博主影片" / old_name
        folder.mkdir(parents=True)
        video = folder / f"{old_name}.mp4"
        video.write_bytes(b"x")
        return {
            "id": 9001,
            "site_id": "ph_t1",
            "module": "ph_creator",
            "title": old_name,
            "title_zh": title,
            "total_ep": 1,
            "keep_separate": 0,
        }, [{"ep": 1, "state": "done", "file_path": str(video), "size": 1}]

    def test_old_english_folder_is_detected(self):
        drama, episodes = self._movie("中文译名", "Old English Title (2020)")
        state = nfo.local_name_state(self.settings, drama, episodes)
        self.assertIsNotNone(state)
        self.assertEqual(state["kind"], "folder")
        self.assertIn("中文译名", state["expected"])

    def test_after_sync_no_mismatch(self):
        drama, episodes = self._movie("中文译名", "Old English Title (2020)")
        updates = nfo.sync_local(self.settings, drama, episodes)
        self.assertEqual(len(updates), 1)
        self.assertTrue(Path(updates[0]["path"]).exists())
        for episode in episodes:
            episode["file_path"] = updates[0]["path"]
        self.assertIsNone(nfo.local_name_state(self.settings, drama, episodes))

    def test_chinese_title_match(self):
        """本来就是中文标题、目录也对：不该被判定为待同步。"""
        expected = nfo.show_folder(self.settings, {
            "id": 9002, "site_id": "ph_t2", "module": "ph_creator",
            "title": "原生中文", "title_zh": None, "total_ep": 1,
        })
        expected.mkdir(parents=True)
        video = expected / (nfo.movie_basename({
            "id": 9002, "module": "ph_creator", "title": "原生中文", "title_zh": None,
        }) + ".mp4")
        video.write_bytes(b"x")
        drama = {"id": 9002, "site_id": "ph_t2", "module": "ph_creator",
                 "title": "原生中文", "title_zh": None, "total_ep": 1}
        self.assertIsNone(nfo.local_name_state(
            self.settings, drama, [{"ep": 1, "state": "done", "file_path": str(video)}]
        ))


if __name__ == "__main__":
    unittest.main()
