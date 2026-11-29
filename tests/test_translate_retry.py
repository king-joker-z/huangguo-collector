"""翻译失败项记录与限流早停。"""
import tempfile
import unittest
from pathlib import Path

from app.db import Database
from app.settings import Settings
from app.translate import TranslateError, TitleTranslateManager


class FakeTranslator:
    """可控的假翻译器：前 N 个抛错，其余返回译文。"""

    def __init__(self, errors: int, reason: str = "HTTP 429 被限流"):
        self.errors = errors
        self.reason = reason
        self.seen: list[int] = []

    def reset_cooldown(self):
        pass

    def target_for(self, group=""):
        return "zh-CN"

    def title_needs_translation(self, title, lang):
        return True

    def translate_drama(self, drama_id, force=False):
        self.seen.append(drama_id)
        if len(self.seen) <= self.errors:
            raise TranslateError(f"翻译失败：{self.reason}")
        return f"中文译名{len(self.seen)}"


class TranslateRetryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = Database(self.root / "test.db")
        self.settings = Settings(self.db)
        self.ids = []
        for index in range(6):
            drama_id, _, _ = self.db.upsert_card({
                "site_id": f"ph_rt{index}",
                "module": "ph_creator",
                "title": f"English Title {index}",
                "url": f"https://x.example.com/view_video.php?viewkey=rt{index}",
                "total_ep": 1,
                "tags": [],
                "badges": [],
                "source": "ph",
            })
            self.ids.append(drama_id)

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def _run(self, errors: int, reason="HTTP 429 被限流"):
        fake = FakeTranslator(errors, reason)
        manager = TitleTranslateManager(self.db, self.settings, fake)
        manager.start(self.ids, force=True)
        manager.thread.join(timeout=30)
        return fake, manager.status()

    def test_failed_ids_recorded(self):
        fake, job = self._run(1, "HTTP 500")
        self.assertEqual(job["state"], "done")
        self.assertEqual(job["failed"], 1)
        self.assertEqual(job["failed_ids"], [self.ids[0]])
        self.assertEqual(job["translated"], 5)
        self.assertEqual(len(fake.seen), 6)

    def test_rate_limit_aborts_early(self):
        fake, job = self._run(6)  # 全部 429
        # 连续 3 次 429 就提前停止，不再把 87 条一路刷成失败
        self.assertEqual(len(fake.seen), 3)
        self.assertEqual(job["failed"], 6)
        self.assertEqual(job["failed_ids"], self.ids)
        self.assertEqual(job["state"], "done")
        self.assertIn("限流", job["message"])


if __name__ == "__main__":
    unittest.main()
