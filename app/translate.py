"""标题翻译：免费 Google 翻译接口 + 本地缓存 + 后台批量任务。

翻译结果只写入 `dramas.title_zh`，`dramas.title` 始终保留站点原文，
因此同名去重（title_key）和扫描逻辑不受影响。
"""
from __future__ import annotations

import logging
import re
import threading
import time
from typing import Any

import requests

from .config import USER_AGENT, module_group
from .db import Database, now_str
from .groupctx import reset_group, set_group
from .settings import Settings

logger = logging.getLogger(__name__)

# 免费翻译接口按优先级依次尝试：
# 1) clients5/dict-chrome-ex：当前可用、限流宽松，返回 [[译文, 源语言], ...]
# 2) gtx/translate_a/single：老接口，常被 Google 以 429 拦截（返回 “Sorry...”）
GOOGLE_CLIENTS5 = "https://clients5.google.com/translate_a/t"
GOOGLE_GTX_ENDPOINTS = (
    "https://translate.googleapis.com/translate_a/single",
    "https://translate.google.com/translate_a/single",
)
# 端点被 429 后按这个秒数暂时跳过，避免每次都撞墙浪费时间
ENDPOINT_COOLDOWN_SECONDS = 600
CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
# 中文标题里夹着的英文片段（如「中文字 Amateur Blonde」），单独拎出来翻译
LATIN_RUN_RE = re.compile(r"[A-Za-z][A-Za-z0-9'’\-\. ]{2,}")
LATIN_LETTER_RE = re.compile(r"[A-Za-z]")


class TranslateError(RuntimeError):
    pass


def cjk_ratio(text: str) -> float:
    raw = str(text or "")
    stripped = re.sub(r"\s+", "", raw)
    if not stripped:
        return 1.0
    return len(CJK_RE.findall(stripped)) / len(stripped)


def is_traditional_text(text: str) -> bool:
    """检测简/繁：GB2312 只收录简体常用字，繁体字大多无法编码。

    站点标题常是繁体（如「紅鑽細跟黃色螺旋飛機杯」），目标 zh-CN 时
    需要走 Google 做繁→简转换，而不是当作"已是中文"跳过。
    """
    for ch in str(text or ""):
        if "\u4e00" <= ch <= "\u9fff":
            try:
                ch.encode("gb2312")
            except UnicodeEncodeError:
                return True
    return False


def needs_script_conversion(text: str, lang: str) -> bool:
    """中文目标语言下，原文简繁与目标字形不一致时需要转换。"""
    lang_lower = str(lang or "").lower()
    if not lang_lower.startswith("zh"):
        return False
    if cjk_ratio(text) <= 0.35:
        return False
    target_traditional = lang_lower in ("zh-tw", "zh-hant")
    return is_traditional_text(text) != target_traditional


def _is_rate_limit(error: str) -> bool:
    """失败原因是否属于「接口被限流 / 网络不通」这类会连累后续请求的情况。"""
    text = str(error or "")
    markers = ("429", "限流", "冷却", "连接失败", "Timeout", "timed out", "ConnectionError")
    return any(marker in text for marker in markers)


class Translator:
    def __init__(self, db: Database, settings: Settings) -> None:
        self.db = db
        self.settings = settings
        self._session: requests.Session | None = None
        self._lock = threading.Lock()
        self._cooldown: dict[str, float] = {}

    # ------------------------------------------------------------------ http
    def _http(self) -> requests.Session:
        with self._lock:
            if self._session is None:
                session = requests.Session()
                session.headers.update({"User-Agent": USER_AGENT, "Accept": "*/*"})
                self._session = session
            return self._session

    @property
    def enabled(self) -> bool:
        return self.settings.get_bool("translate_titles", False)

    def enabled_for(self, group: str = "") -> bool:
        return self.settings.get_bool("translate_titles", False, group=group)

    @property
    def target(self) -> str:
        return (self.settings.get("translate_target") or "zh-CN").strip() or "zh-CN"

    def reset_cooldown(self) -> None:
        """用户手动重试失败项时清掉端点冷却，避免立刻又全部判失败。"""
        with self._lock:
            self._cooldown.clear()

    def target_for(self, group: str = "") -> str:
        raw = self.settings.get("translate_target", "zh-CN", group=group)
        return (raw or "zh-CN").strip() or "zh-CN"

    # ------------------------------------------------------------- translate
    def translate(self, text: str, target: str | None = None) -> str:
        source = str(text or "").strip()
        if not source:
            return ""
        lang = (target or self.target).strip() or "zh-CN"
        cached = self.db.get_translation(source, lang)
        # 缓存里如果只是原文（早期接口把「无改动」也存了），视为没有缓存，重新尝试
        if cached and cached != source:
            return cached
        zh_target = lang.lower().startswith("zh")
        proxy = self.settings.get("proxy").strip()
        proxies = {"http": proxy, "https": proxy} if proxy else None

        if zh_target and cjk_ratio(source) > 0.35 and not needs_script_conversion(source, lang):
            # 整句已是目标字形（简体→zh-CN / 繁体→zh-TW）：中英混排标题只补翻英文片段，
            # 纯中文标题不发请求。
            translated = self._translate_latin_segments(source, lang, proxies)
            if translated and translated != source:
                self.db.save_translation(source, lang, translated)
                return translated
            return source

        translated = self._request_text(source, lang, proxies)
        if not translated:
            raise TranslateError("翻译结果为空")
        if zh_target and translated == source:
            # 接口认为整句无需改写（混排标题常见）：再按英文片段补翻一次
            partial = self._translate_latin_segments(source, lang, proxies)
            if partial and partial != source:
                translated = partial
        if translated != source:
            # 无改动的结果不入缓存，避免以后永远命中「原文」而不再补翻
            self.db.save_translation(source, lang, translated)
        return translated

    def _latin_runs(self, text: str) -> list[str]:
        runs: list[str] = []
        for match in LATIN_RUN_RE.finditer(text):
            run = match.group(0).strip()
            if len(LATIN_LETTER_RE.findall(run)) >= 3:
                runs.append(run)
        return runs

    def title_needs_translation(self, text: str, lang: str = "") -> bool:
        """标题是否真的需要翻译：英文、简繁不一致、或中文里夹着英文片段。

        纯简体中文标题返回 False —— 批量翻译不应把它们算进待翻译数量。
        """
        original = str(text or "").strip()
        if not original:
            return False
        target = (lang or self.target).strip() or "zh-CN"
        if not target.lower().startswith("zh"):
            return True
        if needs_script_conversion(original, target):
            return True
        return bool(self._latin_runs(original))

    def _translate_latin_segments(self, text: str, lang: str, proxies) -> str:
        """把中文标题里的英文片段逐个翻译后拼回；任一片段失败则保留原文。"""
        runs = self._latin_runs(text)
        if not runs:
            return ""
        result = text
        changed = False
        for run in runs:
            try:
                piece = self._request_text(run, lang, proxies)
            except TranslateError:
                continue
            piece = str(piece or "").strip()
            if not piece or piece == run:
                continue
            if piece in result or self._zh_key(piece) in self._zh_key(result):
                # 站点标题本来就是「英文 + 中文」混排，中文已经有了同一句译文：
                # 直接把英文片段删掉，避免译名里出现重复的两遍
                result = result.replace(run, "", 1)
                changed = True
                continue
            result = result.replace(run, piece, 1)
            changed = True
        return self._collapse_duplicate(re.sub(r"\s+", " ", result).strip()) if changed else ""

    @staticmethod
    def _zh_key(text: str) -> str:
        """比较中文译文用：忽略「的/地/得/之」这类虚词差异。"""
        return re.sub(r"[的地得之\s]", "", str(text or ""))

    def _collapse_duplicate(self, text: str) -> str:
        """标题被翻译成「同一句重复两遍」时压回一遍。"""
        value = str(text or "").strip()
        length = len(value)
        if length < 8:
            return value
        for cut in range(4, length - 3):
            head, tail = value[:cut].strip(), value[cut:].strip()
            if not head or not tail:
                continue
            if self._zh_key(head) == self._zh_key(tail):
                return head
        return value

    def _request_text(self, source: str, lang: str, proxies) -> str:
        """按优先级请求翻译接口，返回译文；全部失败时抛出带原因的 TranslateError。"""
        strategies: list[tuple[str, str]] = []
        now = time.monotonic()
        if now >= self._cooldown.get(GOOGLE_CLIENTS5, 0.0):
            strategies.append(("pairs", GOOGLE_CLIENTS5))
        for url in GOOGLE_GTX_ENDPOINTS:
            if now >= self._cooldown.get(url, 0.0):
                strategies.append(("gtx", url))
        last_error = "翻译接口全部不可用"
        for attempt in range(2):
            for kind, url in strategies:
                params = (
                    {"client": "dict-chrome-ex", "sl": "auto", "tl": lang, "q": source}
                    if kind == "pairs"
                    else {"client": "gtx", "sl": "auto", "tl": lang, "dt": "t", "q": source}
                )
                try:
                    response = self._http().get(
                        url, params=params, timeout=20, proxies=proxies
                    )
                except requests.RequestException as exc:
                    last_error = f"{url} 连接失败: {exc}"
                    logger.warning("翻译接口连接失败 %s：%s", url, exc)
                    continue
                if response.status_code == 429:
                    # Google 对高频/可疑 IP 返回 “Sorry...”，冷却后不再反复重试
                    newly_cooling = url not in self._cooldown
                    self._cooldown[url] = time.monotonic() + ENDPOINT_COOLDOWN_SECONDS
                    last_error = f"{url} 被限流 HTTP 429"
                    if newly_cooling:
                        logger.warning("翻译接口被限流 %s，%d 秒内跳过该端点",
                                       url, ENDPOINT_COOLDOWN_SECONDS)
                    continue
                if response.status_code >= 400:
                    last_error = f"{url} HTTP {response.status_code}"
                    logger.warning("翻译接口返回 %s：%s", response.status_code, url)
                    continue
                try:
                    payload: Any = response.json()
                except ValueError:
                    last_error = f"{url} 返回非 JSON"
                    logger.warning("翻译接口返回非 JSON：%s", url)
                    continue
                text = (
                    self._join_pairs(payload) if kind == "pairs"
                    else self._join_segments(payload)
                )
                if text:
                    logger.debug("翻译命中端点 %s：%s -> %s", kind, source[:40], text[:40])
                    return text
                last_error = f"{url} 返回空结果"
            if attempt == 0:
                time.sleep(1.2)
        logger.error("翻译全部端点失败：%s（原文 %s）", last_error, source[:60])
        raise TranslateError(f"翻译失败：{last_error}")

    @staticmethod
    def _join_pairs(payload: Any) -> str:
        """clients5 响应：[[译文, 源语言], ...]，也可能直接是字符串。"""
        if isinstance(payload, str):
            return payload.strip()
        if not isinstance(payload, list):
            return ""
        parts: list[str] = []
        for item in payload:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, list) and item and isinstance(item[0], str):
                parts.append(item[0])
        return "".join(parts).strip()

    @staticmethod
    def _join_segments(payload: Any) -> str:
        if not isinstance(payload, list) or not payload:
            return ""
        segments = payload[0]
        if not isinstance(segments, list):
            return ""
        parts: list[str] = []
        for segment in segments:
            if isinstance(segment, list) and segment and isinstance(segment[0], str):
                parts.append(segment[0])
        return "".join(parts).strip()

    # ---------------------------------------------------------------- dramas
    def translate_drama(self, drama_id: int, force: bool = False) -> str:
        row = self.db.get_drama(drama_id)
        if not row:
            return ""
        existing = str(row["title_zh"] or "").strip()
        if existing and not force:
            return existing
        original = str(row["title"] or "").strip()
        if not original:
            return ""
        group = module_group(str(row["module"] or ""))
        lang = self.target_for(group)
        if cjk_ratio(original) > 0.35 and lang.lower().startswith("zh"):
            # 已是目标字形的中文标题无需翻译；繁体→简体、中英混排（有英文片段）
            # 仍然要走翻译
            if not needs_script_conversion(original, lang) and not self._latin_runs(original):
                return ""
        translated = self.translate(original, lang)
        if translated and translated != original:
            self.db.set_title_zh(drama_id, translated)
            self.sync_local_titles(drama_id, group)
            return translated
        return ""

    def sync_local_titles(self, drama_id: int, group: str = "") -> None:
        """译名落库后同步本地：目录/视频改名，NFO 与海报按新名重建。

        开关 ``translate_sync_local`` 关闭时跳过；正在下载的任务也不动，
        避免改名打断写入。
        """
        try:
            detail = self.db.get_drama_detail(drama_id)
        except Exception as exc:
            logger.warning("本地同步读取详情失败 id=%s：%s", drama_id, exc)
            return
        if not detail:
            return
        group = group or module_group(str(detail.get("module") or ""))
        if not self.settings.get_bool("translate_sync_local", True, group=group):
            return
        if detail.get("tasks"):
            logger.info("本地同步跳过 id=%s：下载任务进行中", drama_id)
            return
        episodes = detail.get("episodes") or []
        if not any(ep.get("state") == "done" for ep in episodes):
            return
        from . import nfo  # 延迟导入：nfo 不依赖 translate，避免互相 import
        try:
            updates = nfo.sync_local(self.settings, detail, episodes)
        except Exception as exc:
            logger.warning("本地同步失败 id=%s：%s", drama_id, exc)
            return
        for item in updates:
            try:
                self.db.set_episode_state(
                    drama_id, int(item["ep"]), "done",
                    str(item["path"]), int(item["size"] or 0),
                )
            except Exception:
                continue
        if updates:
            logger.info(
                "本地文件已同步 id=%s：%d 个视频改名，NFO/海报已重建", drama_id, len(updates)
            )

    def maybe_translate_drama(self, drama_id: int) -> str:
        """扫描流程调用：开关打开时静默翻译，失败不影响采集。"""
        row = self.db.get_drama(drama_id)
        if not row:
            return ""
        if not self.enabled_for(module_group(str(row["module"] or ""))):
            return ""
        try:
            return self.translate_drama(drama_id)
        except Exception:
            return ""


class TitleTranslateManager:
    """批量翻译已有剧集标题，后台执行并暴露进度。"""

    def __init__(self, db: Database, settings: Settings, translator: Translator) -> None:
        self.db = db
        self.settings = settings
        self.translator = translator
        self.lock = threading.RLock()
        self.thread: threading.Thread | None = None
        self.job = self._idle()

    @staticmethod
    def _idle() -> dict:
        return {
            "state": "idle",
            "total": 0,
            "done": 0,
            "translated": 0,
            "skipped": 0,
            "failed": 0,
            "failed_ids": [],
            "message": "",
            "last_error": "",
            "started_at": "",
            "finished_at": "",
        }

    def status(self) -> dict:
        with self.lock:
            return dict(self.job)

    def start(self, drama_ids: list[int] | None = None, force: bool = False,
              group: str = "", creator_keys: list[str] | None = None
              ) -> tuple[bool, str]:
        with self.lock:
            if self.job.get("state") == "running":
                return False, "翻译任务正在进行中"
            rows = self.db.dramas_needing_translation(
                drama_ids, group=group, creator_keys=creator_keys
            )
            skipped_zh = 0
            if drama_ids:
                # 指定 id（包括「重试失败项」）时，先清掉端点冷却再跑
                self.translator.reset_cooldown()
            if force and drama_ids:
                rows = [dict(row) for row in self.db.query(
                    f"SELECT id,title FROM dramas WHERE id IN ({','.join('?' for _ in drama_ids)})",
                    drama_ids,
                )]
            else:
                # 只保留真正需要翻译的标题：纯中文（简体/目标字形）不进入任务
                picked = []
                for row in rows:
                    lang = self.translator.target_for(
                        module_group(str(row.get("module") or ""))
                    )
                    if self.translator.title_needs_translation(str(row.get("title") or ""), lang):
                        picked.append(row)
                    else:
                        skipped_zh += 1
                rows = picked
            self.job = self._idle()
            message = f"准备翻译 {len(rows)} 个标题"
            if skipped_zh:
                message += f"（{skipped_zh} 个已是中文，自动跳过）"
            self.job.update(
                {
                    "state": "running",
                    "total": len(rows),
                    "message": message,
                    "started_at": now_str(),
                }
            )
            self.thread = threading.Thread(
                target=self._run, args=(rows,), name="title-translate", daemon=True
            )
            self.thread.start()
        feedback = f"开始翻译 {len(rows)} 个标题"
        if skipped_zh:
            feedback += f"，{skipped_zh} 个已是中文已跳过"
        logger.info("翻译任务开始：待译 %d 个（跳过中文 %d 个）group=%s creators=%s",
                    len(rows), skipped_zh, group or "-", creator_keys or "-")
        return True, feedback

    def _run(self, rows: list[dict]) -> None:
        translated = failed = skipped = 0
        last_error = ""
        failed_ids: list[int] = []
        aborted = 0
        rate_limit_streak = 0
        try:
            for index, row in enumerate(rows, start=1):
                drama_id = int(row["id"])
                drama = self.db.get_drama(drama_id)
                token = set_group(module_group(str(drama["module"] or ""))) if drama else None
                try:
                    value = self.translator.translate_drama(drama_id, force=True)
                except Exception as exc:
                    failed += 1
                    failed_ids.append(drama_id)
                    last_error = str(exc)
                    logger.warning("翻译失败 id=%s：%s", drama_id, exc)
                    # 端点被限流或网络不通时，后面几乎必然全失败：连续 3 次就提前停，
                    # 把剩下的记进待重试，避免整批都刷成失败
                    rate_limit_streak = rate_limit_streak + 1 if _is_rate_limit(last_error) else 0
                else:
                    rate_limit_streak = 0
                    # 返回空串 = 无需改动（已是简体中文，或接口判定混排标题不需要改写）
                    if value:
                        translated += 1
                        logger.info("翻译成功 %d/%d id=%s：%s -> %s",
                                    index, len(rows), drama_id,
                                    str(row.get("title") or "")[:40], str(value)[:40])
                    else:
                        skipped += 1
                        logger.info("翻译跳过 %d/%d id=%s（无需改动）", index, len(rows), drama_id)
                finally:
                    if token is not None:
                        reset_group(token)
                with self.lock:
                    self.job.update(
                        done=index,
                        translated=translated,
                        skipped=skipped,
                        failed=failed,
                        failed_ids=list(failed_ids),
                        last_error=last_error,
                        message=f"翻译标题 {index}/{len(rows)}（成功 {translated} · 失败 {failed}）",
                    )
                if rate_limit_streak >= 3 and index < len(rows):
                    rest = [int(item["id"]) for item in rows[index:]]
                    aborted = len(rest)
                    failed += aborted
                    failed_ids.extend(rest)
                    logger.warning(
                        "翻译接口连续 %d 次限流/不可用，提前停止：剩余 %d 个留待重试",
                        rate_limit_streak, aborted,
                    )
                    with self.lock:
                        self.job.update(failed=failed, failed_ids=list(failed_ids))
                    break
                if index < len(rows):
                    time.sleep(0.4)  # 轻限速，降低被 Google 判为异常流量的概率
            with self.lock:
                message = f"完成：翻译 {translated} 个，跳过 {skipped} 个，失败 {failed} 个"
                if aborted:
                    message = (
                        f"接口被限流，已提前停止：处理 {len(rows) - aborted}/{len(rows)}，"
                        f"成功 {translated} 个，{failed} 个待重试"
                    )
                if failed and last_error:
                    message += f"（原因：{last_error[:160]}）"
                self.job.update(
                    state="done",
                    message=message,
                    finished_at=now_str(),
                )
            logger.info("翻译任务结束：%s", message)
        except Exception as exc:
            logger.exception("翻译任务异常")
            with self.lock:
                self.job.update(
                    state="error",
                    message=f"翻译异常：{exc}",
                    finished_at=now_str(),
                )
