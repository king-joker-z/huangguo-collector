"""模块隔离 / 进度契约回归测试（D1 跨线程事务、进度终态）。

这些测试锁住审计里修掉的两个「静默」问题：
1. D1：一个线程的事务回滚，不得把另一个线程「已经返回成功」的写一起丢掉；
2. 进度：canceled 是终态、processed/pending 正确，全失败时 failed 不会被钳成 0。
"""
from __future__ import annotations

import pathlib
import tempfile
import threading
import unittest

from app.db import Database
from app.domain.progress import Progress


class _DbCase(unittest.TestCase):
    def setUp(self) -> None:
        self._dir = tempfile.mkdtemp(prefix="hg-iso-")
        self.db = Database(str(pathlib.Path(self._dir) / "iso.db"))

    def tearDown(self) -> None:
        try:
            self.db.close()
        except Exception:
            pass


class CrossThreadTransactionTests(_DbCase):
    def test_rollback_does_not_lose_other_thread_write(self) -> None:
        """事务回滚只回滚本事务的写；另一线程的写必须已经真正提交。"""
        started = threading.Event()
        result: dict = {}

        def writer() -> None:
            started.set()
            self.db.set_setting("iso_probe", "written")
            result["ok"] = True

        with self.assertRaises(RuntimeError):
            with self.db.transaction():
                self.db.set_setting("iso_inside", "x")
                thread = threading.Thread(target=writer, daemon=True)
                thread.start()
                self.assertTrue(started.wait(2))
                # 给 writer 一点时间到达写者门闸并阻塞，再回滚本事务。
                threading.Event().wait(0.2)
                raise RuntimeError("boom")

        thread.join(timeout=5)
        self.assertFalse(thread.is_alive(), "writer 线程卡住（门闸死锁）")
        self.assertTrue(result.get("ok"))
        settings = self.db.get_settings()
        # 事务外的写必须保留
        self.assertEqual(settings.get("iso_probe"), "written")
        # 事务内的写必须被回滚
        self.assertIsNone(settings.get("iso_inside"))

    def test_concurrent_writers_do_not_deadlock(self) -> None:
        """多个线程并发写不变量：全部完成且值都在（门闸无死锁）。"""
        errors: list[BaseException] = []

        def write(i: int) -> None:
            try:
                for j in range(15):
                    self.db.set_setting(f"k{i}_{j}", str(j))
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=write, args=(i,), daemon=True) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=20)
        self.assertFalse([t for t in threads if t.is_alive()], "并发写出现死锁")
        self.assertEqual(errors, [])
        settings = self.db.get_settings()
        self.assertEqual(settings.get("k0_14"), "14")
        self.assertEqual(settings.get("k5_0"), "0")


class ProgressTerminalTests(unittest.TestCase):
    def test_canceled_is_terminal_and_counts_as_processed(self) -> None:
        data = Progress(state="canceled", done=3, failed=1, total=10).to_dict()
        self.assertTrue(data["terminal"])
        self.assertTrue(data["finished"], "canceled 也是终态，前端应停止轮询")
        self.assertEqual(data["processed"], 4)
        self.assertEqual(data["pending"], 6)

    def test_failed_not_wiped_when_done_is_zero(self) -> None:
        """全失败场景：done=0、failed=total 必须保留，不能被钳成 0。"""
        p = Progress(state="partial", done=0, failed=5, total=5)
        self.assertEqual(p.done, 0)
        self.assertEqual(p.failed, 5)
        self.assertEqual(p.percent, 100)
        self.assertEqual(p.tone, "warn")

    def test_processed_capped_by_total(self) -> None:
        p = Progress(state="partial", done=7, failed=5, total=10)
        self.assertLessEqual(p.processed, 10)

    def test_running_never_shows_100(self) -> None:
        self.assertEqual(Progress(state="running", done=10, failed=0, total=10).percent, 99)


class OriginGuardTests(unittest.TestCase):
    """CSRF 兜底：带 Foreign Origin 的写请求被拒，同源/无 Origin 放行。"""

    def _client(self):
        from fastapi.testclient import TestClient
        from starlette.applications import Starlette
        from starlette.responses import JSONResponse
        from starlette.routing import Route

        from app.main import OriginGuardMiddleware

        async def ok(_request):
            return JSONResponse({"ok": True})

        application = Starlette(routes=[Route("/x", ok, methods=["POST"])])
        application.add_middleware(OriginGuardMiddleware)
        return TestClient(application)

    def test_foreign_origin_post_blocked(self) -> None:
        response = self._client().post("/x", headers={"Origin": "http://evil.example"})
        self.assertEqual(response.status_code, 403)

    def test_same_origin_and_script_allowed(self) -> None:
        client = self._client()
        self.assertEqual(
            client.post("/x", headers={"Origin": "http://testserver"}).status_code, 200
        )
        self.assertEqual(client.post("/x").status_code, 200)  # curl/脚本不带 Origin


class CreatorUrlSsrfTests(unittest.TestCase):
    """S1：用户粘贴的博主/影片地址只允许本站 host，站外/内网地址被拒。"""

    def setUp(self) -> None:
        from app.adapters.ph import PhScraper
        from app.settings import Settings

        self._dir = tempfile.mkdtemp(prefix="hg-ssrf-")
        self.db = Database(str(pathlib.Path(self._dir) / "ssrf.db"))
        self.settings = Settings(self.db)
        self.settings.update(
            {"ph_base": "https://www.example-site.com"}, group="film"
        )
        self.scraper = PhScraper(self.db, self.settings)

    def tearDown(self) -> None:
        try:
            self.db.close()
        except Exception:
            pass

    def test_rejects_internal_and_foreign_hosts(self) -> None:
        from app.adapters.ph import ScrapeError

        for bad in (
            "http://169.254.169.254/latest/meta-data/",
            "http://127.0.0.1:6379/",
            "http://10.0.0.5/admin",
            "https://evil.example.com/model/x",
        ):
            with self.assertRaises(ScrapeError, msg=bad):
                self.scraper.creator_from_url(bad)

    def test_rejects_non_http_scheme(self) -> None:
        from app.adapters.ph import ScrapeError

        with self.assertRaises(ScrapeError):
            self.scraper.assert_user_url("file:///etc/passwd")

    def test_allows_site_and_subdomain(self) -> None:
        self.scraper.assert_user_url("https://www.example-site.com/model/janedoe")
        self.scraper.assert_user_url("https://cn.example-site.com/channels/foo")


if __name__ == "__main__":
    unittest.main()
