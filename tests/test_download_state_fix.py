"""下载队列状态机回归测试（B04、D01-D08）。

覆盖：自动入队不复活用户意图状态、取消后重入队的代次隔离、停机中断恢复排队、
暂停可取消且与取消分属不同集合、无音轨降级不判干净完成、时长探测失败记未校验、
临时文件按任务代次隔离、磁盘守卫失效不放行且等磁盘可恢复、同站限流不绕过暂停、
置顶在运行中生效。
"""
import queue
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from collections import namedtuple
from pathlib import Path
from unittest import mock

import app.downloader as dl_mod
from app.db import Database
from app.downloader import (
    DEGRADED_NO_AUDIO_NOTE,
    DISK_GUARD_FAIL_PREFIX,
    DISK_WAIT_PREFIX,
    DURATION_UNVERIFIED_NOTE,
    DownloadManager,
)
from app.settings import Settings


class LocalFileScraper:
    """返回 http 直链的假采集器：_download_once 可用真实 ffmpeg 跑通。
    必须走 http（本地文件路径会让 ffmpeg 拒掉 -headers 输入选项）。"""

    def __init__(self, url: str):
        self.url = url

    def get_playback(self, site_id, ep):
        return {"streams": {"main": self.url}}

    def cdn_headers(self, payload):
        return {"User-Agent": "test"}


class _FileServer:
    """在 127.0.0.1 随机端口上伺服一个目录，供 ffmpeg 当 http 输入下载。"""

    def __init__(self, directory: Path):
        from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

        def handler(*args, **kwargs):
            return SimpleHTTPRequestHandler(*args, directory=str(directory), **kwargs)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return f"http://127.0.0.1:{self.port}"

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()


def make_video(path: Path, with_audio: bool) -> None:
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", "testsrc=duration=1:size=128x128:rate=10",
    ]
    if with_audio:
        cmd += ["-f", "lavfi", "-i", "sine=frequency=440:duration=1",
                "-shortest", "-c:v", "libx264", "-c:a", "aac"]
    else:
        cmd += ["-c:v", "libx264"]
    cmd.append(str(path))
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    assert path.exists() and path.stat().st_size > 1024


class DownloadStateFixTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = Database(self.root / "test.db")
        self.settings = Settings(self.db)
        # 关掉磁盘守卫阈值（沙箱 /tmp 只有 512M，低于默认 3GB；守卫本身另有专测）。
        self.settings.update({"download_root": str(self.root / "lib"), "min_free_gb": 0})
        self.settings.reload()
        self.manager = DownloadManager(self.db, self.settings, {})
        self.drama_id, _, _ = self.db.upsert_card({
            "site_id": "fix_c1", "module": "duanju", "title": "状态修复",
            "url": "https://example/v/1", "cover_url": "", "score": 8.0,
            "total_ep": 4, "views": "", "tags": [], "badges": [],
        })
        self.db.apply_detail("fix_c1", {
            "title": "状态修复", "description": "", "cover_url": "", "score": 8.0,
            "total_ep": 4, "author": "", "status_text": "", "views": "",
            "premiered": "", "duration_text": "", "category_text": "", "tags": [],
            "year": 2026,
            "episodes": [
                {"ep": n, "site_video_id": f"v{n}", "title": f"第{n}集",
                 "synopsis": "", "duration": 60, "cover_url": ""} for n in (1, 2, 3, 4)
            ],
        })

    def tearDown(self):
        self.manager.shutdown()
        self.db.conn.close()
        self.tmp.cleanup()

    # ------------------------------------------------------------------ helpers
    def _task(self, ep, state, **fields):
        task_id = self.db.upsert_task(self.drama_id, ep, "hevc", force=True)
        self.db.update_task(task_id, state=state, **fields)
        return task_id

    def _task_state(self, task_id):
        return str(self.db.get_task(task_id)["state"])

    def _episode_state(self, ep):
        return str(self.db.get_episode(self.drama_id, ep)["state"])

    def _drama_episode(self, ep):
        return dict(self.db.get_drama(self.drama_id)), dict(self.db.get_episode(self.drama_id, ep))

    # ---------------------------------------------------------------------- B04
    def test_b04_enqueue_new_skips_paused_canceled_failed(self):
        paused = self._task(1, "paused")
        canceled = self._task(2, "canceled")
        failed = self._task(3, "failed", error="HTTP 403")
        result = self.manager.enqueue_new(self.drama_id)
        self.assertEqual(result["queued"], 1)  # 只有从未处理过的第 4 集
        self.assertEqual(self._task_state(paused), "paused")
        self.assertEqual(self._task_state(canceled), "canceled")
        self.assertEqual(self._task_state(failed), "failed")
        self.assertIn("HTTP 403", self.db.get_task(failed)["error"])
        # 再跑一次订阅扫描也不会复活
        self.assertEqual(self.manager.enqueue_new(self.drama_id)["queued"], 0)

    def test_b04_enqueue_new_skips_inflight_and_done(self):
        queued = self._task(1, "queued")
        downloading = self._task(2, "downloading")
        done = self._task(3, "done", progress=100)
        self.db.set_episode_state(self.drama_id, 3, "done")
        result = self.manager.enqueue_new(self.drama_id)
        self.assertEqual(result["queued"], 1)  # 只有第 4 集
        self.assertEqual(self._task_state(queued), "queued")
        self.assertEqual(self._task_state(downloading), "downloading")
        self.assertEqual(self._task_state(done), "done")

    def test_b04_enqueue_new_force_is_explicit_user_intent(self):
        self._task(1, "paused")
        self._task(2, "failed", error="boom")
        result = self.manager.enqueue_new(self.drama_id, force=True)
        self.assertEqual(result["queued"], 4)  # force 下全部非完成集都可重下

    # ---------------------------------------------------------------------- D01
    def test_d01_stale_finish_and_fail_do_not_touch_new_generation(self):
        task_id = self._task(1, "downloading")
        old_gen = self.manager._claim_generation(task_id)
        self.assertTrue(self.manager.cancel(task_id))
        self.assertEqual(self._task_state(task_id), "canceled")
        result = self.manager.enqueue(self.drama_id, [1])
        self.assertEqual(result["queued"], 1)
        self.assertEqual(self._task_state(task_id), "queued")
        drama, episode = self._drama_episode(1)
        # 旧 worker 的收尾（取消/失败）不得把新任务改回已取消/失败
        self.manager._finish_canceled(task_id, drama, episode, old_gen)
        self.assertEqual(self._task_state(task_id), "queued")
        self.manager._fail_task(task_id, "旧代次的异常", old_gen)
        self.assertEqual(self._task_state(task_id), "queued")
        self.assertEqual(self._episode_state(1), "queued")

    def test_d01_process_drama_with_stale_generation_returns_early(self):
        task_id = self._task(1, "downloading")
        old_gen = self.manager._claim_generation(task_id)
        self.manager.cancel(task_id)
        self.manager.enqueue(self.drama_id, [1])
        drama, episode = self._drama_episode(1)
        task = self.db.get_task(task_id)
        with mock.patch.object(
            self.manager, "_download_once",
            side_effect=AssertionError("旧代次 worker 不应进入下载"),
        ):
            self.manager._process_drama(task_id, task, drama, old_gen)
        self.assertEqual(self._task_state(task_id), "queued")

    def test_d01_old_worker_returning_after_reenqueue_leaves_new_task(self):
        task_id = self._task(1, "queued")
        old_gen = self.manager._claim_generation(task_id)
        entered = threading.Event()
        release = threading.Event()

        def slow_download(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(timeout=5))
            return ""

        drama, episode = self._drama_episode(1)
        task = self.db.get_task(task_id)
        thread = threading.Thread(
            target=self.manager._process_drama,
            args=(task_id, task, drama, old_gen), daemon=True,
        )
        with mock.patch.object(self.manager, "_download_once", side_effect=slow_download):
            thread.start()
            self.assertTrue(entered.wait(timeout=5))
            # 用户取消后立刻重新入队：新一代已排队
            self.assertTrue(self.manager.cancel(task_id))
            self.assertEqual(self.manager.enqueue(self.drama_id, [1])["queued"], 1)
            self.assertEqual(self._task_state(task_id), "queued")
            release.set()
            thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        # 旧 worker 返回后，新任务仍是 queued，既没被改回 canceled，也没被标 done
        self.assertEqual(self._task_state(task_id), "queued")
        self.assertEqual(self._episode_state(1), "queued")

    # ---------------------------------------------------------------------- D02
    def test_d02_stop_is_interrupted_not_canceled(self):
        task_id = self._task(1, "downloading")
        gen = self.manager._claim_generation(task_id)
        drama, episode = self._drama_episode(1)
        self.manager.stop_event.set()
        try:
            self.manager._finish_stopped(task_id, drama, episode, gen)
        finally:
            self.manager.stop_event.clear()
        self.assertEqual(self._task_state(task_id), "queued")
        self.assertEqual(self._episode_state(1), "queued")
        self.assertIn("停机中断", self.db.get_task(task_id)["error"])

    def test_d02_user_cancel_wins_over_stop(self):
        task_id = self._task(1, "downloading")
        gen = self.manager._claim_generation(task_id)
        drama, episode = self._drama_episode(1)
        self.manager.stop_event.set()
        try:
            self.assertTrue(self.manager.cancel(task_id))
            self.manager._finish_stopped(task_id, drama, episode, gen)
        finally:
            self.manager.stop_event.clear()
        self.assertEqual(self._task_state(task_id), "canceled")

    def test_d02_start_recovers_interrupted_and_disk_waiting(self):
        interrupted = self._task(1, "downloading")
        waiting = self._task(2, "waiting_disk")
        tmpdir = self.root / "tmp"
        tmpdir.mkdir(exist_ok=True)
        with mock.patch.object(dl_mod, "TMP_DIR", tmpdir), \
             mock.patch.object(DownloadManager, "_worker_loop", lambda self: None):
            self.manager.start(count=1)
        self.assertEqual(self._task_state(interrupted), "queued")
        self.assertEqual(self._task_state(waiting), "queued")
        queued_ids = []
        while True:
            try:
                queued_ids.append(self.manager.queue.get_nowait())
            except queue.Empty:
                break
        self.assertEqual(sorted(queued_ids), sorted([interrupted, waiting]))

    # ---------------------------------------------------------------------- D03
    def test_d03_paused_task_can_be_canceled(self):
        task_id = self._task(1, "queued")
        self.assertTrue(self.manager.pause_task(task_id))
        self.assertEqual(self._task_state(task_id), "paused")
        # D03：暂停只记 paused_ids，不进取消集合
        self.assertIn(task_id, self.manager.paused_ids)
        self.assertNotIn(task_id, self.manager.canceled)
        self.assertTrue(self.manager.cancel(task_id))
        self.assertEqual(self._task_state(task_id), "canceled")
        self.assertNotIn(task_id, self.manager.paused_ids)
        self.assertEqual(self._episode_state(1), "pending")

    def test_d03_pause_resume_roundtrip_and_cancel_drama_covers_paused(self):
        first = self._task(1, "queued")
        second = self._task(2, "queued")
        self.assertTrue(self.manager.pause_task(first))
        self.assertTrue(self.manager.resume_task(first))
        self.assertEqual(self._task_state(first), "queued")
        self.assertNotIn(first, self.manager.canceled)
        self.assertNotIn(first, self.manager.paused_ids)
        self.assertIn(first, list(self.manager.queue.queue))
        self.assertTrue(self.manager.pause_task(first))
        self.assertEqual(self.manager.cancel_drama(self.drama_id), 2)
        self.assertEqual(self._task_state(first), "canceled")
        self.assertEqual(self._task_state(second), "canceled")

    # ---------------------------------------------------------------------- D04
    def _download_once_with_fixture(self, with_audio, include_audio):
        fixture = self.root / ("fixture_av.mp4" if with_audio else "fixture_noav.mp4")
        make_video(fixture, with_audio=with_audio)
        with _FileServer(self.root) as base:
            scraper = LocalFileScraper(f"{base}/{fixture.name}")
            manager = DownloadManager(self.db, self.settings, {"huangguo": scraper})
            task_id = self.db.upsert_task(self.drama_id, 1, "hevc", force=True)
            drama, episode = self._drama_episode(1)
            warning = manager._download_once(task_id, drama, episode, "hevc",
                                             include_audio=include_audio)
        return manager, task_id, warning

    @unittest.skipUnless(shutil.which("ffmpeg"), "需要 ffmpeg 合成测试视频")
    def test_d04_no_audio_success_is_degraded_not_clean_done(self):
        manager, task_id, warning = self._download_once_with_fixture(
            with_audio=False, include_audio=False)
        self.assertEqual(self._task_state(task_id), "done")
        self.assertEqual(self._episode_state(1), "done")
        self.assertIn("无音轨降级", warning)
        self.assertIn("无音轨降级", self.db.get_task(task_id)["error"])
        self.assertEqual(manager.summary()["degraded"], 1)

    @unittest.skipUnless(shutil.which("ffmpeg"), "需要 ffmpeg 合成测试视频")
    def test_d04_normal_success_has_no_warning(self):
        _, task_id, warning = self._download_once_with_fixture(
            with_audio=True, include_audio=True)
        self.assertEqual(self._task_state(task_id), "done")
        self.assertEqual(warning, "")
        self.assertEqual(self.db.get_task(task_id)["error"], "")

    # ---------------------------------------------------------------------- D05
    def test_d05_probe_failure_marks_unverified_not_pass(self):
        tmp = self.root / "probe.mp4"
        tmp.write_bytes(b"not-a-video")
        # ffprobe 缺失时探测返回 None
        with mock.patch.object(shutil, "which", return_value=None):
            self.assertIsNone(self.manager._probe_media_duration(tmp))
        with mock.patch.object(self.manager, "_probe_media_duration", return_value=None):
            warning = self.manager._check_duration(
                tmp, {"duration": 60}, seg_info=None, local_input=False)
        self.assertIn("未校验", warning)
        self.assertIn(DURATION_UNVERIFIED_NOTE, warning)

    def test_d05_reliable_baseline_enforced_site_duration_is_not(self):
        tmp = self.root / "probe.mp4"
        tmp.write_bytes(b"x")
        with mock.patch.object(self.manager, "_probe_media_duration", return_value=10.0):
            # 分段流总时长是可靠基线：10 秒 / 60 秒判截断
            with self.assertRaises(RuntimeError):
                self.manager._check_duration(
                    tmp, {"duration": 60}, seg_info={"duration": 60.0}, local_input=True)
            # 只有站点时长时不作失败判据：探测到时长即通过
            self.assertEqual(
                self.manager._check_duration(
                    tmp, {"duration": 60}, seg_info=None, local_input=False), "")
        with mock.patch.object(self.manager, "_probe_media_duration", return_value=55.0):
            self.assertEqual(
                self.manager._check_duration(
                    tmp, {"duration": 60}, seg_info={"duration": 60.0}, local_input=True), "")

    # ---------------------------------------------------------------------- D06
    def test_d06_cleanup_only_deletes_own_generation_files(self):
        from app import nfo

        task_id = self._task(1, "queued")
        gen = self.manager._claim_generation(task_id)
        other_id = task_id + 100
        drama, episode = self._drama_episode(1)
        target_dir = nfo.episode_path(self.settings, drama, 1).parent
        target_dir.mkdir(parents=True, exist_ok=True)
        own_tmp = target_dir / f".hg_fix_c1_1_{task_id}_g{gen}.part.mp4"
        foreign_tmp = target_dir / f".hg_fix_c1_1_{other_id}_g{gen + 9}.part.mp4"
        own_tmp.write_bytes(b"own")
        foreign_tmp.write_bytes(b"foreign")
        tmpdir = self.root / "tmp"
        tmpdir.mkdir(exist_ok=True)
        own_seg = tmpdir / f"fix_c1_1_hevc_t{task_id}_g{gen}_segs"
        foreign_seg = tmpdir / f"fix_c1_1_hevc_t{other_id}_g{gen + 9}_segs"
        own_seg.mkdir()
        foreign_seg.mkdir()
        (own_seg / "s0.ts").write_bytes(b"0")
        (foreign_seg / "s0.ts").write_bytes(b"0")
        with mock.patch.object(dl_mod, "TMP_DIR", tmpdir):
            self.manager._cleanup_tmp(drama, episode, task_id, gen)
        self.assertFalse(own_tmp.exists())
        self.assertTrue(foreign_tmp.exists())
        self.assertFalse(own_seg.exists())
        self.assertTrue(foreign_seg.exists())

    @unittest.skipUnless(shutil.which("ffmpeg"), "需要 ffmpeg 合成测试视频")
    def test_d06_download_once_keeps_other_tasks_part_file(self):
        from app import nfo

        fixture = self.root / "fixture_av.mp4"
        make_video(fixture, with_audio=True)
        with _FileServer(self.root) as base:
            scraper = LocalFileScraper(f"{base}/fixture_av.mp4")
            manager = DownloadManager(self.db, self.settings, {"huangguo": scraper})
            task_id = self.db.upsert_task(self.drama_id, 1, "hevc", force=True)
            drama, episode = self._drama_episode(1)
            target_dir = nfo.episode_path(self.settings, drama, 1).parent
            target_dir.mkdir(parents=True, exist_ok=True)
            foreign_tmp = target_dir / f".hg_fix_c1_1_{task_id + 100}_g99.part.mp4"
            foreign_tmp.write_bytes(b"other-task-half-done")
            manager._download_once(task_id, drama, episode, "hevc", include_audio=True)
        self.assertTrue(foreign_tmp.exists())
        self.assertEqual(self._task_state(task_id), "done")

    # ---------------------------------------------------------------------- D07
    def test_d07_disk_guard_unknown_blocks_enqueue(self):
        with mock.patch.object(shutil, "disk_usage", side_effect=OSError("boom")):
            result = self.manager.enqueue(self.drama_id, [1])
        self.assertEqual(result["queued"], 0)
        self.assertIn("守卫失效", result["error"])
        self.assertIsNone(self.db.query_one(
            "SELECT id FROM tasks WHERE drama_id=? AND ep=1", (self.drama_id,)))

    def test_d07_disk_low_blocks_enqueue(self):
        usage = namedtuple("usage", "total used free")
        self.settings.update({"min_free_gb": 3})
        with mock.patch.object(
                shutil, "disk_usage",
                return_value=usage(100 * 1024 ** 3, 99 * 1024 ** 3, 1 * 1024 ** 3)):
            result = self.manager.enqueue(self.drama_id, [1])
        self.assertEqual(result["queued"], 0)
        self.assertIn("磁盘剩余 1.0 GB", result["error"])

    def test_d07_disk_waiting_parks_and_restores_preserving_error(self):
        task_id = self._task(1, "queued", error="旧错误")
        self.assertTrue(
            self.manager._park_disk_waiting(task_id, "low", 0.5, 3.0))
        self.assertEqual(self._task_state(task_id), "waiting_disk")
        # 不覆盖原有错误
        self.assertEqual(self.db.get_task(task_id)["error"], "旧错误")
        self.assertEqual(self.manager.summary()["waiting_disk"], 1)
        self.manager._restore_disk_waiting()
        self.assertEqual(self._task_state(task_id), "queued")
        self.assertEqual(self.db.get_task(task_id)["error"], "旧错误")
        self.assertEqual(self.manager.queue.get_nowait(), task_id)

    def test_d07_disk_waiting_note_cleared_on_restore_only_if_it_is_the_note(self):
        task_id = self._task(1, "queued")
        self.assertTrue(
            self.manager._park_disk_waiting(task_id, "unknown", 0.0, 0.0))
        self.assertIn(DISK_GUARD_FAIL_PREFIX, self.db.get_task(task_id)["error"])
        self.manager._restore_disk_waiting()
        self.assertEqual(self._task_state(task_id), "queued")
        self.assertEqual(self.db.get_task(task_id)["error"], "")

    def test_d07_wait_for_disk_restores_when_space_returns(self):
        task_id = self._task(1, "queued")
        self.assertTrue(
            self.manager._park_disk_waiting(task_id, "low", 0.5, 3.0))
        with mock.patch.object(
                self.manager, "_disk_guard", return_value=("ok", 10.0, 3.0)):
            self.manager._wait_for_disk("duanju")
        self.assertEqual(self._task_state(task_id), "queued")
        self.assertEqual(self.manager.queue.get_nowait(), task_id)

    # ---------------------------------------------------------------------- D08
    def test_d08_priority_take_prefers_bumped_task(self):
        first = self._task(1, "queued")
        second = self._task(2, "queued")
        # 只改库里的 priority，不动内存队列顺序：取任务时必须按 priority 挑，
        # 而不是按先入队的顺序取。
        self.db.set_task_priority(second, 100)
        self.manager.queue.put(first)
        self.manager.queue.put(second)
        self.assertEqual(self.manager._take_task(timeout=1.0), second)
        self.assertEqual(self.manager._take_task(timeout=1.0), first)
        # bump() 本身也要让置顶在运行中生效
        third = self._task(3, "queued")
        self.manager.queue.put(third)
        self.manager.queue.put(first)
        self.assertTrue(self.manager.bump(first))
        self.assertEqual(self.manager._take_task(timeout=1.0), first)
        self.assertEqual(self.manager._take_task(timeout=1.0), third)

    def test_d08_pause_during_site_wait_does_not_start_download(self):
        self.settings.update({"site_concurrency": 1})
        task_id = self._task(1, "queued")
        self.manager.queue.put(task_id)
        # 模拟同站槽位已被占满
        self.manager.active_sources["huangguo"] = 1
        calls = []
        self.manager._process = lambda tid: calls.append(tid)  # type: ignore[method-assign]
        thread = threading.Thread(target=self.manager._worker_loop, daemon=True)
        thread.start()
        try:
            time.sleep(0.5)  # 让 worker 进入等槽位
            self.manager.pause()
            deadline = time.time() + 3
            while time.time() < deadline and task_id not in list(self.manager.queue.queue):
                time.sleep(0.05)
            self.assertEqual(calls, [])  # 暂停后不得开始下载
            self.assertEqual(self.manager.active_sources.get("huangguo"), 1)  # 不得注册新槽位
            self.assertEqual(self._task_state(task_id), "queued")
        finally:
            self.manager.stop_event.set()
            self.manager.resume()
            thread.join(timeout=3)


if __name__ == "__main__":
    unittest.main()
