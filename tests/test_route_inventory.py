"""路由清单契约测试。

拆分 `api.py` 时最容易犯的错不是逻辑写错，而是整段搬运时漏掉一条路由
（2.2.0 开发中就漏过 `/api/covers/backfill`，前端按钮直接 404）。
这里把前端 `api()` 实际调用的静态路径钉死，少一条就红。
"""
from __future__ import annotations

import unittest

from app.main import app


# 前端 web/app.js 里 api() 直接调用的静态路径（动态段单独断言）。
FRONTEND_PATHS = {
    "/api/activity",
    "/api/art/refresh",
    "/api/comics",
    "/api/comics/categories",
    "/api/comics/categories/refresh",
    "/api/comics/collect",
    "/api/comics/collect/stop",
    "/api/comics/merge/stop",
    "/api/comics/scan",
    "/api/comics/scan/stop",
    "/api/comics/status",
    "/api/comics/tags",
    "/api/covers",
    "/api/covers/backfill",
    "/api/creator-subs",
    "/api/creator-subs/download",
    "/api/drama-ids",
    "/api/dramas",
    "/api/dramas/batch",
    "/api/duplicates",
    "/api/duplicates/batch",
    "/api/excluded-tags",
    "/api/film/video",
    "/api/fs/list",
    "/api/fs/mkdir",
    "/api/health",
    "/api/history",
    "/api/images/repair",
    "/api/images/repair/pending",
    "/api/jobs",
    "/api/local/sync",
    "/api/local/sync/pending",
    "/api/logs/tail",
    "/api/modules",
    "/api/nfo/rebuild",
    "/api/overview",
    "/api/photos",
    "/api/photos/categories",
    "/api/photos/collect",
    "/api/photos/collect/stop",
    "/api/photos/nav/refresh",
    "/api/photos/scan",
    "/api/photos/scan/stop",
    "/api/photos/status",
    "/api/photos/tags",
    "/api/photos/tags/sync",
    "/api/photos/title-repair",
    "/api/photos/title-repair/status",
    "/api/providers",
    "/api/scan",
    "/api/scan-marks/full",
    "/api/scan/cancel",
    "/api/scans",
    "/api/schedules",
    "/api/settings",
    "/api/settings/check-path",
    "/api/subscriptions",
    "/api/subscriptions/auto",
    "/api/subscriptions/download",
    "/api/subtitles",
    "/api/subtitles/config",
    "/api/subtitles/logs",
    "/api/subtitles/pending",
    "/api/subtitles/test",
    "/api/subtitles/test-asr",
    "/api/tags",
    "/api/task-center",
    "/api/tasks",
    "/api/tasks/bulk-cancel",
    "/api/tasks/clear",
    "/api/tasks/ids",
    "/api/tasks/retry-failed",
    "/api/translate",
    "/api/updates",
}

DYNAMIC_PATHS = {
    "/api/comics/{book_id}",
    "/api/comics/{book_id}/cbz",
    "/api/comics/{book_id}/collect",
    "/api/comics/{book_id}/detail",
    "/api/comics/{book_id}/favorite",
    "/api/dramas/{drama_id}",
    "/api/dramas/{drama_id}/favorite",
    "/api/dramas/{drama_id}/subscribe",
    "/api/dramas/{drama_id}/translate",
    "/api/duplicates/{drama_id}/prefer",
    "/api/jobs/{job_id}",
    "/api/photos/{set_id}",
    "/api/photos/{set_id}/pdf",
    "/api/scans/{run_id}/resume",
    "/api/schedules/{schedule_id}",
    "/api/subscriptions/{drama_id}",
    "/api/tasks/{task_id}/cancel",
    "/api/tasks/{task_id}/pause",
    "/api/tasks/{task_id}/resume",
    "/api/watch/{drama_id}/{ep}",
}


class RouteInventoryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.paths = app.openapi()["paths"]

    def test_frontend_static_paths_exist(self):
        missing = sorted(path for path in FRONTEND_PATHS if path not in self.paths)
        self.assertEqual(missing, [], f"以下路由被拆丢了：{missing}")

    def test_dynamic_paths_exist(self):
        missing = sorted(path for path in DYNAMIC_PATHS if path not in self.paths)
        self.assertEqual(missing, [], f"以下动态路由被拆丢了：{missing}")

    def test_no_duplicate_operation(self):
        pairs = [(method, path) for path, item in self.paths.items() for method in item]
        self.assertEqual(len(pairs), len(set(pairs)), "存在重复的 method+path")

    def test_route_count_does_not_shrink(self):
        # 2026-12 拆分层前是 119 条；补回 /covers/backfill 后 120 条。
        # 2.3.3 删掉 PDF 相关功能（cbz/convert、cbz/status、pdf-repair×2）后为 116 条。
        # 2.3.7 新增漫画分区 15 条 /api/comics* 路由。
        self.assertGreaterEqual(len(self.paths), 131)
