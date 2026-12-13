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

    def test_host_of_and_reset(self):
        self.assertEqual(ratelimit.host_of("https://a.test/x"), "a.test")
        self.assertEqual(ratelimit.pending_hosts(), {})


if __name__ == "__main__":
    unittest.main()
