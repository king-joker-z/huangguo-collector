"""备用翻译源：LibreTranslate / OpenAI 兼容接口。"""
import tempfile
import unittest
from pathlib import Path

from app.db import Database
from app.settings import Settings
from app.translate import Translator


class FakeResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status
        self.headers = {}

    def json(self):
        return self._payload


class FakeSession:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.response

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.response


class FallbackTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "test.db")
        self.settings = Settings(self.db)
        self.translator = Translator(self.db, self.settings)

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def test_libre_translate_used_when_configured(self):
        self.settings.update({"translate_libre_url": "http://192.168.1.9:5000"})
        session = FakeSession(FakeResponse({"translatedText": "中文标题"}))
        original = self.translator._http
        self.translator._http = lambda: session
        try:
            text = self.translator._fallback_libre("English Title", "zh-CN", None)
        finally:
            self.translator._http = original
        self.assertEqual(text, "中文标题")
        url, kwargs = session.calls[0]
        self.assertTrue(url.endswith("/translate"))
        self.assertEqual(kwargs["json"]["source"], "auto")
        self.assertEqual(kwargs["json"]["target"], "zh")

    def test_llm_translate_strips_quotes(self):
        self.settings.update({
            "translate_llm_base": "https://api.example.com/v1",
            "translate_llm_key": "sk-test",
            "translate_llm_model": "test-model",
        })
        session = FakeSession(FakeResponse(
            {"choices": [{"message": {"content": "“中文译名”"}}]}
        ))
        original = self.translator._http
        self.translator._http = lambda: session
        try:
            text = self.translator._fallback_llm("English Title", "zh-CN", None)
        finally:
            self.translator._http = original
        self.assertEqual(text, "中文译名")
        url, kwargs = session.calls[0]
        self.assertTrue(url.endswith("/chat/completions"))
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer sk-test")

    def test_llm_base_only_without_key_works(self):
        """本地推理服务（vLLM / Magnitude 等）不要求 Key，只填地址即可。"""
        self.settings.update({
            "translate_llm_base": "http://192.168.88.147:10100/inference/v1",
            "translate_llm_key": "",
            "translate_llm_model": "",
        })
        self.assertTrue(self.translator.source_status()["llm"])
        session = FakeSession(FakeResponse(
            {"choices": [{"message": {"content": "中文译名"}, "finish_reason": "stop"}]}
        ))
        original = self.translator._http
        self.translator._http = lambda: session
        try:
            text = self.translator._fallback_llm("English Title", "zh-CN", None)
        finally:
            self.translator._http = original
        self.assertEqual(text, "中文译名")
        # 第一轮应带 reasoning 禁用参数，Key 空时不带 Authorization
        self.assertEqual(session.calls[0][1]["json"]["reasoning"], {"effort": "none"})
        self.assertNotIn("Authorization", session.calls[0][1]["headers"])

    def test_llm_content_none_not_returned_as_none(self):
        """content 为 null（推理吃掉 max_tokens）应重试，不把 "None" 当译文。"""
        self.settings.update({
            "translate_llm_base": "https://api.example.com/v1",
            "translate_llm_key": "sk-test",
            "translate_mymemory": "0",
        })

        class NullThenOkSession(FakeSession):
            def post(self, url, **kwargs):
                self.calls.append((url, kwargs))
                if len(self.calls) == 1:
                    return FakeResponse({
                        "choices": [{
                            "message": {"content": None, "reasoning_content": "thinking..."},
                            "finish_reason": "length",
                        }]
                    })
                return FakeResponse({
                    "choices": [{"message": {"content": "中文译名"}, "finish_reason": "stop"}]
                })

        session = NullThenOkSession(None)
        original = self.translator._http
        self.translator._http = lambda: session
        try:
            text = self.translator._fallback_llm("English Title", "zh-CN", None)
        finally:
            self.translator._http = original
        self.assertEqual(text, "中文译名")
        self.assertEqual(len(session.calls), 2)

    def test_llm_reasoning_rejected_falls_back(self):
        """服务端 400 拒绝 reasoning 参数时，改用无该参数重试。"""
        self.settings.update({
            "translate_llm_base": "https://api.example.com/v1",
            "translate_llm_key": "sk-test",
            "translate_mymemory": "0",
        })

        class RejectReasoningSession(FakeSession):
            def post(self, url, **kwargs):
                self.calls.append((url, kwargs))
                if "reasoning" in kwargs["json"]:
                    resp = FakeResponse({}, status=400)
                    resp.text = '{"error": "reasoning_effort and reasoning cannot both be set"}'
                    return resp
                return FakeResponse({
                    "choices": [{"message": {"content": "中文译名"}, "finish_reason": "stop"}]
                })

        session = RejectReasoningSession(None)
        original = self.translator._http
        self.translator._http = lambda: session
        try:
            text = self.translator._fallback_llm("English Title", "zh-CN", None)
        finally:
            self.translator._http = original
        self.assertEqual(text, "中文译名")
        self.assertEqual(len(session.calls), 2)
        self.assertNotIn("reasoning", session.calls[1][1]["json"])

    def test_fallback_prefers_libre_over_llm(self):
        self.settings.update({
            "translate_libre_url": "http://192.168.1.9:5000",
            "translate_llm_base": "https://api.example.com/v1",
            "translate_llm_key": "sk-test",
            "translate_mymemory": "0",
        })
        session = FakeSession(FakeResponse({"translatedText": "中文标题"}))
        original = self.translator._http
        self.translator._http = lambda: session
        try:
            text, error, kind = self.translator._request_fallback("English Title", "zh-CN", None)
        finally:
            self.translator._http = original
        self.assertEqual(text, "中文标题")
        self.assertEqual(error, "")
        self.assertEqual(kind, "")
        self.assertEqual(len(session.calls), 1)

    def test_fallback_same_text_is_no_change(self):
        """LLM 把原文原样返回：算「未改动」，不是失败。"""
        self.settings.update({
            "translate_llm_base": "https://api.example.com/v1",
            "translate_llm_key": "sk-test",
            "translate_mymemory": "0",
        })

        class EchoSession(FakeSession):
            def post(self, url, **kwargs):
                self.calls.append((url, kwargs))
                return FakeResponse({
                    "choices": [{"message": {"content": kwargs["json"]["messages"][-1]["content"]}}]
                })

        session = EchoSession(None)
        original = self.translator._http
        self.translator._http = lambda: session
        try:
            text, error, kind = self.translator._request_fallback("Mixed 标题 Here", "zh-CN", None)
        finally:
            self.translator._http = original
        self.assertEqual(text, "")
        self.assertIn("译文与原文相同", error)
        self.assertEqual(kind, "no_change")

    def test_fallback_429_is_rate_limit(self):
        self.settings.update({
            "translate_libre_url": "http://192.168.1.9:5000",
            "translate_mymemory": "0",
        })
        session = FakeSession(FakeResponse({}, status=429))
        original = self.translator._http
        self.translator._http = lambda: session
        try:
            _, _, kind = self.translator._request_fallback("English Title", "zh-CN", None)
        finally:
            self.translator._http = original
        self.assertEqual(kind, "rate_limit")

    def test_all_cooling_message_mentions_cooldown(self):
        from app.translate import GOOGLE_CLIENTS5, GOOGLE_GTX_ENDPOINTS, TranslateError
        import time as _time

        self.settings.update({"translate_mymemory": "0"})
        for url in [GOOGLE_CLIENTS5, *GOOGLE_GTX_ENDPOINTS]:
            self.translator._cooldown[url] = _time.monotonic() + 600
        with self.assertRaises(TranslateError) as ctx:
            self.translator._request_text("English Title", "zh-CN", None)
        self.assertIn("冷却中", str(ctx.exception))
        self.assertEqual(ctx.exception.kind, "config")


if __name__ == "__main__":
    unittest.main()
