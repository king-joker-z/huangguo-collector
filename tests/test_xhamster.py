"""xHamster 创作者订阅适配器测试（fixture 按 2026-12 实测 DOM 精简）。"""
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from app.adapters.xhamster import XhamsterScraper
from app.config import creator_module_for_source, modules_in_group
from app.creators import CreatorManager, CreatorNameConflict, creator_source_for_url
from app.db import Database
from app.settings import Settings

CREATOR_HTML = """<!doctype html><html><head>
<title>Kairix Porn Videos: XXX Hot Nude Sex Model Movies | xHamster</title></head>
<body><main><article class="pornstar-container">
<div class="category-info pornstar with-tabs">
  <p class="h3-bold-1e289 primary-71eab userTitle-61e76">kairix</p>
  <div class="landing-info__logo-image"
       style="background-image: url('https://ic-tt-nss.xhcdn.com/a/abc/webp/000/372/899/avatar1.jpg');"></div>
</div>
<h1 class="page-title">Kairix Porn Videos</h1>
</article></main></body></html>"""

LISTING_HTML = """<!doctype html><html><head><title>Kairix Porn Videos</title></head><body>
<script>window.initials={"paginationComponent":{"currentPageNumber":1,"lastPageNumber":6,"pageLinkTemplate":"https://xhamster.com/creators/kairix/newest/{#}"}};</script>
<section data-role="thumb-list-block" data-block="newest">
  <div class="container-88a92 thumb-list__item video-thumb video-thumb--type-video" data-video-id="32113140">
    <a class="video-thumb__image-container role-pop thumb-image-container ist-trigger"
       href="https://xhamster.com/videos/a-cute-and-tender-young-girl-xh4X1xF">
      <img class="tnum-0 thumb-image-container__image" alt="A cute and tender young girl, she has soft skin."
           src="https://ic-vt-nss.xhcdn.com/a/x/032/113/140/v2/2560x1440.201.webp"/>
      <div class="thumb-image-container__duration" data-role="video-duration-container">
        <div data-role="video-duration"><div class="tiny-02b97">09:33</div></div>
      </div>
    </a>
    <div class="container-4cd1d video-thumb-info">
      <div class="titleContainer-4cd1d">
        <a class="root-4747b primary-0e3a7 video-thumb-info__name role-pop"
           href="https://xhamster.com/videos/a-cute-and-tender-young-girl-xh4X1xF"
           title="A cute and tender young girl, she has soft skin.">A cute and tender young girl, she has soft skin.</a>
        <div class="video-thumb-uploader"><div class="video-uploader-data"><div class="video-thumb-views">802 views</div></div></div>
      </div>
    </div>
  </div>
  <div class="container-88a92 thumb-list__item video-thumb video-thumb--type-video" data-video-id="31670686">
    <a class="video-thumb__image-container" href="https://xhamster.com/videos/innocent-asian-student-xhh3vvd">
      <img alt="Innocent Asian student masturbates with her favorite toy" src="https://ic-vt-nss.xhcdn.com/a/y/031/670/686/v2/2560x1440.202.webp"/>
      <div data-role="video-duration"><div>15:30</div></div>
    </a>
    <a class="video-thumb-info__name" href="https://xhamster.com/videos/innocent-asian-student-xhh3vvd"
       title="Innocent Asian student masturbates with her favorite toy">Innocent Asian student masturbates with her favorite toy</a>
    <div class="video-thumb-views">7.9K views</div>
  </div>
  <div class="video-thumb" data-video-id="">
    <a class="video-thumb__image-container" href="https://xhamster.com/creators/kairix">not a video</a>
  </div>
</section>
<section data-role="thumb-list-block" data-block="extension">
  <div class="video-thumb" data-video-id="99999999">
    <a class="video-thumb__image-container" href="https://xhamster.com/videos/other-creator-video-xhOTHER">
      <img alt="Other creator video" src="https://ic-vt-nss.xhcdn.com/a/z/other.webp"/>
    </a>
    <a class="video-thumb-info__name" title="Other creator video">Other creator video</a>
  </div>
</section>
</body></html>"""


def detail_html():
    data = {
        "videoModel": {
            "id": 32113140, "duration": 573, "title": "A cute and tender young girl, she has soft skin.",
            "views": 960, "rating": {"value": 100}, "created": 1798290075,
            "description": "A cute and tender young girl...",
            "thumbURL": "https://ic-vt-nss.xhcdn.com/a/x/v2/2560x1440.201.webp",
            "landing": {"name": "kairix", "link": "https://xhamster.com/creators/kairix",
                        "logo": "https://ic-tt-nss.xhcdn.com/a/abc/avatar1.jpg"},
        },
        "xplayerSettings": {"duration": 573},
        "videoTagsComponent": {"tags": [
            {"name": "kairix", "isCreator": True},
            {"name": "Bolivian", "isCategory": True},
            {"name": "Amateur", "isTag": True},
            {"name": "Asian", "isCategory": True},
        ]},
        "videoTitle": {"views": 960, "rating": 100},
    }
    return ("<!doctype html><html><body>"
            "<hgroup><h1>A cute and tender young girl, she has soft skin.</h1></hgroup>"
            "<script>window.initials=" + json.dumps(data) + ";</script>"
            "</body></html>")


HLS_MASTER = """#EXTM3U
#EXT-X-STREAM-INF:PROGRAM-ID=1,AVERAGE-BANDWIDTH=91516,BANDWIDTH=137274,RESOLUTION=256x144,CODECS="mp4a.40.2,avc1.4d4015"
144p.h264.mp4.m3u8
#EXT-X-STREAM-INF:PROGRAM-ID=1,AVERAGE-BANDWIDTH=444663,BANDWIDTH=666995,RESOLUTION=854x480
480p.h264.mp4.m3u8
#EXT-X-STREAM-INF:PROGRAM-ID=1,AVERAGE-BANDWIDTH=1134057,BANDWIDTH=1701085,RESOLUTION=1280x720
720p.h264.mp4.m3u8
#EXT-X-STREAM-INF:PROGRAM-ID=1,AVERAGE-BANDWIDTH=2993296,BANDWIDTH=4489944,RESOLUTION=1920x1080
1080p.h264.mp4.m3u8
"""

DETAIL_PAGE = ('<!doctype html><html><head>'
               '<link rel="preload" href="https://video-nss.xhcdn.com/abc/media=hls4/multi=256x144:144p/032/113/140/_TPL_.h264.mp4.m3u8" as="fetch" crossorigin="true"/>'
               '</head><body><h1>test</h1></body></html>')


class XhamsterAdapterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = Database(self.root / "test.db")
        self.settings = Settings(self.db)
        self.settings.update({"xh_base": "https://xhamster.com"}, group="film")
        self.scraper = XhamsterScraper(self.db, self.settings)

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def test_creator_from_url(self):
        info = self.scraper.creator_from_url("https://xhamster.com/creators/kairix")
        self.assertEqual(info["key"], "creators/kairix")
        self.assertEqual(info["page_url"], "https://xhamster.com/creators/kairix/newest")
        info2 = self.scraper.creator_from_url("https://xhamster.com/creators/kairix/newest/2")
        self.assertEqual(info2["page_url"], "https://xhamster.com/creators/kairix/newest")
        with self.assertRaises(Exception):
            self.scraper.creator_from_url("https://xhamster.com/videos/xxx")

    def test_creator_from_url_channels_and_pornstars(self):
        for url, key, page in [
            ("https://xhamster.com/channels/nu-cosplay", "channels/nu-cosplay",
             "https://xhamster.com/channels/nu-cosplay"),
            ("https://xhamster.com/channels/nu-cosplay/2", "channels/nu-cosplay",
             "https://xhamster.com/channels/nu-cosplay"),
            ("https://xhamster.com/pornstars/myra-moans", "pornstars/myra-moans",
             "https://xhamster.com/pornstars/myra-moans"),
            ("https://xhamster.com/pornstars/myra-moans/2", "pornstars/myra-moans",
             "https://xhamster.com/pornstars/myra-moans"),
        ]:
            info = self.scraper.creator_from_url(url)
            self.assertEqual(info["key"], key)
            self.assertEqual(info["page_url"], page)
            self.assertEqual(self.scraper.canonical_creator_url(page), page)

    def test_parse_creator_info(self):
        info = self.scraper.parse_creator_info(CREATOR_HTML)
        self.assertEqual(info["name"], "kairix")
        self.assertIn("avatar1.jpg", info["avatar_url"])
        channel_html = (
            '<html><head><title>Nu Cosplay Porn Videos: nucosplay.com | xHamster</title></head>'
            '<body><h1>Nu Cosplay Porn Videos: nucosplay.com</h1>'
            '<div class="landing-info__logo-image" '
            'style="background-image: url(\'https://thumb-v-nss.xhcdn.com/site/142/345/897/logo.jpg\');"></div>'
            '</body></html>'
        )
        info = self.scraper.parse_creator_info(channel_html)
        self.assertEqual(info["name"], "Nu Cosplay")
        self.assertIn("logo.jpg", info["avatar_url"])

    def test_parse_listing_accepts_best_block(self):
        html = LISTING_HTML.replace('data-block="newest"', 'data-block="best"')
        cards = self.scraper.parse_listing(html, "xh_creator")
        self.assertEqual([c["site_id"] for c in cards], ["xh_32113140", "xh_31670686"])
        self.assertEqual(self.scraper.parse_pages(LISTING_HTML), 6)

    def test_parse_listing_only_newest_block(self):
        cards = self.scraper.parse_listing(LISTING_HTML, "xh_creator")
        self.assertEqual([c["site_id"] for c in cards], ["xh_32113140", "xh_31670686"])
        first = cards[0]
        self.assertEqual(first["title"], "A cute and tender young girl, she has soft skin.")
        self.assertEqual(first["url"], "https://xhamster.com/videos/a-cute-and-tender-young-girl-xh4X1xF")
        self.assertEqual(first["duration_text"], "09:33")
        self.assertEqual(first["duration"], 573)
        self.assertEqual(first["views"], "802 views")
        self.assertEqual(first["source"], "xh")
        self.assertTrue(first["cover_url"].startswith("https://ic-vt-nss.xhcdn.com/"))
        self.assertNotIn("99999999", [c["site_id"] for c in cards])

    def test_parse_pages(self):
        self.assertEqual(self.scraper.parse_pages(LISTING_HTML), 6)
        self.assertEqual(self.scraper.parse_pages("<html>no pager</html>"), 1)

    def test_parse_detail(self):
        detail = self.scraper.parse_detail(detail_html(), "xh_32113140")
        self.assertEqual(detail["title"], "A cute and tender young girl, she has soft skin.")
        self.assertEqual(detail["duration"], 573)
        self.assertEqual(detail["duration_text"], "9:33")
        self.assertEqual(detail["views"], "960")
        self.assertEqual(detail["score"], 10.0)
        self.assertEqual(detail["creator_key"], "creators/kairix")
        self.assertEqual(detail["author"], "kairix")
        self.assertIn("Bolivian", detail["tags"])
        self.assertNotIn("kairix", detail["tags"])
        self.assertEqual(detail["premiered"], datetime.fromtimestamp(1798290075).strftime("%Y-%m-%d"))
        self.assertEqual(detail["year"], datetime.fromtimestamp(1798290075).year)
        self.assertEqual(detail["total_ep"], 1)
        self.assertEqual(detail["episodes"][0]["ep"], 1)
        for link, key in [
            ("https://xhamster.com/channels/nu-cosplay", "channels/nu-cosplay"),
            ("https://xhamster.com/pornstars/myra-moans", "pornstars/myra-moans"),
        ]:
            part = self.scraper.parse_detail(
                detail_html().replace("https://xhamster.com/creators/kairix", link),
                "xh_32113140",
            )
            self.assertEqual(part["creator_key"], key)

    def test_load_segments_accepts_media_playlist(self):
        media = ('#EXTM3U\n#EXT-X-MAP:URI="init.mp4"\n#EXTINF:4.0,\nseg-1.m4s\n'
                 '#EXTINF:4.0,\nseg-2.m4s\n')

        class Resp:
            status_code = 200
            text = media

        with mock.patch("app.adapters.ph.requests.get", return_value=Resp()):
            out = self.scraper._load_segments("https://x/720p.av1.m3u8", {}, None)
        self.assertIsNotNone(out)
        self.assertEqual(len(out["segments"]), 2)
        self.assertTrue(out["map"].endswith("init.mp4"))

    def test_get_playback_prefers_h264_mp4_direct(self):
        self.db.upsert_card({
            "site_id": "xh_31969147", "module": "xh_creator", "title": "t",
            "url": "https://xhamster.com/videos/chloe-xhvQsgm", "cover_url": "",
            "total_ep": 1, "source": "xh",
        })
        page = ("<!doctype html><html><body><h1>t</h1>"
                "<script>window.initials=" + json.dumps({
                    "downloadDropdownComponent": {"sources": {
                        "mp4": {
                            "144p": "https://video7.xhcdn.com/k/144p.h264.mp4",
                            "720p": "https://video7.xhcdn.com/k/720p.h264.mp4",
                        },
                        "download": None,
                    }}
                }) + ";</script></body></html>")
        original = self.scraper._get_text
        self.scraper._get_text = lambda url: page
        try:
            payload = self.scraper.get_playback("xh_31969147", 1)
        finally:
            self.scraper._get_text = original
        self.assertEqual(set(payload["variants"]), {"144", "720"})
        self.assertEqual(payload["streams"]["main"], "https://video7.xhcdn.com/k/720p.h264.mp4")
        self.assertEqual(XhamsterScraper.stream_url(payload, "720p"), "https://video7.xhcdn.com/k/720p.h264.mp4")
        self.assertEqual(XhamsterScraper.stream_url(payload, "hevc"), "https://video7.xhcdn.com/k/720p.h264.mp4")

    def test_get_playback_merges_hls_1080_with_mp4(self):
        """mp4 只有到 720；HLS master 有 1080，要合并进 variants 且 main 选 1080。"""
        self.db.upsert_card({
            "site_id": "xh_31969147", "module": "xh_creator", "title": "t",
            "url": "https://xhamster.com/videos/chloe-xhvQsgm", "cover_url": "",
            "total_ep": 1, "source": "xh",
        })
        page = ("<!doctype html><html><head>"
                '<link rel="preload" href="https://video-nss.xhcdn.com/abc/1080p.av1.m3u8" as="fetch">'
                "</head><body><h1>t</h1>"
                "<script>window.initials=" + json.dumps({
                    "downloadDropdownComponent": {"sources": {"mp4": {
                        "144p": "https://video7.xhcdn.com/k/144p.h264.mp4",
                        "720p": "https://video7.xhcdn.com/k/720p.h264.mp4",
                    }}}
                }) + ";</script></body></html>")
        original = self.scraper._get_text
        original_hls = self.scraper._hls_variants
        self.scraper._get_text = lambda url: page
        self.scraper._hls_variants = lambda master: {
            "144": "https://video-nss.xhcdn.com/abc/144p.av1.m3u8",
            "1080": "https://video-nss.xhcdn.com/abc/1080p.av1.m3u8",
        }
        try:
            payload = self.scraper.get_playback("xh_31969147", 1)
        finally:
            self.scraper._get_text = original
            self.scraper._hls_variants = original_hls
        self.assertEqual(set(payload["variants"]), {"144", "720", "1080"})
        self.assertEqual(payload["variants"]["144"], "https://video7.xhcdn.com/k/144p.h264.mp4")
        self.assertEqual(payload["variants"]["1080"], "https://video-nss.xhcdn.com/abc/1080p.av1.m3u8")
        self.assertEqual(payload["streams"]["main"], payload["variants"]["1080"])
        self.assertEqual(payload["streams"]["mp4"], "https://video7.xhcdn.com/k/720p.h264.mp4")

    def test_get_playback_variants(self):
        self.db.upsert_card({
            "site_id": "xh_32113140", "module": "xh_creator", "title": "t",
            "url": "https://xhamster.com/videos/slug-xh4X1xF", "cover_url": "",
            "total_ep": 1, "source": "xh",
        })
        page = DETAIL_PAGE
        master = "https://video-nss.xhcdn.com/abc/media=hls4/multi=.../_TPL_.h264.mp4.m3u8"
        origin = "https://video-nss.xhcdn.com/abc/media=hls4/multi=.../032/113/140/_TPL_.h264.mp4.m3u8"
        mapping = {"https://xhamster.com/videos/slug-xh4X1xF": page,
                   "https://video-nss.xhcdn.com/abc/media=hls4/multi=256x144:144p/032/113/140/_TPL_.h264.mp4.m3u8": HLS_MASTER}
        # 用实际 _hls_master_url 抽到的 URL 作为 key
        actual = self.scraper._hls_master_url(page)
        mapping[actual] = HLS_MASTER
        original = self.scraper._get_text
        self.scraper._get_text = lambda url: mapping.get(url) or ""
        try:
            payload = self.scraper.get_playback("xh_32113140", 1)
        finally:
            self.scraper._get_text = original
        self.assertEqual(set(payload["variants"]), {"144", "480", "720", "1080"})
        self.assertEqual(payload["streams"]["main"], payload["variants"]["1080"])
        self.assertEqual(XhamsterScraper.stream_url(payload, "720p"), payload["variants"]["720"])
        self.assertEqual(XhamsterScraper.stream_url(payload, "hevc"), payload["variants"]["1080"])

    def test_list_tabs_and_list_url_for_xh(self):
        cid = self.db.insert_creator_sub(
            source="xh", creator_key="creators/kairix", name="kairix",
            page_url="https://xhamster.com/creators/kairix/newest", enabled=1,
        )
        self.assertEqual(self.scraper.list_tabs("xh_creator"), [(f"sub:{cid}", "kairix")])
        self.assertEqual(self.scraper.list_url(f"sub:{cid}", 1), "https://xhamster.com/creators/kairix/newest")
        self.assertEqual(self.scraper.list_url(f"sub:{cid}", 2), "https://xhamster.com/creators/kairix/newest/2")

    def test_parse_video_url_uses_numeric_video_id(self):
        url = "https://xhamster.com/videos/fit18-halloween-cosplay-special-xh8v26E"
        original = self.scraper._get_text
        self.scraper._get_text = lambda u: detail_html()
        try:
            info = self.scraper.parse_video_url(url)
        finally:
            self.scraper._get_text = original
        self.assertEqual(info["site_id"], "xh_32113140")
        self.assertEqual(info["url"], url)
        self.assertIn("window.initials", info["html"])
        with self.assertRaises(Exception):
            self.scraper.parse_video_url("https://xhamster.com/creators/kairix")

    def test_manager_add_video_xhamster(self):
        url = "https://xhamster.com/videos/fit18-halloween-cosplay-special-i-creampie-amber-kawaii-as-android-2b-xh8v26E"
        manager = CreatorManager(self.db, self.settings, {"xh": self.scraper})
        original = self.scraper._get_text
        self.scraper._get_text = lambda u: detail_html()
        try:
            with mock.patch.object(self.scraper, "save_cover", return_value=""), \
                 mock.patch("app.actors.download_avatar", return_value=""):
                drama_id, created, message = manager.add_video(url)
                again_id, created_again, _ = manager.add_video(url)
        finally:
            self.scraper._get_text = original
        self.assertTrue(created)
        self.assertIn("已添加影片", message)
        self.assertEqual((again_id, created_again), (drama_id, False))
        row = self.db.get_drama(drama_id)
        self.assertEqual(row["source"], "xh")
        self.assertEqual(row["module"], "xh_creator")
        self.assertEqual(row["site_id"], "xh_32113140")
        self.assertEqual(row["url"], url)
        self.assertEqual(row["creator_key"], "creators/kairix")
        self.assertEqual(int(row["duration"]), 573)
        self.assertEqual(row["title"], "A cute and tender young girl, she has soft skin.")
        self.assertEqual(len(self.db.get_episodes(drama_id)), 1)
        self.assertEqual(self.db.list_dramas(group="film")["total"], 1)

    def test_creator_from_url_users_videos(self):
        for url in [
            "https://xhamster.com/users/mynewlygoing/videos",
            "https://xhamster.com/users/mynewlygoing/videos/2",
            "https://xhamster.com/users/mynewlygoing",
        ]:
            info = self.scraper.creator_from_url(url)
            self.assertEqual(info["key"], "users/mynewlygoing")
            self.assertEqual(info["page_url"], "https://xhamster.com/users/mynewlygoing/videos")
            self.assertEqual(
                self.scraper.canonical_creator_url("https://xhamster.com/users/mynewlygoing/videos/30"),
                "https://xhamster.com/users/mynewlygoing/videos",
            )
        with self.assertRaises(Exception):
            self.scraper.creator_from_url("https://xhamster.com/users/mynewlygoing/friends")

    def test_parse_user_listing_from_video_list_component(self):
        data = {"maxVideoPages": 30, "page": 1, "videoListComponent": {"videoThumbProps": [
            {"id": 31969023, "duration": 732, "title": "Sushi Bang – Best of 2026 Faphouse",
             "pageURL": "https://xhamster.com/videos/sushi-bang-xTEST1",
             "imageURL": "https://ic-vt-nss.xhcdn.com/a/img.webp", "views": 116828},
            {"id": 31893876, "duration": 332, "title": "Nurse Harem",
             "pageURL": "https://xhamster.com/videos/nurse-harem-xhpUCZs",
             "imageURL": "https://ic-vt-nss.xhcdn.com/a/img2.webp", "views": 16097},
        ]}}
        html = ('<html><body><div class="user-name"><a class="value">mynewlygoing</a></div>'
                '<script>window.initials=' + json.dumps(data) + ';</script></body></html>')
        page = "https://xhamster.com/users/mynewlygoing/videos"
        cards = self.scraper.parse_listing(html, "xh_creator", page_url=page)
        self.assertEqual([c["site_id"] for c in cards], ["xh_31969023", "xh_31893876"])
        self.assertEqual(cards[0]["title"], "Sushi Bang – Best of 2026 Faphouse")
        self.assertEqual(cards[0]["duration"], 732)
        self.assertEqual(cards[0]["duration_text"], "12:12")
        self.assertEqual(cards[1]["duration_text"], "05:32")
        self.assertEqual(cards[0]["views"], "116828")
        self.assertEqual(cards[0]["url"],
                         "https://xhamster.com/videos/sushi-bang-xTEST1")
        self.assertEqual(cards[0]["source"], "xh")
        self.assertEqual(self.scraper.parse_pages(html), 30)
        self.assertEqual(self.scraper.parse_creator_info(html)["name"], "mynewlygoing")

    def test_add_same_name_other_site_is_rejected(self):
        ph_id = self.db.insert_creator_sub(
            source="ph", creator_key="model/kairix", name="Kairix",
            page_url="https://cn.pornhub.com/model/kairix/videos", enabled=1,
        )
        manager = CreatorManager(self.db, self.settings, {"xh": self.scraper})
        original = self.scraper._get_text
        listing_body = LISTING_HTML.split("<body>", 1)[1].rsplit("</body>", 1)[0]
        page = CREATOR_HTML.replace("</body></html>", listing_body + "</body></html>")
        self.scraper._get_text = lambda u: page
        try:
            with mock.patch("app.creators.download_avatar") as avatar:
                with self.assertRaises(CreatorNameConflict) as ctx:
                    manager.add("https://xhamster.com/creators/kairix")
                avatar.assert_not_called()
            msg = str(ctx.exception)
            self.assertIn("Pornhub", msg)
            self.assertIn("xHamster", msg)
            self.assertIn("kairix", msg.lower())
            self.assertEqual([r["id"] for r in self.db.list_creator_subs()], [ph_id])
            # 删除旧站订阅后即可在 xHamster 添加
            self.db.execute("DELETE FROM creator_subs WHERE id=?", (ph_id,))
            with mock.patch("app.creators.download_avatar", return_value=""):
                item, warning = manager.add("https://xhamster.com/creators/kairix")
            self.assertEqual(item["source"], "xh")
            self.assertEqual(item["creator_key"], "creators/kairix")
            self.assertEqual(warning, "")
        finally:
            self.scraper._get_text = original

    def test_source_detection_and_module_map(self):
        self.assertEqual(creator_source_for_url("https://xhamster.com/creators/kairix"), "xh")
        self.assertEqual(creator_source_for_url("https://cn.pornhub.com/pornstar/x"), "ph")
        self.assertEqual(creator_module_for_source("xh"), "xh_creator")
        self.assertIn("xh_creator", modules_in_group("film"))


if __name__ == "__main__":
    unittest.main()
