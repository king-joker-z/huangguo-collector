"""字幕流水线：SRT 解析、批量切分、模型返回容错、重试、回声、队列。"""
import json
import tempfile
import unittest
import wave
from pathlib import Path
from unittest import mock

from app import subtitles
from app.db import Database
from app.settings import Settings
from app.subtitles import (Cue, SubtitleManager, SubtitleTranslator, format_srt,
                           parse_numbered, parse_srt, plan_batches, zh_subtitle_path)

SRT = """1
00:00:01,000 --> 00:00:03,500
Hello there.

2
00:00:04,200 --> 00:00:06,000
<i>Where are you going?</i>
"""


class FakeResponse:
    def __init__(self, status=200, payload=None, text=""):
        self.status_code = status
        self._payload = payload
        self.text = text

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


def chat_reply(content: str, finish: str = "stop") -> FakeResponse:
    return FakeResponse(200, {"choices": [{"message": {"content": content},
                                           "finish_reason": finish}]})


class ParseTests(unittest.TestCase):
    def test_parse_and_format_roundtrip(self):
        cues = parse_srt(SRT)
        self.assertEqual(len(cues), 2)
        self.assertEqual(cues[0].start, 1000)
        self.assertEqual(cues[1].end, 6000)
        self.assertIn("Where are you going?", cues[1].text)
        out = format_srt(cues)
        self.assertIn("00:00:01,000 --> 00:00:03,500", out)
        self.assertEqual(len(parse_srt(out)), 2)

    def test_parse_dot_milliseconds_and_bom(self):
        text = "\ufeff1\n00:00:01.5 --> 00:00:02.25\nHi\n"
        cues = parse_srt(text)
        self.assertEqual(cues[0].start, 1500)
        self.assertEqual(cues[0].end, 2250)

    def test_plan_batches_respects_limits(self):
        cues = [Cue(i, i * 1000, i * 1000 + 900, "x" * 30) for i in range(1, 11)]
        batches = plan_batches(cues, max_lines=4, max_chars=1000)
        self.assertEqual([len(b) for b in batches], [4, 4, 2])
        batches = plan_batches(cues, max_lines=99, max_chars=70)
        self.assertTrue(all(len(b) <= 2 for b in batches))

    def test_parse_numbered_formats(self):
        self.assertEqual(parse_numbered("1|||你好\n2|||走吧", 2), {1: "你好", 2: "走吧"})
        self.assertEqual(parse_numbered("1. 你好\n2) 走吧", 2), {1: "你好", 2: "走吧"})
        self.assertEqual(parse_numbered('["你好", "走吧"]', 2), {1: "你好", 2: "走吧"})
        self.assertEqual(parse_numbered("```\n1|||好\n```", 1), {1: "好"})
        self.assertEqual(parse_numbered("你好\n走吧", 2), {1: "你好", 2: "走吧"})


class TranslatorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = Database(self.root / "t.db")
        self.settings = Settings(self.db)
        self.settings.update({
            "sub_llm_base": "https://api.example.com/v1",
            "sub_llm_key": "k",
            "sub_llm_model": "m",
            "sub_workers": "1",
            "sub_batch_lines": "10",
            "sub_trans_engine": "llm",
        })
        self.settings.reload()
        self.tr = SubtitleTranslator(self.db, self.settings)
        self.calls = []

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def _session(self, handler):
        fake = mock.Mock()
        fake.post.side_effect = handler
        self.tr.session = fake
        return fake

    def test_retries_on_429_then_succeeds(self):
        seq = [FakeResponse(429), chat_reply("1|||你好\n2|||走吧")]

        def handler(url, **kwargs):
            self.calls.append(kwargs)
            return seq.pop(0)

        self._session(handler)
        cues = [Cue(1, 0, 1000, "Hello"), Cue(2, 1000, 2000, "Let's go")]
        with mock.patch("app.subtitles.time.sleep"):
            stats = self.tr.translate(cues)
        self.assertEqual(stats["translated"], 2)
        self.assertEqual(cues[0].target, "你好")
        self.assertEqual(len(self.calls), 2)

    def test_truncated_response_is_split(self):
        def handler(url, **kwargs):
            user = kwargs["json"]["messages"][1]["content"]
            self.calls.append(user)
            lines = [line for line in user.splitlines() if line.strip()]
            if len(lines) > 2:
                return chat_reply("1|||好", "length")
            return chat_reply("\n".join(f"{i + 1}|||译{i + 1}" for i in range(len(lines))))

        self._session(handler)
        cues = [Cue(i, i * 1000, i * 1000 + 900, f"line{i}") for i in range(1, 5)]
        stats = self.tr.translate(cues)
        self.assertEqual(stats["translated"], 4)
        self.assertTrue(all(c.target.startswith("译") for c in cues))

    def test_empty_body_with_length_counts_as_truncated(self):
        """中转站把 token 全花在推理上，正文为空 + finish=length，应按截断处理而不是重试 4 次。"""
        def handler(url, **kwargs):
            user = kwargs["json"]["messages"][1]["content"]
            self.calls.append(user)
            lines = [line for line in user.splitlines() if line.strip()]
            if len(lines) > 1:
                return FakeResponse(200, {"choices": [{"message": {"reasoning_content": "想…"},
                                                      "finish_reason": "length"}]})
            return chat_reply("1|||译好了")

        self._session(handler)
        cues = [Cue(i, i * 1000, i * 1000 + 900, f"line{i}") for i in range(1, 5)]
        stats = self.tr.translate(cues)
        self.assertEqual(stats["translated"], 4)
        self.assertEqual(cues[0].target, "译好了")
        self.assertEqual(len(self.calls), 7)  # 1 批 + 2 次拆半 + 4 次单行，空正文不空转重试

    def test_failed_batch_falls_back_to_single_lines(self):
        """整批返回格式不合规时，最终逐句补翻，不把整段留成原文。"""
        def handler(url, **kwargs):
            user = kwargs["json"]["messages"][1]["content"]
            self.calls.append(user)
            lines = [line for line in user.splitlines() if line.strip()]
            if len(lines) > 1:
                return chat_reply("抱歉，我无法处理")
            return chat_reply(f"1|||第{len(self.calls)}句")

        self._session(handler)
        cues = [Cue(i, i * 1000, i * 1000 + 900, f"line{i}") for i in range(1, 5)]
        stats = self.tr.translate(cues)
        self.assertEqual(stats["translated"], 4)
        self.assertEqual(stats["failed"], 0)
        self.assertTrue(all(c.target.startswith("第") for c in cues))

    def test_echo_is_retried_then_fixed(self):
        def handler(url, **kwargs):
            user = kwargs["json"]["messages"][1]["content"]
            if "上一版把原文照抄" in kwargs["json"]["messages"][1]["content"]:
                return chat_reply("1|||早上好，警探")
            return chat_reply("1|||Good morning, detective")

        self._session(handler)
        cues = [Cue(1, 0, 1000, "Good morning, detective")]
        stats = self.tr.translate(cues)
        self.assertEqual(stats["translated"], 1)
        self.assertEqual(cues[0].target, "早上好，警探")

    def test_echo_twice_keeps_source_and_counts(self):
        def handler(url, **kwargs):
            return chat_reply("1|||Good morning")

        self._session(handler)
        cues = [Cue(1, 0, 1000, "Good morning")]
        stats = self.tr.translate(cues)
        self.assertEqual(stats["echo"], 1)
        self.assertEqual(cues[0].target, "Good morning")

    def test_skips_chinese_and_symbols_and_uses_cache(self):
        self.assertEqual(self.db.tm_get("nope"), "")
        cues = [Cue(1, 0, 1000, "已经是中文"), Cue(2, 1000, 2000, "♪"),
                Cue(3, 2000, 3000, "Hello")]
        self._session(lambda url, **kw: chat_reply("1|||你好"))
        stats = self.tr.translate([cues[2]])
        self.assertEqual(stats["translated"], 1)

        cues2 = [Cue(1, 0, 1000, "Hello")]
        self._session(lambda url, **kw: (_ for _ in ()).throw(AssertionError("不该再请求")))
        stats2 = self.tr.translate(cues2)
        self.assertEqual(stats2["cached"], 1)
        self.assertEqual(cues2[0].target, "你好")

    def test_asr_falls_back_to_llm_endpoint(self):
        conf = self.tr.asr_config()
        self.assertEqual(conf["base"], "https://api.example.com/v1")
        self.assertEqual(conf["key"], "k")
        self.assertTrue(self.tr.asr_ready())

    def test_deepseek_chat_disables_thinking(self):
        self.settings.update({"sub_llm_base": "https://api.deepseek.com/v1",
                              "sub_llm_model": "deepseek-flash"})
        self.settings.reload()
        captured = {}

        def handler(url, **kwargs):
            captured.update(kwargs["json"])
            return chat_reply("1|||你好")

        self._session(handler)
        self.tr.translate([Cue(1, 0, 1000, "Hello")])
        self.assertEqual(captured.get("thinking"), {"type": "disabled"})

    def test_deepseek_asr_chunks_and_spreads(self):
        self.settings.update({"sub_llm_base": "https://api.deepseek.com/v1",
                              "sub_llm_key": "k",
                              "sub_asr_engine": "deepseek"})
        self.settings.reload()
        video = self.root / "v.mp4"
        video.write_bytes(b"x")
        fmts = []

        def fake_extract(v, target, start=0, duration=0, fmt="mp3"):
            fmts.append((start, duration, fmt))
            Path(target).write_bytes(b"audio")
            return True

        fake = mock.Mock()
        fake.post.return_value = FakeResponse(200, {"text": "Hello there. Where are you going?"})
        self.tr.session = fake
        with mock.patch("app.subtitles.extract_audio", side_effect=fake_extract), \
             mock.patch("app.subtitles.probe_duration", return_value=230):
            cues = self.tr.transcribe(video)
        self.assertEqual(len(fmts), 3)
        self.assertTrue(all(f == "wav" for _, _, f in fmts))
        self.assertEqual([c.index for c in cues], list(range(1, len(cues) + 1)))
        self.assertGreater(len(cues), 3)
        self.assertTrue(all(c.end > c.start for c in cues))
        self.assertEqual(cues[0].start, 0)
        self.assertEqual(fake.post.call_args[0][0], "https://api.deepseek.com/v1/tools/asr")
        self.assertEqual(cues[-1].text[-1], "?")

    def test_asr_404_is_config_error(self):
        self.settings.update({"sub_asr_base": "https://asr.example.com/v1",
                              "sub_asr_key": "a",
                              "sub_asr_engine": "openai"})
        self.settings.reload()
        video = self.root / "v.mp4"
        video.write_bytes(b"x")
        fake = mock.Mock()
        fake.post.return_value = FakeResponse(404)
        self.tr.session = fake
        def fake_extract(video, target, start=0, duration=0, fmt="mp3"):
            Path(target).write_bytes(b"audio")
            return True

        with mock.patch("app.subtitles.extract_audio", side_effect=fake_extract), \
             mock.patch("app.subtitles.probe_duration", return_value=30):
            with self.assertRaises(subtitles.SubtitleError) as ctx:
                self.tr.transcribe(video)
        self.assertEqual(ctx.exception.kind, "config")
        self.assertIn("ASR", str(ctx.exception))

    def test_bad_key_stops_with_config_error(self):
        self._session(lambda url, **kw: FakeResponse(401))
        with self.assertRaises(subtitles.SubtitleError) as ctx:
            self.tr.translate([Cue(1, 0, 1000, "Hello")])
        self.assertEqual(ctx.exception.kind, "config")

    def test_part_file_resumes(self):
        part = self.root / "v.zh.part.json"
        part.write_text(json.dumps({"done": [{"i": 1, "t": "你好"}]}), encoding="utf-8")
        cues = [Cue(1, 0, 1000, "Hello"), Cue(2, 1000, 2000, "Bye")]
        self._session(lambda url, **kw: chat_reply("1|||再见"))
        stats = self.tr.translate(cues, part_path=part)
        self.assertEqual(cues[0].target, "你好")
        self.assertEqual(cues[1].target, "再见")
        self.assertEqual(stats["translated"], 2)


class GoogleEngineTests(unittest.TestCase):
    """谷歌优先：命中的直接用，缺的/可疑的才交给大模型。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = Database(self.root / "t.db")
        self.settings = Settings(self.db)
        self.settings.update({
            "sub_llm_base": "https://api.example.com/v1",
            "sub_llm_key": "k",
            "sub_llm_model": "m",
            "sub_trans_engine": "google",
            "sub_trans_review": "off",
            "sub_trans_workers": "2",
            "sub_batch_lines": "10",
        })
        self.settings.reload()
        self.tr = SubtitleTranslator(self.db, self.settings)
        self.llm_calls = []

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    @staticmethod
    def gtx(text: str) -> FakeResponse:
        return FakeResponse(200, [[[text, "src", None, None, 10]], None, "en"])

    def _session(self, get_handler, llm_text="1|||走开"):
        def post(url, **kwargs):
            self.llm_calls.append(kwargs["json"]["messages"][1]["content"])
            return chat_reply(llm_text)

        fake = mock.Mock()
        fake.get.side_effect = get_handler
        fake.post.side_effect = post
        self.tr.session = fake
        return fake

    def test_google_hit_skips_llm_for_good_lines(self):
        def get(url, **kwargs):
            return self.gtx("你好") if kwargs["params"]["q"] == "Hello" else self.gtx("")

        self._session(get)
        cues = [Cue(1, 0, 1000, "Hello"), Cue(2, 1000, 2000, "Go away")]
        stats = self.tr.translate(cues)
        self.assertEqual(cues[0].target, "你好")
        self.assertEqual(cues[1].target, "走开")
        self.assertEqual(stats["google"], 1)
        self.assertEqual(stats["llm"], 1)
        self.assertEqual(len(self.llm_calls), 1)          # 只有缺口那句发了大模型
        self.assertNotIn("Hello", self.llm_calls[0])

    def test_google_echo_is_suspect_and_gets_reviewed(self):
        def get(url, **kwargs):
            return self.gtx(kwargs["params"]["q"])        # 原样返回英文 = 可疑

        self._session(get, llm_text="1|||早上好")
        cues = [Cue(1, 0, 1000, "Good morning")]
        stats = self.tr.translate(cues)
        self.assertEqual(cues[0].target, "早上好")
        self.assertEqual(stats["llm"], 1)
        self.assertIn("Good morning", self.llm_calls[0])

    def test_google_429_cools_down_and_falls_back(self):
        def get(url, **kwargs):
            return FakeResponse(429)

        self._session(get)
        cues = [Cue(1, 0, 1000, "Go away")]
        stats = self.tr.translate(cues)
        self.assertEqual(cues[0].target, "走开")
        self.assertEqual(stats["llm"], 1)
        self.assertFalse(self.tr.google_available())      # 端点进冷却，下一句不再撞墙


class CueBuildTests(unittest.TestCase):
    """词级时间戳拼行：静音断开、单行限长，避免字幕挂在画面上不走。"""

    class W:
        def __init__(self, start, end, word):
            self.start, self.end, self.word = start, end, word

    def _words(self, items):
        return [self.W(s, e, w) for s, e, w in items]

    def test_gap_splits_cues(self):
        words = self._words([(0.0, 0.5, " Hello"), (0.6, 1.0, " there."),
                             (8.0, 8.5, " Bye"), (8.6, 9.0, " now.")])
        cues = subtitles.cues_from_words(words)
        self.assertEqual(len(cues), 2)
        self.assertEqual(cues[0].text, "Hello there.")
        self.assertEqual(cues[0].end, 1000)
        self.assertEqual(cues[1].start, 8000)

    def test_long_segment_is_split(self):
        words = self._words([(i * 3.0, i * 3.0 + 2.8, f" word{i}") for i in range(6)])
        cues = subtitles.cues_from_words(words, max_seconds=7.0)
        self.assertGreater(len(cues), 1)
        self.assertTrue(all(c.end - c.start <= 7200 for c in cues))

    def test_char_limit_splits_cjk(self):
        words = self._words([(i * 0.3, i * 0.3 + 0.3, "字") for i in range(60)])
        cues = subtitles.cues_from_words(words, max_chars=20)
        self.assertTrue(all(len(c.text) <= 20 for c in cues))

    def test_clamp_cues_trims_lingering_line(self):
        cues = [Cue(1, 7320, 170980, "都不用像以前那样打过来")]
        subtitles.clamp_cues(cues)
        self.assertLess(cues[0].end - cues[0].start, 11000)

    def test_clamp_cues_respects_next_cue(self):
        cues = [Cue(1, 0, 30000, "Hello"), Cue(2, 5000, 6000, "Bye")]
        subtitles.clamp_cues(cues)
        self.assertLessEqual(cues[0].end, 5000)


class LocalAsrTests(unittest.TestCase):
    """本地 faster-whisper 分支：引擎决策、免 Key 可用、时间戳来自模型。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = Database(self.root / "s.db")
        self.settings = Settings(self.db)
        self.tr = SubtitleTranslator(self.db, self.settings)
        self.video = self.root / "v.mp4"
        self.video.write_bytes(b"x")

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def test_engine_kind_prefers_local_when_installed(self):
        with mock.patch.object(SubtitleTranslator, "local_installed", return_value=True):
            self.assertEqual(self.tr.engine_kind({"engine": "auto", "base": "https://x/v1"}), "local")
        with mock.patch.object(SubtitleTranslator, "local_installed", return_value=False):
            self.assertEqual(
                self.tr.engine_kind({"engine": "auto", "base": "https://api.deepseek.com/v1"}),
                "deepseek")
            self.assertEqual(
                self.tr.engine_kind({"engine": "auto", "base": "https://asr.example.com/v1"}),
                "openai")

    def test_explicit_engine_wins(self):
        with mock.patch.object(SubtitleTranslator, "local_installed", return_value=True):
            self.assertEqual(self.tr.engine_kind({"engine": "openai", "base": "x"}), "openai")

    def test_local_ready_without_any_key(self):
        self.settings.update({"sub_asr_engine": "local", "sub_asr_base": "", "sub_asr_key": ""})
        self.settings.reload()
        with mock.patch.object(SubtitleTranslator, "local_installed", return_value=True):
            self.assertTrue(self.tr.asr_ready())
        with mock.patch.object(SubtitleTranslator, "local_installed", return_value=False):
            self.assertFalse(self.tr.asr_ready())

    def test_local_model_present_detects_snapshot(self):
        model_dir = SubtitleTranslator.local_dir() / "models--Systran--faster-whisper-small"
        created = not model_dir.exists()
        model_dir.mkdir(parents=True, exist_ok=True)
        (model_dir / "model.bin").write_bytes(b"x")
        try:
            self.assertTrue(self.tr.local_model_present("small"))
        finally:
            if created:
                import shutil
                shutil.rmtree(model_dir, ignore_errors=True)

    def test_transcribe_local_uses_model_timestamps(self):
        class Seg:
            def __init__(self, start, end, text):
                self.start, self.end, self.text = start, end, text

        class Info:
            language = "en"
            duration = 10.0

        class Model:
            def transcribe(self, path, **kwargs):
                self.path = path
                self.kwargs = kwargs
                return iter([Seg(0.2, 2.0, " Hello there."), Seg(2.4, 4.0, " Where to?")]), Info()

        model = Model()
        seen = []
        fake_audio = object()
        with mock.patch.object(SubtitleTranslator, "local_installed", return_value=True), \
             mock.patch.object(SubtitleTranslator, "_load_local_model", return_value=model), \
             mock.patch("app.subtitles.extract_audio", side_effect=lambda v, t, *a, **k: (Path(t).write_bytes(b"wav"), True)[1]), \
             mock.patch("app.subtitles.read_wav_float32", return_value=fake_audio), \
             mock.patch("app.subtitles.probe_duration", return_value=10.0):
            cues = self.tr.transcribe_local(self.video, {"local_model": "small", "lang": ""},
                                            progress=lambda r, n, m: seen.append(n))
        self.assertEqual([c.text for c in cues], ["Hello there.", "Where to?"])
        self.assertEqual((cues[0].start, cues[0].end), (200, 2000))
        self.assertEqual([c.index for c in cues], [1, 2])
        self.assertIs(model.path, fake_audio)  # 喂 numpy 数组，绕开 pyav
        self.assertEqual(model.kwargs.get("language"), None)
        self.assertTrue(seen)

    def test_no_speech_reports_empty_kind(self):
        """纯音乐/无声：没有字幕行时报 empty（语言标签不可信，别当失败）。"""
        class Info:
            language = "ko"
            duration = 10.0

        class Model:
            def transcribe(self, path, **kwargs):
                return iter([]), Info()

        with mock.patch.object(SubtitleTranslator, "local_installed", return_value=True), \
             mock.patch.object(SubtitleTranslator, "_load_local_model", return_value=Model()), \
             mock.patch("app.subtitles.extract_audio", side_effect=lambda v, t, *a, **k: (Path(t).write_bytes(b"wav"), True)[1]), \
             mock.patch("app.subtitles.read_wav_float32", return_value=object()), \
             mock.patch("app.subtitles.probe_duration", return_value=10.0):
            with self.assertRaises(subtitles.SubtitleError) as ctx:
                self.tr.transcribe_local(self.video, {"local_model": "small", "lang": ""})
        self.assertEqual(ctx.exception.kind, "empty")
        self.assertIn("未检测到人声", str(ctx.exception))
        self.assertNotIn("ko", str(ctx.exception))

    def test_read_wav_float32_decodes_and_downmixes(self):
        import numpy as np

        path = self.root / "a.wav"
        frames = np.array([1000, -1000, 30000, 30000], dtype="int16").reshape(-1, 2)
        with wave.open(str(path), "wb") as f:
            f.setnchannels(2)
            f.setsampwidth(2)
            f.setframerate(16000)
            f.writeframes(frames.tobytes())
        data = subtitles.read_wav_float32(path)
        self.assertEqual(data.dtype, np.float32)
        self.assertEqual(len(data), 2)
        self.assertAlmostEqual(float(data[0]), 0.0, places=4)
        self.assertGreater(float(data[1]), 0.0)



class SettingsScopeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "s.db")
        self.settings = Settings(self.db)

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def test_effective_reads_group_value_without_group_context(self):
        self.settings.update({"sub_llm_base": "https://api.deepseek.com/v1",
                              "sub_llm_model": "deepseek-flash",
                              "sub_llm_key": "sk-x"}, group="film")
        # H02：没有分区上下文时不再按字典序“借”其它分区的值——无 group 就是空；
        # 后台线程要显式传 group 才能读到分区配置。
        self.assertEqual(self.settings.get_effective("sub_llm_base"), "")
        self.assertEqual(self.settings.get_effective("sub_llm_base", group="film"),
                         "https://api.deepseek.com/v1")
        self.assertEqual(self.settings.get_effective("sub_llm_model", group="film"),
                         "deepseek-flash")
        self.assertEqual(self.settings.get_effective("sub_llm_key", group="film"), "sk-x")
        self.assertEqual(self.settings.get("sub_llm_base"), "")   # 普通 get 仍按分区语义

    def test_effective_prefers_global_then_any(self):
        self.settings.update({"sub_workers": "3"}, group="original")
        self.settings.update({"sub_workers": "2"})
        self.assertEqual(self.settings.get_effective("sub_workers"), "2")
        # H02：清空全局后就是空，不再回退到其它分区（"original" 的 "3"）。
        self.settings.update({"sub_workers": ""})
        self.assertEqual(self.settings.get_effective("sub_workers"), "")
        self.assertEqual(self.settings.get_effective("sub_workers", group="original"), "3")


class ManagerTests(unittest.TestCase):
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
        self.db.execute("INSERT INTO episodes(drama_id,ep,state,file_path,duration) VALUES(?,1,'done',?,120)",
                        (self.drama_id, str(self.video)))

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def test_zh_path_naming(self):
        self.assertEqual(zh_subtitle_path(self.video).name, "Show.S01E01.zh.srt")

    def test_enqueue_dedupes_and_skips_existing_subtitle(self):
        self.assertTrue(self.manager.enqueue_episode(self.drama_id, 1, str(self.video)))
        self.assertFalse(self.manager.enqueue_episode(self.drama_id, 1, str(self.video)))
        self.assertEqual(self.db.subtitle_counts()["queued"], 1)
        self.db.update_subtitle_job(self.db.next_queued_subtitle_job()["id"], state="done")
        zh_subtitle_path(self.video).write_text("1\n00:00:00,000 --> 00:00:01,000\n你好\n",
                                                encoding="utf-8")
        self.assertFalse(self.manager.enqueue_episode(self.drama_id, 1, str(self.video)))

    def test_pending_excludes_queued_and_subtitled(self):
        self.assertEqual(len(self.manager.pending_episodes()), 1)
        self.manager.enqueue_episode(self.drama_id, 1, str(self.video))
        self.assertEqual(len(self.manager.pending_episodes()), 0)

    def test_bulk_enqueue_scans_each_folder_once(self):
        """批量入队不能按集数扫描目录：几千集时每集两次 stat 会把接口拖到超时。"""
        for n in range(2, 41):
            video = self.video.parent / f"Show.S01E{n:02d}.mp4"
            video.write_bytes(b"fake")
            self.db.execute(
                "INSERT INTO episodes(drama_id,ep,state,file_path,duration) VALUES(?,?, 'done',?,120)",
                (self.drama_id, n, str(video)),
            )
        calls = []
        real_scandir = subtitles.os.scandir

        def counting_scandir(path):
            calls.append(str(path))
            return real_scandir(path)

        with mock.patch.object(subtitles.os, "scandir", counting_scandir):
            rows = self.manager.pending_episodes()
            self.assertEqual(len(rows), 40)
            self.assertEqual(len(calls), 1, "同一个目录只应列举一次")
            queued, _ = self.manager.enqueue()
        self.assertEqual(queued, 40)
        self.assertEqual(self.db.subtitle_counts()["queued"], 40)
        # 再点一次：全部已在队列，不应重复入队
        again, _ = self.manager.enqueue()
        self.assertEqual(again, 0)
        self.assertEqual(self.db.subtitle_counts()["queued"], 40)

    def test_pending_count_sql_matches_exact_when_consistent(self):
        """纯 SQL 计数（轮询用）与逐集检查的口径在数据一致时应完全相等。"""
        for n in range(2, 11):
            video = self.video.parent / f"Show.S01E{n:02d}.mp4"
            video.write_bytes(b"fake")
            self.db.execute(
                "INSERT INTO episodes(drama_id,ep,state,file_path,duration) VALUES(?,?, 'done',?,120)",
                (self.drama_id, n, str(video)),
            )
        self.assertEqual(self.db.subtitle_pending_count(), len(self.manager.pending_episodes()))
        self.manager.enqueue()
        self.assertEqual(self.db.subtitle_pending_count(), 0)
        self.assertEqual(len(self.manager.pending_episodes()), 0)

    def test_bulk_enqueue_does_not_requeue_running_job(self):
        """批量入队走 ON CONFLICT：正在跑的任务不能被重置回 queued，否则同一集会被反复重做。"""
        job_id = self.db.enqueue_subtitle_job(self.drama_id, 1, str(self.video))
        self.assertTrue(job_id)
        row = self.db.query_one("SELECT id FROM subtitle_jobs WHERE drama_id=? AND ep=1",
                               (self.drama_id,))
        self.db.update_subtitle_job(int(row["id"]), state="running")
        queued = self.db.enqueue_subtitle_jobs([(self.drama_id, 1, str(self.video))])
        self.assertEqual(queued, 0)
        self.assertEqual(
            self.db.query_one("SELECT state FROM subtitle_jobs WHERE id=?", (int(row["id"]),))["state"],
            "running",
        )

    def test_retry_moves_failed_back_to_queue(self):
        self.manager.enqueue_episode(self.drama_id, 1, str(self.video))
        job_id = int(self.db.next_queued_subtitle_job()["id"])
        self.db.update_subtitle_job(job_id, state="failed")
        self.assertEqual(self.manager.retry(job_id), 1)
        self.assertEqual(self.db.subtitle_counts()["queued"], 1)

    def test_claim_next_job_is_exclusive(self):
        self.manager.enqueue_episode(self.drama_id, 1, str(self.video))
        first = self.db.claim_next_subtitle_job()
        second = self.db.claim_next_subtitle_job()
        self.assertIsNotNone(first)
        self.assertIsNone(second)
        self.assertEqual(self.db.subtitle_counts()["running"], 1)

    def test_avg_seconds_from_finished_jobs(self):
        self.manager.enqueue_episode(self.drama_id, 1, str(self.video))
        job_id = int(self.db.next_queued_subtitle_job()["id"])
        self.db.update_subtitle_job(job_id, state="done",
                                    started_at="2026-12-03 21:00:00",
                                    finished_at="2026-12-03 21:01:30")
        self.assertAlmostEqual(self.db.subtitle_avg_seconds(), 90.0, places=0)

    def test_enqueue_dedupes_by_video_path(self):
        """同一文件被两部剧引用时，只排一个任务（防止一个文件被反复识别）。"""
        other_id, _, _ = self.db.upsert_card({
            "site_id": "ph_z2", "module": "ph_creator", "title": "Show 2",
            "url": "https://x.example.com/view_video.php?viewkey=z2",
            "total_ep": 1, "tags": [], "badges": [], "source": "ph",
        })
        self.assertTrue(self.manager.enqueue_episode(self.drama_id, 1, str(self.video)))
        self.assertFalse(self.manager.enqueue_episode(other_id, 1, str(self.video)))
        self.assertEqual(self.db.subtitle_counts()["queued"], 1)

    def test_jobs_page_filters_searches_and_clears(self):
        """队列分页：按状态/标题过滤，计数正确，清理只动已结束任务。"""
        other_video = self.root / "Other" / "Other.S01E01.mp4"
        other_video.parent.mkdir(parents=True, exist_ok=True)
        other_video.write_bytes(b"fake")
        other_id, _, _ = self.db.upsert_card({
            "site_id": "ph_z3", "module": "ph_creator", "title": "别的剧",
            "url": "https://x.example.com/view_video.php?viewkey=z3",
            "total_ep": 1, "tags": [], "badges": [], "source": "ph",
        })
        self.db.execute("INSERT INTO episodes(drama_id,ep,state,file_path,duration) VALUES(?,1,'done',?,120)",
                        (other_id, str(other_video)))
        self.manager.enqueue_episode(self.drama_id, 1, str(self.video))
        self.manager.enqueue_episode(other_id, 1, str(other_video))
        jobs = self.db.subtitle_jobs_page()
        self.assertEqual(len(jobs), 2)
        self.db.update_subtitle_job(int(jobs[0]["id"]), state="done")
        self.assertEqual(len(self.db.subtitle_jobs_page(state="done")), 1)
        self.assertEqual(self.db.subtitle_jobs_count(state="done"), 1)
        self.assertEqual(self.db.subtitle_jobs_count(state="queued"), 1)
        hit = self.db.subtitle_jobs_page(q="别的剧")
        self.assertEqual(len(hit), 1)
        self.assertEqual(hit[0]["drama_title"], "别的剧")
        self.assertEqual(self.db.subtitle_jobs_page(limit=1)[0]["state"], "queued")
        cleared = self.db.clear_subtitle_jobs(["done"])
        self.assertEqual(cleared, 1)
        self.assertEqual(self.db.subtitle_counts()["done"], 0)
        self.assertEqual(self.db.subtitle_counts()["queued"], 1)

    def test_process_skips_when_subtitle_already_exists(self):
        """字幕已在 → 非强制直接 done 跳过，不会再花钱识别一遍。"""
        zh_subtitle_path(self.video).write_text(
            "1\n00:00:00,000 --> 00:00:01,000\n你好\n", encoding="utf-8")
        # 直接建任务行（manager.enqueue_episode 非强制时见 .zh.srt 就拒绝入队，
        # 这里要测的是 _process 内部的幂等捷径）。
        self.assertTrue(self.db.enqueue_subtitle_job(
            self.drama_id, 1, str(self.video), force=True))
        job = dict(self.db.next_queued_subtitle_job())
        with mock.patch("app.subtitles.list_subtitle_streams") as streams:
            self.manager._process(job)
        streams.assert_not_called()
        saved = self.db.get_subtitle_job(job["id"])
        self.assertEqual(saved["state"], "done")
        self.assertIn("已存在中文字幕", str(saved["message"]))

    def test_process_force_redoes_when_subtitle_already_exists(self):
        """E01：强制重做时字幕已在也不许直接 done，要重新生成。"""
        zh_subtitle_path(self.video).write_text(
            "1\n00:00:00,000 --> 00:00:01,000\n旧字幕\n", encoding="utf-8")
        self.manager.enqueue_episode(self.drama_id, 1, str(self.video), force=True)
        job = dict(self.db.next_queued_subtitle_job())
        streams = [{"index": 2, "codec": "subrip", "language": "zh", "title": ""}]
        zh_srt = ("1\n00:00:01,000 --> 00:00:03,500\n你好呀。\n\n"
                  "2\n00:00:04,200 --> 00:00:06,000\n你要去哪里？\n")

        def fake_extract(video, index, target):
            target.write_text(zh_srt, encoding="utf-8")
            return True

        with mock.patch("app.subtitles.list_subtitle_streams", return_value=streams), \
             mock.patch("app.subtitles.extract_stream", side_effect=fake_extract):
            self.manager._process(job)
        body = zh_subtitle_path(self.video).read_text(encoding="utf-8")
        self.assertNotIn("旧字幕", body)
        self.assertIn("你好呀", body)
        saved = self.db.get_subtitle_job(job["id"])
        self.assertEqual(saved["state"], "done")

    def test_nospeech_pair_is_not_requeued(self):
        """跳过为「无人声」的集，普通入队不再抓它；强制才重做。"""
        self.manager.enqueue_episode(self.drama_id, 1, str(self.video))
        job_id = int(self.db.next_queued_subtitle_job()["id"])
        self.db.update_subtitle_job(job_id, state="skipped", error="nospeech")
        self.assertEqual(len(self.manager.pending_episodes()), 0)
        self.assertFalse(self.manager.enqueue_episode(self.drama_id, 1, str(self.video)))
        self.assertEqual(len(self.manager.pending_episodes(force=True)), 1)
        self.assertTrue(self.manager.enqueue_episode(self.drama_id, 1, str(self.video), force=True))

    def test_process_fails_cleanly_without_any_subtitle_source(self):
        self.manager.enqueue_episode(self.drama_id, 1, str(self.video))
        job = dict(self.db.next_queued_subtitle_job())
        # 云端没配、本地引擎也当作没装 → 走「什么源都没有」的提示
        self.settings.update({"sub_llm_base": "", "sub_llm_key": "",
                              "sub_asr_engine": "openai"})
        self.settings.reload()
        with mock.patch("app.subtitles.list_subtitle_streams", return_value=[]):
            with self.assertRaises(subtitles.SubtitleError) as ctx:
                self.manager._process(job)
        self.assertIn("没有文本字幕", str(ctx.exception))
        self.assertIn("语音识别", str(ctx.exception))

    def test_process_writes_only_chinese_srt(self):
        self.manager.enqueue_episode(self.drama_id, 1, str(self.video))
        job = dict(self.db.next_queued_subtitle_job())
        streams = [{"index": 2, "codec": "subrip", "language": "en", "title": ""}]
        other = self.video.parent / "Show.S01E01.en.srt"
        other.write_text("x", encoding="utf-8")

        def fake_extract(video, index, target):
            target.write_text(SRT, encoding="utf-8")
            return True

        self.manager.translator.session = mock.Mock()
        self.manager.translator.session.post.return_value = chat_reply(
            "1|||你好\n2|||你要去哪里？"
        )
        with mock.patch("app.subtitles.list_subtitle_streams", return_value=streams), \
             mock.patch("app.subtitles.extract_stream", side_effect=fake_extract):
            self.manager._process(job)
        target = zh_subtitle_path(self.video)
        self.assertTrue(target.is_file())
        body = target.read_text(encoding="utf-8")
        self.assertIn("你好", body)
        self.assertIn("你要去哪里", body)
        # E03：同名英文字幕必须保留，生成 .zh.srt 不得删除其它语言字幕。
        self.assertTrue(other.exists())
        self.assertEqual(other.read_text(encoding="utf-8"), "x")
        saved = self.db.get_subtitle_job(job["id"])
        self.assertEqual(saved["state"], "done")
        self.assertEqual(int(saved["total_cues"]), 2)


if __name__ == "__main__":
    unittest.main()
