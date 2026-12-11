"""GZip 策略：PDF/CBZ 与 /api/stream 视频分片不走 gzip。

真实事故风险：写真 PDF/CBZ 动辄几百 MB，Starlette 默认只排除 video/*、
image/*，application/pdf 与 comicbook+zip 会被 level=9 压缩，CPU 打满且
Content-Length / Range 失真。这里锁住按路径跳过的策略。
"""
from __future__ import annotations

import unittest

from starlette.applications import Starlette
from starlette.responses import Response
from starlette.routing import Route
from starlette.testclient import TestClient

from app.main import SelectiveGZipMiddleware, app


class GzipPolicyTests(unittest.TestCase):
    def test_app_uses_selective_gzip(self):
        classes = [middleware.cls for middleware in app.user_middleware]
        self.assertIn(SelectiveGZipMiddleware, classes)

    def test_binary_responses_are_not_gzipped(self):
        async def pdf(request):
            return Response(b"x" * 5000, media_type="application/pdf")

        async def cbz(request):
            return Response(b"x" * 5000, media_type="application/vnd.comicbook+zip")

        async def segment(request):
            return Response(b"x" * 5000, media_type="application/octet-stream")

        async def payload(request):
            return Response(b'{"ok": "' + b"x" * 5000 + b'"}', media_type="application/json")

        sample = Starlette(routes=[
            Route("/pdf", pdf), Route("/api/photos/1/pdf", cbz),
            Route("/api/stream/seg.m4s", segment), Route("/json", payload),
        ])
        sample.add_middleware(SelectiveGZipMiddleware, minimum_size=600)
        client = TestClient(sample)
        for path in ("/pdf", "/api/photos/1/pdf", "/api/stream/seg.m4s"):
            response = client.get(path, headers={"Accept-Encoding": "gzip"})
            self.assertIsNone(response.headers.get("content-encoding"), path)
        response = client.get("/json", headers={"Accept-Encoding": "gzip"})
        # 大 JSON 仍然要压缩，确认不是把 gzip 整体关掉。
        self.assertEqual(response.headers.get("content-encoding"), "gzip")


if __name__ == "__main__":
    unittest.main()
