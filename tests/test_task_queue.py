"""下载队列的分页 / 排序 / 搜索 / 清理规则。

这些是「几百条排队也看不到失败」那次事故的回归测试：
列表必须支持服务端分页与状态计数，失败永远排最前，排队按 FIFO。
"""
import tempfile
import unittest
from pathlib import Path

from app.db import Database


class TaskQueueTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "test.db")
        self.drama = self._drama("queue-1", "排队测试剧", "duanju", 80)

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def _drama(self, site_id, title, module, episodes):
        card = {
            "site_id": site_id, "module": module, "title": title,
            "url": "https://example/v/1", "cover_url": "", "score": 8.0,
            "total_ep": episodes, "views": "", "tags": [], "badges": [],
        }
        drama_id, _, _ = self.db.upsert_card(card)
        detail = {
            "title": title, "description": "", "cover_url": "", "score": 8.0,
            "total_ep": episodes, "author": "", "status_text": "", "views": "",
            "premiered": "", "duration_text": "", "category_text": "", "tags": [], "year": 2026,
            "episodes": [
                {"ep": i + 1, "site_video_id": f"v{i + 1}", "title": f"第{i + 1}集",
                 "synopsis": "", "duration": 60, "cover_url": ""}
                for i in range(episodes)
            ],
        }
        self.db.apply_detail(site_id, detail)
        return drama_id

    def _task(self, ep, state, **fields):
        task_id = self.db.upsert_task(self.drama, ep, "hevc", force=True)
        self.db.update_task(task_id, state=state, **fields)
        return task_id

    def _fill(self, queued=60, failed=3, done=2):
        for ep in range(1, queued + 1):
            self._task(ep, "queued")
        for ep in range(queued + 1, queued + failed + 1):
            self._task(ep, "failed", error="HTTP 403: 资源不存在")
        for ep in range(queued + failed + 1, queued + failed + done + 1):
            self._task(ep, "done", progress=100, size=1024)

    def test_failed_first_and_paginated(self):
        self._fill()
        first = self.db.list_tasks(limit=10, sort="auto")
        self.assertEqual(len(first), 10)
        self.assertEqual([t["state"] for t in first[:3]], ["failed"] * 3)
        # 第 65 条之后还有记录，说明 limit 不再是唯一出口
        self.assertEqual(self.db.count_tasks(), 65)
        tail = self.db.list_tasks(limit=10, offset=60, sort="auto")
        self.assertEqual(len(tail), 5)
        # 60 条之后剩下 3 条排队 + 2 条完成，完成排在最后
        self.assertEqual([t["state"] for t in tail], ["queued", "queued", "queued", "done", "done"])

    def test_queued_fifo_order(self):
        self._fill(queued=5, failed=0, done=0)
        rows = self.db.list_tasks(["queued"], limit=10, sort="auto")
        self.assertEqual([int(r["ep"]) for r in rows], [1, 2, 3, 4, 5])

    def test_search_and_counts(self):
        self._fill()
        self.assertEqual(self.db.count_tasks(q="排队测试剧"), 65)
        self.assertEqual(self.db.count_tasks(q="queue-1"), 65)
        self.assertEqual(self.db.count_tasks(q="不存在的剧"), 0)
        self.assertEqual(self.db.list_tasks(q="不存在的剧"), [])

        counts = self.db.task_state_counts()
        self.assertEqual(counts["queued"], 60)
        self.assertEqual(counts["failed"], 3)
        self.assertEqual(counts["done"], 2)
        self.assertEqual(counts["all"], 65)

    def test_filter_by_state_and_title_sort(self):
        self._fill()
        failed = self.db.list_tasks(["failed"], limit=50)
        self.assertEqual(len(failed), 3)
        self.assertEqual(self.db.count_tasks(["failed"]), 3)
        titled = self.db.list_tasks(limit=5, sort="title")
        self.assertEqual({r["drama_title"] for r in titled}, {"排队测试剧"})

    def test_clear_selected_ids_keeps_other_failed(self):
        self._fill()
        ids = [int(t["id"]) for t in self.db.list_tasks(["failed"], limit=50)]
        self.assertEqual(len(ids), 3)
        self.db.clear_tasks(["failed"], ids=ids[:1])
        left = self.db.list_tasks(["failed"], limit=50)
        self.assertEqual(len(left), 2)
        self.assertNotIn(ids[0], [int(t["id"]) for t in left])

    def test_history_pagination_and_search(self):
        for ep in (1, 2, 3):
            self.db.execute(
                "UPDATE episodes SET state='done', downloaded_at=?, file_size=? WHERE drama_id=? AND ep=?",
                (f"2026-12-0{ep} 10:00:00", 1000 * ep, self.drama, ep),
            )
        self.assertEqual(self.db.recent_activity_count(), 3)
        page = self.db.recent_activity(limit=2, offset=0)
        self.assertEqual([int(r["ep"]) for r in page], [3, 2])
        self.assertEqual(len(self.db.recent_activity(limit=2, offset=2)), 1)
        self.assertEqual(self.db.recent_activity_count(q="排队测试剧"), 3)
        self.assertEqual(self.db.recent_activity_count(q="没有这个"), 0)


if __name__ == "__main__":
    unittest.main()
