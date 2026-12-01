"""按演员筛选：博主订阅（creator_key）与详情页演员名（actors_json）都要能筛。"""
import json
import tempfile
import unittest
from pathlib import Path

from app.db import Database
from app.settings import Settings


class ActorFilterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "test.db")
        self.settings = Settings(self.db)
        self.settings.update({"ph_base": "https://x.example.com"}, group="film")

        self.a_id, _, _ = self.db.upsert_card({
            "site_id": "ph_a1", "module": "ph_creator", "title": "Alpha One",
            "url": "https://x.example.com/view_video.php?viewkey=a1",
            "total_ep": 1, "tags": [], "badges": [], "source": "ph",
            "creator_key": "model_alpha",
        })
        self.db.execute(
            "UPDATE dramas SET actors_json=? WHERE id=?",
            (json.dumps([{"name": "Actor Alice", "role": ""}]), self.a_id),
        )
        self.b_id, _, _ = self.db.upsert_card({
            "site_id": "ph_b1", "module": "ph_creator", "title": "Beta One",
            "url": "https://x.example.com/view_video.php?viewkey=b1",
            "total_ep": 1, "tags": [], "badges": [], "source": "ph",
            "creator_key": "model_beta",
        })
        self.db.execute(
            "UPDATE dramas SET actors_json=? WHERE id=?",
            (json.dumps([{"name": "Actor Bob", "role": ""}]), self.b_id),
        )
        self.db.insert_creator_sub("ph", "model_alpha", "Alpha Model",
                                   "https://x.example.com/model/alpha")

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def _ids(self, **kwargs):
        data = self.db.list_dramas(group="film", **kwargs)
        return {int(item["id"]) for item in data["items"]}

    def test_filter_by_creator_key(self):
        self.assertEqual(self._ids(creator="creator:model_alpha"), {self.a_id})

    def test_filter_by_actor_name(self):
        self.assertEqual(self._ids(creator="actor:Actor Bob"), {self.b_id})

    def test_filter_bare_value_matches_either(self):
        self.assertEqual(self._ids(creator="Actor Alice"), {self.a_id})

    def test_actor_ids_respect_filter(self):
        self.assertEqual(
            self.db.list_drama_ids(group="film", creator="actor:Actor Alice"),
            [self.a_id],
        )

    def test_actor_options_list_subs_and_actors(self):
        options = self.db.actor_options(group="film")
        values = [o["value"] for o in options]
        self.assertIn("creator:model_alpha", values)
        self.assertIn("actor:Actor Alice", values)
        self.assertIn("actor:Actor Bob", values)
        # 订阅优先，且没有重复的同名条目
        labels = [o["label"].lower() for o in options]
        self.assertEqual(len(labels), len(set(labels)))

    def test_search_hits_actor_name(self):
        self.assertEqual(self._ids(q="Actor Bob"), {self.b_id})


if __name__ == "__main__":
    unittest.main()
