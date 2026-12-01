"""翻译失败项记录与限流早停。"""
import tempfile
import unittest
from pathlib import Path

from app.db import Database
from app.settings import Settings
from app.translate import TranslateError, TitleTranslateManager


class FakeTranslator:
    """可控的假翻译器：前 N 个抛错，其余返回译文。"""

    def __init__(self, errors: int, reason: str = "HTTP 429 被限流", kind: str = "rate_limit"):
        self.errors = errors
        self.reason = reason
        self.kind = kind
        self.seen: list[int] = []

    def reset_cooldown(self):
        pass

    def source_status(self):
        return {"google": True, "libre": False, "llm": False, "mymemory": False}

    def source_summary(self):
        return "Google 端点冷却中"

    def target_for(self, group=""):
        return "zh-CN"

    def title_needs_translation(self, title, lang):
        return True

    def translate_drama(self, drama_id, force=False):
        self.seen.append(drama_id)
        if len(self.seen) <= self.errors:
            raise TranslateError(f"翻译失败：{self.reason}", self.kind)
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

    def _run(self, errors: int, reason="HTTP 429 被限流", kind="rate_limit"):
        fake = FakeTranslator(errors, reason, kind)
        manager = TitleTranslateManager(self.db, self.settings, fake)
        started, message = manager.start(self.ids, force=True)
        if not started:
            return fake, {**manager.status(), "blocked": message}
        manager.thread.join(timeout=30)
        return fake, manager.status()

    def test_failed_ids_recorded(self):
        fake, job = self._run(1, "HTTP 500", kind="other")
        self.assertEqual(job["state"], "done")
        self.assertEqual(job["failed"], 1)
        self.assertEqual(job["failed_ids"], [self.ids[0]])
        self.assertEqual(job["translated"], 5)
        self.assertEqual(len(fake.seen), 6)

    def test_rate_limit_aborts_early(self):
        fake, job = self._run(6)  # 全部 429
        # 连续 3 次 429 就提前停止，不再把剩下的条目一路刷成失败
        self.assertEqual(len(fake.seen), 3)
        self.assertEqual(job["failed"], 3)          # 只算真正试过的
        self.assertEqual(job["pending"], 3)         # 剩余的是「未处理」，不是失败
        self.assertEqual(job["failed_ids"], self.ids[:3])
        self.assertEqual(job["retry_ids"], self.ids)  # 重试覆盖失败 + 未处理
        self.assertEqual(job["state"], "done")
        self.assertIn("未处理", job["message"])

    def test_config_failure_says_no_source(self):
        _, job = self._run(6, "翻译接口全部不可用；备用源也不可用：OpenAI 兼容接口未配置", kind="config")
        self.assertIn("没有可用翻译源", job["message"])
        self.assertNotIn("被限流", job["message"])

    def test_same_text_counts_as_unchanged_not_failed(self):
        fake, job = self._run(6, "翻译失败：LLM 接口返回原文", kind="no_change")
        self.assertEqual(job["failed"], 0)
        self.assertEqual(job["unchanged"], 6)
        self.assertEqual(job["failed_ids"], [])
        self.assertEqual(len(fake.seen), 6)  # 不会因为「未改动」提前停
        self.assertIn("只返回原文", job["message"])

    def test_no_source_blocks_before_start(self):
        fake = FakeTranslator(0)
        fake.source_status = lambda: {"google": False, "libre": False, "llm": False, "mymemory": False}
        fake.source_summary = lambda: "Google 端点冷却中，LibreTranslate / OpenAI 兼容接口未配置"
        manager = TitleTranslateManager(self.db, self.settings, fake)
        started, message = manager.start(self.ids, force=True)
        self.assertFalse(started)
        self.assertIn("没有可用的翻译源", message)
        self.assertEqual(fake.seen, [])  # 一条都没试


if __name__ == "__main__":
    unittest.main()
