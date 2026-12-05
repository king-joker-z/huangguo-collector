"""柚子短剧（youzidj.com）适配器：列表、详情、多季合并、播放、分片下载。"""
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

from app.db import Database
from app.settings import Settings
from app.adapters import youzi as yz
from app.scraper import ScrapeError


LIST_HTML = """
<html><body><main>
<article class="drama-card">
  <a class="home-drama-card-link" href="https://youzidj.com/dramas/sweet-moans/">
    <div class="drama-card-cover"><div class="drama-poster">
      <img class="drama-poster-image" src="/catalogue-art/abc-960.webp" alt="好呻吟海报">
      <span class="home-card-badge" data-badge="updated">更新</span>
      <div class="home-card-bottom"><span class="home-card-episodes">
        <span class="home-card-episodes-long">更新至10集</span></span></div>
    </div></div>
    <div class="drama-card-copy"><p class="drama-card-title" title="好呻吟">好呻吟</p></div>
  </a>
  <div class="drama-card-tags">
    <a class="drama-card-tag" href="/tags/ming-xing/"><span>明星</span></a>
    <a class="drama-card-tag" href="/tags/hou-ru/"><span>后入</span></a>
  </div>
</article>
<article class="drama-card">
  <a class="home-drama-card-link" href="https://youzidj.com/ai-face-swap/hb878d23/">
    <img class="drama-poster-image" src="/catalogue-art/def-960.webp" alt="换脸作品海报">
    <p class="drama-card-title" title="换脸作品">换脸作品</p>
  </a>
</article>
<nav><ul>
  <li><a href="https://youzidj.com/dramas/page/2/">2</a></li>
  <li><a href="https://youzidj.com/dramas/page/49/">49</a></li>
</ul></nav>
</main></body></html>
"""


DETAIL_ONE_SEASON = """
<html><body><main><article><header>
<div class="series-intro">
  <div class="series-poster"><img src="/catalogue-art/abc-960.webp"></div>
  <div class="drama-detail-copy">
    <div class="series-heading"><h1 class="series-title">好呻吟</h1>
      <p class="series-status"><span>连载中</span><span>10集可看</span>
      <time datetime="2026-12-03T12:44:37.940Z">最近上新</time></p></div>
    <section class="series-synopsis"><p id="drama-synopsis-text">
      <strong>剧情简介</strong> 中国好呻吟！魔改那英。</p></section>
    <div class="series-context">
      <a href="https://youzidj.com/tags/ming-xing/"><span>明星</span></a>
      <a href="https://youzidj.com/tags/hou-ru/"><span>后入</span></a>
    </div>
  </div>
  <section class="series-episodes">
    <a class="series-episode-link" data-episode-number="1" data-analytics-video="vid-1"
       href="https://youzidj.com/dramas/sweet-moans/season-1/episode-1/">
      <span class="series-episode-name">第一集名字</span></a>
    <a class="series-episode-link" data-episode-number="2" data-analytics-video="vid-2"
       href="https://youzidj.com/dramas/sweet-moans/season-1/episode-2/">
      <span class="series-episode-name">第二集名字</span></a>
  </section>
  <aside class="drama-season-facts">作品资料
    <span>发布年份</span><span>2026</span>
    <span>制作形式</span><span>AI真人</span>
    <span>平均时长</span><span>约3分钟</span>
  </aside>
</div>
</header></article></main></body></html>
"""


SEASON_ONE = """
<html><body><main><article><header><div class="series-intro">
  <div class="drama-detail-copy"><h1>花田里犯的错</h1></div>
  <section class="series-episodes">
    <a class="series-episode-link" data-episode-number="1" data-analytics-video="s1v1"
       href="/dramas/flower/season-1/episode-1/"><span class="series-episode-name">s1e1</span></a>
    <a class="series-episode-link" data-episode-number="2" data-analytics-video="s1v2"
       href="/dramas/flower/season-1/episode-2/"><span class="series-episode-name">s1e2</span></a>
  </section>
  <aside class="drama-season-facts">本季资料
    <span>平均时长</span><span>约2分钟</span></aside>
</div></header></article></main></body></html>
"""


SEASON_ROOT = """
<html><body><main><article><header><div class="series-intro">
  <div class="drama-detail-copy"><h1>花田里犯的错</h1></div>
  <a href="/dramas/flower/season-1/">第1季</a>
  <a href="/dramas/flower/season-2/">第2季</a>
  <a href="/zh-hant/dramas/flower/season-2/">繁體</a>
</div></header></article></main></body></html>
"""


SEASON_TWO = """
<html><body><main><article><header><div class="series-intro">
  <div class="drama-detail-copy"><h1>花田里犯的错 · 第2季</h1></div>
  <section class="series-episodes">
    <a class="series-episode-link" data-episode-number="1" data-analytics-video="s2v1"
       href="/dramas/flower/season-2/episode-1/"><span class="series-episode-name">s2e1</span></a>
  </section>
</div></header></article></main></body></html>
"""


SINGLE_VIDEO = """
<html><head>
<meta property="og:image" content="/catalogue-art/single.webp">
<meta name="description" content="剧情介绍：单集简介">
<script type="application/ld+json">{"@type":"VideoObject","description":"单集简介","uploadDate":"2026-11-28T15:48:50.016Z","duration":"PT198S","contentUrl":"https://youzidj.com/media/222ededa-e10c-4f84-91d2-0ece88c6cead/asset/master.m3u8"}</script>
</head><body><main><article><header><h1>换脸作品</h1></header>
<div id="player" data-video="222ededa-e10c-4f84-91d2-0ece88c6cead">
  <video id="video"></video></div>
<a href="/tags/wang-hong/"><span>网红</span></a>
</article></main></body></html>
"""


class YouziBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = Database(self.root / "t.db")
        self.settings = Settings(self.db)
        self.scraper = yz.YouziScraper(self.db, self.settings)

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()


class ListingTests(YouziBase):
    def test_parse_listing_drama_and_single(self):
        items = self.scraper.parse_listing(LIST_HTML, "yz_drama")
        self.assertEqual(len(items), 1)  # 第二个是换脸，不属于 yz_drama
        item = items[0]
        self.assertEqual(item["site_id"], "yz_drama_sweet-moans")
        self.assertEqual(item["source"], "youzi")
        self.assertEqual(item["module"], "yz_drama")
        self.assertEqual(item["title"], "好呻吟")
        self.assertEqual(item["total_ep"], 10)
        self.assertEqual(item["tags"], ["明星", "后入"])
        self.assertEqual(item["cover_url"], "https://youzidj.com/catalogue-art/abc-960.webp")
        self.assertEqual(item["badges"], ["更新"])

    def test_parse_listing_swap(self):
        items = self.scraper.parse_listing(LIST_HTML, "yz_swap")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["site_id"], "yz_swap_hb878d23")
        self.assertEqual(items[0]["total_ep"], 1)

    def test_parse_pages(self):
        self.assertEqual(yz.YouziScraper.parse_pages(LIST_HTML), 49)


class DetailTests(YouziBase):
    def test_single_season_detail(self):
        with mock.patch.object(self.scraper.http, "get_text", return_value=DETAIL_ONE_SEASON):
            detail = self.scraper.fetch_detail("yz_drama_sweet-moans")
        self.assertEqual(detail["title"], "好呻吟")
        self.assertEqual(detail["total_ep"], 2)
        self.assertEqual(detail["tags"], ["明星", "后入"])
        self.assertEqual(detail["duration_text"], "约3分钟")
        self.assertEqual(detail["episodes"][0]["duration"], 180)
        self.assertEqual(detail["episodes"][0]["site_video_id"], "vid-1")
        self.assertEqual(detail["year"], 2026)
        self.assertIn("魔改", detail["description"])
        self.assertNotIn("剧情简介", detail["description"])

    def test_multi_season_episodes_are_flattened(self):
        pages = {
            "https://youzidj.com/dramas/flower/": SEASON_ROOT,
            "https://youzidj.com/dramas/flower/season-1/": SEASON_ONE,
            "https://youzidj.com/dramas/flower/season-2/": SEASON_TWO,
        }

        def fake_text(url, **kwargs):
            return pages[url]

        with mock.patch.object(self.scraper.http, "get_text", side_effect=fake_text):
            detail = self.scraper.fetch_detail("yz_drama_flower")
        self.assertEqual(detail["total_ep"], 3)
        self.assertEqual([e["ep"] for e in detail["episodes"]], [1, 2, 3])
        self.assertEqual([e["site_video_id"] for e in detail["episodes"]], ["s1v1", "s1v2", "s2v1"])
        self.assertTrue(detail["episodes"][0]["title"].startswith("第1季"))
        self.assertTrue(detail["episodes"][2]["title"].startswith("第2季"))

    def test_single_video_detail(self):
        with mock.patch.object(self.scraper.http, "get_text", return_value=SINGLE_VIDEO):
            detail = self.scraper.fetch_detail("yz_swap_hb878d23")
        self.assertEqual(detail["total_ep"], 1)
        self.assertEqual(detail["episodes"][0]["site_video_id"], "222ededa-e10c-4f84-91d2-0ece88c6cead")
        self.assertEqual(detail["episodes"][0]["duration"], 198)
        self.assertEqual(detail["cover_url"], "https://youzidj.com/catalogue-art/single.webp")
        self.assertEqual(detail["year"], 2026)


class PlaybackTests(YouziBase):
    def _seed(self, site_id, video_id, total=1):
        self.db.upsert_card({
            "site_id": site_id, "source": "youzi", "module": "yz_drama", "title": "测试剧",
            "url": "", "cover_url": "", "score": None, "total_ep": total, "tags": [],
            "views": "", "badges": [],
        })
        self.db.apply_detail(site_id, {
            "site_id": site_id, "title": "测试剧", "description": "", "cover_url": "",
            "score": None, "total_ep": total, "author": "", "status_text": "", "views": "",
            "premiered": "", "duration_text": "", "category_text": "", "tags": [], "year": 2026,
            "episodes": [{"ep": i + 1, "site_video_id": f"{video_id}-{i + 1}", "title": f"第{i + 1}集",
                          "synopsis": "", "duration": 120, "cover_url": ""} for i in range(total)],
        })

    def test_get_playback_returns_absolute_url(self):
        self._seed("yz_drama_test", "vid", total=2)
        response = mock.Mock(status_code=200)
        response.json.return_value = {"url": "/media/vid/asset/master.m3u8"}
        with mock.patch.object(self.scraper.http, "request", return_value=response) as patched, \
             mock.patch.object(self.scraper, "_episode_cover", return_value=""):
            payload = self.scraper.get_playback("yz_drama_test", 2)
        self.assertEqual(
            payload["streams"]["main"],
            "https://youzidj.com/media/vid/asset/master.m3u8",
        )
        called_url = patched.call_args[0][1]
        self.assertIn("/api/playback/vid-2", called_url)

    def test_get_playback_missing_video_id_refetches_detail(self):
        self._seed("yz_drama_test", "vid")
        self.db.execute("UPDATE episodes SET site_video_id='' WHERE ep=1")
        response = mock.Mock(status_code=200)
        response.json.return_value = {"url": "/media/new/asset/master.m3u8"}
        detail = {
            "site_id": "yz_drama_test", "title": "测试剧", "episodes": [],
        }
        with mock.patch.object(self.scraper, "fetch_detail", return_value=detail), \
             mock.patch.object(self.db, "apply_detail"), \
             mock.patch.object(self.scraper.http, "request", return_value=response):
            self.db.execute("UPDATE episodes SET site_video_id='vid-1' WHERE ep=1")
            payload = self.scraper.get_playback("yz_drama_test", 1)
        self.assertIn("master.m3u8", payload["streams"]["main"])


VALID_INIT = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + b"moov" + b"\x00" * 32
VALID_SEG = b"\x00\x00\x00\x10stypmsdh" + b"moof" + b"\x00" * 64


class DownloadStreamTests(YouziBase):
    def _payload(self):
        return {"streams": {"main": "https://youzidj.com/media/v/asset/master.m3u8"}}

    def test_download_writes_playlist_and_merges_inputs(self):
        segs = [{"url": f"https://youzidj.com/media/v/asset/1280/seg{i}.m4s", "duration": 2.0}
                for i in range(3)]
        info = {"segments": segs, "map": "https://youzidj.com/media/v/asset/1280/init.mp4",
                "encrypted": False}

        def fake_fetch(url, target):
            target.write_bytes(VALID_INIT if "init" in url else VALID_SEG)
            return True

        workdir = self.root / "segs"
        with mock.patch.object(self.scraper, "_load_segments", return_value=info), \
             mock.patch.object(self.scraper, "_fetch_segment", side_effect=fake_fetch):
            result = self.scraper.download_stream(
                self._payload(), "yz_drama_test", 1, "hevc", workdir
            )
        text = Path(result["playlist"]).read_text(encoding="utf-8")
        self.assertIn('#EXT-X-MAP:URI="init.mp4"', text)
        self.assertIn("seg_00002.m4s", text)
        self.assertIn("#EXT-X-VERSION:7", text)
        self.assertEqual(result["segments"], 3)
        self.assertAlmostEqual(result["duration"], 6.0)

    def test_quality_switch_clears_stale_cache(self):
        workdir = self.root / "segs"
        workdir.mkdir()
        (workdir / "init.mp4").write_bytes(b"old")
        (workdir / "seg_00000.m4s").write_bytes(b"old")
        (workdir / "meta.json").write_text(
            '{"box": "https://cdn/old/master.m3u8", "ext": ".m4s", "total": 3, "quality": "1080p"}',
            encoding="utf-8",
        )
        segs = [{"url": f"https://youzidj.com/media/v/asset/1280/seg{i}.m4s", "duration": 2.0}
                for i in range(3)]
        info = {"segments": segs, "map": "https://youzidj.com/media/v/asset/1280/init.mp4",
                "encrypted": False}

        def fake_fetch(url, target):
            target.write_bytes(VALID_INIT if "init" in url else VALID_SEG)
            return True

        with mock.patch.object(self.scraper, "_load_segments", return_value=info), \
             mock.patch.object(self.scraper, "_fetch_segment", side_effect=fake_fetch):
            result = self.scraper.download_stream(
                self._payload(), "yz_drama_test", 1, "720p", workdir
            )
        self.assertTrue((workdir / "init.mp4").read_bytes().startswith(b"\x00\x00\x00\x18ftyp"))
        self.assertIn("seg_00000.m4s", Path(result["playlist"]).read_text(encoding="utf-8"))

    def test_transient_403_recovers_without_rebootstrap(self):
        """首波整批 403 不应让整集失败：续期播放凭证后后续波次应下完。"""
        segs = [{"url": f"https://youzidj.com/media/v/asset/1280/seg{i}.m4s", "duration": 2.0}
                for i in range(6)]
        info = {"segments": segs, "map": "https://youzidj.com/media/v/asset/1280/init.mp4",
                "encrypted": False}
        seen = {}
        bootstrap = mock.Mock(return_value="c")

        def fake_fetch(url, target):
            if "init" in url:
                target.write_bytes(VALID_INIT)
                return True
            seen[url] = seen.get(url, 0) + 1
            if seen[url] == 1:
                self.scraper._tls.error = "HTTP 403 播放凭证已过期"
                return False
            target.write_bytes(VALID_SEG)
            return True

        with mock.patch.object(self.scraper, "_load_segments", return_value=info), \
             mock.patch.object(self.scraper, "_fetch_segment", side_effect=fake_fetch), \
             mock.patch.object(self.scraper.http, "bootstrap", bootstrap), \
             mock.patch.object(self.scraper, "get_playback", return_value=self._payload()):
            result = self.scraper.download_stream(
                self._payload(), "yz_drama_test", 1, "hevc", self.root / "segs")
        self.assertEqual(result["segments"], 6)
        bootstrap.assert_not_called()

    def test_failure_message_carries_reason_summary(self):
        self.scraper.SEGMENT_BACKOFF = 0
        segs = [{"url": f"https://youzidj.com/media/v/asset/1280/seg{i}.m4s", "duration": 2.0}
                for i in range(2)]
        info = {"segments": segs, "map": "https://youzidj.com/media/v/asset/1280/init.mp4",
                "encrypted": False}

        def fake_fetch(url, target):
            if "init" in url:
                target.write_bytes(VALID_INIT)
                return True
            self.scraper._tls.error = "HTTP 403 播放凭证已过期"
            return False

        with mock.patch.object(self.scraper, "_load_segments", return_value=info), \
             mock.patch.object(self.scraper, "_fetch_segment", side_effect=fake_fetch), \
             mock.patch.object(self.scraper.http, "bootstrap", return_value="c"), \
             mock.patch.object(self.scraper, "get_playback", return_value=self._payload()):
            with self.assertRaises(yz.ScrapeError) as ctx:
                self.scraper.download_stream(self._payload(), "yz_drama_test", 1, "hevc",
                                             self.root / "segs")
        message = str(ctx.exception)
        self.assertIn("2 个分片下载失败", message)
        self.assertIn("HTTP 403×2", message)

    def test_broken_segment_is_retried_then_fails(self):
        segs = [{"url": "https://youzidj.com/media/v/asset/1280/seg0.m4s", "duration": 2.0}]
        info = {"segments": segs, "map": "https://youzidj.com/media/v/asset/1280/init.mp4",
                "encrypted": False}

        def fake_fetch(url, target):
            target.write_bytes(VALID_INIT if "init" in url else b"<html>403</html>")
            return True

        with mock.patch.object(self.scraper, "_load_segments", return_value=info), \
             mock.patch.object(self.scraper, "_fetch_segment", side_effect=fake_fetch), \
             mock.patch.object(self.scraper.http, "bootstrap", return_value="c"), \
             mock.patch.object(self.scraper, "get_playback", return_value=self._payload()):
            with self.assertRaises(yz.ScrapeError):
                self.scraper.download_stream(self._payload(), "yz_drama_test", 1, "hevc",
                                             self.root / "segs")
        self.assertFalse((self.root / "segs" / "local.m3u8").exists())


class EpisodeCoverTests(YouziBase):
    SITE = "yz_drama_sweet-moans"

    def setUp(self):
        super().setUp()
        self.db.upsert_card({
            "site_id": self.SITE, "module": "yz_drama", "title": "好呻吟",
            "url": "https://youzidj.com/dramas/sweet-moans/", "total_ep": 2,
            "tags": [], "badges": [], "source": "youzi",
        })
        self.db.apply_detail(self.SITE, {
            "site_id": self.SITE, "title": "好呻吟", "cover_url": "https://cdn.example.com/a.webp",
            "total_ep": 2,
            "episodes": [
                {"ep": 1, "site_video_id": "vid-1", "title": "e1", "cover_url": ""},
                {"ep": 2, "site_video_id": "vid-2", "title": "e2", "cover_url": ""},
            ],
        })

    @staticmethod
    def _jpeg() -> bytes:
        buf = io.BytesIO()
        Image.new("RGB", (40, 60), (120, 30, 30)).save(buf, "JPEG")
        return buf.getvalue()

    def test_fetch_image_retries_after_transient_failure(self):
        calls = {"n": 0}

        def flaky(url, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise ScrapeError("HTTP 403: cdn")
            return self._jpeg(), "image/jpeg"

        with mock.patch.object(self.scraper.http, "get_bytes", side_effect=flaky):
            content = self.scraper._fetch_image("https://youzidj.com/catalogue-art/x-960.webp")
        self.assertEqual(content, self._jpeg())
        self.assertEqual(calls["n"], 2)

    def test_episode_covers_are_downloaded_and_linked(self):
        ep1 = "https://youzidj.com/dramas/sweet-moans/season-1/episode-1/"
        ep2 = "https://youzidj.com/dramas/sweet-moans/season-1/episode-2/"
        pages = {
            "https://youzidj.com/dramas/sweet-moans/": DETAIL_ONE_SEASON,
            ep1: '<html><head><meta property="og:image" content="https://cdn.example.com/e1.jpg"></head></html>',
            ep2: '<html><head><meta property="og:image" content="https://cdn.example.com/e2.jpg"></head></html>',
        }

        def fake_text(url, **kwargs):
            return pages[url]

        target_dir = self.root / "epcovers"
        with mock.patch.object(self.scraper.http, "get_text", side_effect=fake_text), \
                mock.patch.object(self.scraper.http, "get_bytes", return_value=(self._jpeg(), "image/jpeg")), \
                mock.patch.object(yz, "EPISODE_COVERS_DIR", target_dir):
            res = self.scraper.save_episode_covers(self.SITE)
        self.assertEqual(res, {"saved": 2, "failed": 0})
        for ep in (1, 2):
            cover = target_dir / f"{self.SITE}_{ep}.jpg"
            self.assertTrue(cover.is_file() and cover.stat().st_size > 0)
        eps = self.db.get_episodes(self.db.get_drama_by_site_id(self.SITE)["id"])
        self.assertTrue(all(str(e["cover_path"]).endswith(".jpg") for e in eps))
        self.assertTrue(all(str(e["cover_url"]).startswith("https://cdn.example.com/e") for e in eps))

    def test_episode_covers_skips_existing_file(self):
        target_dir = self.root / "epcovers"
        target_dir.mkdir(parents=True)
        (target_dir / f"{self.SITE}_1.jpg").write_bytes(self._jpeg())
        with mock.patch.object(yz, "EPISODE_COVERS_DIR", target_dir), \
                mock.patch.object(self.scraper.http, "get_text", return_value=DETAIL_ONE_SEASON), \
                mock.patch.object(self.scraper, "save_episode_cover", return_value="/tmp/x.jpg") as saver:
            res = self.scraper.save_episode_covers(self.SITE)
        self.assertEqual(res["saved"], 1)
        self.assertEqual(saver.call_count, 1)


class DedupTests(YouziBase):
    """柚子三个模块都在短剧分区，同名剧按「集数最多」的版本保留。"""

    def _card(self, site_id, module, title, total):
        return {
            "site_id": site_id, "source": "youzi", "module": module, "title": title,
            "url": "", "cover_url": "", "score": None, "total_ep": total, "tags": [],
            "views": "", "badges": [],
        }

    @staticmethod
    def _detail(site_id, title, total):
        return {
            "site_id": site_id, "title": title, "description": "", "cover_url": "",
            "score": None, "total_ep": total, "author": "", "status_text": "", "views": "",
            "premiered": "", "duration_text": "", "category_text": "", "tags": [], "year": 2026,
            "episodes": [
                {"ep": i + 1, "site_video_id": f"v{i + 1}", "title": f"第{i + 1}集",
                 "synopsis": "", "duration": 60, "cover_url": ""}
                for i in range(total)
            ],
        }

    def test_youzi_participates_in_duanju_dedup(self):
        yeguo_id, _, _ = self.db.upsert_card({
            "site_id": "yeguo_1", "source": "yeguo", "module": "yeguo", "title": "同名短剧",
            "url": "", "cover_url": "", "score": None, "total_ep": 3, "tags": [],
            "views": "", "badges": [],
        })
        self.db.apply_detail("yeguo_1", self._detail("yeguo_1", "同名短剧", 3))
        youzi_id, _, _ = self.db.upsert_card(self._card("yz_drama_same", "yz_drama", "同名短剧", 6))
        self.db.apply_detail("yz_drama_same", self._detail("yz_drama_same", "同名短剧", 6))

        rows = {int(r["id"]): dict(r) for r in self.db.query(
            "SELECT id,is_duplicate,duplicate_of FROM dramas WHERE id IN (?,?)", (yeguo_id, youzi_id)
        )}
        # 集数多的柚子版保留，集数少的野果版标为重复
        self.assertEqual(rows[youzi_id]["is_duplicate"], 0)
        self.assertEqual(rows[yeguo_id]["is_duplicate"], 1)
        self.assertEqual(rows[yeguo_id]["duplicate_of"], youzi_id)


if __name__ == "__main__":
    unittest.main()
