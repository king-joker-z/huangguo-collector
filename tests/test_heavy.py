"""C3 全局重型算力闸门：默认排队等待、超时、取消与归还配对。"""
import threading
import time
import unittest

from app import heavy


class HeavyGateTests(unittest.TestCase):
    def setUp(self):
        self._old_sem = heavy.HEAVY_SEM
        self._old_poll = heavy.POLL_SECONDS
        heavy.HEAVY_SEM = threading.BoundedSemaphore(heavy.HEAVY_LIMIT)
        heavy.POLL_SECONDS = 0.01

    def tearDown(self):
        heavy.HEAVY_SEM = self._old_sem
        heavy.POLL_SECONDS = self._old_poll

    def _fill(self):
        for _ in range(heavy.HEAVY_LIMIT):
            self.assertTrue(heavy.acquire_heavy())

    def _drain(self):
        for _ in range(heavy.HEAVY_LIMIT):
            heavy.release_heavy()

    def test_default_waits_until_slot_freed(self):
        # 修复点：timeout=None 以前被转成 -1（Semaphore 里等于立即失败），
        # 现在必须排队等到有名额，而不是直接判超时。
        self._fill()
        got = []
        worker = threading.Thread(target=lambda: got.append(heavy.acquire_heavy()))
        worker.start()
        time.sleep(0.2)
        self.assertEqual(got, [])  # 仍在排队，没有立刻失败
        heavy.release_heavy()
        worker.join(2)
        self.assertEqual(got, [True])
        self._drain()

    def test_timeout_returns_false_without_taking_slot(self):
        self._fill()
        started = time.monotonic()
        self.assertFalse(heavy.acquire_heavy(timeout=0.1))
        self.assertGreaterEqual(time.monotonic() - started, 0.09)
        self._drain()

    def test_cancel_returns_false(self):
        self._fill()
        self.assertFalse(heavy.acquire_heavy(cancel=lambda: True))
        self._drain()

    def test_cancel_wakes_up_while_waiting(self):
        self._fill()
        flag = threading.Event()
        timer = threading.Timer(0.1, flag.set)
        timer.start()
        started = time.monotonic()
        try:
            self.assertFalse(heavy.acquire_heavy(cancel=flag.is_set))
        finally:
            timer.cancel()
        self.assertLess(time.monotonic() - started, 1.0)
        self._drain()

    def test_release_without_acquire_does_not_inflate_gate(self):
        # 调用方没拿到名额却归还：BoundedSemaphore 兜住，计数不会被顶高，
        # 闸门限额仍然有效（以前用的是普通 Semaphore，多还一次就永久失效）。
        heavy.release_heavy()
        self._fill()
        self.assertFalse(heavy.acquire_heavy(timeout=0.05))
        self._drain()

    def test_heavy_slot_releases_on_exception(self):
        with self.assertRaises(RuntimeError):
            with heavy.heavy_slot():
                raise RuntimeError("boom")
        self._fill()  # 名额已归还，能再次拿满
        self._drain()

    def test_heavy_slot_timeout_raises(self):
        self._fill()
        with self.assertRaises(TimeoutError):
            with heavy.heavy_slot(timeout=0.05):
                self.fail("不应拿到名额")
        self._drain()


if __name__ == "__main__":
    unittest.main()
