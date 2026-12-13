"""H/I 分队回归测试：API、设置、播放代理、生命周期与任务中心。"""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi import HTTPException

from app import api
from app.db import Database
from app.downloader import DownloadManager
from app.groupctx import get_group, group_scope, require_group, resolve_group, run_with_group
from app.hlsproxy import HlsProxy
from app.jobs import JobManager
from app.settings import Settings


def make_drama(db, site_id, title, module, episodes=3):
    card = {
        "site_id": site_id, "module": module, "title": title,
        "url": "https://example/v/1", "cover_url": "", "score": 8.0,
        "total_ep": episodes, "views": "", "tags": [], "badges": [],
    }
    drama_id, _, _ = db.upsert_card(card)
    detail = {
        "title": title, "description": "", "cover_url": "", "score": 8.0,
        "total_ep": episodes, "author": "", "status_text": "", "views": "",
        "premiered": "", "duration_text": "", "category_text": "", "tags": [],
        "year": 2026,
        "episodes": [
            {"ep": i + 1, "site_video_id": f"v{i + 1}", "title": f"第{i + 1}集",
             "synopsis": "", "duration": 60, "cover_url": ""}
            for i in range(episodes)
        ],
    }
    db.apply_detail(site_id, detail)
    return drama_id


def make_task(db, drama_id, ep, state):
    task_id = db.upsert_task(drama_id, ep, "hevc", force=True)
    db.update_task(task_id, state=state)
    return task_id


class ApiFixTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = Database(self.root / "test.db")
        self.settings = Settings(self.db)
        self.settings.update({"download_root": str(self.root / "library")})
        (self.root / "library").mkdir(exist_ok=True)
        self.downloads = DownloadManager(self.db, self.settings, {})
        self.patches = [
            mock.patch.object(api, "db", self.db),
            mock.patch.object(api, "settings", self.settings),
            mock.patch.object(api, "downloads", self.downloads),
        ]
        for patcher in self.patches:
            patcher.start()

    def tearDown(self):
        for patcher in reversed(self.patches):
            patcher.stop()
        self.db.conn.close()
        self.tmp.cleanup()

    # ------------------------------------------------------------------ H01
    def test_settings_response_redacts_secrets(self):
        self.settings.update({"cookie": "session=abc", "translate_llm_key": "sk-secret"})
        res = api.get_settings(group="")
        self.assertEqual(res["settings"]["cookie"], "")
        self.assertEqual(res["settings"]["translate_llm_key"], "")
        self.assertTrue(res["settings_configured"]["cookie"])
        self.assertTrue(res["settings_configured"]["translate_llm_key"])
        self.assertNotIn("sk-secret", str(res))
        self.assertNotIn("session=abc", str(res))
        self.assertEqual(res["download_root_source"], "saved")

    def test_settings_save_keeps_masked_secret(self):
        self.settings.update({"cookie": "session=abc"})
        # 前端保存时敏感字段是空串（GET 已脱敏）：空串表示保持原值，不能清掉。
        api.update_settings({"cookie": "", "quality": "hevc"})
        self.assertEqual(self.settings.get("cookie"), "session=abc")
        # 显式 __CLEAR__ 才能清空。
        api.update_settings({"cookie": "__CLEAR__"})
        self.assertEqual(self.settings.get("cookie"), "")

    def test_fs_list_cannot_escape_roots(self):
        outside = self.root / "outside"
        outside.mkdir()
        with self.assertRaises(HTTPException) as ctx:
            api.fs_list(path=str(outside))
        self.assertEqual(ctx.exception.status_code, 403)
        with self.assertRaises(HTTPException) as ctx:
            api.fs_list(path="/etc")
        self.assertEqual(ctx.exception.status_code, 403)
        sub = self.root / "library" / "sub"
        sub.mkdir()
        res = api.fs_list(path=str(sub))
        self.assertEqual(res["current"], str(sub.resolve()))
        self.assertEqual(res["drives"], [])
        self.assertEqual(res["home"], "")

    def test_check_path_never_writes_probe_outside_roots(self):
        outside = self.root / "outside"
        outside.mkdir()
        res = api.check_download_path({"path": str(outside)})
        self.assertTrue(res["ok"])
        self.assertTrue(res["outside_roots"])
        self.assertFalse((outside / ".huangguo_write_test").exists())

    def test_check_path_inside_roots_writes_probe(self):
        res = api.check_download_path({"path": str(self.root / "library")})
        self.assertTrue(res["ok"])
        self.assertFalse((self.root / "library" / ".huangguo_write_test").exists())

    def test_fs_mkdir_cannot_escape_roots(self):
        with self.assertRaises(HTTPException) as ctx:
            api.fs_mkdir({"parent": "/etc", "name": "evil"})
        self.assertEqual(ctx.exception.status_code, 403)

    def test_resolve_bind_host_defaults_to_localhost(self):
        from app.main import resolve_bind_host

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("HUANGGUO_BIND_HOST", None)
            os.environ.pop("ALLOW_LAN", None)
            self.assertEqual(resolve_bind_host(), "127.0.0.1")
        with mock.patch.dict(os.environ, {"HUANGGUO_BIND_HOST": "0.0.0.0"}):
            self.assertEqual(resolve_bind_host(), "0.0.0.0")
        with mock.patch.dict(os.environ, {"ALLOW_LAN": "1"}):
            os.environ.pop("HUANGGUO_BIND_HOST", None)
            self.assertEqual(resolve_bind_host(), "0.0.0.0")

    # ------------------------------------------------------------------ H02
    def test_effective_does_not_borrow_other_group(self):
        from app.groupctx import reset_group, set_group

        self.settings.update({"sub_llm_key": "sk-film"}, group="film")
        self.settings.update({"sub_llm_key": ""}, group="duanju")
        token = set_group("duanju")
        try:
            # 当前分区清空了就是空，不能用 film 分区的值“复活”。
            self.assertEqual(self.settings.get_effective("sub_llm_key"), "")
        finally:
            reset_group(token)
        # 没有分区上下文时也不去别的分区借值。
        self.assertEqual(self.settings.get_effective("sub_llm_key"), "")
        token = set_group("film")
        try:
            self.assertEqual(self.settings.get_effective("sub_llm_key"), "sk-film")
        finally:
            reset_group(token)

    # ------------------------------------------------------------------ H03
    def test_unknown_key_is_rejected_not_silently_dropped(self):
        with self.assertRaises(ValueError):
            self.settings.update({"no_such_key": "1"})
        with self.assertRaises(HTTPException) as ctx:
            api.update_settings({"no_such_key": "1"})
        self.assertEqual(ctx.exception.status_code, 400)

    def test_invalid_values_are_rejected(self):
        for values in (
            {"concurrency": "100"},
            {"concurrency": "abc"},
            {"concurrency": "0"},
            {"quality": "4k"},
            {"download_root": "relative/path"},
            {"folder_template": "../escape"},
            {"folder_template": "/abs"},
            {"folder_template": "C:/Windows/Temp/{title}"},
            {"folder_template": "\\\\server\\share\\{title}"},
            {"proxy": "not-a-url"},
            {"photo_cbz_quality": "101"},
            {"sub_trans_engine": "bogus"},
        ):
            with self.assertRaises(ValueError, msg=str(values)):
                self.settings.update(values)

    def test_settings_save_is_atomic(self):
        self.settings.update({"concurrency": "2", "quality": "hevc"})
        with self.assertRaises(ValueError):
            self.settings.update({"concurrency": "3", "quality": "bogus"})
        # 内存与库里都还是旧值，没有“一半内存一半库”。
        self.assertEqual(self.settings.get("concurrency"), "2")
        self.assertEqual(self.db.get_settings().get("concurrency"), "2")
        self.assertEqual(self.settings.get("quality"), "hevc")

    def test_removed_pdf_settings_are_ignored_on_save(self):
        # 老浏览器缓存可能还带已删除的 PDF 设置键，不能让整次保存 400。
        api.update_settings({
            "photo_cbz_raw": "0", "photo_pdf_quality": "70", "photo_pdf_dpi": "150",
            "quality": "hevc",
        }, group="photo")
        self.assertEqual(self.settings.get("quality", group="photo"), "hevc")

    def test_caller_default_beats_builtin_default(self):
        fresh = Settings(self.db)
        self.assertEqual(fresh.get("quality", "h264"), "h264")
        self.assertEqual(fresh.get("quality"), "hevc")

    def test_save_concurrency_on_group_page_writes_global_pool(self):
        # 回归：在分区页保存下载并发，必须同时落到全局值，否则重启后又退回默认。
        api.update_settings({"concurrency": "10"}, group="duanju")
        self.assertEqual(self.settings.get("concurrency"), "10")
        self.assertEqual(self.settings.get("concurrency", group="duanju"), "10")
        self.assertEqual(self.settings.get_scoped_int("concurrency", 1, group=""), 10)
        self.assertEqual(self.downloads.configured_workers, 10)

    def test_saved_download_root_survives_reload(self):
        self.settings.update({"download_root": str(self.root / "library")})
        self.settings.reload()
        self.assertEqual(self.settings.get("download_root"), str(self.root / "library"))
        self.assertEqual(self.settings.download_root_source, "saved")

    # ------------------------------------------------------------------ H04
    def _setup_clear_tasks(self):
        duanju = make_drama(self.db, "d1", "短剧甲", "duanju", episodes=3)
        film = make_drama(self.db, "f1", "影片乙", "ph_creator", episodes=2)
        downloading = make_task(self.db, duanju, 1, "downloading")
        queued = make_task(self.db, duanju, 2, "queued")
        done_duanju = make_task(self.db, duanju, 3, "done")
        done_film = make_task(self.db, film, 1, "done")
        return duanju, film, downloading, queued, done_duanju, done_film

    def test_clear_by_ids_never_deletes_active_tasks(self):
        _, _, downloading, queued, _, _ = self._setup_clear_tasks()
        with self.assertRaises(HTTPException):
            api.clear_tasks({"ids": [downloading], "states": ["done"]})
        with self.assertRaises(HTTPException):
            api.clear_tasks({"ids": [queued], "states": ["done", "canceled"]})
        self.assertIsNotNone(self.db.get_task(downloading))
        self.assertIsNotNone(self.db.get_task(queued))

    def test_clear_by_ids_without_valid_states_is_rejected(self):
        _, _, downloading, _, done_duanju, _ = self._setup_clear_tasks()
        with self.assertRaises(HTTPException):
            api.clear_tasks({"ids": [downloading], "states": []})
        with self.assertRaises(HTTPException):
            api.clear_tasks({"ids": [done_duanju], "states": ["bogus"]})
        with self.assertRaises(HTTPException):
            api.clear_tasks({"ids": [done_duanju], "states": ["downloading"]})
        self.assertIsNotNone(self.db.get_task(downloading))
        self.assertIsNotNone(self.db.get_task(done_duanju))

    def test_clear_by_ids_respects_group(self):
        _, _, _, _, done_duanju, done_film = self._setup_clear_tasks()
        res = api.clear_tasks({"ids": [done_film], "states": ["done"], "group": "duanju"})
        self.assertEqual(res["cleared"], 0)
        self.assertIsNotNone(self.db.get_task(done_film))
        res = api.clear_tasks({"ids": [done_duanju], "states": ["done"], "group": "duanju"})
        self.assertEqual(res["cleared"], 1)
        self.assertIsNone(self.db.get_task(done_duanju))

    # ------------------------------------------------------------------ I03
    def test_hidden_drama_tasks_are_visible_and_cancellable(self):
        drama_id = make_drama(self.db, "dup1", "重复剧", "duanju", episodes=2)
        self.db.execute("UPDATE dramas SET is_duplicate=1 WHERE id=?", (drama_id,))
        task_id = make_task(self.db, drama_id, 1, "downloading")
        # I03：重复条目的任务默认可见（db.list_tasks 默认 include_hidden=True）；
        # 旧的可见视图口径（include_hidden=False）下它才消失。
        self.assertEqual(self.db.list_tasks(include_hidden=False), [])
        self.assertEqual(len(self.db.list_tasks()), 1)
        res = api.tasks(state="all", group="")
        self.assertIn(task_id, [t["id"] for t in res["tasks"]])
        self.assertEqual(res["counts"].get("downloading"), 1)
        # 取消走的路径不依赖可见性，任务取消得了。
        self.assertTrue(self.downloads.cancel(task_id))
        self.assertEqual(self.db.get_task(task_id)["state"], "canceled")

    def test_excluded_drama_tasks_are_visible(self):
        drama_id = make_drama(self.db, "ex1", "排除剧", "duanju", episodes=2)
        self.db.execute("UPDATE dramas SET excluded=1 WHERE id=?", (drama_id,))
        task_id = make_task(self.db, drama_id, 1, "queued")
        res = api.tasks(state="queued", group="duanju")
        self.assertIn(task_id, [t["id"] for t in res["tasks"]])

    def test_task_center_includes_hidden_tasks(self):
        drama_id = make_drama(self.db, "dup2", "重复剧二", "duanju", episodes=2)
        self.db.execute("UPDATE dramas SET is_duplicate=1 WHERE id=?", (drama_id,))
        task_id = make_task(self.db, drama_id, 1, "downloading")

        photos_stub = mock.Mock()
        photos_stub.status.return_value = {
            "collect": {"state": "idle"}, "merge": {"state": "idle"},
            "queue": 0, "merge_queue": 0,
        }
        photos_stub.photo_stats.return_value = {"total": 0, "pending": 0, "failed": 0, "merging": 0}
        subtitles_stub = mock.Mock()
        subtitles_stub.status.return_value = {"counts": {"failed": 0, "running": 0, "queued": 0}}
        scan_stub = mock.Mock()
        scan_stub.status.return_value = {"state": "idle"}
        images_stub = mock.Mock()
        images_stub.status.return_value = {"state": "idle"}
        jobs_stub = mock.Mock()
        jobs_stub.list.return_value = []
        with mock.patch.object(api, "photos", photos_stub), \
             mock.patch.object(api, "subtitles", subtitles_stub), \
             mock.patch.object(api, "scan", scan_stub), \
             mock.patch.object(api, "images", images_stub), \
             mock.patch.object(api, "jobs", jobs_stub):
            res = api.task_center(group="")
        self.assertIn(task_id, [t["id"] for t in res["downloads"]])
        self.assertEqual(res["summary"]["download_active"], 1)

    # ------------------------------------------------------------------ I05
    def test_overview_refreshes_after_invalidation(self):
        make_drama(self.db, "o1", "概览剧一", "duanju", episodes=1)
        first = api.overview()
        self.assertEqual(first["by_group"].get("duanju"), 1)
        make_drama(self.db, "o2", "概览剧二", "duanju", episodes=1)
        # 写入路径失效缓存后，首页数字立即更新，不等后台刷新。
        self.db.invalidate_stats()
        second = api.overview()
        self.assertEqual(second["by_group"].get("duanju"), 2)

    def test_overview_does_not_return_day_old_snapshot(self):
        from app import db as db_mod

        make_drama(self.db, "o3", "概览剧三", "duanju", episodes=1)
        api.overview()
        cached_at = self.db._stats_cache["__overview__"][0]
        make_drama(self.db, "o4", "概览剧四", "duanju", episodes=1)
        # 把单调时钟拨快 61 秒：超过 60 秒的快照必须就地重算，不能再返回旧值。
        with mock.patch.object(db_mod.time, "monotonic", return_value=cached_at + 61):
            res = api.overview()
        self.assertEqual(res["by_group"].get("duanju"), 2)


class ConcurrencyFixTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = Database(self.root / "test.db")
        self.settings = Settings(self.db)
        self.settings.update({"download_root": str(self.root / "library")})
        self.downloads = DownloadManager(self.db, self.settings, {})

    def tearDown(self):
        try:
            self.downloads.shutdown()
        except Exception:
            pass
        self.db.conn.close()
        self.tmp.cleanup()

    def test_scoped_concurrency_beats_cross_group_max(self):
        # H06：film 设 10、duanju 设 1 时，duanju 取 1，而不是所有分区的最大值 10。
        self.settings.update({"concurrency": "10"}, group="film")
        self.settings.update({"concurrency": "1"}, group="duanju")
        self.assertEqual(self.settings.get_scoped_int("concurrency", 2, group="duanju"), 1)
        self.assertEqual(self.settings.get_scoped_int("concurrency", 2, group="film"), 10)
        self.settings.update({"site_concurrency": "5"}, group="film")
        self.settings.update({"site_concurrency": "1"}, group="duanju")
        self.assertEqual(self.settings.get_scoped_int("site_concurrency", 0, group="duanju"), 1)

    def test_concurrency_change_applies_without_restart(self):
        from app import runtime

        self.settings.update({"concurrency": "2"})
        self.downloads.start(count=2)
        self.assertEqual(self.downloads.worker_count, 2)
        # 调大：立即补 worker。
        self.settings.update({"concurrency": "4"}, group="duanju")
        res = runtime.apply_download_concurrency(self.downloads, group="duanju")
        self.assertTrue(res["applied"])
        self.assertEqual(self.downloads.worker_count, 4)
        # 调小：空闲时重启 worker 池，立即生效。
        self.settings.update({"concurrency": "1"}, group="duanju")
        res = runtime.apply_download_concurrency(self.downloads, group="duanju")
        self.assertTrue(res["applied"])
        self.assertEqual(self.downloads.worker_count, 1)


class HlsProxyFixTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = Database(self.root / "test.db")
        self.settings = Settings(self.db)
        self.drama_id = make_drama(self.db, "hg1", "播放剧", "duanju", episodes=2)
        self.master = (
            "#EXTM3U\n"
            '#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=640x360\n'
            "low/prog.m3u8\n"
            '#EXT-X-STREAM-INF:BANDWIDTH=2000000,RESOLUTION=1280x720\n'
            "high/prog.m3u8\n"
        )
        self.variant = (
            "#EXTM3U\n"
            '#EXT-X-KEY:METHOD=AES-128,URI="key.bin"\n'
            "#EXTINF:6.0,\nseg1.ts\n"
            "#EXTINF:6.0,\nseg2.ts\n"
        )

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def _proxy(self, payload):
        class FakeHttp:
            def __init__(self, text):
                self.text = text

            def get_text(self, url, headers=None):
                return self.text

        class FakeScraper:
            site_base = "https://huangguoai.com"
            cdn_hosts = ()

            def __init__(self, payload, text):
                self.payload = payload
                self.http = FakeHttp(text)

            def get_playback(self, site_id, ep):
                return self.payload

            def cdn_headers(self, payload):
                return {"Referer": "https://huangguoai.com/"}

        scraper = FakeScraper(payload, self.master)
        return HlsProxy(self.db, self.settings, {"huangguo": scraper})

    def test_nested_playlist_uris_are_rewritten(self):
        payload = {"streams": {"main": "https://a.qnlycc.cn/v/master.m3u8"}}
        proxy = self._proxy(payload)
        text = proxy.manifest(self.drama_id, 1)
        self.assertIn("/api/stream?u=https%3A%2F%2Fa.qnlycc.cn%2Fv%2Flow%2Fprog.m3u8", text)
        self.assertIn("/api/stream?u=https%3A%2F%2Fa.qnlycc.cn%2Fv%2Fhigh%2Fprog.m3u8", text)

    def test_variant_playlist_rewritten_on_stream(self):
        payload = {"streams": {"main": "https://a.qnlycc.cn/v/master.m3u8"}}
        proxy = self._proxy(payload)
        url = "https://a.qnlycc.cn/v/low/prog.m3u8"
        token = proxy.sign(url)

        class Resp:
            status_code = 200
            headers = {"Content-Type": "application/vnd.apple.mpegurl"}

            def __init__(self, body):
                self.content = body.encode()

            def close(self):
                pass

        with mock.patch("app.hlsproxy.requests.Session.get",
                        return_value=Resp(self.variant)) as fake_get:
            resp = proxy.stream(url, token)
        # 相对分片与密钥地址都改写成站内代理地址。
        self.assertIn("/api/stream?u=https%3A%2F%2Fa.qnlycc.cn%2Fv%2Flow%2Fseg1.ts",
                      resp.body.decode())
        self.assertIn('URI="/api/stream?u=https%3A%2F%2Fa.qnlycc.cn%2Fv%2Flow%2Fkey.bin',
                      resp.body.decode())
        self.assertEqual(fake_get.call_args.kwargs.get("allow_redirects"), False)

    def test_custom_quality_and_mp4_direct_link(self):
        payload = {"streams": {"main": "https://a.qnlycc.cn/v/master.m3u8",
                               "mp4": "https://a.qnlycc.cn/v/v.mp4"}}
        proxy = self._proxy(payload)

        class QualityScraper:
            site_base = "https://huangguoai.com"
            cdn_hosts = ()

            def get_playback(self, site_id, ep):
                return payload

            def cdn_headers(self, payload):
                return {}

            def stream_url(self, payload, quality):
                if quality == "720p":
                    return payload["streams"]["mp4"]
                return payload["streams"]["main"]

        proxy.scrapers = {"huangguo": QualityScraper()}
        proxy.scraper = proxy.scrapers["huangguo"]
        result = proxy.playback(self.drama_id, 1, quality="720p")
        self.assertEqual(result["kind"], "mp4")
        self.assertTrue(result["url"].startswith("/api/stream?u="))
        resp = proxy.manifest_response(self.drama_id, 1, quality="720p")
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/api/stream?u=", resp.headers["location"])

    def test_range_returns_content_range(self):
        proxy = HlsProxy(None, None, None)
        url = "https://a.qnlycc.cn/seg.ts"
        token = proxy.sign(url)

        class Resp206:
            status_code = 206
            headers = {"Content-Type": "video/mp2t", "Content-Range": "bytes 0-99/1000",
                       "Content-Length": "100"}

            def iter_content(self, chunk_size=65536):
                yield b"x" * 100

            def close(self):
                pass

        with mock.patch("app.hlsproxy.requests.Session.get", return_value=Resp206()):
            resp = proxy.stream(url, token, "bytes=0-99")
        self.assertEqual(resp.status_code, 206)
        self.assertEqual(resp.headers["Content-Range"], "bytes 0-99/1000")
        self.assertEqual(resp.headers["Content-Length"], "100")

    def test_range_sliced_when_upstream_ignores_range(self):
        proxy = HlsProxy(None, None, None)
        url = "https://a.qnlycc.cn/seg.ts"
        token = proxy.sign(url)

        class Resp200:
            status_code = 200
            headers = {"Content-Type": "video/mp2t", "Content-Length": "10"}
            content = b"0123456789"

            def iter_content(self, chunk_size=65536):
                yield self.content

            def close(self):
                pass

        with mock.patch("app.hlsproxy.requests.Session.get", return_value=Resp200()):
            resp = proxy.stream(url, token, "bytes=2-5")
        self.assertEqual(resp.status_code, 206)
        self.assertEqual(resp.headers["Content-Range"], "bytes 2-5/10")
        self.assertEqual(resp.body, b"2345")

    def test_redirect_to_non_whitelisted_host_is_blocked(self):
        proxy = HlsProxy(None, None, None)
        url = "https://a.qnlycc.cn/seg.ts"
        token = proxy.sign(url)

        class Resp302:
            status_code = 302
            headers = {"Location": "https://evil.example/x.ts"}

            def close(self):
                pass

        with mock.patch("app.hlsproxy.requests.Session.get", return_value=Resp302()):
            resp = proxy.stream(url, token)
        self.assertEqual(resp.status_code, 403)

    def test_redirect_to_whitelisted_host_is_followed(self):
        proxy = HlsProxy(None, None, None)
        url = "https://a.qnlycc.cn/seg.ts"
        token = proxy.sign(url)

        class Resp302:
            status_code = 302
            headers = {"Location": "https://b.qnlycc.cn/seg2.ts"}

            def close(self):
                pass

        class Resp200:
            status_code = 200
            headers = {"Content-Type": "video/mp2t", "Content-Length": "4"}
            content = b"data"

            def iter_content(self, chunk_size=65536):
                yield self.content

            def close(self):
                pass

        calls = []

        def fake_get(url, headers=None, stream=True, timeout=60, **kwargs):
            calls.append(url)
            return Resp302() if "seg.ts" in url and "seg2" not in url else Resp200()

        with mock.patch("app.hlsproxy.requests.Session.get", side_effect=fake_get):
            resp = proxy.stream(url, token)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(calls[-1], "https://b.qnlycc.cn/seg2.ts")


class JobsPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = Database(self.root / "test.db")
        self.settings = Settings(self.db)
        self.jobs = JobManager(self.db, self.settings, {})

    def tearDown(self):
        try:
            self.jobs.shutdown()
        except Exception:
            pass
        self.db.conn.close()
        self.tmp.cleanup()

    def test_jobs_survive_restart_and_running_are_never_pruned(self):
        running = self.jobs._new("recollect", "运行中", 1)
        self.jobs._update(running["id"], state="running", started_at="2026-01-01 00:00:00")
        for i in range(105):
            job = self.jobs._new("recollect", f"旧任务 {i}", 1)
            self.jobs._update(job["id"], state="done", finished_at="2026-01-01 00:00:00")
        # 运行中的任务还在，列表里找得到；总数被控制在 100 以内。
        self.assertIsNotNone(self.jobs.get(running["id"]))
        self.assertEqual(self.jobs.get(running["id"])["state"], "running")
        self.assertLessEqual(len(self.jobs.list(limit=100)), 100)
        # 换一个 JobManager（模拟重启）：记录还在，只是被标记为中断，而不是消失。
        restarted = JobManager(self.db, self.settings, {})
        try:
            survived = restarted.get(running["id"])
            self.assertIsNotNone(survived)
            self.assertEqual(survived["state"], "error")
        finally:
            restarted.shutdown()


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = Database(self.root / "test.db")
        self.settings = Settings(self.db)

    def tearDown(self):
        # 用 Database.close()（持锁关库）而不是直接 conn.close()，避免
        # 关库时仍有线程在 sqlite3 查询里（见 SubtitleManager.stop 注释）。
        self.db.close()
        self.tmp.cleanup()

    def test_subtitle_manager_does_not_autostart(self):
        from app.subtitles import SubtitleManager

        manager = SubtitleManager(self.db, self.settings, autostart=False)
        try:
            self.assertEqual(manager.threads, [])
            manager.start()
            self.assertTrue(any(t.is_alive() for t in manager.threads))
        finally:
            manager.stop()

    def test_runtime_does_not_start_background_work_on_import(self):
        from app import runtime

        self.assertEqual(runtime.subtitles.threads, [])
        self.assertTrue(getattr(runtime.photos, "_restore_deferred", False))

    def test_shutdown_stops_subtitle_threads(self):
        from app import runtime

        runtime.start_background_services()
        try:
            self.assertTrue(any(t.is_alive() for t in runtime.subtitles.threads))
        finally:
            runtime.shutdown_background_services(timeout=5)
        self.assertTrue(runtime.subtitles.stop_event.is_set())
        self.assertFalse(any(t.is_alive() for t in runtime.subtitles.threads))


class GroupContextTests(unittest.TestCase):
    def test_explicit_group_wins_and_missing_group_raises(self):
        from app.groupctx import reset_group, set_group

        self.assertEqual(resolve_group("film"), "film")
        token = set_group("duanju")
        try:
            self.assertEqual(resolve_group(), "duanju")
            self.assertEqual(resolve_group("film"), "film")
        finally:
            reset_group(token)
        self.assertEqual(resolve_group(), "")
        with self.assertRaises(ValueError):
            resolve_group(strict=True)
        with self.assertRaises(ValueError):
            require_group()

    def test_group_scope_restores_on_exit(self):
        from app.groupctx import reset_group, set_group

        token = set_group("duanju")
        try:
            with group_scope("film"):
                self.assertEqual(get_group(), "film")
            self.assertEqual(get_group(), "duanju")
            try:
                with group_scope("photo"):
                    raise RuntimeError("boom")
            except RuntimeError:
                pass
            self.assertEqual(get_group(), "duanju")
        finally:
            reset_group(token)

    def test_run_with_group_carries_group_into_new_thread(self):
        import threading

        seen = []
        thread = threading.Thread(
            target=run_with_group("film", lambda: seen.append(get_group())),
            daemon=True,
        )
        thread.start()
        thread.join(timeout=5)
        self.assertEqual(seen, ["film"])
        # 不包一层时新线程拿不到调用方的分区。
        seen_plain = []
        thread = threading.Thread(target=lambda: seen_plain.append(get_group()), daemon=True)
        thread.start()
        thread.join(timeout=5)
        self.assertEqual(seen_plain, [""])


if __name__ == "__main__":
    unittest.main()
