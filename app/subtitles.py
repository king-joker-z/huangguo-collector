"""字幕流水线：抽出视频内嵌字幕（没有就语音识别）→ 大模型译成中文 → 只写 .zh.srt。

设计要点：
- 队列落库（subtitle_jobs），进程重启不丢；失败可重试，可取消，可暂停。
- 翻译按句批量走 OpenAI 兼容接口，带限流退避、超时重试、长度截断自动拆分、
  回显（模型偷懒照抄原文）检测与单独重翻、跨集译文缓存（subtitle_tm）。
- 进度写到任务行（stage / done_cues / total_cues / message），前端轮询即可。
- 每条影片只写一个字幕文件：``<视频同名>.zh.srt``，其它语言字幕一律不动；
  抽出来的原字幕都在临时目录，用完删除。
- 部分句子翻译失败时任务判 partial/failed（不是 done），可重试补翻。
"""
from __future__ import annotations

import hashlib
import gc
import json
import logging
import os
import random
import re
import shutil
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

import requests

from .config import DATA_DIR, TMP_DIR, module_group
from .db import Database, now_str
from .groupctx import reset_group, set_group
from .heavy import acquire_heavy, release_heavy
from .settings import Settings

logger = logging.getLogger("app.subtitles")

CREATE_NO_WINDOW = 0x08000000
NO_WINDOW = CREATE_NO_WINDOW if os.name == "nt" else 0

TEXT_CODECS = {"subrip", "srt", "ass", "ssa", "mov_text", "webvtt", "text", "microdvd"}
CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
LETTER_RE = re.compile(r"[^\W\d_]", re.UNICODE)
TAG_RE = re.compile(r"<[^>]{1,20}>|\{\\[^}]{1,40}\}")
TIME_RE = re.compile(r"(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})")
NUM_LINE_RE = re.compile(r"^\s*[\[\(]?(\d{1,4})[\]\)]?\s*(?:\|\|\||\t|[:：]|\s-\s|\.|\))\s*(.*)$")

# 免费谷歌翻译端点（按顺序试；被 429/验证码页拦就冷却 10 分钟）
GOOGLE_TRANS_URLS = (
    "https://translate.googleapis.com/translate_a/single",
    "https://translate.google.com/translate_a/single",
    "https://clients5.google.com/translate_a/t",
)

# 本地语音识别（faster-whisper，CPU int8，免费离线，带时间戳）
LOCAL_MODEL_CHOICES = ("tiny", "base", "small", "medium", "large-v3")
LOCAL_MODEL_HINT = {
    "tiny": "~75MB，最慢最不准，只适合试水",
    "base": "~145MB，快，中文一般",
    "small": "~480MB，中文可用，默认",
    "medium": "~1.5GB，更准，慢 2-3 倍",
    "large-v3": "~3GB，最准，很吃 CPU",
}
_MODEL_CACHE: dict[str, object] = {}
_MODEL_USED: dict[str, float] = {}
_MODEL_LOCK = threading.Lock()
# 本地识别模型常驻 0.5–3GB 内存；字幕队列空下来一段时间后释放，别和 Emby 抢 NAS 内存。
MODEL_IDLE_SECONDS = 15 * 60


def _unload_idle_models(keep: str = "") -> None:
    """释放长时间没用的本地模型（调用方须持有 _MODEL_LOCK）。"""
    now = time.time()
    for key in [k for k in _MODEL_CACHE if k != keep]:
        if now - _MODEL_USED.get(key, 0) < MODEL_IDLE_SECONDS:
            continue
        _MODEL_CACHE.pop(key, None)
        _MODEL_USED.pop(key, None)
        logger.info("本地识别模型 %s 已闲置 %.0f 分钟，释放内存", key, MODEL_IDLE_SECONDS / 60)
        gc.collect()


class SubtitleError(RuntimeError):
    """kind: rate_limit（限流/网络，可重试）| config（Key/地址问题，需人工）| other。"""

    def __init__(self, message: str, kind: str = "other"):
        super().__init__(message)
        self.kind = kind


class CanceledError(RuntimeError):
    pass


# --------------------------------------------------------------------- SRT 基础
@dataclass
class Cue:
    index: int
    start: int          # 毫秒
    end: int
    text: str
    target: str = ""
    status: str = "pending"   # pending | ok | cached | skipped | echo | failed
    via: str = ""             # google | llm（这句译文最终来自谁）


def _to_ms(hour: str, minute: str, second: str, frac: str) -> int:
    ms = int(frac.ljust(3, "0")[:3])
    return ((int(hour) * 60 + int(minute)) * 60 + int(second)) * 1000 + ms


def _from_ms(value: int) -> str:
    value = max(0, int(value))
    hour, rest = divmod(value, 3600 * 1000)
    minute, rest = divmod(rest, 60 * 1000)
    second, ms = divmod(rest, 1000)
    return f"{hour:02d}:{minute:02d}:{second:02d},{ms:03d}"


def parse_srt(text: str) -> list[Cue]:
    """容错解析：编号缺失、时间轴用点号、BOM、多余空行都能吃。"""
    raw = str(text or "").lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    cues: list[Cue] = []
    for block in re.split(r"\n{2,}", raw.strip()):
        lines = [line for line in block.split("\n")]
        if not lines:
            continue
        time_index = -1
        for i, line in enumerate(lines):
            if "-->" in line:
                time_index = i
                break
        if time_index < 0:
            continue
        match = TIME_RE.findall(lines[time_index])
        if len(match) < 2:
            continue
        start = _to_ms(*match[0])
        end = _to_ms(*match[1])
        body = "\n".join(lines[time_index + 1:]).strip()
        if not body:
            continue
        cues.append(Cue(index=len(cues) + 1, start=start, end=end, text=body))
    return cues


def format_srt(cues: list[Cue]) -> str:
    parts = []
    for i, cue in enumerate(cues, start=1):
        body = (cue.target or cue.text).strip() or " "
        parts.append(
            f"{i}\n{_from_ms(cue.start)} --> {_from_ms(cue.end)}\n{body}\n"
        )
    return "\n".join(parts)


def plain_text(text: str) -> str:
    return TAG_RE.sub("", str(text or "")).replace("&nbsp;", " ").strip()


def has_letters(text: str) -> bool:
    return bool(LETTER_RE.search(plain_text(text)))


def is_chinese(text: str) -> bool:
    body = plain_text(text)
    letters = [ch for ch in body if LETTER_RE.match(ch) or CJK_RE.match(ch)]
    if not letters:
        return False
    return len(CJK_RE.findall(body)) / len(letters) >= 0.35


def plan_batches(cues: list[Cue], max_lines: int = 20, max_chars: int = 1200) -> list[list[Cue]]:
    batches: list[list[Cue]] = []
    current: list[Cue] = []
    chars = 0
    for cue in cues:
        length = len(plain_text(cue.text))
        if current and (len(current) >= max_lines or chars + length > max_chars):
            batches.append(current)
            current, chars = [], 0
        current.append(cue)
        chars += length
    if current:
        batches.append(current)
    return batches


def parse_numbered(text: str, expected: int) -> dict[int, str]:
    """解析模型返回：支持 `1|||译文`、`1. 译文`、JSON 数组、纯行对齐。"""
    raw = str(text or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```[a-zA-Z]*\n?", "", raw)
        raw = re.sub(r"\n?```$", "", raw).strip()
    result: dict[int, str] = {}
    if raw.startswith("[") or raw.startswith("{"):
        try:
            data = json.loads(raw)
            if isinstance(data, dict):
                data = data.get("lines") or data.get("subtitles") or []
            if isinstance(data, list):
                for pos, item in enumerate(data, start=1):
                    if isinstance(item, dict):
                        idx = int(item.get("id") or item.get("index") or pos)
                        val = str(item.get("text") or item.get("target") or "").strip()
                    else:
                        idx, val = pos, str(item).strip()
                    if val:
                        result[idx] = val
                if result:
                    return result
        except (ValueError, TypeError) as exc:
            # B13：字幕轨返回的 JSON 结构异常时会落到纯文本解析，这里留痕便于定位。
            logger.debug("字幕 JSON 解析失败，回退纯文本解析: %s: %s",
                         type(exc).__name__, exc)
    lines = [line for line in raw.splitlines() if line.strip()]
    numbered = {}
    for line in lines:
        match = NUM_LINE_RE.match(line)
        if match:
            numbered[int(match.group(1))] = match.group(2).strip()
    if numbered and len(numbered) >= max(1, expected // 2):
        return numbered
    if len(lines) == expected and not numbered:
        return {i: line.strip() for i, line in enumerate(lines, start=1)}
    return numbered or {}


# --------------------------------------------------------------------- 媒体探测
def _ffmpeg() -> str:
    return shutil.which("ffmpeg") or "ffmpeg"


def _ffprobe() -> str:
    found = shutil.which("ffprobe")
    if found:
        return found
    candidate = Path(_ffmpeg()).parent / "ffprobe.exe"
    return str(candidate) if candidate.exists() else "ffprobe"


def probe_duration(video: Path) -> float:
    try:
        proc = subprocess.run(
            [_ffprobe(), "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(video)],
            capture_output=True, text=True, timeout=120, creationflags=NO_WINDOW,
        )
        return float(str(proc.stdout).strip() or 0)
    except (ValueError, OSError, subprocess.SubprocessError):
        return 0.0


def list_subtitle_streams(video: Path) -> list[dict]:
    """返回可抽成文本的字幕流；图形字幕（pgs/dvdsub）不支持，直接忽略。"""
    try:
        proc = subprocess.run(
            [_ffprobe(), "-v", "error", "-select_streams", "s",
             "-show_entries", "stream=index,codec_name:stream_tags=language,title",
             "-of", "json", str(video)],
            capture_output=True, text=True, timeout=120, creationflags=NO_WINDOW,
        )
        data = json.loads(proc.stdout or "{}")
    except (ValueError, OSError, subprocess.SubprocessError):
        return []
    streams = []
    for stream in data.get("streams") or []:
        codec = str(stream.get("codec_name") or "").lower()
        if codec not in TEXT_CODECS:
            continue
        tags = stream.get("tags") or {}
        streams.append({
            "index": int(stream.get("index") or 0),
            "codec": codec,
            "language": str(tags.get("language") or "").lower(),
            "title": str(tags.get("title") or ""),
        })
    return streams


def extract_stream(video: Path, stream_index: int, target: Path) -> bool:
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        proc = subprocess.run(
            [_ffmpeg(), "-y", "-v", "error", "-i", str(video),
             "-map", f"0:{stream_index}", "-c:s", "srt", str(target)],
            capture_output=True, text=True, timeout=600, creationflags=NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("抽字幕失败 %s：%s", video.name, exc)
        return False
    return proc.returncode == 0 and target.exists() and target.stat().st_size > 0


def read_wav_float32(path: Path):
    """读 16k 单声道 s16 的 wav 成 numpy 数组。

    faster-whisper 传路径时会走 pyav（av.open(..., metadata_errors=...)），
    av/pyav 版本一错位就整个识别失败；我们自己用 ffmpeg 抽好的 wav 直接喂数组，
    绕开 pyav，既稳又省一次解码。
    """
    import wave

    import numpy as np

    with wave.open(str(path), "rb") as f:
        channels = f.getnchannels()
        width = f.getsampwidth()
        rate = f.getframerate()
        raw = f.readframes(f.getnframes())
    if width != 2:
        raise SubtitleError(f"音频位深不是 16bit（{width * 8}bit），无法直接识别", "other")
    if rate != 16000:
        raise SubtitleError(f"音频采样率不是 16k（{rate}），无法直接识别", "other")
    data = np.frombuffer(raw, dtype=np.int16).astype("float32") / 32768.0
    if channels > 1:
        data = data.reshape(-1, channels).mean(axis=1)
    return data


def extract_audio(video: Path, target: Path, start: float = 0, duration: float = 0,
                  fmt: str = "mp3") -> bool:
    target.parent.mkdir(parents=True, exist_ok=True)
    cmd = [_ffmpeg(), "-y", "-v", "error"]
    if start:
        cmd += ["-ss", f"{start:.3f}"]
    if duration:
        cmd += ["-t", f"{duration:.3f}"]
    cmd += ["-i", str(video), "-vn", "-ac", "1", "-ar", "16000"]
    if fmt == "wav":
        cmd += ["-c:a", "pcm_s16le", "-f", "wav", str(target)]
    else:
        cmd += ["-c:a", "libmp3lame", "-b:a", "48k", str(target)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=1800,
                              creationflags=NO_WINDOW)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("抽音轨失败 %s：%s", video.name, exc)
        return False
    return proc.returncode == 0 and target.exists() and target.stat().st_size > 1024


# ------------------------------------------------------- 词级时间戳 → 字幕行
def _join_words(parts: list[str]) -> str:
    text = ""
    for raw in parts:
        word = str(raw or "")
        if not word.strip():
            continue
        if not text:
            text = word.strip()
        elif word.startswith(" ") or text.endswith(" "):
            text += word
        elif CJK_RE.search(word) or CJK_RE.search(text[-1]):
            text += word.strip()
        else:
            text += " " + word.strip()
    return re.sub(r"\s{2,}", " ", text).strip()


def cues_from_words(words, max_chars: int = 42, max_seconds: float = 7.0,
                    gap: float = 1.0) -> list[Cue]:
    """把 whisper 的词级时间戳拼成一行行字幕。

    whisper 经常把隔着十几秒沉默的两句话塞进同一个 segment，直接用 segment
    的 start/end 会出现「话说完了字幕还挂着」。这里按词切：静音超过 ``gap``、
    单行超过 ``max_seconds`` 或字符数超过 ``max_chars`` 就断行。
    """
    lines: list[tuple[float, float, str]] = []
    buf: list[str] = []
    start = end = 0.0

    def flush() -> None:
        nonlocal buf, start, end
        if buf:
            text = _join_words(buf)
            if text:
                lines.append((start, end, text))
        buf = []
        start = end = 0.0

    for item in words:
        word = str(getattr(item, "word", "") or "")
        if not word.strip():
            continue
        w_start = float(getattr(item, "start", 0.0) or 0.0)
        w_end = float(getattr(item, "end", w_start) or w_start)
        w_end = max(w_end, w_start + 0.05)
        if not buf:
            buf, start, end = [word], w_start, w_end
            continue
        too_long = (w_start - end) >= gap or (w_end - start) > max_seconds
        too_wide = len(_join_words(buf)) + len(word.strip()) > max_chars
        if too_long or too_wide:
            flush()
            buf, start, end = [word], w_start, w_end
        else:
            buf.append(word)
            end = max(end, w_end)
    flush()
    # 单个字的碎片并回上一行（间隔 2 秒内），避免出现孤零零一个「都」
    merged: list[tuple[float, float, str]] = []
    for start_s, end_s, text in lines:
        if (merged and len(text) <= 1
                and start_s - merged[-1][1] <= 2.0
                and len(merged[-1][2]) + len(text) <= max_chars):
            prev = merged[-1]
            merged[-1] = (prev[0], max(prev[1], end_s), prev[2] + text)
        else:
            merged.append((start_s, end_s, text))
    return [Cue(index=i, start=int(s * 1000), end=int(e * 1000), text=t)
            for i, (s, e, t) in enumerate(merged, start=1)]


def clamp_cues(cues: list[Cue], max_seconds: float = 10.0) -> None:
    """保险：任何一行超过 ``max_seconds`` 就按字数收紧尾部，并避免压住下一行。"""
    for pos, cue in enumerate(cues):
        limit = max_seconds
        char_hint = max(1.5, min(limit, len(cue.text) * 0.32 + 0.8))
        if cue.end - cue.start > char_hint * 1000:
            cue.end = cue.start + int(min(char_hint, limit) * 1000)
        if pos + 1 < len(cues):
            nxt = cues[pos + 1].start
            if cue.end > nxt - 60:
                cue.end = max(cue.start + 400, nxt - 60)


# --------------------------------------------------------------------- 翻译器
class SubtitleTranslator:
    def __init__(self, db: Database, settings: Settings) -> None:
        self.db = db
        self.settings = settings
        self.session = requests.Session()
        self._g_lock = threading.Lock()
        self._g_cool: dict[str, float] = {}

    # ------------------------------------------------------------- configuration
    def config(self) -> dict:
        def pick(name: str, fallback: str = "") -> str:
            value = str(self.settings.get_effective(name) or "").strip()
            if value:
                return value
            return str(self.settings.get_effective(fallback) or "").strip() if fallback else ""
        return {
            "base": pick("sub_llm_base", "translate_llm_base").rstrip("/"),
            "key": pick("sub_llm_key", "translate_llm_key"),
            "model": pick("sub_llm_model", "translate_llm_model") or "gpt-4o-mini",
        }

    def ready(self) -> bool:
        if self.trans_conf()["engine"] == "google":
            return True
        conf = self.config()
        return bool(conf["base"] and conf["key"])

    def asr_config(self) -> dict:
        def pick(name: str, fallback: str, fallback2: str = "") -> str:
            value = str(self.settings.get_effective(name) or "").strip()
            if value:
                return value
            for other in (fallback, fallback2):
                if not other:
                    continue
                value = str(self.settings.get_effective(other) or "").strip()
                if value:
                    return value
            return ""
        # 语音识别留空时复用大模型那套地址/Key（OpenAI、硅基流动、Groq 都是同一入口）
        return {
            "engine": str(self.settings.get_effective("sub_asr_engine") or "auto").strip().lower(),
            "base": pick("sub_asr_base", "sub_llm_base", "translate_llm_base").rstrip("/"),
            "key": pick("sub_asr_key", "sub_llm_key", "translate_llm_key"),
            "model": str(self.settings.get_effective("sub_asr_model") or "").strip() or "whisper-1",
            "lang": str(self.settings.get_effective("sub_asr_lang") or "").strip(),
            "local_model": (str(self.settings.get_effective("sub_asr_local_model") or "").strip()
                            or "small"),
            "local_threads": str(self.settings.get_effective("sub_asr_threads") or "0").strip(),
            "local_workers": str(self.settings.get_effective("sub_asr_workers") or "2").strip(),
            "hf_mirror": str(self.settings.get_effective("sub_asr_hf_mirror") or "").strip(),
        }

    # ------------------------------------------------------------- 本地识别引擎
    @staticmethod
    def local_dir() -> Path:
        path = DATA_DIR / "models"
        path.mkdir(parents=True, exist_ok=True)
        return path

    @staticmethod
    def local_installed() -> bool:
        try:
            import importlib.util
            return importlib.util.find_spec("faster_whisper") is not None
        except Exception:
            return False

    def local_model_present(self, size: str) -> bool:
        name = str(size or "small")
        root = self.local_dir()
        for candidate in (root / f"models--Systran--faster-whisper-{name}",
                          root / f"faster-whisper-{name}",
                          root / name):
            if (candidate / "model.bin").exists():
                return True
        return False

    def engine_kind(self, conf: dict | None = None) -> str:
        """实际会用的引擎：local / openai / deepseek。"""
        conf = conf or self.asr_config()
        engine = conf.get("engine") or "auto"
        if engine in ("local", "openai", "deepseek"):
            return engine
        # auto：本地引擎装了就用本地（免费、离线、有时间戳）；否则看云端地址
        if self.local_installed():
            return "local"
        return "deepseek" if self._is_deepseek(conf["base"]) else "openai"

    def _load_local_model(self, size: str, mirror: str = "", progress=None,
                          threads: int = 0, workers: int = 1):
        size = str(size or "small")
        threads = int(threads or 0)
        if threads <= 0:
            # 多路并发时把 CPU 核数按路数切开，避免两个实例各抢满 16 核互相拖慢
            cpus = os.cpu_count() or 4
            threads = max(1, cpus // max(1, int(workers or 1)))
        cache_key = f"{size}/{threads}"
        with _MODEL_LOCK:
            cached = _MODEL_CACHE.get(cache_key)
            if cached is not None:
                _MODEL_USED[cache_key] = time.time()
                _unload_idle_models(keep=cache_key)
                return cached
            if not self.local_installed():
                raise SubtitleError(
                    "本地语音识别引擎未安装（缺 faster-whisper）。"
                    "请在镜像/环境里执行 pip install faster-whisper，"
                    "或把语音识别引擎改成云端接口", "config",
                )
            # 国内直连 huggingface.co 常失败，默认走镜像；模型落在 data/models 里，重装不重下
            endpoint = mirror or os.environ.get("HF_ENDPOINT") or "https://hf-mirror.com"
            os.environ["HF_ENDPOINT"] = endpoint
            present = self.local_model_present(size)
            if not present:
                logger.info("本地识别模型 %s 未下载，开始从 %s 拉取（首次会久一点）", size, endpoint)
                if progress:
                    progress(0.0, 0, f"首次使用，正在下载模型 {size}（{LOCAL_MODEL_HINT.get(size, '')}）")
            t0 = time.time()
            try:
                from faster_whisper import WhisperModel
            except Exception as exc:
                raise SubtitleError(f"加载 faster-whisper 失败：{exc}", "config") from exc
            try:
                model = WhisperModel(size, device="cpu", compute_type="int8",
                                     download_root=str(self.local_dir()),
                                     cpu_threads=int(threads or 0),
                                     local_files_only=False)
            except Exception as exc:
                raise SubtitleError(
                    f"加载本地识别模型 {size} 失败：{exc}（模型下载源可改 {endpoint}）", "config",
                ) from exc
            _MODEL_CACHE[cache_key] = model
            _MODEL_USED[cache_key] = time.time()
            logger.info("本地识别模型 %s 就绪，用时 %.1fs%s", size, time.time() - t0,
                        "" if present else "（含下载）")
            return model

    def asr_ready(self) -> bool:
        conf = self.asr_config()
        if self.engine_kind(conf) == "local":
            return self.local_installed()
        return bool(conf["base"] and conf["key"])

    def _is_deepseek(self, base: str) -> bool:
        return "deepseek.com" in str(base or "").lower()

    def _proxies(self):
        proxy = str(self.settings.get("proxy") or "").strip()
        return {"http": proxy, "https": proxy} if proxy else None

    def trans_conf(self) -> dict:
        engine = str(self.settings.get_effective("sub_trans_engine") or "google").strip().lower()
        if engine not in ("google", "llm"):
            engine = "google"
        review = str(self.settings.get_effective("sub_trans_review") or "suspect").strip().lower()
        if review not in ("off", "suspect", "all"):
            review = "suspect"
        try:
            workers = int(str(self.settings.get_effective("sub_trans_workers") or "4"))
        except (TypeError, ValueError):
            workers = 4
        return {"engine": engine, "review": review, "workers": max(1, min(8, workers))}

    # --------------------------------------------------- 谷歌免费翻译（逐句）
    def google_available(self) -> bool:
        now = time.monotonic()
        return any(now >= self._g_cool.get(url, 0.0) for url in GOOGLE_TRANS_URLS)

    @staticmethod
    def _join_google(payload) -> str:
        """兼容两种返回：gtx 的 [[[译文, 原文…], …], …] 和 clients5 的 [[译文, 语言], …]。"""
        if isinstance(payload, str):
            return payload.strip()
        if not isinstance(payload, list) or not payload:
            return ""
        head = payload[0]
        parts: list[str] = []
        if isinstance(head, list) and head and isinstance(head[0], list):
            for seg in head:
                if isinstance(seg, list) and seg and isinstance(seg[0], str):
                    parts.append(seg[0])
        elif isinstance(head, list) and head and isinstance(head[0], str):
            for item in payload:
                if isinstance(item, list) and item and isinstance(item[0], str):
                    parts.append(item[0])
        elif isinstance(head, str):
            parts.append(head)
        return "".join(parts).strip()

    def google_text(self, text: str) -> str:
        """单句走谷歌免费接口；端点被限流/拦截会冷却 10 分钟，返回空串交给大模型。"""
        source = str(text or "").strip()
        if not source:
            return ""
        proxies = self._proxies()
        errors: list[str] = []
        for url in GOOGLE_TRANS_URLS:
            if time.monotonic() < self._g_cool.get(url, 0.0):
                continue
            params = (
                {"client": "gtx", "sl": "auto", "tl": "zh-CN", "dt": "t", "q": source}
                if "translate_a/single" in url
                else {"client": "dict-chrome-ex", "sl": "auto", "tl": "zh-CN", "q": source}
            )
            try:
                response = self.session.get(url, params=params, timeout=15,
                                            proxies=proxies, allow_redirects=False)
            except requests.RequestException as exc:
                # 连不上（被墙/DNS 失败）也短暂冷却，否则每句都要白等 15 秒
                self._g_cool[url] = time.monotonic() + 60
                errors.append(f"{url} 连接失败 {exc}")
                continue
            location = str((getattr(response, "headers", None) or {}).get("location") or "")
            if response.status_code in (301, 302, 303, 307, 308) and "/sorry/" in location:
                self._g_cool[url] = time.monotonic() + 600
                errors.append(f"{url} 被 Google 验证码页拦截")
                continue
            if response.status_code == 429:
                self._g_cool[url] = time.monotonic() + 600
                errors.append(f"{url} 被限流 HTTP 429")
                continue
            if response.status_code >= 500:
                self._g_cool[url] = time.monotonic() + 60
                errors.append(f"{url} HTTP {response.status_code}")
                continue
            if response.status_code >= 400:
                errors.append(f"{url} HTTP {response.status_code}")
                continue
            try:
                payload = response.json()
            except ValueError:
                errors.append(f"{url} 返回非 JSON")
                continue
            out = self._join_google(payload)
            if out and out != source:
                return out
            if out == source:
                return ""   # 原样返回等于没翻，交大模型
            errors.append(f"{url} 返回空结果")
        if errors:
            logger.debug("谷歌翻译不可用：%s（%s）", errors[0], source[:40])
        return ""

    def google_batch(self, batch: list[Cue], workers: int = 4) -> dict[int, str]:
        """并发逐句调谷歌；返回 {批内序号: 译文}，缺的就是失败/原样返回。"""
        out: dict[int, str] = {}
        if not batch:
            return out
        if not self.google_available():
            return out

        def one(pos: int, cue: Cue) -> None:
            text = self.google_text(plain_text(cue.text))
            if text:
                with self._g_lock:
                    out[pos] = text

        pairs = list(enumerate(batch, start=1))
        with ThreadPoolExecutor(max_workers=max(1, min(int(workers or 4), len(batch)))) as pool:
            for _ in pool.map(lambda pair: one(*pair), pairs):
                pass
        return out

    @staticmethod
    def suspect_translation(source: str, draft: str) -> bool:
        """谷歌结果是否可疑：空、没中文、照抄原文、残留太多英文、长度离谱。"""
        body = str(draft or "").strip()
        if not body:
            return True
        if not is_chinese(body):
            return True
        if SubtitleTranslator._norm(body) == SubtitleTranslator._norm(source):
            return True
        latin = len(re.findall(r"[A-Za-z]", body))
        if latin >= max(16, len(body) // 3):
            return True
        ratio = len(body) / max(1, len(plain_text(source)))
        return ratio > 3.0 or ratio < 0.15

    # ---------------------------------------------------------------- chat 调用
    def _chat(self, messages: list[dict], max_tokens: int = 1500) -> tuple[str, str]:
        conf = self.config()
        if not conf["base"] or not conf["key"]:
            raise SubtitleError("字幕翻译的大模型接口未配置（地址 / API Key）", "config")
        url = conf["base"] if conf["base"].endswith("/chat/completions") else f"{conf['base']}/chat/completions"
        payload = {
            "model": conf["model"],
            "temperature": 0,
            "max_tokens": int(max_tokens),
            "messages": messages,
        }
        # DeepSeek V4.1 默认开思考模式，字幕逐句翻译要的是快和稳，显式关掉
        if self._is_deepseek(conf["base"]):
            payload["thinking"] = {"type": "disabled"}
        last: SubtitleError | None = None
        for attempt in range(4):
            try:
                response = self.session.post(
                    url, json=payload,
                    headers={"Authorization": f"Bearer {conf['key']}",
                             "Content-Type": "application/json"},
                    timeout=90, proxies=self._proxies(),
                )
            except requests.RequestException as exc:
                last = SubtitleError(f"大模型接口连接失败：{exc}", "rate_limit")
            else:
                if response.status_code in (401, 403):
                    raise SubtitleError("大模型 API Key 无效或无权限（HTTP 401/403）", "config")
                if response.status_code == 402:
                    raise SubtitleError("大模型账户余额不足（HTTP 402）", "config")
                if response.status_code == 429:
                    last = SubtitleError("大模型接口被限流（HTTP 429）", "rate_limit")
                elif response.status_code >= 500:
                    last = SubtitleError(f"大模型接口异常（HTTP {response.status_code}）", "rate_limit")
                elif response.status_code >= 400:
                    body = str(response.text or "")[:160]
                    raise SubtitleError(f"大模型接口拒绝请求（HTTP {response.status_code}）：{body}", "config")
                else:
                    try:
                        data = response.json()
                        choice = (data.get("choices") or [{}])[0]
                        text = str((choice.get("message") or {}).get("content") or "")
                        finish = str(choice.get("finish_reason") or "")
                    except (ValueError, KeyError, IndexError, TypeError) as exc:
                        raise SubtitleError("大模型返回格式异常", "other") from exc
                    text = text.strip()
                    # 中转站开思考时，推理 token 也算在 max_tokens 里，会被截成空正文
                    if finish == "length":
                        raise SubtitleError(
                            "大模型输出被截断（finish_reason=length）：正文为空" if not text
                            else "大模型输出被截断（finish_reason=length）", "truncated")
                    if not text:
                        last = SubtitleError("大模型返回空内容", "other")
                    else:
                        return text, finish
            if attempt < 3:
                time.sleep(min(20, (2 ** attempt) + random.uniform(0, 0.6)))
        raise last or SubtitleError("大模型调用失败", "rate_limit")

    # ------------------------------------------------------------- 单批翻译
    def _prompt(self, batch: list[Cue], glossary: str) -> list[dict]:
        system = (
            "你是专业影视字幕译者。用户给出编号台词，逐条译成简体中文。硬性要求：\n"
            "1) 输出行数必须与输入完全一致，每行格式严格为 `编号|||译文`，不要序号重复、不要空行、不要解释；\n"
            "2) 逐条对应，不合并、不拆分、不省略；口语保持口语，短句保持短句；\n"
            "3) 人名、品牌名保留原文或通用译名；语气词照译；纯符号/音乐记号原样输出；\n"
            "4) 禁止把原文照抄当作译文（除纯符号行）。"
        )
        if glossary.strip():
            system += "\n术语表（必须遵守）：\n" + glossary.strip()[:1500]
        user = "\n".join(f"{i}|||{plain_text(cue.text)}" for i, cue in enumerate(batch, start=1))
        return [{"role": "system", "content": system}, {"role": "user", "content": user}]

    def _translate_batch(self, batch: list[Cue], glossary: str, echo_hint: bool = False,
                         depth: int = 0) -> dict[int, str]:
        messages = self._prompt(batch, glossary)
        if echo_hint:
            messages[1]["content"] += "\n\n注意：上一版把原文照抄了，这次必须真正译成中文。"
        # 中转站即便传 thinking:disabled 仍会返回推理内容，推理 token 与正文共用 max_tokens，
        # 所以预算要按「固定推理开销 + 每字 4 token」给，宁大勿小（用不到不扣费）。
        max_tokens = min(8192, 1200 + sum(len(plain_text(c.text)) for c in batch) * 4)
        try:
            text, _finish = self._chat(messages, max_tokens)
        except SubtitleError as exc:
            if exc.kind == "truncated" and len(batch) > 1 and depth < 4:
                half = len(batch) // 2
                merged = self._translate_batch(batch[:half], glossary, echo_hint, depth + 1)
                tail = self._translate_batch(batch[half:], glossary, echo_hint, depth + 1)
                merged.update({k + half: v for k, v in tail.items()})
                return merged
            if exc.kind in ("config", "rate_limit"):
                raise
            if len(batch) > 1 and depth < 4:
                half = len(batch) // 2
                merged = self._translate_batch(batch[:half], glossary, echo_hint, depth + 1)
                tail = self._translate_batch(batch[half:], glossary, echo_hint, depth + 1)
                merged.update({k + half: v for k, v in tail.items()})
                return merged
            raise

        mapping = parse_numbered(text, len(batch))
        if len(mapping) < len(batch):
            if len(batch) > 1 and depth < 4:
                half = len(batch) // 2
                merged = self._translate_batch(batch[:half], glossary, echo_hint, depth + 1)
                tail = self._translate_batch(batch[half:], glossary, echo_hint, depth + 1)
                merged.update({k + half: v for k, v in tail.items()})
                return merged
            raise SubtitleError(
                f"模型只返回 {len(mapping)}/{len(batch)} 条（格式不合规）", "other"
            )
        return mapping

    def _review_batch(self, batch: list[Cue], drafts: dict[int, str],
                      glossary: str) -> dict[int, str]:
        """大模型审校谷歌译文：给出「原文 + 机翻」，逐条校对；没有机翻的就直接翻。"""
        if not drafts:
            return self._translate_batch(batch, glossary)
        system = (
            "你在校对机器翻译的影视字幕。用户每行给出 `编号|||原文|||机翻`，"
            "请逐条输出简体中文字幕，格式严格为 `编号|||译文`，行数与编号必须与输入一致，"
            "不合并、不拆分、不省略、不解释；机翻已经通顺的照用，错的、漏译的、夹英文的改对。"
        )
        if glossary.strip():
            system += "\n术语表（必须遵守）：\n" + glossary.strip()[:1500]
        lines = []
        total_chars = 0
        for pos, cue in enumerate(batch, start=1):
            source = plain_text(cue.text)
            draft = str(drafts.get(pos) or "").strip()
            total_chars += len(source) + len(draft)
            lines.append(f"{pos}|||{source}|||{draft}")
        max_tokens = min(8192, 1500 + total_chars * 3)
        try:
            text, _finish = self._chat(
                [{"role": "system", "content": system},
                 {"role": "user", "content": "\n".join(lines)}],
                max_tokens,
            )
        except SubtitleError as exc:
            if exc.kind in ("config", "rate_limit"):
                raise
            logger.warning("字幕审校失败（%d 句）：%s，改为直接重翻", len(batch), exc)
            return self._translate_batch(batch, glossary)
        mapping = parse_numbered(text, len(batch))
        if len(mapping) < len(batch):
            fixed = self._translate_batch(batch, glossary)
            fixed.update(mapping)
            return fixed
        return mapping

    # ------------------------------------------------------------------ 主流程
    @staticmethod
    def _norm(text: str) -> str:
        return re.sub(r"[\s\W_]+", "", str(text or "")).lower()

    def _cache_key(self, source: str) -> str:
        return hashlib.sha1(("sub\x00" + self._norm(source)).encode("utf-8")).hexdigest()

    def translate(self, cues: list[Cue], progress=None, cancel=None,
                  part_path: Path | None = None) -> dict:
        """逐句翻译。progress(done, total, stats) 回调；cancel() 返回 True 时中止。"""
        stats = {"translated": 0, "cached": 0, "skipped": 0, "echo": 0, "failed": 0,
                 "google": 0, "llm": 0}
        todo: list[Cue] = []
        for cue in cues:
            body = plain_text(cue.text)
            if not has_letters(body):
                cue.target = body
                cue.status = "skipped"
                stats["skipped"] += 1
            elif is_chinese(body):
                cue.target = body
                cue.status = "skipped"
                stats["skipped"] += 1
            else:
                todo.append(cue)

        done_ids = set()
        if part_path and part_path.exists():
            try:
                saved = json.loads(part_path.read_text(encoding="utf-8"))
                for item in saved.get("done") or []:
                    pos = int(item.get("i") or 0)
                    text = str(item.get("t") or "").strip()
                    if 1 <= pos <= len(cues) and text:
                        cues[pos - 1].target = text
                        cues[pos - 1].status = "ok"
                        done_ids.add(pos)
            except (ValueError, OSError, TypeError) as exc:
                # B13：断点续跑读不出来只会导致「白翻一遍」，以前完全无日志。
                logger.warning("读取翻译断点文件失败 path=%s: %s: %s",
                               part_path, type(exc).__name__, exc)

        pending: list[Cue] = []
        for cue in todo:
            if cue.index in done_ids:
                stats["translated"] += 1
                continue
            cached = self.db.tm_get(self._cache_key(cue.text))
            if cached:
                cue.target = cached
                cue.status = "cached"
                stats["cached"] += 1
                done_ids.add(cue.index)
            else:
                pending.append(cue)

        total = len(cues)
        batch_lines = max(4, min(60, int(self.settings.get_effective("sub_batch_lines") or 20)))
        batch_chars = max(300, min(4000, int(self.settings.get_effective("sub_batch_chars") or 1200)))
        workers = max(1, min(4, int(self.settings.get_effective("sub_workers") or 2)))
        glossary = str(self.settings.get_effective("sub_glossary") or "")
        tc = self.trans_conf()
        if tc["engine"] == "google" and not self.google_available():
            logger.info("谷歌翻译端点都在冷却中，本批直接用大模型")
        batches = plan_batches(pending, batch_lines, batch_chars)

        lock = threading.Lock()
        finished = [total - len(pending)]

        def report():
            if progress:
                progress(min(total, finished[0]), total, dict(stats))

        def flush_part():
            if not part_path:
                return
            try:
                payload = {"done": [
                    {"i": c.index, "t": c.target}
                    for c in cues if c.target and c.status in ("ok", "cached")
                ]}
                tmp = part_path.with_suffix(".tmp")
                tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
                os.replace(tmp, part_path)
            except OSError:
                pass

        def work(batch: list[Cue]) -> None:
            if cancel and cancel():
                raise CanceledError()
            mapping: dict[int, str] = {}
            google_map: dict[int, str] = {}
            if tc["engine"] == "google":
                google_map = self.google_batch(batch, tc["workers"])
                mapping = dict(google_map)
                need: list[int] = []
                for pos in range(1, len(batch) + 1):
                    draft = str(mapping.get(pos) or "")
                    if tc["review"] == "off":
                        if not draft:
                            need.append(pos)
                    elif tc["review"] == "all" or self.suspect_translation(
                            plain_text(batch[pos - 1].text), draft):
                        need.append(pos)
                if need:
                    sub = [batch[pos - 1] for pos in need]
                    drafts = {i + 1: google_map.get(pos, "") for i, pos in enumerate(need)}
                    try:
                        fixed = self._review_batch(sub, drafts, glossary)
                    except SubtitleError as exc:
                        if exc.kind in ("config", "rate_limit") and not google_map:
                            raise
                        # 谷歌已经给出译文时，审校失败不能把整集拖死，先用谷歌的结果
                        logger.warning("字幕审校失败（%d 句）：%s，先用谷歌译文", len(sub), exc)
                        fixed = {}
                    for i, pos in enumerate(need, start=1):
                        value = str(fixed.get(i) or "").strip()
                        if value:
                            mapping[pos] = value
            else:
                try:
                    mapping = self._translate_batch(batch, glossary)
                except SubtitleError as exc:
                    if exc.kind in ("config", "rate_limit"):
                        raise
                    logger.warning("字幕翻译整批失败（%d 句）：%s，改为逐句重试", len(batch), exc)
                    mapping = {}
            # 批量还缺的行，逐句补翻一次，别让整段留在原文
            gaps = [pos for pos in range(1, len(batch) + 1)
                    if not str(mapping.get(pos) or "").strip()]
            if gaps:
                for pos in gaps:
                    if cancel and cancel():
                        raise CanceledError()
                    try:
                        single = self._translate_batch([batch[pos - 1]], glossary)
                    except SubtitleError as exc:
                        if exc.kind == "rate_limit":
                            logger.warning("字幕翻译被限流，放弃剩余 %d 句", len(gaps))
                            break
                        if exc.kind == "config":
                            raise
                        logger.warning("字幕翻译逐句失败（第 %d/%d 句）：%s",
                                       pos, len(batch), exc)
                        continue
                    value = str(single.get(1) or "").strip()
                    if value:
                        mapping[pos] = value
            # 回显（照抄原文）单独拎出来重翻一次
            echoes: list[Cue] = []
            for pos, cue in enumerate(batch, start=1):
                value = str(mapping.get(pos) or "").strip()
                if not value:
                    cue.status = "failed"
                    continue
                if not is_chinese(value) and self._norm(value) == self._norm(cue.text):
                    echoes.append(cue)
                    cue.status = "echo"
                    cue.target = value
                    continue
                cue.target = value
                cue.status = "ok"
                cue.via = "google" if str(google_map.get(pos) or "") == value else "llm"
            if echoes:
                try:
                    again = self._translate_batch(echoes, glossary, echo_hint=True)
                except SubtitleError:
                    again = {}
                for pos, cue in enumerate(echoes, start=1):
                    value = str(again.get(pos) or "").strip()
                    if value and not (not is_chinese(value) and self._norm(value) == self._norm(cue.text)):
                        cue.target = value
                        cue.status = "ok"
                    else:
                        cue.target = plain_text(cue.text)
                        cue.status = "echo"
            # 统计这一批里有多少句是谷歌直出、多少句是大模型兜底/审校过的
            ok_total = sum(1 for cue in batch if cue.status == "ok")
            from_google = sum(1 for cue in batch if cue.status == "ok" and cue.via == "google")
            with lock:
                stats["google"] += from_google
                stats["llm"] += ok_total - from_google

        try:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = {pool.submit(work, batch): batch for batch in batches}
                for future in as_completed(futures):
                    if cancel and cancel():
                        raise CanceledError()
                    future.result()
                    batch = futures[future]
                    with lock:
                        for cue in batch:
                            if cue.status == "ok":
                                stats["translated"] += 1
                                self.db.tm_set(self._cache_key(cue.text), cue.text, cue.target)
                            elif cue.status == "echo":
                                stats["echo"] += 1
                            elif cue.status == "failed":
                                stats["failed"] += 1
                        finished[0] += len(batch)
                        flush_part()
                        report()
        finally:
            flush_part()

        if pending and stats["translated"] == 0 and stats["echo"] == 0:
            raise SubtitleError("全部句子都没翻译成功，检查模型输出格式或换个模型", "other")
        return stats

    # ---------------------------------------------------------------------- ASR
    @staticmethod
    def _spread_text(text: str, start_s: float, span_s: float) -> list[Cue]:
        """没有时间戳的 ASR（如 DeepSeek）按字数把一句话铺到分片时间里。"""
        body = re.sub(r"\s+", " ", str(text or "")).strip()
        if not body:
            return []
        parts = [p.strip() for p in re.findall(r"[^。！？!?….…\n]+[。！？!?….…]?", body) if p.strip()]
        if not parts:
            parts = [body]
        total = sum(len(p) for p in parts) or 1
        cues: list[Cue] = []
        cursor = float(start_s)
        for part in parts:
            share = span_s * len(part) / total
            end = cursor + max(0.6, share)
            cues.append(Cue(index=0, start=int(cursor * 1000), end=int(end * 1000), text=part))
            cursor = end
        return cues

    def _post_deepseek_asr(self, audio: Path, conf: dict) -> str:
        base = conf["base"]
        if base.endswith("/tools/asr"):
            url = base
        elif base.endswith("/v1"):
            url = f"{base}/tools/asr"
        else:
            url = f"{base}/v1/tools/asr"
        try:
            with audio.open("rb") as handle:
                response = self.session.post(
                    url, files={"file": (audio.name, handle, "audio/wav")},
                    headers={"Authorization": f"Bearer {conf['key']}"},
                    timeout=300, proxies=self._proxies(),
                )
        except requests.RequestException as exc:
            raise SubtitleError(f"DeepSeek 语音识别连接失败：{exc}", "rate_limit") from exc
        if response.status_code in (401, 403):
            raise SubtitleError("DeepSeek API Key 无效或无 ASR 权限（HTTP 401/403）", "config")
        if response.status_code == 404:
            raise SubtitleError("DeepSeek ASR 接口不存在（HTTP 404），检查地址是否为 "
                                "https://api.deepseek.com/v1", "config")
        if response.status_code == 413:
            raise SubtitleError("DeepSeek ASR 音频分片过大（上限 8MB / 120 秒）", "other")
        if response.status_code >= 400:
            kind = "rate_limit" if response.status_code == 429 or response.status_code >= 500 else "other"
            detail = str(response.text or "")[:160]
            raise SubtitleError(f"DeepSeek 语音识别失败 HTTP {response.status_code}：{detail}", kind)
        try:
            payload = response.json()
        except ValueError:
            return str(response.text or "").strip()
        if isinstance(payload, dict):
            for key in ("text", "transcript", "result"):
                if isinstance(payload.get(key), str) and payload[key].strip():
                    return payload[key].strip()
            data = payload.get("data")
            if isinstance(data, dict) and isinstance(data.get("text"), str):
                return data["text"].strip()
        return ""

    def transcribe_local(self, video: Path, conf: dict, cancel=None, progress=None) -> list[Cue]:
        """本地 faster-whisper：CPU int8，整段识别，时间戳来自模型本身。"""
        size = conf.get("local_model") or "small"
        model = self._load_local_model(size, conf.get("hf_mirror", ""), progress,
                                       int(conf.get("local_threads") or 0),
                                       int(conf.get("local_workers") or 1))
        duration = probe_duration(video) or 0.0
        workdir = Path(tempfile.mkdtemp(prefix="sub_local_", dir=str(TMP_DIR)))
        heavy_held = False
        try:
            audio = workdir / "all.wav"
            if not extract_audio(video, audio, 0, 0, fmt="wav"):
                raise SubtitleError(f"抽取音轨失败：{video.name}", "other")
            t0 = time.time()
            # C3：识别本身会把所有核吃满，先拿全局重型名额；名额在 held 标记下
            # 由外层 finally 统一归还，异常/取消都不会漏放。放在抽音轨之后拿，
            # 是为了不把「等音频抽取」的时间也占着名额。
            # 返回值必须接住：没拿到（等名额期间被取消）就抛 CanceledError 退出，
            # 否则 finally 里会多还一个名额、把闸门计数顶高。
            heavy_held = acquire_heavy(cancel=cancel)
            if not heavy_held:
                raise CanceledError()
            try:
                samples = read_wav_float32(audio)
                segments, info = model.transcribe(
                    samples,
                    language=(conf.get("lang") or None),
                    task="transcribe",
                    beam_size=1,
                    vad_filter=True,
                    vad_parameters={"min_silence_duration_ms": 500, "speech_pad_ms": 200},
                    condition_on_previous_text=False,
                    word_timestamps=True,
                )
            except Exception as exc:
                logger.exception("本地识别启动失败 %s", video.name)
                raise SubtitleError(f"本地语音识别失败：{exc}", "other") from exc
            lang = str(getattr(info, "language", "") or "")
            total = float(getattr(info, "duration", 0) or duration or 0)
            words: list = []
            fallback: list[Cue] = []
            last_log = 0.0
            try:
                for seg in segments:
                    if cancel and cancel():
                        raise CanceledError()
                    seg_words = list(getattr(seg, "words", None) or [])
                    words.extend(seg_words)
                    body = str(getattr(seg, "text", "") or "").strip()
                    if body:
                        fallback.append(Cue(index=len(fallback) + 1,
                                            start=int(float(seg.start or 0) * 1000),
                                            end=int(float(seg.end or 0) * 1000),
                                            text=body))
                    ratio = min(1.0, float(seg.end or 0) / total) if total else 0.0
                    if progress:
                        progress(ratio, len(fallback),
                                 f"语音识别 {ratio * 100:.0f}% · {len(fallback)} 句")
                    if time.time() - last_log > 15:
                        last_log = time.time()
                        logger.info("本地识别 %s：%.0f%% / %d 句（%.0fs）",
                                    video.name, ratio * 100, len(fallback), time.time() - t0)
            except SubtitleError:
                raise
            except Exception as exc:
                logger.exception("本地识别中断 %s", video.name)
                raise SubtitleError(f"本地语音识别失败：{exc}", "other") from exc
            # 词级时间戳拼行：静音断开、单行限长，避免「话说完了字幕还挂着」
            cues = cues_from_words(words) if words else []
            if not cues:
                cues = fallback
            clamp_cues(cues)
            elapsed = max(0.1, time.time() - t0)
            if not cues:
                # 语言检测是拿开头 30 秒硬分类的，纯音乐/无声也会给个标签（常是错的），别当结论报
                logger.info("本地识别完成 %s：未检测到人声（无字幕行），用时 %.1fs", video.name, elapsed)
                raise SubtitleError("未检测到人声（可能是纯音乐或无声视频），已跳过", "empty")
            logger.info("本地识别完成 %s：%d 句，语言 %s，用时 %.1fs（%.1fx 实时）",
                        video.name, len(cues), lang or "?", elapsed,
                        (total / elapsed) if total else 0)
        finally:
            # C3：识别彻底结束（含中途抛错/取消）才归还全局重型名额。
            if heavy_held:
                release_heavy()
                heavy_held = False
            shutil.rmtree(workdir, ignore_errors=True)
        for pos, cue in enumerate(cues, start=1):
            cue.index = pos
        return cues

    def transcribe(self, video: Path, cancel=None, progress=None) -> list[Cue]:
        conf = self.asr_config()
        kind = self.engine_kind(conf)
        if kind == "local":
            if not self.local_installed():
                raise SubtitleError(
                    "本地语音识别引擎未安装（缺 faster-whisper），"
                    "请 pip install faster-whisper 或改用云端 ASR 接口", "config",
                )
            return self.transcribe_local(video, conf, cancel=cancel, progress=progress)
        if not conf["base"] or not conf["key"]:
            raise SubtitleError("视频没有内嵌字幕，且未配置语音识别接口", "config")
        deepseek = kind == "deepseek"
        if deepseek:
            url = ""
        else:
            url = conf["base"] if conf["base"].endswith("/audio/transcriptions") else f"{conf['base']}/audio/transcriptions"
        duration = probe_duration(video)
        # DeepSeek ASR 单条上限 120 秒 / 8MB，切成 110 秒的 16k 单声道 WAV
        chunk = 110.0 if deepseek else 900.0
        pieces = max(1, int((duration + chunk - 1) // chunk)) if duration else 1
        cues: list[Cue] = []
        workdir = Path(tempfile.mkdtemp(prefix="sub_asr_", dir=str(TMP_DIR)))
        try:
            for piece in range(pieces):
                if cancel and cancel():
                    raise CanceledError()
                start = piece * chunk
                span = min(chunk, max(1.0, duration - start)) if duration else chunk
                audio = workdir / (f"part{piece}.wav" if deepseek else f"part{piece}.mp3")
                if not extract_audio(video, audio, start, chunk if duration else 0,
                                     fmt="wav" if deepseek else "mp3"):
                    raise SubtitleError(f"抽取音轨失败（第 {piece + 1} 段）", "other")
                if deepseek:
                    body = self._post_deepseek_asr(audio, conf)
                    piece_cues = self._spread_text(body, start, span)
                    cues.extend(piece_cues)
                    logger.info("DeepSeek ASR %s 第 %d/%d 段：%d 条",
                                video.name, piece + 1, pieces, len(piece_cues))
                    continue
                data = {"model": conf["model"], "response_format": "verbose_json"}
                if conf["lang"]:
                    data["language"] = conf["lang"]
                try:
                    with audio.open("rb") as handle:
                        response = self.session.post(
                            url, data=data,
                            files={"file": (audio.name, handle, "audio/mpeg")},
                            headers={"Authorization": f"Bearer {conf['key']}"},
                            timeout=600, proxies=self._proxies(),
                        )
                except requests.RequestException as exc:
                    raise SubtitleError(f"语音识别连接失败：{exc}", "rate_limit") from exc
                if response.status_code in (401, 403):
                    raise SubtitleError("语音识别 API Key 无效（HTTP 401/403）", "config")
                if response.status_code >= 400:
                    if response.status_code == 404:
                        raise SubtitleError(
                            "语音识别接口不存在（HTTP 404），请在设置里单独填支持 "
                            "/audio/transcriptions 的 ASR 地址", "config",
                        )
                    kind = "rate_limit" if response.status_code == 429 or response.status_code >= 500 else "other"
                    raise SubtitleError(f"语音识别失败 HTTP {response.status_code}", kind)
                try:
                    payload = response.json()
                except ValueError:
                    payload = {"text": response.text}
                segments = payload.get("segments") or []
                if segments:
                    for seg in segments:
                        body = str(seg.get("text") or "").strip()
                        if not body:
                            continue
                        cues.append(Cue(
                            index=len(cues) + 1,
                            start=int((float(seg.get("start") or 0) + start) * 1000),
                            end=int((float(seg.get("end") or 0) + start) * 1000),
                            text=body,
                        ))
                else:
                    body = str(payload.get("text") or "").strip()
                    if body:
                        cues.append(Cue(
                            index=len(cues) + 1,
                            start=int(start * 1000),
                            end=int((start + (chunk if duration else 60)) * 1000),
                            text=body,
                        ))
                logger.info("语音识别 %s 第 %d/%d 段：%d 条", video.name, piece + 1, pieces, len(cues))
        finally:
            shutil.rmtree(workdir, ignore_errors=True)
        for pos, cue in enumerate(cues, start=1):
            cue.index = pos
        clamp_cues(cues)
        return cues

    def probe_asr(self, video: Path, seconds: float = 20.0, start: float = 15.0) -> dict:
        """拿真实视频的一小段跑一遍识别，返回引擎/耗时/识别文本，用来验证可用性。"""
        kind = self.engine_kind()
        conf = self.asr_config()
        workdir = Path(tempfile.mkdtemp(prefix="sub_probe_", dir=str(TMP_DIR)))
        t0 = time.time()
        try:
            clip = workdir / "clip.wav"
            if not extract_audio(video, clip, start, seconds, fmt="wav"):
                raise SubtitleError("抽音轨失败，视频可能没有音轨", "other")
            cues = self.transcribe(clip)
            text = " ".join(c.text for c in cues).strip()
            return {
                "ok": bool(text),
                "engine": kind,
                "model": conf.get("local_model") if kind == "local" else conf.get("model"),
                "cues": len(cues),
                "seconds": round(time.time() - t0, 1),
                "text": text[:300],
                "source": str(video),
            }
        finally:
            shutil.rmtree(workdir, ignore_errors=True)


# --------------------------------------------------------------------- 队列管理
def zh_subtitle_path(video: Path) -> Path:
    return video.parent / (video.stem + ".zh.srt")


class SubtitleManager:
    """多线程消费 subtitle_jobs（默认 2 路，可配），翻译内部再按批并发。"""

    def __init__(self, db: Database, settings: Settings, autostart: bool = True) -> None:
        self.db = db
        self.settings = settings
        self.translator = SubtitleTranslator(db, settings)
        self.lock = threading.RLock()
        self.stop_event = threading.Event()
        self.paused = threading.Event()
        self.paused_reason = ""
        self.threads: list[threading.Thread] = []
        self.currents: set[int] = set()
        self.fail_streak = 0
        # E01：强制重做的集（(drama_id, ep)）。_process 见到它就跳过“字幕已存在”
        # 捷径、真正重新生成；处理开始即消费掉，避免之后非强制的同集任务误用。
        self._force_pairs: set[tuple[int, int]] = set()
        # E05：大模型/ASR 就绪状态的上一次观测。False→True 跃变时自动把配置类
        # skipped 任务重排入队；构造时已就绪则不在启动时误触。
        self._config_ready_seen: bool | None = None
        if autostart:
            self.start()

    # ------------------------------------------------------------------ lifecycle
    def _worker_count(self) -> int:
        try:
            raw = int(float(self.settings.get_effective("sub_asr_workers") or 2))
        except (TypeError, ValueError):
            raw = 2
        cpus = os.cpu_count() or 2
        return max(1, min(raw, 4, max(1, cpus // 2)))

    def _alive(self) -> bool:
        return any(t.is_alive() for t in self.threads)

    def start(self) -> None:
        # 用户在界面上“停止队列”后持久化 sub_queue_enabled=0：进程重启也不再
        # 自动拉起字幕 worker，需要用户手动点“启动队列”。
        if not self.settings.get_bool("sub_queue_enabled", True):
            logger.info("字幕队列已被用户停止（sub_queue_enabled=0），本次不自动启动")
            return
        if self._alive():
            return
        self.stop_event.clear()
        self.db.requeue_running_subtitles()
        self._config_ready_seen = self._any_engine_ready()
        # E05：启动时配置已就绪，说明用户在停机期间配好了接口——把之前因“未配置”
        # 落为 skipped 的任务自动恢复入队（无人声的 skipped 不动）。
        if self._config_ready_seen:
            recovered = self.retry_config_skipped()
            if recovered:
                logger.info("字幕队列启动：配置已就绪，自动恢复 %d 条配置类跳过任务", recovered)
        count = self._worker_count()
        self.threads = [
            threading.Thread(target=self._loop, name=f"subtitles-{i + 1}", daemon=True)
            for i in range(count)
        ]
        for thread in self.threads:
            thread.start()
        logger.info("字幕队列启动，%d 路并发", count)

    def stop(self, timeout: float = 10.0) -> None:
        """停止字幕队列并等 worker 线程真正退出。

        只置 ``stop_event`` 不 join 是段错误的根因：调用方在 stop() 返回后
        立即关闭数据库连接时，worker 可能还在 ``claim_next_subtitle_job``
        的 sqlite3 查询里，关掉正在使用的连接会让 CPython 的 sqlite3
        在 C 层崩溃（CI #89 退出码 139）。空闲 worker 在 ``wait(3)`` 里，
        置位后会立刻醒来，正常情况几秒内退出；超时后只保留仍存活的线程，
        不无限挂起，调用方仍可继续收尾。
        """
        self.stop_event.set()
        deadline = time.monotonic() + max(0.0, float(timeout or 0.0))
        for thread in list(self.threads):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                thread.join(timeout=remaining)
            except Exception:
                pass

    def pause(self, reason: str = "手动暂停") -> str:
        self.paused.set()
        self.paused_reason = reason
        return reason

    def resume(self) -> None:
        self.paused.clear()
        self.paused_reason = ""
        # E05：手动“继续队列”也是配好配置后的恢复入口：只重排配置类 skipped，
        # 不重跑已判定无人声的 skipped。
        recovered = self.retry_config_skipped()
        if recovered:
            logger.info("字幕队列继续：恢复 %d 条配置类跳过任务", recovered)

    def stop_queue(self) -> str:
        """用户主动“停止队列”：停掉 worker 线程并持久化，重启后不再自动启动。"""
        try:
            self.settings.update({"sub_queue_enabled": "0"})
        except Exception:
            logger.exception("持久化字幕队列停止状态失败")
        self.paused.clear()
        self.paused_reason = ""
        self.stop()
        logger.info("字幕队列已被用户停止（重启后保持停止）")
        return "已停止字幕队列（重启后也保持停止）"

    def start_queue(self) -> str:
        """用户点“启动队列”：清除停止标记并（重新）拉起 worker。"""
        try:
            self.settings.update({"sub_queue_enabled": "1"})
        except Exception:
            logger.exception("持久化字幕队列启用状态失败")
        self.paused.clear()
        self.paused_reason = ""
        # 先清 stop_event，再（在已停止时）重新起线程；已在跑时 start() 会跳过。
        self.stop_event.clear()
        self.start()
        logger.info("字幕队列已由用户启动")
        return "已启动字幕队列"

    def _any_engine_ready(self) -> bool:
        """任一字幕引擎就绪（大模型或语音识别）：E05 自动恢复的判断口径。"""
        try:
            return bool(self.translator.ready() or self.translator.asr_ready())
        except Exception:
            return False

    def retry_config_skipped(self) -> int:
        """重排配置类 skipped 任务（E05）。

        只动 state='skipped' 且 error 不是 'nospeech' 的任务；无人声判定
        （error='nospeech'）的 skipped 不会被重跑。
        """
        cur = self.db.execute(
            """UPDATE subtitle_jobs SET state='queued',stage='',message='配置已就绪，重新排队',
               error='',updated_at=? WHERE state='skipped' AND error<>'nospeech'""",
            (now_str(),),
        )
        return int(cur.rowcount or 0)

    def _maybe_recover_config_skipped(self) -> None:
        """队列空闲时检查配置就绪跃变：False→True 时自动恢复配置类 skipped。"""
        ready = self._any_engine_ready()
        if ready and self._config_ready_seen is False:
            recovered = self.retry_config_skipped()
            if recovered:
                logger.info("字幕配置已就绪，自动恢复 %d 条配置类跳过任务", recovered)
        self._config_ready_seen = ready

    def status(self) -> dict:
        counts = self.db.subtitle_counts()
        with self.lock:
            currents = sorted(self.currents)
        jobs = []
        for job_id in currents:
            row = self.db.get_subtitle_job(job_id)
            if row:
                jobs.append(dict(row))
        avg = self.db.subtitle_avg_seconds()
        queued = int(counts.get("queued") or 0)
        alive_workers = sum(1 for t in self.threads if t.is_alive())
        enabled = self.settings.get_bool("sub_queue_enabled", True)
        return {
            "counts": counts,
            "paused": self.paused.is_set(),
            "paused_reason": self.paused_reason,
            "current": jobs[0] if jobs else None,
            "currents": jobs,
            "workers": alive_workers,
            "enabled": enabled,
            "stopped": (not enabled) or alive_workers == 0,
            "avg_seconds": round(avg, 1),
            "eta_seconds": int(avg * queued / max(1, alive_workers)) if avg and queued else 0,
            "llm": self.translator.ready(),
            "asr": self.translator.asr_ready(),
            "queue_running": self._alive(),
        }

    # -------------------------------------------------------------------- 入队
    def enqueue_episode(self, drama_id: int, ep: int, video_path: str, force: bool = False) -> bool:
        path = Path(str(video_path or ""))
        if not str(video_path or "").strip() or not path.is_file():
            return False
        if zh_subtitle_path(path).exists() and not force:
            return False
        # 上次判定「无人声/纯音乐」的，别再自动抓回来重跑 35 秒（要重做请显式强制）
        if not force and self.db.subtitle_is_nospeech(int(drama_id), int(ep)):
            return False
        # 同一个视频文件只允许一个任务在队列里：别的剧集/分集也指向同一路径时不再重复入队
        if self.db.subtitle_path_busy(str(path)):
            return False
        queued = self.db.enqueue_subtitle_job(
            int(drama_id), int(ep), str(path),
            force=force or not zh_subtitle_path(path).exists(),
        )
        if queued:
            if force:
                # E01：记下这集是强制重做，_process 见到它就不走“字幕已存在”捷径。
                with self.lock:
                    self._force_pairs.add((int(drama_id), int(ep)))
            logger.info("字幕入队 %s（剧集 %s 第 %s 集%s）", path.name, drama_id, ep,
                        "，强制重做" if force else "")
        return queued

    def enqueue(self, drama_ids: list[int] | None = None, group: str = "",
                force: bool = False, limit: int = 0) -> tuple[int, str]:
        rows = self.pending_episodes(drama_ids=drama_ids, group=group, force=force)
        if not rows:
            return 0, "没有需要生成字幕的已下载视频"
        if limit:
            rows = rows[:limit]
        # pending_episodes 已经做过文件存在性、字幕存在性、任务去重；
        # 这里不再逐集重复查「无人声集合 / 队列路径集合」，否则几千集就是几千次查询。
        items: list[tuple[int, int, str]] = []
        seen_paths: set[str] = set()
        for row in rows:
            path = str(row["file_path"])
            if path in seen_paths:
                continue
            seen_paths.add(path)
            items.append((int(row["drama_id"]), int(row["ep"]), path))
        queued = self.db.enqueue_subtitle_jobs(items)
        # partial/failed 的集已有 .zh.srt 但不完整，普通「加入队列」也必须让 _process
        # 真正重做（否则会命中「已有字幕→done」捷径，失败句永远补不回来）。
        try:
            recoverable = set(self.db.subtitle_job_pairs(["partial", "failed"]))
        except Exception:
            recoverable = set()
        with self.lock:
            for drama_id, ep, _ in items:
                pair = (int(drama_id), int(ep))
                if force or pair in recoverable:
                    # E01：批量强制重做 / partial/failed 补翻都要走真正的重做。
                    self._force_pairs.add(pair)
        logger.info("字幕批量入队 %s 条（候选 %s 条）", queued, len(items))
        message = f"已加入字幕队列 {queued} 条"
        if not self.translator.ready():
            message += "；注意：字幕大模型还没配置，只有自带中文字幕的视频能直接出结果"
        if self.paused.is_set():
            message += f"（队列仍处于暂停：{self.paused_reason}）"
        return queued, message

    def pending_episodes(self, drama_ids: list[int] | None = None, group: str = "",
                         force: bool = False) -> list[dict]:
        table = self.db.scope_table(group)
        params: list = []
        sql = f"""SELECT e.drama_id,e.ep,e.file_path,e.duration,d.title,d.module
                  FROM episodes e JOIN {table} d ON d.id=e.drama_id
                  WHERE e.state='done' AND e.file_path<>''"""
        if drama_ids:
            sql += f" AND e.drama_id IN ({','.join('?' for _ in drama_ids)})"
            params.extend(drama_ids)
        sql += " ORDER BY d.id DESC, e.ep"
        rows = [dict(row) for row in self.db.query(sql, params)]
        busy = self.db.subtitle_job_pairs(["queued", "running"])
        nospeech = set() if force else self.db.subtitle_nospeech_pairs()
        # E04：部分失败（partial）/失败（failed）的集即使已有 .zh.srt 也要能再入队
        # 补翻——那个文件是不完整的，不能当作“已处理”挡住重试。
        recoverable = self.db.subtitle_job_pairs(["partial", "failed"])
        dir_files: dict[str, set[str]] = {}
        out = []
        for row in rows:
            pair = (int(row["drama_id"]), int(row["ep"]))
            if pair in busy or pair in nospeech:
                continue
            video = Path(str(row["file_path"]))
            names = self._dir_names(video.parent, dir_files)
            # 一次目录列举代替每集两次 stat：NAS 上几千集逐条 is_file()/exists()
            # 是最容易把接口拖到超时的地方（每集两次网络文件系统调用）。
            if names is None or video.name not in names:
                continue
            # E01：force 时不跳过已有 .zh.srt 的集；E04：partial/failed 的集同理。
            if (video.stem + ".zh.srt") in names and not force and pair not in recoverable:
                continue
            out.append(row)
        return out

    @staticmethod
    def _dir_names(folder: Path, cache: dict[str, set[str]]) -> set[str] | None:
        """列出目录内的文件名（带缓存）；目录不可读时返回 None。

        只取名字、不逐条 stat：SMB/NFS 上 readdir 已经带回目录项，
        再对每个条目做一次属性查询等于把放射状的小请求又翻一倍。
        """
        key = str(folder)
        if key in cache:
            return cache[key]
        try:
            with os.scandir(folder) as it:
                names = {entry.name for entry in it}
        except OSError:
            names = None
        cache[key] = names
        return names

    # ------------------------------------------------------------------ 控制
    def cancel(self, job_id: int) -> bool:
        # E02：已失败/已跳过的任务点取消，不要把失败记录改成已取消（保留原失败原因）；
        # 已完成/已取消的同样不动。只取消排队中/运行中的任务。
        row = self.db.get_subtitle_job(int(job_id))
        if not row:
            return False
        if str(row["state"]) in ("done", "canceled", "failed", "skipped"):
            return False
        return self.db.cancel_subtitle_job(int(job_id))

    def retry(self, job_id: int | None = None) -> int:
        """重试入口（E05）。

        - 指定 job_id：显式重试这一条（任何终态都可重试，包括无人声 skipped，
          因为这是用户对单条任务的明确操作）；partial/failed 的重跑记为强制，
          避免 _process 见已有 .zh.srt 就直接 done。
        - 不指定：批量重试 failed/canceled/partial，以及配置类 skipped；
          已判定无人声的 skipped（error='nospeech'）不重跑。
        """
        if job_id is not None:
            row = self.db.get_subtitle_job(int(job_id))
            if not row:
                return 0
            if str(row["state"]) in ("queued", "running", "done"):
                return 0
            if str(row["state"]) == "partial":
                # db.retry_subtitle_jobs 只认 failed/canceled/skipped，partial 要自己排队。
                cur = self.db.execute(
                    """UPDATE subtitle_jobs SET state='queued',stage='',message='重试排队中',
                       error='',updated_at=? WHERE id=? AND state='partial'""",
                    (now_str(), int(job_id)),
                )
                count = int(cur.rowcount or 0)
            else:
                count = self.db.retry_subtitle_jobs(int(job_id))
            if count:
                with self.lock:
                    self._force_pairs.add((int(row["drama_id"]), int(row["ep"])))
            return count
        with self.lock:
            recoverable = self.db.subtitle_job_pairs(["partial", "failed"])
            self._force_pairs.update(recoverable)
        cur = self.db.execute(
            """UPDATE subtitle_jobs SET state='queued',stage='',message='重试排队中',
               error='',updated_at=? WHERE state IN ('failed','canceled','partial')
               OR (state='skipped' AND error<>'nospeech')""",
            (now_str(),),
        )
        return int(cur.rowcount or 0)

    # ------------------------------------------------------- 内嵌中文字幕快查
    @staticmethod
    def _is_chinese_language(lang: str) -> bool:
        """语言码是否是中文：zh / zh-CN / zh-Hans / zh-TW / chi / zho / chs / cht 等。"""
        value = str(lang or "").strip().lower()
        if not value:
            return False
        if value in {"chi", "zho", "chs", "cht"}:
            return True
        return value == "zh" or value.startswith("zh-") or value.startswith("zh_")

    @staticmethod
    def has_embedded_chinese(video: Path) -> bool:
        """视频是否自带可抽成文本的中文字幕轨（E04）。

        供下载完成自动入队使用：不要先以“大模型未就绪”整集跳过——自带中文轨
        的视频即使没配大模型也能直接抽取成 .zh.srt。
        """
        video = Path(video)
        if not video.is_file():
            return False
        for stream in list_subtitle_streams(video):
            if not SubtitleManager._is_chinese_language(str(stream.get("language") or "")):
                continue
            with tempfile.TemporaryDirectory(prefix="sub_probe_zh_") as tmp:
                target = Path(tmp) / "probe.srt"
                if not extract_stream(video, int(stream["index"]), target):
                    continue
                try:
                    cues = parse_srt(target.read_text(encoding="utf-8", errors="replace"))
                except OSError:
                    continue
                if any(is_chinese(cue.text) for cue in cues):
                    return True
        return False

    # ------------------------------------------------------------------- 主循环
    def _loop(self) -> None:
        while not self.stop_event.is_set():
            if self.paused.is_set():
                self.stop_event.wait(2)
                continue
            job = self.db.claim_next_subtitle_job()
            if not job:
                # E05：空闲时检查配置就绪跃变，配好后自动恢复配置类 skipped。
                self._maybe_recover_config_skipped()
                # 队列空闲一段时间后释放本地 whisper 模型，别一直占着几百 MB~几 GB。
                try:
                    with _MODEL_LOCK:
                        _unload_idle_models()
                except Exception:
                    logger.debug("释放空闲识别模型失败", exc_info=True)
                self.stop_event.wait(3)
                continue
            with self.lock:
                self.currents.add(int(job["id"]))
            try:
                self._process(dict(job))
            except CanceledError:
                # E02：只在任务仍是活动状态时才落为已取消；已经 done/failed/skipped
                # 的不要被取消覆盖（例如取消点在失败落库之后）。
                self._mark_terminal_if_active(
                    int(job["id"]), "canceled", message="已取消", finished_at=now_str())
            except SubtitleError as exc:
                if exc.kind == "empty":
                    # 无人声/纯音乐不是失败，标跳过；普通入队不再反复抓它
                    if self._mark_terminal_if_active(
                        int(job["id"]), "skipped", stage="",
                        message=str(exc)[:300], error="nospeech", finished_at=now_str(),
                    ):
                        logger.info("字幕跳过 id=%s：%s", job["id"], exc)
                    continue
                # 所有配置类失败（未配置 / 本地引擎未安装 / 模型加载失败）都落
                # skipped，配好或装好后由 E05 自动恢复；只有真正的运行失败才 failed。
                state = "skipped" if exc.kind == "config" else "failed"
                if self._mark_terminal_if_active(
                    int(job["id"]), state, stage="",
                    message=str(exc)[:300], error=str(exc)[:500], finished_at=now_str(),
                ):
                    logger.warning("字幕任务失败 id=%s：%s", job["id"], exc)
                # E05：配置类失败只落为 skipped，不再暂停整个队列——配好配置后
                # 这些任务由 resume()/空闲自动恢复重新入队。
                if exc.kind == "rate_limit":
                    self.fail_streak += 1
                    if self.fail_streak >= 3:
                        self.pause("连续 3 个字幕任务被限流/网络失败，队列已自动暂停，"
                                   "检查接口后可点「继续队列」")
            except Exception as exc:
                self._mark_terminal_if_active(
                    int(job["id"]), "failed", stage="",
                    message=f"异常：{exc}"[:300], error=str(exc)[:500], finished_at=now_str(),
                )
                logger.exception("字幕任务异常 id=%s", job["id"])
            finally:
                with self.lock:
                    self.currents.discard(int(job["id"]))
                done = self.db.get_subtitle_job(int(job["id"]))
                if done is not None and str(done["state"]) == "done":
                    with self.lock:
                        self.fail_streak = 0

    def _mark_terminal_if_active(self, job_id: int, state: str, **fields) -> bool:
        """终态落库前复核：任务已是 done/canceled 时不覆盖（E02）。

        取消与失败/完成是竞态：取消点得稍晚，worker 的失败落库不能把“已取消”
        改回失败；反过来失败已落库，取消也不能把它改成已取消。
        """
        row = self.db.get_subtitle_job(int(job_id))
        if not row:
            return False
        if str(row["state"]) in ("done", "canceled"):
            return False
        self.db.update_subtitle_job(int(job_id), state=state, **fields)
        return True

    def _canceled(self, job_id: int) -> bool:
        if self.stop_event.is_set():
            return True
        row = self.db.get_subtitle_job(job_id)
        return not row or str(row["state"]) == "canceled"

    @staticmethod
    def _needs_translation(cues: list[Cue]) -> bool:
        """这批字幕里有没有需要翻译的句子（E04 内嵌中文快 path 的判断口径）。"""
        for cue in cues:
            body = plain_text(cue.text)
            if has_letters(body) and not is_chinese(body):
                return True
        return False

    def _write_zh_srt(self, video: Path, cues: list[Cue], job_id: int) -> Path:
        """原子写 .zh.srt。

        E02：写文件前、写文件后都检查取消标志；取消后不再写文件，状态也不许
        再翻成 done（已原子落盘的文件本身是完整可用的，留在磁盘上，不删除）。
        E03：只写自己的 .zh.srt，绝不动其它语言字幕文件。
        """
        if self._canceled(job_id):
            raise CanceledError()
        target = zh_subtitle_path(video)
        temp_out = target.with_suffix(".srt.tmp")
        temp_out.write_text(format_srt(cues), encoding="utf-8")
        os.replace(temp_out, target)
        if self._canceled(job_id):
            raise CanceledError()
        if not target.exists() or target.stat().st_size <= 20:
            raise SubtitleError(f"中文字幕没写成功：{target}", "other")
        return target

    def _process(self, job: dict) -> None:
        job_id = int(job["id"])
        drama_id = int(job["drama_id"])
        ep = int(job["ep"])
        video = Path(str(job["video_path"]))
        current = self.db.get_subtitle_job(job_id)
        if current is None or str(current["state"]) == "canceled":
            raise CanceledError()
        # E01：这集是强制重做（或 partial/failed 重试）时，处理开始即消费掉标记，
        # 后面不走“字幕已存在”捷径，真正重新生成。
        with self.lock:
            force = (drama_id, ep) in self._force_pairs
            self._force_pairs.discard((drama_id, ep))
        self.db.update_subtitle_job(
            job_id, state="running", stage="probe", message="检查字幕流…",
            started_at=now_str(), error="",
        )
        if not video.is_file():
            raise SubtitleError(f"视频文件不存在：{video}", "other")
        # 幂等保护：字幕已经在了就别再识别一遍（重复入队/多个入口重复触发都挡住）；
        # 但强制重做时不走这条捷径（E01）。
        existing = zh_subtitle_path(video)
        if existing.exists() and existing.stat().st_size > 20 and not force:
            self.db.update_subtitle_job(
                job_id, state="done", stage="", out_path=str(existing),
                message="已存在中文字幕，跳过重复处理", finished_at=now_str(),
            )
            logger.info("字幕已存在，跳过 %s", video.name)
            return

        drama = self.db.get_drama(drama_id)
        token = set_group(module_group(str(drama["module"] or ""))) if drama else None
        tempdir = Path(tempfile.mkdtemp(prefix=f"sub_{job_id}_", dir=str(TMP_DIR)))
        try:
            cues: list[Cue] = []
            source_kind = ""
            streams = list_subtitle_streams(video)
            if streams:
                # 优先中文字幕轨（zh / zh-CN / zh-Hans / zh-TW 等），其次第一条文本轨
                streams.sort(key=lambda s: (
                    0 if SubtitleManager._is_chinese_language(str(s.get("language") or "")) else 1,
                    s["index"],
                ))
                out = tempdir / "source.srt"
                if extract_stream(video, streams[0]["index"], out):
                    cues = parse_srt(out.read_text(encoding="utf-8", errors="replace"))
                    source_kind = f"embedded:{streams[0]['codec']}"
            if not cues and self.translator.asr_ready():
                kind = self.translator.engine_kind()
                label = {"local": "本地 Whisper", "deepseek": "DeepSeek ASR"}.get(kind, "云端 ASR")
                # P0-6：ASR 没有可靠的「总句数」，total_cues 固定为 0（=未知），
                # 前端据此画 indeterminate；用「已识别 N 句 + 音频进度」表示还在动。
                self.db.update_subtitle_job(
                    job_id, stage="asr", done_cues=0, total_cues=0,
                    message=f"没有文本字幕，用{label}识别中…",
                )
                last_tick = [0.0]

                def asr_progress(ratio: float, count: int, text: str) -> None:
                    now = time.time()
                    if now - last_tick[0] < 2 and ratio < 1.0:
                        return
                    last_tick[0] = now
                    hint = str(text or "").strip()
                    if ratio and ratio < 1:
                        hint = f"{hint} · 音频进度 {int(ratio * 100)}%".strip(" ·")
                    self.db.update_subtitle_job(
                        job_id, stage="asr", done_cues=count, total_cues=0,
                        message=(f"{hint}（已识别 {count} 句）" if hint else f"已识别 {count} 句"),
                    )

                cues = self.translator.transcribe(
                    video, cancel=lambda: self._canceled(job_id), progress=asr_progress,
                )
                source_kind = "asr"
            if not cues:
                if streams:
                    hint = "视频有字幕轨但没能抽成文本（可能是图形字幕 PGS 或加密）"
                    kind = "other"
                else:
                    hint = "视频没有文本字幕" + (
                        "，语音识别也没出结果" if self.translator.asr_ready()
                        else "，且未配置语音识别（可在设置里填 ASR 接口）"
                    )
                    kind = "empty" if self.translator.asr_ready() else "other"
                raise SubtitleError(hint, kind)
            if self._canceled(job_id):
                raise CanceledError()

            if not self._needs_translation(cues):
                # E04：内嵌字幕已经是中文，直接抽取写出，不经过大模型/翻译引擎——
                # 未配大模型时这条路也照样走通，不会被“大模型未就绪”整集跳过。
                for pos, cue in enumerate(cues, start=1):
                    cue.index = pos
                    cue.target = plain_text(cue.text)
                    cue.status = "skipped"
                target = self._write_zh_srt(video, cues, job_id)
                if self._canceled(job_id):
                    raise CanceledError()
                self.db.update_subtitle_job(
                    job_id, state="done", stage="", out_path=str(target),
                    done_cues=len(cues), total_cues=len(cues),
                    message=f"完成：内嵌中文字幕，直接抽取 {len(cues)} 句（{source_kind}）",
                    finished_at=now_str(),
                )
                logger.info("字幕完成 %s：内嵌中文字幕直接抽取 %d 句",
                            video.name, len(cues))
                return

            total = len(cues)
            self.db.update_subtitle_job(
                job_id, stage="translate", total_cues=total, done_cues=0,
                source_kind=source_kind,
                message=f"开始翻译 {total} 句（{source_kind}）",
            )

            # B10：翻译进度回调是逐句触发的，一句一次 update_subtitle_job 等于
            # 一句一次 SQLite 写（还带 JSON 序列化 + 锁）。这里按 2 秒节流，
            # 与 ASR 进度同一套思路；最后一句（done == tot）必须无条件写，否则
            # 界面会停在 99%。
            last_tick = [0.0]

            def progress(done: int, tot: int, stats: dict) -> None:
                if self._canceled(job_id):
                    raise CanceledError()
                now_ts = time.time()
                if done != tot and now_ts - last_tick[0] < 2.0:
                    return
                last_tick[0] = now_ts
                self.db.update_subtitle_job(
                    job_id, done_cues=done, total_cues=tot,
                    message=(f"翻译 {done}/{tot} · 新译 {stats['translated']}"
                             f" · 缓存 {stats['cached']} · 跳过 {stats['skipped']}"
                             f" · 回显 {stats['echo']} · 失败 {stats['failed']}"),
                )
                if done == tot or done % 50 == 0:
                    logger.info("字幕进度 %s：%d/%d（新译 %d，缓存 %d，失败 %d）",
                                video.name, done, tot, stats["translated"],
                                stats["cached"], stats["failed"])

            part = video.parent / (video.stem + ".zh.part.json")
            stats = self.translator.translate(
                cues, progress=progress, cancel=lambda: self._canceled(job_id), part_path=part,
            )
            if self._canceled(job_id):
                raise CanceledError()

            self.db.update_subtitle_job(job_id, stage="write", message="写入中文字幕…")
            target = self._write_zh_srt(video, cues, job_id)
            part.unlink(missing_ok=True)
            # E03：其它语言字幕（.en.srt、.ja.srt、用户自备字幕）一律不动；
            # 这里只写自己的 .zh.srt，绝不删除、绝不覆盖同名他语文件。
            message = (f"完成：{total} 句（新译 {stats['translated']} · 缓存 {stats['cached']}"
                       f" · 跳过 {stats['skipped']} · 回显 {stats['echo']}"
                       f" · 谷歌 {stats.get('google', 0)} · 大模型 {stats.get('llm', 0)}）")
            failed = int(stats.get("failed") or 0)
            echo = int(stats.get("echo") or 0)
            if failed or echo:
                # E04：部分句子失败时不得判 done——有成功句判 partial（可重试补翻），
                # 一句都没翻出来判 failed；文件照常落盘（失败句保留原文）。
                ok = int(stats.get("translated") or 0) + int(stats.get("cached") or 0)
                state = "partial" if ok > 0 else "failed"
                message += f"，{failed} 句翻译失败、{echo} 句回显原文未译出"
                if self._canceled(job_id):
                    raise CanceledError()
                self.db.update_subtitle_job(
                    job_id, state=state, stage="", out_path=str(target),
                    done_cues=ok, total_cues=total, message=message,
                    finished_at=now_str(),
                )
                logger.warning("字幕%s %s：%s", "部分完成" if state == "partial" else "失败",
                               video.name, message)
                return
            if self._canceled(job_id):
                raise CanceledError()
            self.db.update_subtitle_job(
                job_id, state="done", stage="", out_path=str(target), done_cues=total,
                total_cues=total, message=message, finished_at=now_str(),
            )
            logger.info("字幕完成 %s：%s", video.name, message)
        finally:
            shutil.rmtree(tempdir, ignore_errors=True)
            if token is not None:
                reset_group(token)
