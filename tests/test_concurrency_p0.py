"""P0/P2 并发回归：只读连接回收 + 全局限速。"""
from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path

from app import ratelimit
from app.db import Database


class ReadConnLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "test.db")

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_worker_closes_thread_read_conn(self):
        """线程池 worker 退出前 close_thread_read_conn，登记簿不能越跑越长。"""
        barrier = threading.Barrier(40)

        def work():
            self.db.query_one("SELECT 1")
            self.db.close_thread_read_conn()
            barrier.wait(timeout=10)

        threads = [threading.Thread(target=work) for _ in range(40)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=15)
        # setUp 的主线程自己也可能有一条只读连接；主线程主动关掉后应为 0。
        self.db.close_thread_read_conn()
        self.assertEqual(len(self.db._read_registry._conns), 0)

    def test_read_conn_registry_has_lru_cap(self):
        """登记簿满 4 条后按 LRU 淘汰，不能无限累积。"""
        self.db._read_registry._max_conns = 4
        barrier = threading.Barrier(8)

        def work():
            self.db.query_one("SELECT 1")
            # 查询结束、锁已释放，但仍占着线程局部连接，正是需要淘汰的场景。
            barrier.wait(timeout=10)

        threads = [threading.Thread(target=work) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=15)
        self.assertLessEqual(len(self.db._read_registry._conns), 4)


class RateLimitTests(unittest.TestCase):
    def setUp(self):
        ratelimit.reset()

    def tearDown(self):
        ratelimit.reset()

    def test_wait_is_global_per_host(self):
        """同一 host 的 3 个线程按 0.05s 排队，总耗时至少 0.10s。"""
        started = time.monotonic()

        def work():
            ratelimit.wait("example.test", 0.05)

        threads = [threading.Thread(target=work) for _ in range(3)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        self.assertGreaterEqual(time.monotonic() - started, 0.09)

    def test_penalty_blocks_all_threads_even_without_delay(self):
        """403/429 冷却期间，即使单次 delay=0 也要等冷却结束。"""
        ratelimit.penalty("blocked.test", 0.15)
        started = time.monotonic()
        ratelimit.wait("blocked.test", 0)
        self.assertGreaterEqual(time.monotonic() - started, 0.12)
        self.assertGreaterEqual(ratelimit.blocked_for("blocked.test"), 0.0)

    def test_penalty_does_not_let_sleeping_threads_send_during_cooldown(self):
        """线程已预约了发送时刻，冷却中途生效时不能按旧预约点放行。"""
        # 先预约 0.2 秒后的发送位；第二个线程会睡在这个预约点上。
        ratelimit.wait("late-block.test", 0.2)
        threaded = False

        def work():
            nonlocal threaded
            ratelimit.wait("late-block.test", 0.03)
            threaded = True

        started = time.monotonic()
        thread = threading.Thread(target=work)
        thread.start()
        time.sleep(0.01)
        ratelimit.penalty("late-block.test", 0.4)
        thread.join(timeout=3)
        self.assertTrue(threaded)
        self.assertGreaterEqual(time.monotonic() - started, 0.3)

    def test_wait_returns_after_reserved_slot_instead_of_looping(self):
        """预约一个未来时刻后必须放行，不能每睡一次又预约下一次。"""
        finished = threading.Event()

        def work():
            ratelimit.wait("loop.test", 0.03)
            ratelimit.wait("loop.test", 0.03)
            finished.set()

        started = time.monotonic()
        thread = threading.Thread(target=work)
        thread.start()
        self.assertTrue(finished.wait(2), "wait 在两个预约后仍未返回")
        self.assertLess(time.monotonic() - started, 0.5)
        thread.join(timeout=1)

    def test_host_of_and_reset(self):
        self.assertEqual(ratelimit.host_of("https://a.test/x"), "a.test")
        self.assertEqual(ratelimit.pending_hosts(), {})


if __name__ == "__main__":
    unittest.main()
