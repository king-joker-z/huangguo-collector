"""jobs 表与统一任务注册表的测试（阶段 2）。

覆盖：
1. 写读往返：state/progress/payload/title 原样存回来；
2. 相同快照不重复写（避免每 2 秒一次无意义 commit）；
3. running 期间按 min_interval 节流，force/终态必须立刻落库；
4. mark_interrupted：上次 running 的任务被打成 error，而不是永远「跑着」；
5. list 排序把 running 排前面，支持 group/kind 过滤；
6. PhotoManager 集成：快照能落库，新建实例（模拟重启）会把未完成任务标成中断并展示。
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app.db import Database
from app.job_registry import JobRegistry
from app.photos import PhotoManager
from app.settings import Settings


def _progress(state="running", done=3, total=10, **extra):
    data = {
        "state": state, "phase": "download", "done": done, "total": total,
        "unit": "本", "failed": 0, "message": "正在采集", "percent": 30,
        "started_at": "2026-12-10 10:00:00", "updated_at": "2026-12-10 10:00:05",
        "finished_at": "",
    }
    data.update(extra)
    return data


class JobRegistryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)
        self.db = Database(self.root / "t.db")
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(self.db.conn.close)
        self.registry = JobRegistry(self.db)

    def test_publish_and_get_roundtrip(self):
        self.registry.publish(
            "photo", "collect", _progress(), title="采集写真套图",
            group="photo", payload={"queue": 4}, force=True,
        )
        row = self.registry.get("photo", "collect")
        self.assertIsNotNone(row)
        self.assertEqual(row["state"], "running")
        self.assertEqual(row["title"], "采集写真套图")
        self.assertEqual(row["payload"]["queue"], 4)
        self.assertEqual(row["progress"]["done"], 3)
        self.assertEqual(row["progress"]["unit"], "本")
        self.assertEqual(row["finished_at"], "")

    def test_same_snapshot_is_not_rewritten(self):
        # 不传 force：force 的语义是「无条件落库」，拿它验证去重会退化成「同秒内的话
        # updated_at 恰好相同」，跨秒即偶发失败。
        self.registry.publish("photo", "scan", _progress())
        first = self.registry.get("photo", "scan")["updated_at"]
        self.registry.publish("photo", "scan", _progress())
        self.assertEqual(self.registry.get("photo", "scan")["updated_at"], first)

    def test_running_is_throttled_but_terminal_is_not(self):
        self.registry.publish("photo", "merge", _progress(done=1), force=True)
        # 立刻再来一次不同的 running 快照：节流窗口内丢掉
        self.registry.publish("photo", "merge", _progress(done=2))
        self.assertEqual(self.registry.get("photo", "merge")["progress"]["done"], 1)
        # 终态无论如何都要写进去，否则用户看不到「完成/失败」
        self.registry.publish("photo", "merge", _progress(state="done", done=10, percent=100))
        row = self.registry.get("photo", "merge")
        self.assertEqual(row["state"], "done")
        self.assertTrue(row["finished_at"])

    def test_mark_interrupted_turns_running_into_error(self):
        self.registry.publish("photo", "scan", _progress(), force=True)
        self.registry.publish("photo", "tag", _progress(state="queued", done=0), force=True)
        changed = JobRegistry(self.db).mark_interrupted()
        self.assertEqual(changed, 2)
        for key in ("scan", "tag"):
            row = self.registry.get("photo", key)
            self.assertEqual(row["state"], "error")
            self.assertIn("中断", row["progress"]["message"])
            self.assertTrue(row["progress"]["finished_at"])
        # 已经完成的不会被改写
        self.registry.publish("photo", "collect", _progress(state="done", done=10), force=True)
        self.assertEqual(JobRegistry(self.db).mark_interrupted(), 0)
        self.assertEqual(self.registry.get("photo", "collect")["state"], "done")

    def test_list_puts_running_first_and_filters(self):
        self.registry.publish("photo", "scan", _progress(state="done", done=10),
                              group="photo", force=True)
        self.registry.publish("photo", "collect", _progress(), group="photo", force=True)
        self.registry.publish("other", "x", _progress(state="queued", done=0), group="other",
                              force=True)
        self.registry.publish("photo", "idle", _progress(state="idle", done=0), group="photo",
                              force=True)
        rows = self.registry.list(group="photo")
        self.assertEqual([r["key"] for r in rows], ["collect", "scan"])
        self.assertEqual([r["key"] for r in self.registry.list(kind="other")], ["x"])
        self.assertEqual(len(self.registry.list()), 3)


class PhotoRegistryIntegrationTests(unittest.TestCase):
    def _settings(self, root: Path) -> Settings:
        db = Database(root / "photo.db")
        settings = Settings(db)
        settings.update({"download_root": str(root / "lib"), "photo_workers": "1"})
        settings.reload()
        return db, settings

    def test_snapshot_survives_restart_as_interrupted(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            db, settings = self._settings(root)
            manager = PhotoManager(db, settings)
            manager.cover_dir = root / "covers"
            manager.cover_dir.mkdir(parents=True, exist_ok=True)
            manager.scan_job.update(
                state="running", phase="list", done=12, total=None, unit="页",
                message="扫描分类", updated_at="2026-12-10 10:00:00",
            )
            manager._publish_jobs()
            row = manager.registry.get("photo", "scan")
            self.assertEqual(row["state"], "running")
            self.assertEqual(row["progress"]["done"], 12)

            # 模拟容器重启：同一份库上新建的实例在 lifespan 恢复时先把 running
            # 标成中断，再回填展示。构造器本身保持无副作用。
            restarted = PhotoManager(db, settings)
            restarted.cover_dir = root / "covers"
            self.assertEqual(restarted.registry.get("photo", "scan")["state"], "running")
            restarted.start_restored()
            scan = restarted.status()["scan"]
            self.assertEqual(scan["state"], "error")
            self.assertIn("中断", scan["message"])
            self.assertEqual(scan["done"], 12)  # 上次跑到哪仍然看得到
            self.assertEqual(scan["progress"]["tone"], "bad")
            db.conn.close()


if __name__ == "__main__":
    unittest.main()
