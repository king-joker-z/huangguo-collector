"""fMP4（CMAF）HLS 分片合并：缺 EXT-X-MAP 会让 ffmpeg 报 no tfhd was found。"""
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app.adapters import ph as ph_mod
from app.adapters.ph import PhScraper


class Fmp4PlaylistTests(unittest.TestCase):
    def setUp(self):
        from app.db import Database
        from app.settings import Settings

        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = Database(self.root / "test.db")
        self.settings = Settings(self.db)
        self.settings.update({"ph_base": "https://www.example-site.com"}, group="film")
        self.scraper = PhScraper(self.db, self.settings)

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def test_load_segments_parses_ext_x_map(self):
        class Resp:
            def __init__(self, text):
                self.status_code = 200
                self.text = text
                self.content = text.encode()

        master = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1600000\nmedia_1080.m3u8?token=a\n"
        media = (
            "#EXTM3U\n#EXT-X-VERSION:7\n#EXT-X-TARGETDURATION:6\n"
            '#EXT-X-MAP:URI="init.mp4?token=a"\n'
            "#EXTINF:5.000,\nseg-1.m4s?token=a\n"
            "#EXTINF:4.000,\nseg-2.m4s?token=a\n"
            "#EXT-X-ENDLIST\n"
        )
        media_url_map = {
            "https://www.example-site.com/x/master.m3u8": master,
            "https://www.example-site.com/x/media_1080.m3u8?token=a": media,
        }

        def fake_get(url, headers=None, proxies=None, timeout=None, **kwargs):
            return Resp(media_url_map[url])

        with mock.patch.object(ph_mod.requests, "get", side_effect=fake_get):
            info = self.scraper._load_segments(
                "https://www.example-site.com/x/master.m3u8", {}, None
            )
        self.assertEqual(len(info["segments"]), 2)
        self.assertEqual(
            info["map"], "https://www.example-site.com/x/init.mp4?token=a"
        )
        self.assertFalse(info["encrypted"])

    def test_encrypted_stream_raises(self):
        info = {"segments": [{"url": "u", "duration": 4}], "map": "", "encrypted": True}
        with mock.patch.object(PhScraper, "_load_segments", return_value=info):
            with self.assertRaises(ph_mod.ScrapeError) as ctx:
                self.scraper.download_stream(
                    {"streams": {"main": "https://x/index.m3u8"}}, "ph_a", 1, "hevc",
                    self.root / "segs",
                )
        self.assertIn("加密", str(ctx.exception))

    @unittest.skipUnless(shutil.which("ffmpeg"), "本机没有 ffmpeg")
    def test_ffmpeg_merges_generated_playlist(self):
        # 1. 用 ffmpeg 造一份真实的 fMP4 HLS：init.mp4 + 若干 .m4s
        src = self.root / "src.mp4"
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
             "-i", "testsrc=size=320x240:rate=15", "-f", "lavfi", "-i", "sine=frequency=440",
             "-t", "6", "-c:v", "libx264", "-g", "30", "-c:a", "aac", "-shortest", str(src)],
            check=True,
        )
        hls_dir = self.root / "hls_src"
        (hls_dir).mkdir()
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-i", str(src), "-c", "copy",
             "-f", "hls", "-hls_time", "2", "-hls_playlist_type", "vod",
             "-hls_segment_type", "fmp4",
             "-hls_fmp4_init_filename", str(hls_dir / "init.mp4"),
             "-hls_segment_filename", str(hls_dir / "seg_%04d.m4s"),
             str(hls_dir / "index.m3u8")],
            check=True,
            cwd=hls_dir,
        )
        seg_files = sorted(hls_dir.glob("seg_*.m4s"))
        self.assertGreaterEqual(len(seg_files), 2)

        workdir = self.root / "segs"
        segs = [
            {"url": f"https://cdn/seg-{i}.m4s?token=t", "duration": 2.0}
            for i in range(len(seg_files))
        ]

        def fake_fetch(url, target, headers, proxies):
            if "init" in url:
                shutil.copy(hls_dir / "init.mp4", target)
            else:
                index = int(url.split("seg-")[1].split(".")[0])
                shutil.copy(seg_files[index], target)
            return True

        info_playlist = {"segments": segs, "map": "https://cdn/init.mp4?token=t",
                         "encrypted": False}
        with mock.patch.object(PhScraper, "_load_segments", return_value=info_playlist), \
             mock.patch.object(PhScraper, "_fetch_segment", side_effect=fake_fetch):
            info = self.scraper.download_stream(
                {"streams": {"main": "https://cdn/master.m3u8"}}, "ph_a", 1, "hevc", workdir
            )

        playlist = Path(info["playlist"]).read_text(encoding="utf-8")
        self.assertIn('#EXT-X-MAP:URI="init.mp4"', playlist)
        self.assertIn("seg_0000.m4s", playlist)
        self.assertIn("#EXT-X-VERSION:7", playlist)

        out = self.root / "merged.mp4"
        proc = subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-i", str(info["playlist"]),
             "-c", "copy", str(out)],
            capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr[-400:])
        self.assertNotIn("no tfhd", proc.stderr)
        self.assertGreater(out.stat().st_size, 1000)


if __name__ == "__main__":
    unittest.main()
