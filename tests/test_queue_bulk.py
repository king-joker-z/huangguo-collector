"""下载队列批量取消 + 删除演员订阅时清队列。"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app import api
from app.creators import CreatorManager
from app.db import Database
from app.downloader import DownloadManager
from app.settings import Settings


def make_drama(db, site_id, title, module="duanju", episodes=1):
    card = {
        "site_id": site_id, "module": module, "title": title,
        "url": "https://example/v/1", "cover_url": "", "score": 8.0,
        "total_ep": episodes, "views": "", "tags": [], "badges": [],
    }
    drama_id, _, _ = db.upsert_card(card)
    detail = {
        "title": title, "description": "", "cover_url": "", "score": 8.0,
        "total_ep": episodes, "author": "", "status_text": "", "views": "",
        "premiered": "", "duration_text": "", "category_text": "", "tags": [],
        "year": 2026,
        "episodes": [
            {"ep": i + 1, "site_video_id": f"v{i + 1}", "title": f"第{i + 1}集",
             "synopsis": "", "duration": 60, "cover_url": ""}
            for i in range(episodes)
        ],
    }
    db.apply_detail(site_id, detail)
    return drama_id


def make_task(db, drama_id, ep, state):
    task_id = db.upsert_task(drama_id, ep, "hevc", force=True)
    db.update_task(task_id, state=state)
    return task_id


class QueueBulkCancelTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = Database(self.root / "test.db")
        self.settings = Settings(self.db)
        self.settings.update({"download_root": str(self.root / "library")})
        (self.root / "library").mkdir(exist_ok=True)
        self.downloads = DownloadManager(self.db, self.settings, {})
        self.patches = [
            mock.patch.object(api, "db", self.db),
            mock.patch.object(api, "settings", self.settings),
            mock.patch.object(api, "downloads", self.downloads),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.db.conn.close()
        self.tmp.cleanup()

    def test_bulk_cancel_by_filter(self):
        d1 = make_drama(self.db, "a1", "alpha one")
        d2 = make_drama(self.db, "a2", "alpha two")
        d3 = make_drama(self.db, "b1", "beta")
        t1 = make_task(self.db, d1, 1, "queued")
        t2 = make_task(self.db, d1, 2, "downloading")
        t3 = make_task(self.db, d1, 3, "paused")
        t4 = make_task(self.db, d2, 1, "queued")
        t5 = make_task(self.db, d3, 1, "queued")

        res = api.bulk_cancel_tasks({
            "q": "alpha", "group": "duanju",
            "states": "queued,downloading,paused",
        })
        self.assertEqual(res["cancelled"], 4)
        for tid in (t1, t2, t3, t4):
            self.assertEqual(self.db.get_task(tid)["state"], "canceled")
        self.assertEqual(self.db.get_task(t5)["state"], "queued")

    def test_bulk_cancel_by_ids_skips_non_active(self):
        d1 = make_drama(self.db, "i1", "id task")
        queued = make_task(self.db, d1, 1, "queued")
        done = make_task(self.db, d1, 2, "done")
        failed = make_task(self.db, d1, 3, "failed")
        res = api.bulk_cancel_tasks({"ids": [queued, done, failed]})
        self.assertEqual(res["cancelled"], 1)
        self.assertEqual(res["skipped"], 2)
        self.assertEqual(self.db.get_task(queued)["state"], "canceled")
        self.assertEqual(self.db.get_task(done)["state"], "done")
        self.assertEqual(self.db.get_task(failed)["state"], "failed")

    def test_bulk_cancel_by_drama_ids(self):
        d1 = make_drama(self.db, "d1", "drama one", episodes=2)
        d2 = make_drama(self.db, "d2", "drama two")
        t1 = make_task(self.db, d1, 1, "queued")
        t2 = make_task(self.db, d1, 2, "downloading")
        t3 = make_task(self.db, d2, 1, "queued")
        res = api.bulk_cancel_tasks({"drama_ids": [d1]})
        self.assertEqual(res["cancelled"], 2)
        self.assertEqual(self.db.get_task(t1)["state"], "canceled")
        self.assertEqual(self.db.get_task(t2)["state"], "canceled")
        self.assertEqual(self.db.get_task(t3)["state"], "queued")

    def test_task_ids_filter(self):
        d1 = make_drama(self.db, "x1", "alpha one")
        d2 = make_drama(self.db, "x2", "beta two")
        t1 = make_task(self.db, d1, 1, "queued")
        t2 = make_task(self.db, d2, 1, "queued")
        res = api.task_ids(state="queued", group="duanju", q="alpha")
        self.assertEqual(res["ids"], [t1])
        self.assertNotIn(t2, res["ids"])

    def test_drop_pending_auto(self):
        from app.scan import ScanManager

        scan = ScanManager(self.db, self.settings, {}, self.downloads, mark_interrupted=False)
        scan._pending_auto = {1, 2, 3}
        self.assertEqual(scan.drop_pending_auto([2]), 1)
        self.assertEqual(scan._pending_auto, {1, 3})
        self.assertEqual(scan.drop_pending_auto([99]), 0)

    def test_delete_creator_sub_cancels_active_tasks_and_pending(self):
        creator_id = self.db.insert_creator_sub(
            source="ph", creator_key="pornstar/foo", name="Foo",
            page_url="https://cn.pornhub.com/pornstar/foo/videos",
            auto_download=1,
        )
        d1 = make_drama(self.db, "c1", "creator drama", module="ph_creator", episodes=2)
        self.db.execute(
            "UPDATE dramas SET source='ph', creator_key='pornstar/foo' WHERE id=?", (d1,)
        )
        d2 = make_drama(self.db, "c2", "other drama", module="ph_creator")
        t1 = make_task(self.db, d1, 1, "queued")
        t2 = make_task(self.db, d1, 2, "downloading")
        t3 = make_task(self.db, d2, 1, "queued")
        self.db.set_setting("scan_pending_auto_download", json.dumps([d1, d2]))

        mgr = CreatorManager(self.db, self.settings, {}, self.downloads)
        res = mgr.delete(creator_id)
        self.assertEqual(res["cancelled"], 2)
        self.assertEqual(self.db.get_task(t1)["state"], "canceled")
        self.assertEqual(self.db.get_task(t2)["state"], "canceled")
        self.assertEqual(self.db.get_task(t3)["state"], "queued")
        self.assertIsNone(self.db.get_creator_sub(creator_id))
        left = json.loads(self.db.get_settings().get("scan_pending_auto_download") or "[]")
        self.assertNotIn(d1, left)
        self.assertIn(d2, left)


if __name__ == "__main__":
    unittest.main()
