"""译名同步本地：目录/视频/NFO/缩略图改名 + 数据库路径回写。"""
import tempfile
import unittest
from pathlib import Path

from app import nfo
from app.db import Database
from app.settings import Settings


class LocalSyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = Database(self.root / "test.db")
        self.settings = Settings(self.db)
        self.settings.update(
            {"download_root": str(self.root / "lib"), "translate_sync_local": "1"},
            group="film",
        )
        self.settings.update({"download_root": str(self.root / "lib")}, group="duanju")
        self.settings.reload()

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def _make(self, site_id, module, english, total_ep=1):
        did, _, _ = self.db.upsert_card({
            "site_id": site_id,
            "module": module,
            "title": english,
            "url": "https://x.example.com/view_video.php?viewkey=" + site_id,
            "total_ep": total_ep,
            "tags": [],
            "badges": [],
            "source": "ph",
        })
        for ep in range(1, total_ep + 1):
            self.db.execute(
                "INSERT INTO episodes(drama_id,ep,state) VALUES(?,?,'pending')", (did, ep)
            )
        return did

    def _lay_down(self, module, english, year, eps):
        """按纯英文标题落盘，模拟翻译前的本地文件。"""
        drama = {"module": module, "title": english, "title_zh": "", "year": year}
        folder = nfo.show_folder(self.settings, drama)
        for ep in eps:
            path = nfo.episode_path(self.settings, drama, ep)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"video-" + bytes([ep]))
            path.with_suffix(".nfo").write_text("<x/>", "utf-8")
            path.with_name(path.stem + "-thumb.jpg").write_bytes(b"thumb")
        (folder / "poster.jpg").write_bytes(b"poster")
        return folder

    def test_movie_folder_and_file_renamed(self):
        did = self._make("m1", "ph_creator", "Old English Title")
        old_folder = self._lay_down("ph_creator", "Old English Title", 2019, [1])
        old_path = Path(
            str(self.db.query_one(
                "SELECT file_path FROM episodes WHERE drama_id=?", (did,)
            )["file_path"] or "")
        )
        # 用落盘后的真实旧路径回写，模拟下载完成后的数据库状态
        old_path = next(old_folder.glob("*.mp4"))
        self.db.set_episode_state(did, 1, "done", str(old_path), old_path.stat().st_size)
        self.db.execute("UPDATE dramas SET title_zh=?, year=? WHERE id=?",
                        ("中文片名", 2019, did))

        detail = self.db.get_drama_detail(did)
        updates = nfo.sync_local(self.settings, detail, detail["episodes"])

        self.assertFalse(old_folder.exists())
        self.assertEqual(len(updates), 1)
        new_path = Path(updates[0]["path"])
        self.assertTrue(new_path.exists())
        self.assertEqual(new_path.name, "中文片名 (2019).mp4")
        self.assertTrue(new_path.parent.name.startswith("中文片名"))
        self.assertTrue(new_path.with_suffix(".nfo").exists())
        self.assertIn("<title>中文片名</title>", new_path.with_suffix(".nfo").read_text("utf-8"))
        self.assertTrue((new_path.parent / "poster.jpg").exists())
        self.assertTrue((new_path.parent / "中文片名 (2019)-thumb.jpg").exists())

    def test_series_episodes_renamed_in_season_folder(self):
        did = self._make("s1", "duanju", "Old Series Title", total_ep=2)
        old_folder = self._lay_down("duanju", "Old Series Title", 2021, [1, 2])
        for ep in (1, 2):
            path = next(old_folder.glob(f"Season 01/*S01E{ep:02d}.mp4"))
            self.db.set_episode_state(did, ep, "done", str(path), path.stat().st_size)
        self.db.execute("UPDATE dramas SET title_zh=?, year=? WHERE id=?",
                        ("中文剧名", 2021, did))

        detail = self.db.get_drama_detail(did)
        updates = nfo.sync_local(self.settings, detail, detail["episodes"])

        self.assertFalse(old_folder.exists())
        self.assertEqual(len(updates), 2)
        for item in updates:
            path = Path(item["path"])
            self.assertTrue(path.exists())
            self.assertIn("中文剧名 - S01E", path.name)
            self.assertTrue(path.with_suffix(".nfo").exists())
        tvshow = Path(updates[0]["path"]).parents[1] / "tvshow.nfo"
        self.assertIn("<title>中文剧名</title>", tvshow.read_text("utf-8"))

    def test_second_sync_is_idempotent(self):
        did = self._make("m2", "ph_creator", "Another English")
        old_folder = self._lay_down("ph_creator", "Another English", 2020, [1])
        old_path = next(old_folder.glob("*.mp4"))
        self.db.set_episode_state(did, 1, "done", str(old_path), old_path.stat().st_size)
        self.db.execute("UPDATE dramas SET title_zh=?, year=? WHERE id=?",
                        ("另一个中文名", 2020, did))
        detail = self.db.get_drama_detail(did)
        first = nfo.sync_local(self.settings, detail, detail["episodes"])
        again_detail = self.db.get_drama_detail(did)
        second = nfo.sync_local(self.settings, again_detail, again_detail["episodes"])
        self.assertEqual(len(first), 1)
        self.assertEqual([Path(x["path"]).name for x in second],
                         [Path(x["path"]).name for x in first])
        self.assertTrue(Path(first[0]["path"]).exists())

    def test_switch_off_keeps_files(self):
        did = self._make("m3", "ph_creator", "Keep English")
        old_folder = self._lay_down("ph_creator", "Keep English", 2018, [1])
        old_path = next(old_folder.glob("*.mp4"))
        self.db.set_episode_state(did, 1, "done", str(old_path), old_path.stat().st_size)
        self.db.execute("UPDATE dramas SET title_zh=?, year=? WHERE id=?",
                        ("被关掉的译名", 2018, did))
        self.settings.update({"translate_sync_local": "0"}, group="film")
        self.settings.reload()
        from app.translate import Translator

        Translator(self.db, self.settings).sync_local_titles(did, "film")
        self.assertTrue(old_folder.exists())

    def test_pending_scan_uses_batch_queries(self):
        """「未改名条目」扫描不能对每部剧查一次详情：几千部剧时会拖到超时。"""
        import app.api as api_mod
        from unittest import mock

        ids = []
        for n in range(1, 6):
            did = self._make(f"b{n}", "duanju", f"Batch Title {n}", total_ep=2)
            folder = self._lay_down("duanju", f"Batch Title {n}", 2021, [1, 2])
            for ep in (1, 2):
                path = nfo.episode_path(
                    self.settings, {"module": "duanju", "title": f"Batch Title {n}",
                                    "title_zh": "", "year": 2021}, ep)
                self.db.set_episode_state(did, ep, "done", str(path), 100)
            self.db.execute("UPDATE dramas SET title_zh=? WHERE id=?",
                            (f"批量剧名 {n}", did))
            ids.append(did)
        with mock.patch.object(api_mod, "db", self.db), \
             mock.patch.object(api_mod, "settings", self.settings), \
             mock.patch.object(Database, "get_drama_detail",
                               side_effect=AssertionError("不应逐部剧查详情")):
            found = api_mod._local_sync_candidates()
        self.assertEqual({item["id"] for item in found}, set(ids))
        self.assertTrue(all(item["kind"] == "folder" for item in found))


if __name__ == "__main__":
    unittest.main()
