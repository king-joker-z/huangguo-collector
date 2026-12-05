"""封面 CDN 负缓存回退：空响应时尝试 ``//`` 路径变体。"""
import io
import tempfile
import unittest
from pathlib import Path

from PIL import Image

from app import scraper as scraper_module
from app.scraper import Scraper


class _FakeHttp:
    def __init__(self, ok_url: str):
        self.ok_url = ok_url
        self.calls: list[tuple[str, int]] = []

    def get_bytes(self, url, **kwargs):
        self.calls.append((url, len(kwargs.get("headers") or {})))
        if url == self.ok_url:
            return _jpeg_bytes(), "image/jpeg"
        return b"", "text/html; charset=utf-8"


class _FakeDb:
    def __init__(self):
        self.updates = []

    def execute(self, sql, params):
        self.updates.append((sql, params))


def _jpeg_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (40, 60), (90, 40, 120)).save(buf, "JPEG")
    return buf.getvalue()


class CoverCacheBustTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cover_dir = Path(self.tmp.name)
        self.addCleanup(self._restore_dir)
        self._orig_dir = scraper_module.COVERS_DIR
        scraper_module.COVERS_DIR = self.cover_dir
        self.base = "https://pic.example.com/upload/20261201/2026120121060724431.jpeg"
        self.query = "?auth_key=1796468768-0-0-abc"
        self.double_slash = "https://pic.example.com/upload/20261201//2026120121060724431.jpeg" + self.query

    def _restore_dir(self):
        scraper_module.COVERS_DIR = self._orig_dir

    def _scraper(self, ok_url):
        s = Scraper.__new__(Scraper)
        s.site_base = "https://site.example.com"
        s.http = _FakeHttp(ok_url)
        s.db = _FakeDb()
        return s

    def test_candidates_include_query_stripped_and_double_slash(self):
        s = self._scraper(self.double_slash)
        urls = s._cover_url_candidates(self.base + self.query)
        self.assertEqual(urls[0], self.base + self.query)
        self.assertIn(self.base, urls)
        self.assertIn(self.double_slash, urls)

    def test_empty_cdn_response_falls_back_to_double_slash_and_saves(self):
        s = self._scraper(self.double_slash)
        path = s.save_cover("17118", self.base + self.query)
        self.assertTrue(path)
        self.assertTrue(Path(path).is_file())
        image = Image.open(path)
        image.load()
        self.assertEqual(image.size, (40, 60))
        self.assertEqual(len(s.db.updates), 1)
        self.assertEqual(s.db.updates[0][1][1], "17118")

    def test_all_empty_returns_empty_without_writing(self):
        s = self._scraper("https://never.example.com/ok.jpg")
        path = s.save_cover("17118", self.base + self.query)
        self.assertEqual(path, "")
        self.assertEqual(list(self.cover_dir.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
