"""标题翻译：免费 Google 翻译接口 + 本地缓存 + 后台批量任务。

翻译结果只写入 `dramas.title_zh`，`dramas.title` 始终保留站点原文，
因此同名去重（title_key）和扫描逻辑不受影响。
"""
from __future__ import annotations

import html
import logging
import re
import threading
import time
from typing import Any

import requests

from .config import USER_AGENT, module_group
from .db import Database, now_str
from .domain.progress import attach_progress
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
# Google 出口 IP 被封时的兜底源（无需 key，但配额很小，作最后一道保险）
MYMEMORY_URL = "https://api.mymemory.translated.net/get"
CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
# 中文标题里夹着的英文片段（如「中文字 Amateur Blonde」），单独拎出来翻译
LATIN_RUN_RE = re.compile(r"[A-Za-z][A-Za-z0-9'’\-\. ]{2,}")
LATIN_LETTER_RE = re.compile(r"[A-Za-z]")


class TranslateError(RuntimeError):
    """翻译失败。kind 区分原因，决定批量任务是否该提前停：

    - ``rate_limit``：限流 / 封 IP / 网络不通，会连累后续条目；
    - ``config``：备用源没配置（LibreTranslate / OpenAI 兼容接口）；
    - ``no_change``：接口把原文原样返回，等于没翻，不算失败；
    - ``other``：返回格式异常、空结果等。
    """

    def __init__(self, message: str, kind: str = "other"):
        super().__init__(message)
        self.kind = kind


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
            if piece in result:
                result = result.replace(run, "", 1)
                changed = True
                continue
            piece_key = self._zh_key(piece)
            # 空 key（译文只有标点/空白）不能当「已存在」——否则 "" in 任意串
            # 恒为真，会把原英文片段直接删掉。
            if piece_key and piece_key in self._zh_key(result):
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
        last_error = (
            "Google 翻译端点均在冷却中（此前被限流/封 IP）"
            if not strategies else "翻译接口全部不可用"
        )
        google_kinds: list[str] = []
        for attempt in range(2):
            for kind, url in strategies:
                params = (
                    {"client": "dict-chrome-ex", "sl": "auto", "tl": lang, "q": source}
                    if kind == "pairs"
                    else {"client": "gtx", "sl": "auto", "tl": lang, "dt": "t", "q": source}
                )
                try:
                    response = self._http().get(
                        url, params=params, timeout=20, proxies=proxies,
                        allow_redirects=False,
                    )
                except requests.RequestException as exc:
                    last_error = f"{url} 连接失败: {exc}"
                    google_kinds.append("rate_limit")
                    logger.warning("翻译接口连接失败 %s：%s", url, exc)
                    continue
                location = str((getattr(response, "headers", None) or {}).get("location") or "")
                if response.status_code in (301, 302, 303, 307, 308) and "/sorry/" in location:
                    # Google 把可疑 IP 重定向到验证码页：整个端点直接冷却，别再跟着跳转
                    self._cooldown[url] = time.monotonic() + ENDPOINT_COOLDOWN_SECONDS
                    last_error = f"{url} 被 Google 验证码页拦截（出口 IP 被封）"
                    google_kinds.append("rate_limit")
                    logger.warning("翻译端点被 Google 反爬拦截：%s", url)
                    continue
                if response.status_code == 429:
                    # Google 对高频/可疑 IP 返回 “Sorry...”，冷却后不再反复重试
                    newly_cooling = url not in self._cooldown
                    self._cooldown[url] = time.monotonic() + ENDPOINT_COOLDOWN_SECONDS
                    last_error = f"{url} 被限流 HTTP 429"
                    google_kinds.append("rate_limit")
                    if newly_cooling:
                        logger.warning("翻译接口被限流 %s，%d 秒内跳过该端点",
                                       url, ENDPOINT_COOLDOWN_SECONDS)
                    continue
                if response.status_code >= 400:
                    last_error = f"{url} HTTP {response.status_code}"
                    google_kinds.append("other")
                    logger.warning("翻译接口返回 %s：%s", response.status_code, url)
                    continue
                try:
                    payload: Any = response.json()
                except ValueError:
                    last_error = f"{url} 返回非 JSON"
                    google_kinds.append("other")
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
                google_kinds.append("other")
            if attempt == 0:
                time.sleep(1.2)
        # Google 全部端点不可用时，依次尝试可自建的备用源
        fallback_text, fallback_error, fallback_kind = self._request_fallback(source, lang, proxies)
        if fallback_text:
            return fallback_text
        error_kinds = google_kinds + ([fallback_kind] if fallback_kind else [])
        if "rate_limit" in error_kinds:
            fail_kind = "rate_limit"
        elif "no_change" in error_kinds:
            # 有源确实答了（哪怕答的是原文）比「另一个源没配置」更能说明问题
            fail_kind = "no_change"
        elif "config" in error_kinds:
            fail_kind = "config"
        else:
            fail_kind = "other"
        if fallback_error:
            last_error = f"{last_error}；备用源也不可用：{fallback_error}"
        elif not (
            str(self.settings.get("translate_libre_url") or "").strip()
            or str(self.settings.get("translate_llm_base") or "").strip()
            or str(self.settings.get("proxy") or "").strip()
        ):
            last_error += "；可在「设置 → 翻译接口」配置 LibreTranslate / OpenAI 兼容接口，或填 HTTP 代理"
        logger.error("翻译全部端点失败：%s（原文 %s）", last_error, source[:60])
        raise TranslateError(f"翻译失败：{last_error}", fail_kind)

    # ------------------------------------------------------- fallback providers
    def _request_fallback(self, source: str, lang: str, proxies) -> tuple[str, str, str]:
        """Google 走不通时用备用源：LibreTranslate → LLM → MyMemory。

        返回 ``(译文, 汇总错误, 失败类型)``；失败类型用于区分「没配置」和
        「被限流」，避免把配置问题误判成限流而整批提前停。
        """
        errors: list[str] = []
        kinds: list[str] = []
        for name, handler in (
            ("libre", self._fallback_libre),
            ("llm", self._fallback_llm),
            ("mymemory", self._fallback_mymemory),
        ):
            try:
                text = handler(source, lang, proxies)
            except TranslateError as exc:
                errors.append(str(exc))
                kinds.append(getattr(exc, "kind", "other"))
                continue
            except Exception as exc:  # 备用源异常不影响主链路报错
                errors.append(f"{name}: {exc}")
                kinds.append("other")
                continue
            if text and text != source:
                logger.info("翻译改用备用源 %s：%s -> %s", name, source[:40], text[:40])
                return text, "", ""
            if text == source:
                errors.append(f"{name}: 译文与原文相同")
                kinds.append("no_change")
        if "rate_limit" in kinds:
            kind = "rate_limit"
        elif "no_change" in kinds:
            kind = "no_change"
        elif "config" in kinds:
            kind = "config"
        else:
            kind = "other"
        return "", "；".join(errors[:3]), kind

    def source_status(self) -> dict[str, bool]:
        """当前有哪些翻译源可用（Google 是否在冷却、备用源是否已配置）。"""
        now = time.monotonic()
        google_urls = [GOOGLE_CLIENTS5, *GOOGLE_GTX_ENDPOINTS]
        return {
            "google": any(now >= self._cooldown.get(url, 0.0) for url in google_urls),
            "libre": bool(str(self.settings.get("translate_libre_url") or "").strip()),
            "llm": bool(
                # 本地推理服务（vLLM / Ollama / Magnitude 等）通常不需要 Key；
                # 只要求地址已配置，Key 是否填写不影响可用性。
                str(self.settings.get("translate_llm_base") or "").strip()
            ),
            "mymemory": str(self.settings.get("translate_mymemory") or "1") != "0",
        }

    def source_summary(self) -> str:
        """没有可用源时，给一句人话说明缺什么。"""
        state = self.source_status()
        parts: list[str] = []
        if not state["google"]:
            parts.append("Google 端点冷却中")
        if not state["libre"] and not state["llm"]:
            parts.append("LibreTranslate / OpenAI 兼容接口未配置")
        if not state["mymemory"]:
            parts.append("MyMemory 已关闭")
        return "，".join(parts) or "无"

    def _source_lang(self, source: str, lang: str) -> str:
        if cjk_ratio(source) > 0.35:
            return "zh-TW" if is_traditional_text(source) else "zh-CN"
        return "en"

    def _fallback_libre(self, source: str, lang: str, proxies) -> str:
        base = str(self.settings.get("translate_libre_url") or "").strip().rstrip("/")
        if not base:
            raise TranslateError("LibreTranslate 未配置", "config")
        target = str(lang or "").strip().lower()
        if target.startswith("zh-tw") or target in ("zh-hant", "zh-hk"):
            libre_target = "zt"
        elif target.startswith("zh"):
            libre_target = "zh"
        else:
            libre_target = target.split("-")[0] or "en"
        body = {
            "q": source,
            "source": "auto",
            "format": "text",
            "target": libre_target,
        }
        key = str(self.settings.get("translate_libre_key") or "").strip()
        if key:
            body["api_key"] = key
        try:
            response = self._http().post(f"{base}/translate", json=body, timeout=25, proxies=proxies)
        except requests.RequestException as exc:
            raise TranslateError(f"LibreTranslate 连接失败: {exc}", "rate_limit") from exc
        if response.status_code >= 400:
            raise TranslateError(f"LibreTranslate HTTP {response.status_code}", "rate_limit" if response.status_code == 429 else "other")
        try:
            data = response.json()
        except ValueError as exc:
            raise TranslateError("LibreTranslate 返回非 JSON", "other") from exc
        text = str(data.get("translatedText") or "").strip()
        if not text:
            raise TranslateError("LibreTranslate 返回空译文", "other")
        return text

    def _fallback_llm(self, source: str, lang: str, proxies) -> str:
        base = str(self.settings.get("translate_llm_base") or "").strip().rstrip("/")
        key = str(self.settings.get("translate_llm_key") or "").strip()
        model = str(self.settings.get("translate_llm_model") or "").strip() or "gpt-4o-mini"
        if not base:
            raise TranslateError("OpenAI 兼容接口未配置", "config")
        url = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
        lang_l = str(lang or "").strip().lower()
        if lang_l.startswith("zh-tw") or lang_l in ("zh-hant", "zh-hk"):
            target_label = "繁体中文"
        elif lang_l.startswith("zh"):
            target_label = "简体中文"
        else:
            target_label = str(lang or "").strip() or "中文"
        payload = {
            "model": model,
            "temperature": 0,
            "max_tokens": 200,
            "messages": [
                {
                    "role": "system",
                    "content": f"你是影视标题本地化工具。把用户给的标题翻译成{target_label}，"
                               "只输出译文，不要引号、不要解释、不要保留原文。",
                },
                {"role": "user", "content": source},
            ],
        }
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"

        # 很多推理模型默认开启 reasoning（xhigh 等），会把 max_tokens
        # 全部吃掉推理过程，最终 content 为 null、finish_reason=length，
        # 表现为“接口返回原文 / 失败”。标题翻译不需要思考：
        # 先试禁用 reasoning，服务端拒绝该参数时再退回无该参数的大 max_tokens。
        attempts: list[tuple[dict, int]] = []
        with_reasoning = dict(payload)
        with_reasoning["reasoning"] = {"effort": "none"}
        attempts.append((with_reasoning, 512))
        attempts.append((dict(payload), 1000))

        last_error: str = "LLM 接口返回空译文"
        for attempt_idx, (attempt_payload, attempt_max_tokens) in enumerate(attempts):
            attempt_payload["max_tokens"] = attempt_max_tokens
            try:
                response = self._http().post(
                    url, json=attempt_payload, headers=headers,
                    timeout=40, proxies=proxies,
                )
            except requests.RequestException as exc:
                raise TranslateError(f"LLM 接口连接失败: {exc}", "rate_limit") from exc
            if response.status_code >= 400:
                body = str(response.text or "")[:300]
                if attempt_idx == 0 and "reasoning" in body.lower():
                    # 服务端不接受 reasoning 参数，下一轮无该参数重试
                    logger.warning("LLM 接口拒绝 reasoning 参数 (%s)，改用无 reasoning 重试", response.status_code)
                    continue
                raise TranslateError(f"LLM 接口 HTTP {response.status_code}", "rate_limit" if response.status_code == 429 else "other")
            try:
                data = response.json()
                choice = (data.get("choices") or [{}])[0]
                message = choice.get("message") or {}
                content = message.get("content")
            except (ValueError, KeyError, IndexError, TypeError) as exc:
                raise TranslateError("LLM 接口返回格式异常", "other") from exc
            # content 为 None（推理未完成 / 被截断）不等于“原文”，也不能
            # 用 str(None) == "None" 冒充译文。此时扩大预算再试一次。
            if not content:
                last_error = "LLM 接口返回空译文（content 为空，finish_reason=%s）" % (
                    str(choice.get("finish_reason") or "")
                )
                logger.warning("LLM 返回空 content：%s，扩大 max_tokens 重试", last_error)
                continue
            # 标题是一行：多行回复只保留第一行，避免把解释/拒答带入译名。
            first_line = str(content).splitlines()[0].strip().strip('"“”').strip()
            if not first_line:
                last_error = "LLM 返回空译文"
                continue
            return first_line
        raise TranslateError(last_error, "other")

    def _fallback_mymemory(self, source: str, lang: str, proxies) -> str:
        if str(self.settings.get("translate_mymemory") or "1") == "0":
            raise TranslateError("MyMemory 已关闭", "config")
        params = {
            "q": source,
            "langpair": f"{self._source_lang(source, lang)}|{lang}",
        }
        try:
            response = self._http().get(MYMEMORY_URL, params=params, timeout=25, proxies=proxies)
        except requests.RequestException as exc:
            raise TranslateError(f"MyMemory 连接失败: {exc}", "rate_limit") from exc
        if response.status_code == 429:
            raise TranslateError("MyMemory 被限流 HTTP 429", "rate_limit")
        if response.status_code >= 400:
            raise TranslateError(f"MyMemory HTTP {response.status_code}", "rate_limit" if response.status_code == 429 else "other")
        try:
            data = response.json()
        except ValueError as exc:
            raise TranslateError("MyMemory 返回非 JSON") from exc
        if int(data.get("responseStatus") or 0) != 200:
            details = str(data.get("responseDetails") or "返回异常")
            kind = "rate_limit" if "429" in details or "LIMIT" in details.upper() else "other"
            raise TranslateError(f"MyMemory {details}", kind)
        raw = str((data.get("responseData") or {}).get("translatedText") or "")
        return html.unescape(raw).strip()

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
        self._stop = threading.Event()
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
            "pending": 0,
            "unchanged": 0,
            "failed_ids": [],
            "retry_ids": [],
            "message": "",
            "last_error": "",
            "started_at": "",
            "finished_at": "",
        }

    def status(self) -> dict:
        with self.lock:
            job = dict(self.job)
        return attach_progress(job, unit="部")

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
            status_fn = getattr(self.translator, "source_status", None)
            if rows and callable(status_fn) and not any(status_fn().values()):
                summary_fn = getattr(self.translator, "source_summary", None)
                reason = summary_fn() if callable(summary_fn) else "所有翻译源均不可用"
                # 一个源都用不了：直接拒绝，不启动任务，也不把条目记成失败
                return False, (
                    f"没有可用的翻译源：{reason}；"
                    f"未开始翻译，{len(rows)} 个标题仍待译"
                )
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
            self._stop.clear()
            self.thread.start()
        feedback = f"开始翻译 {len(rows)} 个标题"
        if skipped_zh:
            feedback += f"，{skipped_zh} 个已是中文已跳过"
        logger.info("翻译任务开始：待译 %d 个（跳过中文 %d 个）group=%s creators=%s",
                    len(rows), skipped_zh, group or "-", creator_keys or "-")
        return True, feedback

    def stop(self) -> bool:
        """停止批量翻译：当前标题译完/超时后退出，剩余条目保留待译。"""
        with self.lock:
            if self.job.get("state") != "running":
                return False
            self._stop.set()
            self.job["stopping"] = True
            self.job["message"] = "正在停止翻译…"
            thread = self.thread
        if thread and thread.is_alive():
            thread.join(timeout=3.0)
        return True

    def _run(self, rows: list[dict]) -> None:
        translated = failed = skipped = unchanged = pending = 0
        last_error = ""
        failed_ids: list[int] = []
        retry_ids: list[int] = []
        aborted = 0
        stopped = False
        processed = 0
        streak = 0
        last_kind = ""
        # 开跑先看有没有可用源：全都不可用就别硬试，一上来就给准确说明，
        # 而不是刷 3 条失败后把整批记成「待重试」。
        status_fn = getattr(self.translator, "source_status", None)
        summary_fn = getattr(self.translator, "source_summary", None)
        if rows and callable(status_fn) and not any(status_fn().values()):
            reason = summary_fn() if callable(summary_fn) else "所有翻译源均不可用"
            pending = len(rows)
            retry_ids = [int(row["id"]) for row in rows]
            message = (
                f"没有可用的翻译源：{reason}；本次未处理任何标题，"
                f"{pending} 个留待稍后重试"
            )
            with self.lock:
                self.job.update(
                    state="done",
                    pending=pending,
                    retry_ids=retry_ids,
                    last_error=reason,
                    message=message,
                    finished_at=now_str(),
                )
            logger.warning("翻译任务未启动：%s", message)
            return
        try:
            for index, row in enumerate(rows, start=1):
                if self._stop.is_set():
                    stopped = True
                    rest = [int(item["id"]) for item in rows[index - 1:]]
                    pending = len(rest)
                    retry_ids = list(failed_ids) + rest
                    break
                processed = index
                drama_id = int(row["id"])
                drama = self.db.get_drama(drama_id)
                token = set_group(module_group(str(drama["module"] or ""))) if drama else None
                try:
                    value = self.translator.translate_drama(drama_id, force=True)
                except Exception as exc:
                    last_kind = str(getattr(exc, "kind", "") or "")
                    last_error = str(exc)
                    if last_kind == "no_change":
                        # 接口把原文原样返回：没有可写入的译文，不算失败，也不该进重试队列
                        unchanged += 1
                        logger.info("翻译未改动 id=%s：接口返回原文（%s）", drama_id, last_error[:80])
                    else:
                        failed += 1
                        failed_ids.append(drama_id)
                        logger.warning("翻译失败 id=%s：%s", drama_id, exc)
                    # 限流/封 IP/未配置这类会连累后续条目的原因才累计提前停计数
                    streak = streak + 1 if last_kind in ("rate_limit", "config") else 0
                else:
                    streak = 0
                    last_kind = ""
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
                    # 进度隔离：done 只计「完成且未失败」（译出/跳过/无需改动），
                    # 失败单列，已处理写 sub_done；绝不把 index 写进 done，否则
                    # 全失败时 failed 会被契约钳成 0。
                    self.job.update(
                        done=translated + skipped + unchanged,
                        failed=failed,
                        sub_done=index,
                        sub_total=len(rows),
                        translated=translated,
                        skipped=skipped,
                        unchanged=unchanged,
                        failed_ids=list(failed_ids),
                        retry_ids=list(failed_ids),
                        last_error=last_error,
                        message=(
                            f"翻译标题 {index}/{len(rows)}（成功 {translated} · "
                            f"失败 {failed} · 未改动 {unchanged}）"
                        ),
                    )
                if streak >= 3 and index < len(rows):
                    rest = [int(item["id"]) for item in rows[index:]]
                    aborted = len(rest)
                    pending = aborted
                    retry_ids = list(failed_ids) + rest
                    logger.warning(
                        "翻译连续 %d 次限流/不可用（%s），提前停止：剩余 %d 个未处理",
                        streak, last_error[:80], aborted,
                    )
                    with self.lock:
                        self.job.update(
                            pending=pending,
                            retry_ids=list(retry_ids),
                        )
                    break
                if index < len(rows) and not self._stop.is_set():
                    time.sleep(0.4)  # 轻限速，降低被 Google 判为异常流量的概率
            with self.lock:
                message = f"完成：翻译 {translated} 个，跳过 {skipped} 个，失败 {failed} 个"
                if unchanged:
                    message += f"（{unchanged} 个接口只返回原文，未改动）"
                if stopped:
                    message = (
                        f"已停止：处理 {processed}/{len(rows)}，成功 {translated} · "
                        f"失败 {failed} · 未改动 {unchanged}；剩余 {pending} 个未处理"
                    )
                elif aborted:
                    label = "没有可用翻译源" if last_kind == "config" else "翻译接口被限流/不可用"
                    message = (
                        f"{label}，已提前停止：处理 {len(rows) - aborted}/{len(rows)}，"
                        f"成功 {translated} · 失败 {failed} · 未改动 {unchanged}，"
                        f"剩余 {pending} 个未处理（稍后可重试）"
                    )
                elif failed == 0 and translated == 0 and unchanged:
                    message += "；接口疑似没有真正翻译，请检查 OpenAI 兼容接口的模型或提示"
                if failed and last_error:
                    message += f"（原因：{last_error[:160]}）"
                self.job.update(
                    state="canceled" if stopped else "done",
                    pending=pending,
                    retry_ids=list(retry_ids) if retry_ids else list(failed_ids),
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
        finally:
            self.db.close_thread_read_conn()
