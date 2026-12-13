"""huangguo-logic-errors E/F/G 节回归测试（1.15.31 修复分队：字幕/写真/落盘/NFO）。

覆盖：E01 强制重做、E02 取消语义、E03 不删他语字幕、E04 内嵌中文与 partial、
E05 配置类 skipped 恢复、F01 重复入队、F02 缺图阈值、F03 合并原子替换、
F04 停止、F05 本次新增自动采集、F06 全失败扫描与空详情、F07 断点续采、
G01 同名冲突、G02 模板逃逸、G03 孤儿文件、G04 改名不删文件、G05 状态与 fanart。
"""
from __future__ import annotations

import io
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

from app import nfo, subtitles
from app.db import Database
from app.photos import PhotoManager
from app.settings import Settings
from app.subtitles import (
    Cue, SubtitleError, SubtitleManager, zh_subtitle_path,
)

SRT_EN = ("1\n00:00:01,000 --> 00:00:03,500\nHello there.\n\n"
          "2\n00:00:04,200 --> 00:00:06,000\nWhere are you going?\n")
SRT_ZH = ("1\n00:00:01,000 --> 00:00:03,500\n你好呀。\n\n"
          "2\n00:00:04,200 --> 00:00:06,000\n你要去哪里？\n")


class FakeResponse:
    def __init__(self, status=200, payload=None, text=""):
        self.status_code = status
        self._payload = payload
        self.text = text

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


def chat_reply(content: str) -> FakeResponse:
    return FakeResponse(200, {"choices": [{"message": {"content": content},
                                           "finish_reason": "stop"}]})


def wait_until(predicate, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


# --------------------------------------------------------------------- 字幕
class SubtitleFixTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = Database(self.root / "t.db")
        self.settings = Settings(self.db)
        self.settings.update({
            "download_root": str(self.root / "lib"),
            "sub_llm_base": "https://api.example.com/v1",
            "sub_llm_key": "k",
            "sub_trans_engine": "llm",
        })
        self.settings.reload()
        self.manager = SubtitleManager(self.db, self.settings, autostart=False)
        self.video = self.root / "Show" / "Show.S01E01.mp4"
        self.video.parent.mkdir(parents=True, exist_ok=True)
        self.video.write_bytes(b"fake")
        self.drama_id, _, _ = self.db.upsert_card({
            "site_id": "ph_z1", "module": "ph_creator", "title": "Show",
            "url": "https://x.example.com/view_video.php?viewkey=z1",
            "total_ep": 1, "tags": [], "badges": [], "source": "ph",
        })
        self.db.execute(
            "INSERT INTO episodes(drama_id,ep,state,file_path,duration) VALUES(?,1,'done',?,120)",
            (self.drama_id, str(self.video)))

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def _enqueue(self, force=False):
        self.assertTrue(self.manager.enqueue_episode(self.drama_id, 1, str(self.video), force=force))
        return dict(self.db.next_queued_subtitle_job())

    def _zh_stream(self, lang="en"):
        return [{"index": 2, "codec": "subrip", "language": lang, "title": ""}]

    def _fake_extract(self, text):
        def _extract(video, index, target):
            target.write_text(text, encoding="utf-8")
            return True
        return _extract

    # E01
    def test_force_pending_includes_subtitled_episodes(self):
        for n in (1, 2):
            video = self.video.parent / f"Show.S01E{n:02d}.mp4"
            video.write_bytes(b"fake")
            if n > 1:
                self.db.execute(
                    "INSERT INTO episodes(drama_id,ep,state,file_path,duration) "
                    "VALUES(?,?,'done',?,120)", (self.drama_id, n, str(video)))
            zh_subtitle_path(video).write_text(
                "1\n00:00:00,000 --> 00:00:01,000\n你好\n", encoding="utf-8")
        self.assertEqual(len(self.manager.pending_episodes()), 0)
        forced = self.manager.pending_episodes(force=True)
        self.assertEqual(len(forced), 2)
        queued, _ = self.manager.enqueue(force=True)
        self.assertEqual(queued, 2)

    # E02
    def test_cancel_keeps_failed_and_skipped_records(self):
        self._enqueue()
        job_id = int(self.db.next_queued_subtitle_job()["id"])
        self.db.update_subtitle_job(job_id, state="failed", error="翻译炸了")
        self.assertFalse(self.manager.cancel(job_id))
        row = self.db.get_subtitle_job(job_id)
        self.assertEqual(row["state"], "failed")
        self.assertEqual(row["error"], "翻译炸了")
        self.db.update_subtitle_job(job_id, state="skipped", error="nospeech")
        self.assertFalse(self.manager.cancel(job_id))
        self.assertEqual(self.db.get_subtitle_job(job_id)["state"], "skipped")

    def test_cancel_before_write_writes_nothing(self):
        job = self._enqueue()
        self.assertTrue(self.db.cancel_subtitle_job(job["id"]))
        with mock.patch("app.subtitles.list_subtitle_streams",
                        return_value=self._zh_stream("zh")), \
             mock.patch("app.subtitles.extract_stream",
                        side_effect=self._fake_extract(SRT_ZH)):
            with self.assertRaises(subtitles.CanceledError):
                self.manager._process(job)
        self.assertFalse(zh_subtitle_path(self.video).exists())

    def test_cancel_after_write_does_not_flip_to_done(self):
        """写文件后、标记 done 前取消：文件已落盘可留，但状态不许变回 done。"""
        job = self._enqueue()
        calls = {"n": 0}

        def _canceled(job_id):
            calls["n"] += 1
            return calls["n"] >= 3  # 前两次放行（抽取后、写前），写后取消

        with mock.patch("app.subtitles.list_subtitle_streams",
                        return_value=self._zh_stream("zh")), \
             mock.patch("app.subtitles.extract_stream",
                        side_effect=self._fake_extract(SRT_ZH)), \
             mock.patch.object(SubtitleManager, "_canceled",
                               side_effect=_canceled):
            with self.assertRaises(subtitles.CanceledError):
                self.manager._process(job)
        self.assertTrue(zh_subtitle_path(self.video).exists())
        row = self.db.get_subtitle_job(job["id"])
        self.assertNotEqual(row["state"], "done")

    # E03
    def test_other_language_subtitles_are_never_deleted(self):
        job = self._enqueue()
        en = self.video.parent / "Show.S01E01.en.srt"
        ja = self.video.parent / "Show.S01E01.ja.srt"
        en.write_text("english subs", encoding="utf-8")
        ja.write_text("japanese subs", encoding="utf-8")
        self.manager.translator.session = mock.Mock()
        self.manager.translator.session.post.return_value = chat_reply(
            "1|||你好\n2|||你要去哪里？")
        with mock.patch("app.subtitles.list_subtitle_streams",
                        return_value=self._zh_stream("en")), \
             mock.patch("app.subtitles.extract_stream",
                        side_effect=self._fake_extract(SRT_EN)):
            self.manager._process(job)
        self.assertTrue(zh_subtitle_path(self.video).is_file())
        self.assertEqual(en.read_text(encoding="utf-8"), "english subs")
        self.assertEqual(ja.read_text(encoding="utf-8"), "japanese subs")
        self.assertEqual(self.db.get_subtitle_job(job["id"])["state"], "done")

    # E04
    def test_embedded_chinese_needs_no_llm(self):
        """未配大模型/ASR 时，内嵌中文字幕照样直接抽取，不走翻译。"""
        self.settings.update({"sub_llm_base": "", "sub_llm_key": "",
                              "sub_asr_engine": "openai", "sub_asr_base": "",
                              "sub_asr_key": ""})
        self.settings.reload()
        job = self._enqueue()
        session = mock.Mock()
        session.post.side_effect = AssertionError("不该调大模型")
        self.manager.translator.session = session
        with mock.patch("app.subtitles.list_subtitle_streams",
                        return_value=self._zh_stream("zh")), \
             mock.patch("app.subtitles.extract_stream",
                        side_effect=self._fake_extract(SRT_ZH)):
            self.manager._process(job)
        body = zh_subtitle_path(self.video).read_text(encoding="utf-8")
        self.assertIn("你好呀", body)
        self.assertEqual(self.db.get_subtitle_job(job["id"])["state"], "done")
        session.post.assert_not_called()

    def test_partial_translation_is_partial_not_done(self):
        job = self._enqueue()

        def fake_translate(cues, progress=None, cancel=None, part_path=None):
            cues[0].target = "你好"
            cues[0].status = "ok"
            cues[1].status = "failed"
            return {"translated": 1, "cached": 0, "skipped": 0, "echo": 0,
                    "failed": 1, "google": 0, "llm": 1}

        with mock.patch("app.subtitles.list_subtitle_streams",
                        return_value=self._zh_stream("en")), \
             mock.patch("app.subtitles.extract_stream",
                        side_effect=self._fake_extract(SRT_EN)), \
             mock.patch.object(self.manager.translator, "translate",
                               side_effect=fake_translate):
            self.manager._process(job)
        row = self.db.get_subtitle_job(job["id"])
        self.assertEqual(row["state"], "partial")
        self.assertIn("1 句翻译失败", row["message"])
        self.assertTrue(zh_subtitle_path(self.video).is_file())
        # partial 的集即使已有 .zh.srt 也要能再入队补翻。
        self.assertEqual(len(self.manager.pending_episodes()), 1)
        # partial 可重试：重试后回到队列，且 _process 不会见 .zh.srt 就 done。
        self.assertEqual(self.manager.retry(job["id"]), 1)
        self.assertEqual(self.db.get_subtitle_job(job["id"])["state"], "queued")
        self.assertIn((self.drama_id, 1), self.manager._force_pairs)

    def test_has_embedded_chinese_helper(self):
        with mock.patch("app.subtitles.list_subtitle_streams",
                        return_value=self._zh_stream("zh")), \
             mock.patch("app.subtitles.extract_stream",
                        side_effect=self._fake_extract(SRT_ZH)):
            self.assertTrue(SubtitleManager.has_embedded_chinese(self.video))
        with mock.patch("app.subtitles.list_subtitle_streams",
                        return_value=self._zh_stream("en")), \
             mock.patch("app.subtitles.extract_stream",
                        side_effect=self._fake_extract(SRT_EN)):
            self.assertFalse(SubtitleManager.has_embedded_chinese(self.video))

    # E05
    def test_resume_recovers_config_skipped_not_nospeech(self):
        video2 = self.video.parent / "Show.S01E02.mp4"
        video2.write_bytes(b"fake")
        self.db.execute(
            "INSERT INTO episodes(drama_id,ep,state,file_path,duration) VALUES(?,2,'done',?,120)",
            (self.drama_id, str(video2)))
        self.manager.enqueue_episode(self.drama_id, 1, str(self.video))
        cfg_id = int(self.db.next_queued_subtitle_job()["id"])
        self.db.update_subtitle_job(
            cfg_id, state="skipped", error="字幕翻译的大模型接口未配置（地址 / API Key）")
        self.manager.enqueue_episode(self.drama_id, 2, str(video2))
        ns_id = int(self.db.query_one(
            "SELECT id FROM subtitle_jobs WHERE state='queued'")["id"])
        self.db.update_subtitle_job(ns_id, state="skipped", error="nospeech")
        self.manager.pause("测试暂停")
        self.manager.resume()
        self.assertFalse(self.manager.paused.is_set())
        self.assertEqual(self.db.get_subtitle_job(cfg_id)["state"], "queued")
        self.assertEqual(self.db.get_subtitle_job(ns_id)["state"], "skipped")

    def test_bulk_retry_skips_nospeech(self):
        ids = {}
        cases = (("failed", "failed", "boom"), ("cfg", "skipped", "大模型接口未配置"),
                 ("ns", "skipped", "nospeech"), ("cx", "canceled", ""))
        for pos, (label, state, error) in enumerate(cases, start=1):
            video = self.video.parent / f"Show.S01E{pos:02d}.mp4"
            video.write_bytes(b"fake")
            if pos > 1:
                self.db.execute(
                    "INSERT INTO episodes(drama_id,ep,state,file_path,duration) "
                    "VALUES(?,?,'done',?,120)", (self.drama_id, pos, str(video)))
            self.manager.enqueue_episode(self.drama_id, pos, str(video))
            job_id = int(self.db.query_one(
                "SELECT id FROM subtitle_jobs WHERE drama_id=? AND ep=?",
                (self.drama_id, pos))["id"])
            self.db.update_subtitle_job(job_id, state=state, error=error)
            ids[label] = job_id
        self.assertEqual(self.manager.retry(), 3)
        self.assertEqual(self.db.get_subtitle_job(ids["failed"])["state"], "queued")
        self.assertEqual(self.db.get_subtitle_job(ids["cfg"])["state"], "queued")
        self.assertEqual(self.db.get_subtitle_job(ids["cx"])["state"], "queued")
        self.assertEqual(self.db.get_subtitle_job(ids["ns"])["state"], "skipped")

    def test_config_failure_does_not_pause_queue(self):
        """配置类失败只落 skipped，队列不暂停；跑 _loop 验证。"""
        self.settings.update({"sub_llm_base": "", "sub_llm_key": "",
                              "sub_asr_engine": "openai", "sub_asr_base": "",
                              "sub_asr_key": ""})
        self.settings.reload()
        job = self._enqueue()
        with mock.patch.object(
                self.manager, "_process",
                side_effect=SubtitleError("字幕翻译的大模型接口未配置", "config")):
            thread = threading.Thread(target=self.manager._loop, daemon=True)
            thread.start()
            try:
                self.assertTrue(wait_until(
                    lambda: self.db.get_subtitle_job(job["id"])["state"] == "skipped",
                    timeout=10))
                self.assertFalse(self.manager.paused.is_set())
            finally:
                self.manager.stop_event.set()
                thread.join(timeout=10)


if __name__ == "__main__":
    unittest.main()


# --------------------------------------------------------------------- 写真
class FakePhotoScraper:
    """可配坏图/阻塞的假站点。"""
    source = "xiuren"
    site_base = "https://example.test"

    def __init__(self, total=3, fail_idx=(), block=None):
        self.total = total
        self.fail_idx = set(fail_idx)
        self.block = block  # threading.Event：置位时 download_image 阻塞等待 release
        self.release = threading.Event()
        self.download_calls: list[str] = []
        self.detail_calls = 0
        self.listing_sets: list[dict] = []
        self.listing_fail = False

    def fetch_nav(self):
        return [{"key": "girls", "parent_key": "", "label": "网络美女",
                 "url": "/girls", "kind": "channel", "sort": 1}]

    def fetch_listing(self, url, page=1):
        if self.listing_fail:
            raise RuntimeError("站点限流")
        return list(self.listing_sets), 1, len(self.listing_sets)

    def fetch_detail(self, url):
        self.detail_calls += 1
        suffix = url.rstrip("/").rsplit("/", 1)[-1]
        return {
            "source": "xiuren", "site_id": f"set/{suffix}", "title": f"测试套图 {suffix}",
            "url": url, "cover_url": "https://example.test/cover.jpg",
            "published_at": "2026-12-01", "tags": ["测试"], "total_images": self.total,
            "images": [{"idx": i, "url": f"https://example.test/{suffix}-{i}.jpg"}
                       for i in range(1, self.total + 1)],
        }

    @staticmethod
    def _jpeg():
        image = Image.new("RGB", (320, 480), (120, 80, 90))
        buf = io.BytesIO()
        image.save(buf, "JPEG", quality=80)
        return buf.getvalue()

    def get_bytes(self, url, timeout=30):
        return self._jpeg(), "image/jpeg"

    def download_image(self, url, target):
        self.download_calls.append(url)
        idx = int(url.rsplit("-", 1)[-1].split(".")[0])
        if self.block is not None and self.block.is_set():
            self.release.wait(15)
        if idx in self.fail_idx:
            raise RuntimeError(f"图片 HTTP 404: {url}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(self._jpeg())
        return len(self._jpeg()), "image/jpeg"


class PhotoFixTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = Database(self.root / "photo.db")
        self.settings = Settings(self.db)
        self.settings.update({"download_root": str(self.root / "lib"),
                              "min_free_gb": "0"}, group="photo")
        self.settings.update({"download_root": str(self.root / "lib")})
        self.settings.reload()

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def _manager(self, scraper):
        manager = PhotoManager(self.db, self.settings, scraper=scraper)
        manager.cover_dir = self.root / "covers"
        manager.cover_dir.mkdir(parents=True, exist_ok=True)
        return manager

    def _make_set(self, manager, site_id="set/1", title="测试套图 1"):
        set_id, _ = manager.store.upsert_set({
            "site_id": site_id, "title": title,
            "url": f"https://example.test/{site_id.rsplit('/', 1)[-1]}",
            "cover_url": "https://example.test/cover.jpg",
            "published_at": "2026-12-01", "tags": [], "total_images": 3,
        }, "girls", "网络美女")
        return set_id

    # F01
    def test_duplicate_collect_rejected_while_collecting(self):
        manager = self._manager(FakePhotoScraper())
        set_id = self._make_set(manager)
        manager._collecting.add(set_id)
        try:
            started, _ = manager.start_collect(ids=[set_id])
            self.assertFalse(started)
        finally:
            manager._collecting.discard(set_id)
        manager.store.update_set(set_id, state="downloading")
        started, _ = manager.start_collect(ids=[set_id])
        self.assertFalse(started)

    def test_collect_one_rejects_second_concurrent_worker(self):
        block = threading.Event()
        scraper = FakePhotoScraper(block=block)
        manager = self._manager(scraper)
        set_id = self._make_set(manager)
        block.set()
        errors = []

        def run():
            try:
                manager._collect_one(set_id)
            except Exception as exc:  # noqa: BLE001 - 汇总给主线程断言
                errors.append(str(exc))

        first = threading.Thread(target=run, daemon=True)
        first.start()
        self.assertTrue(wait_until(lambda: set_id in manager._collecting, timeout=5))
        with self.assertRaisesRegex(Exception, "正在采集中"):
            manager._collect_one(set_id)
        scraper.release.set()
        first.join(timeout=10)
        self.assertTrue(wait_until(
            lambda: manager.status()["merge"]["state"] == "done", timeout=10))
        self.assertFalse(errors, errors)

    # F02
    def test_less_than_half_available_fails(self):
        manager = self._manager(FakePhotoScraper(total=5, fail_idx={3, 4, 5}))
        set_id = self._make_set(manager)
        with mock.patch.object(manager, "_enqueue_merge_locked", lambda set_id: None):
            with self.assertRaisesRegex(Exception, "可用图片不足：2/5"):
                manager._collect_one(set_id)

    def test_missing_over_40_percent_is_partial_not_done(self):
        manager = self._manager(FakePhotoScraper(total=7, fail_idx={5, 6, 7}))
        set_id = self._make_set(manager)
        with mock.patch.object(manager, "_enqueue_merge_locked", lambda set_id: None):
            manager._collect_one(set_id)  # 4/7 可用：过半但缺失 43%
        row = manager.store.get_set(set_id)
        self.assertEqual(row["state"], "merging")
        manager._merge_one(set_id)
        row = manager.store.get_set(set_id)
        self.assertEqual(row["state"], "partial")
        self.assertTrue(Path(row["pdf_path"]).is_file())
        self.assertIn("残缺", row["error"])
        # 残缺套图仍在待处理里，可再次采集补齐。
        self.assertIn(set_id, manager.store.collect_ids(filters={"state": "pending"}))

    # F03
    def test_merge_failure_keeps_old_cbz(self):
        manager = self._manager(FakePhotoScraper(total=3))
        set_id = self._make_set(manager)
        with mock.patch.object(manager, "_enqueue_merge_locked", lambda set_id: None):
            manager._collect_one(set_id)
        old = self.root / "old.cbz"
        old.write_bytes(b"old-cbz-bytes")
        manager.store.update_set(set_id, state="merging", pdf_path=str(old))
        # 直通打包模式下失败点在 write_cbz_from_files（不再重编码）。
        with mock.patch("app.photos.write_cbz_from_files",
                        side_effect=RuntimeError("打包炸了")):
            with self.assertRaises(RuntimeError):
                manager._merge_one(set_id)
        self.assertTrue(old.is_file())
        self.assertEqual(old.read_bytes(), b"old-cbz-bytes")
        self.assertEqual(manager.store.get_set(set_id)["pdf_path"], str(old))

    def test_merge_success_replaces_old_cbz_only_after_verify(self):
        manager = self._manager(FakePhotoScraper(total=3))
        set_id = self._make_set(manager)
        with mock.patch.object(manager, "_enqueue_merge_locked", lambda set_id: None):
            manager._collect_one(set_id)
        old = self.root / "old.cbz"
        old.write_bytes(b"old-cbz-bytes")
        manager.store.update_set(set_id, state="merging", pdf_path=str(old))
        manager._merge_one(set_id)
        row = manager.store.get_set(set_id)
        self.assertEqual(row["state"], "done")
        self.assertTrue(Path(row["pdf_path"]).is_file())
        # 旧成品只在新成品成功落盘后才删。
        self.assertFalse(old.exists())
        self.assertNotEqual(Path(row["pdf_path"]).read_bytes(), b"old-cbz-bytes")

    def test_same_title_merge_targets_are_reserved_not_collided(self):
        # 两本同名套图并发合并时，第二本必须换到 [id] 文件名，不能写同一个 .cbz。
        manager = self._manager(FakePhotoScraper(total=1))
        row1 = {"id": 1, "title": "同名套图", "category_label": "某分类", "pdf_path": ""}
        row2 = {"id": 2, "title": "同名套图", "category_label": "某分类", "pdf_path": ""}
        t1 = manager._pdf_target(row1, {"title": "同名套图"})
        t2 = manager._pdf_target(row2, {"title": "同名套图"})
        self.assertNotEqual(t1, t2)
        with manager.lock:
            manager._merge_targets.discard(str(t1))
            manager._merge_targets.discard(str(t2))
        # 归还后原文件名可再次使用（失败重试不残留 [id] 后缀）。
        t3 = manager._pdf_target(row1, {"title": "同名套图"})
        self.assertEqual(t3, t1)

    def test_tag_sync_skips_recently_synced_sets(self):
        # 最近已同步、已有标签且已知图片数的套图，同步标签时应直接跳过。
        scraper = FakePhotoScraper(total=3)
        manager = self._manager(scraper)
        set_id = self._make_set(manager)
        manager.store.update_set(set_id, tags=["模特"], total_images=3)
        started, _ = manager.start_sync_tags()
        self.assertTrue(started)
        self.assertTrue(wait_until(
            lambda: manager.status()["tag"]["state"] in ("done", "partial", "error"),
            timeout=10))
        self.assertEqual(scraper.detail_calls, 0)
        self.assertEqual(manager.status()["tag"]["state"], "done")

    # F04
    def test_stop_aborts_running_collect_and_recollect_works(self):
        block = threading.Event()
        scraper = FakePhotoScraper(total=3, block=block)
        manager = self._manager(scraper)
        set_id = self._make_set(manager)
        block.set()
        manager.force_ids.add(999)  # 停止时 force 标记要被清理
        started, _ = manager.start_collect(ids=[set_id])
        self.assertTrue(started)
        self.assertTrue(wait_until(lambda: scraper.download_calls, timeout=10))
        merge_epoch_before = manager._merge_epoch
        manager.stop_collect()
        # 「停止采集」只停采集，不能把合并代次也推进；合并有独立 stop_merge。
        self.assertEqual(manager._merge_epoch, merge_epoch_before)
        self.assertNotIn(999, manager.force_ids)
        # 停止后立刻重新入队：必须能进队（不被 stopping 标志/旧 worker 挡住）。
        started, _ = manager.start_collect(ids=[set_id])
        self.assertTrue(started)
        scraper.release.set()
        self.assertTrue(wait_until(
            lambda: manager.status()["merge"]["state"] == "done", timeout=20))
        row = manager.store.get_set(set_id)
        self.assertEqual(row["state"], "done")
        # 停止前的那次下载没白跑：每张图只下载了一次（断点续采复用）。
        self.assertEqual(len(scraper.download_calls), 3)
        self.assertEqual(len(set(scraper.download_calls)), 3)

    # F05
    def test_auto_collect_only_scans_new_sets(self):
        scraper = FakePhotoScraper(total=1)
        manager = self._manager(scraper)
        old_id = self._make_set(manager, site_id="set/old", title="旧积压")
        scraper.listing_sets = [{
            "source": "xiuren", "site_id": "set/new", "title": "本次新增",
            "url": "https://example.test/new",
            "cover_url": "https://example.test/cover.jpg",
            "published_at": "2026-12-01", "tags": [], "total_images": 1,
        }]
        started, _ = manager.start_scan(categories=["girls"], pages=1,
                                        auto_collect=True)
        self.assertTrue(started)
        self.assertTrue(wait_until(
            lambda: manager.status()["scan"]["state"] == "done", timeout=10))
        self.assertTrue(wait_until(
            lambda: manager.status()["merge"]["state"] == "done", timeout=20))
        self.assertEqual(manager.store.get_set(old_id)["state"], "new")
        new_id = manager.store.get_by_site_id("xiuren", "set/new")["id"]
        self.assertEqual(manager.store.get_set(new_id)["state"], "done")

    def test_auto_collect_does_nothing_when_no_new_sets(self):
        scraper = FakePhotoScraper(total=1)
        manager = self._manager(scraper)
        self._make_set(manager, site_id="set/1", title="测试套图 1")
        scraper.listing_sets = [{
            "source": "xiuren", "site_id": "set/1", "title": "测试套图 1",
            "url": "https://example.test/1",
            "cover_url": "https://example.test/cover.jpg",
            "published_at": "2026-12-01", "tags": [], "total_images": 1,
        }]
        started, _ = manager.start_scan(categories=["girls"], pages=1,
                                        auto_collect=True)
        self.assertTrue(started)
        self.assertTrue(wait_until(
            lambda: manager.status()["scan"]["state"] == "done", timeout=10))
        time.sleep(0.5)
        self.assertEqual(manager.status()["collect"]["state"], "idle")
        self.assertEqual(manager.queue, [])

    # F06
    def test_all_categories_failed_scan_is_error_not_done(self):
        scraper = FakePhotoScraper()
        scraper.listing_fail = True
        manager = self._manager(scraper)
        started, _ = manager.start_scan(categories=["girls"], pages=1)
        self.assertTrue(started)
        self.assertTrue(wait_until(
            lambda: manager.status()["scan"]["state"] in ("done", "error"),
            timeout=10))
        self.assertEqual(manager.status()["scan"]["state"], "error")

    def test_empty_detail_keeps_existing_images(self):
        manager = self._manager(FakePhotoScraper())
        set_id = self._make_set(manager)
        manager.store.replace_images(set_id, [
            {"idx": 1, "url": "https://example.test/1.jpg"},
            {"idx": 2, "url": "https://example.test/2.jpg"},
        ])
        manager.store.update_set(set_id, total_images=2)
        # 空列表直接调 replace_images 也不得清空。
        manager.store.replace_images(set_id, [])
        row = manager.store.get_set(set_id)
        self.assertEqual(len(row["images"]), 2)
        # 详情同步返回空图片列表：不替换记录、不把总图数写成 0。
        with mock.patch.object(manager, "scraper_for") as scraper_for:
            fake = mock.Mock()
            fake.fetch_detail.return_value = {
                "title": "测试套图 1", "cover_url": "", "published_at": "",
                "tags": [], "total_images": 0, "images": [],
            }
            scraper_for.return_value = fake
            manager._sync_details_for_ids([set_id])
        row = manager.store.get_set(set_id)
        self.assertEqual(len(row["images"]), 2)
        self.assertEqual(row["total_images"], 2)

    # F07
    def test_retry_reuses_downloaded_images(self):
        scraper = FakePhotoScraper(total=3)
        manager = self._manager(scraper)
        set_id = self._make_set(manager)
        work = manager.root / ".work" / str(set_id)
        work.mkdir(parents=True, exist_ok=True)
        # 模拟上次失败留下的进度：第 1、2 张已下载并记在库里。
        manager.store.replace_images(set_id, [
            {"idx": i, "url": f"https://example.test/1-{i}.jpg"} for i in (1, 2, 3)])
        for idx in (1, 2):
            path = work / f"{idx:04d}.img"
            path.write_bytes(FakePhotoScraper._jpeg())
            manager.store.set_image_done(set_id, idx, str(path),
                                         path.stat().st_size, "image/jpeg")
        calls = []
        real_download = scraper.download_image

        def counting_download(url, target):
            calls.append(url)
            idx = int(url.rsplit("-", 1)[-1].split(".")[0])
            assert idx == 3, f"已下载的第 {idx} 张不该重下"
            return real_download(url, target)

        scraper.download_image = counting_download
        with mock.patch.object(manager, "_enqueue_merge_locked", lambda set_id: None):
            manager._collect_one(set_id)
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0].endswith("-3.jpg"))


# --------------------------------------------------------------------- 落盘/NFO
class NfoFixTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = Database(self.root / "test.db")
        self.settings = Settings(self.db)
        self.settings.update({"download_root": str(self.root / "lib")}, group="film")
        self.settings.update({"download_root": str(self.root / "lib")}, group="duanju")
        self.settings.reload()
        self.cover = self.root / "cover.jpg"
        Image.new("RGB", (1280, 720), (40, 90, 160)).save(self.cover, "JPEG")

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def _drama(self, site_id, title="同名剧", title_zh="", year=2026,
               module="duanju", status_text="", total_ep=0):
        return {"id": 1, "module": module, "source": "huangguo", "site_id": site_id,
                "title": title, "title_zh": title_zh, "year": year,
                "tags_site": [], "actors": [], "cover_path": str(self.cover),
                "status_text": status_text, "total_ep": total_ep}

    def _episodes(self, count, folder, names=None):
        eps = []
        for i in range(1, count + 1):
            name = (names or {}).get(i, f"同名剧 - S01E{i:02d}.mp4")
            path = folder / "Season 01" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"video-" + bytes([i]))
            eps.append({"ep": i, "state": "done", "file_path": str(path)})
        return eps

    # G01
    def test_same_title_different_source_gets_unique_folder(self):
        drama_a = self._drama("site_a")
        folder_a = nfo.show_folder(self.settings, drama_a)
        folder_a.mkdir(parents=True, exist_ok=True)
        nfo.write_show_nfo(self.settings, drama_a, [])
        self.assertTrue((folder_a / "tvshow.nfo").exists())
        drama_b = self._drama("site_b")
        folder_b = nfo.show_folder(self.settings, drama_b)
        self.assertNotEqual(folder_a, folder_b)
        self.assertIn("[site_b]", folder_b.name)
        self.assertEqual(nfo.show_folder(self.settings, drama_a), folder_a)
        # 文件名也不共用同一路径。
        self.assertNotEqual(nfo.episode_path(self.settings, drama_a, 1),
                            nfo.episode_path(self.settings, drama_b, 1))

    def test_no_conflict_keeps_legacy_path(self):
        drama = self._drama("only_one")
        folder = nfo.show_folder(self.settings, drama)
        self.assertEqual(folder.name, "同名剧 (2026)")
        self.assertNotIn("[", folder.name)

    # G02
    def test_template_traversal_cannot_escape_root(self):
        # 模板含 .. 时设置层（H03/G02）会直接拒绝保存；这里绕过校验直接写库，
        # 模拟历史脏数据，验证 nfo.show_folder 自身的清洗仍能兜底。
        self.db.set_setting("duanju/folder_template", "{module}/../../etc/{title} ({year})")
        self.settings.reload()
        folder = nfo.show_folder(self.settings, self._drama("x1"))
        root = self.settings.root_for("duanju")
        self.assertTrue(folder == root or root in folder.parents)
        self.assertNotIn("..", folder.parts)

    def test_site_id_traversal_is_sanitized(self):
        self.settings.update(
            {"folder_template": "{module}/{site_id}/{title} ({year})"}, group="duanju")
        self.settings.reload()
        drama = self._drama("a/../../b")
        folder = nfo.show_folder(self.settings, drama)
        root = self.settings.root_for("duanju")
        self.assertTrue(folder == root or root in folder.parents)
        self.assertNotIn("..", folder.parts)
        self.assertIn("a_b", folder.parts)

    # G03
    def test_orphan_report_lists_leftover_files(self):
        drama = self._drama("m1", title="旧标题")
        old_folder = nfo.show_folder(self.settings, drama)
        eps = self._episodes(1, old_folder, {1: "旧标题 - S01E01.mp4"})
        orphans = nfo.find_orphans(self.settings, drama, eps)
        # 标题还没变时无孤儿；改名后旧目录即孤儿。
        self.assertEqual(orphans, [])
        drama["title_zh"] = "新标题"
        orphans = nfo.find_orphans(self.settings, drama, eps)
        self.assertEqual(len(orphans), 1)
        self.assertIn("旧标题", orphans[0]["path"])

    # G04
    def test_rename_keeps_old_file_when_target_exists(self):
        drama = self._drama("m1", title="Old Title", title_zh="新标题", year=2021)
        old_drama = {"module": "duanju", "title": "Old Title", "title_zh": "",
                     "year": 2021, "site_id": "m1"}
        old_folder = nfo.show_folder(self.settings, old_drama)
        eps = self._episodes(1, old_folder, {1: "Old Title - S01E01.mp4"})
        old_file = Path(eps[0]["file_path"])
        # 目标位置已被另一个文件占住（不是当前条目这一集）。
        target = nfo.episode_path(self.settings, drama, 1)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"other-drama-video")
        updates = nfo.relayout_title(self.settings, drama, eps)
        # 旧名文件被整体搬到新目录下（保留原内容），目标文件原样不动。
        kept = Path(updates[0]["path"])
        self.assertEqual(kept.read_bytes(), b"video-\x01")
        self.assertEqual(kept.name, "Old Title - S01E01.mp4")
        self.assertEqual(target.read_bytes(), b"other-drama-video")
        self.assertEqual(len(updates), 1)
        self.assertIn("warning", updates[0])

    # G05
    def test_show_status_distinguishes_ended(self):
        self.assertEqual(nfo.show_status({"status_text": "已完结"}, 10), "Ended")
        self.assertEqual(nfo.show_status({"status_text": "更新至第5集"}, 5), "Continuing")
        self.assertEqual(nfo.show_status({"status_text": "", "total_ep": 10}, 10), "Ended")
        self.assertEqual(nfo.show_status({"status_text": "", "total_ep": 20}, 10), "Continuing")
        self.assertEqual(nfo.show_status({"status_text": "全10集"}, 10), "Ended")

    def test_show_nfo_writes_ended_status(self):
        drama = self._drama("s1", status_text="已完结", total_ep=2)
        path = nfo.write_show_nfo(self.settings, drama, [{"ep": 1}, {"ep": 2}])
        self.assertIn("<status>Ended</status>", path.read_text(encoding="utf-8"))

    def test_force_rebuild_respects_fanart_switch(self):
        self.settings.update({"write_fanart": "0"}, group="film")
        self.settings.reload()
        drama = {"module": "ph_creator", "source": "ph", "site_id": "ph_f1",
                 "title": "A Movie", "title_zh": "中文片名", "year": 2025,
                 "tags_site": [], "actors": [], "cover_path": str(self.cover)}
        nfo.write_art(self.settings, drama, force=True)
        folder = nfo.show_folder(self.settings, drama)
        self.assertTrue((folder / "poster.jpg").exists())
        self.assertFalse((folder / "fanart.jpg").exists())
        self.settings.update({"write_fanart": "1"}, group="film")
        self.settings.reload()
        nfo.write_art(self.settings, drama, force=True)
        self.assertTrue((folder / "fanart.jpg").exists())


if __name__ == "__main__":
    unittest.main()
