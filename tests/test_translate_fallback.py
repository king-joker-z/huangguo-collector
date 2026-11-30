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
            text, error = self.translator._request_fallback("English Title", "zh-CN", None)
        finally:
            self.translator._http = original
        self.assertEqual(text, "中文标题")
        self.assertEqual(error, "")
        self.assertEqual(len(session.calls), 1)


if __name__ == "__main__":
    unittest.main()
