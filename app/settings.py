"""可持久化的运行时设置（支持按分区隔离）。

分区语义（H02/H03/H06 修复后）：
- 每个分区只读自己的值与全局值，不会串读其它分区的值。
- 某个键在当前分区被清空（存成空串）就是空，不会再用其它分区的值“复活”。
- 读取时调用方传的默认值优先于内置默认值；只有调用方没传默认值时才用内置值。
- ``HUANGGUO_DOWNLOAD_ROOT`` 环境变量只是下载根的初始默认值；
  一旦用户在界面保存过下载根，保存的值优先，环境变量不再静默覆盖。
  当前来源见 :attr:`Settings.download_root_source`（saved/env/default）。
"""
from __future__ import annotations

import logging
import os
import re
import threading
from pathlib import Path
from urllib.parse import urlparse

from .config import DEFAULT_SETTINGS
from .db import Database
from .groupctx import get_group
from .secure_settings import (
    SecretDecryptError,
    base_key,
    decrypt_text,
    encrypt_text,
    is_encrypted,
    migrate_plaintext_secrets,
)

logger = logging.getLogger(__name__)

# 敏感键：GET /api/settings 与 /api/subtitles/config 一律脱敏，只返回是否已配置。
# 判断规则与 api.py 的 _SENSITIVE_KEY 保持一致（键名含 _key / cookie / proxy）。
SENSITIVE_KEYS = frozenset({
    "cookie",
    "proxy",
    "translate_libre_key",
    "translate_llm_key",
    "sub_llm_key",
    "sub_asr_key",
})

# 下载线程池是「全进程一个」，与分区无关。这两个键必须只有一套全局值：
# - 以前设置页按分区保存（{group}/concurrency），而进程启动时只读全局值，
#   于是「在某个分区把下载并发设成 10」重启后又退回默认，表现为「设了 10
#   却只跑 2~3 路」。这里把它们统一收敛到全局作用域（见 _migrate_pool_keys
#   与 api_routers/settings.update_settings）。
POOL_SCOPED_KEYS = ("concurrency", "site_concurrency")


def is_sensitive_key(key: str) -> bool:
    """是否敏感键：Cookie / 各类 API Key / 可能含账号口令的代理地址。"""
    name = str(key or "")
    return name in SENSITIVE_KEYS or name.endswith("_key") or name == "cookie"


def _is_int_text(text: str) -> bool:
    try:
        float(text)
    except (TypeError, ValueError):
        return False
    return True


def _validate_int(key: str, text: str, low: int, high: int) -> str:
    # 空串表示“清空/未配置”（H02：清空要生效），不按非法值拒绝。
    if str(text).strip() == "":
        return ""
    try:
        number = float(str(text).strip())
    except (TypeError, ValueError):
        raise ValueError(f"设置 {key} 应为整数，收到 {text!r}") from None
    if number != int(number):
        raise ValueError(f"设置 {key} 应为整数，收到 {text!r}")
    value = int(number)
    if not low <= value <= high:
        raise ValueError(f"设置 {key} 应在 {low}~{high} 之间，收到 {value}")
    return str(value)


def _validate_float(key: str, text: str, low: float, high: float) -> str:
    # 空串表示“清空/未配置”（H02：清空要生效），不按非法值拒绝。
    if str(text).strip() == "":
        return ""
    try:
        value = float(str(text).strip())
    except (TypeError, ValueError):
        raise ValueError(f"设置 {key} 应为数字，收到 {text!r}") from None
    if not low <= value <= high:
        raise ValueError(f"设置 {key} 应在 {low}~{high} 之间，收到 {value}")
    return str(value)


def _validate_bool(key: str, text: str) -> str:
    value = str(text).strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return "1"
    if value in {"0", "false", "no", "off", ""}:
        return "0"
    raise ValueError(f"设置 {key} 应为 0/1，收到 {text!r}")


def _validate_enum(key: str, text: str, allowed: set[str]) -> str:
    value = str(text).strip()
    if value not in allowed:
        raise ValueError(f"设置 {key} 只能是 {sorted(allowed)} 之一，收到 {text!r}")
    return value


def _validate_url(key: str, text: str) -> str:
    value = str(text).strip()
    if not value:
        return ""
    if len(value) > 2048:
        raise ValueError(f"设置 {key} 过长")
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https", "socks5", "socks5h"} or not parsed.netloc:
        raise ValueError(f"设置 {key} 应为 http(s) 地址，收到 {text!r}")
    return value


def _validate_download_root(key: str, text: str) -> str:
    value = str(text).strip()
    if not value:
        return ""
    if not os.path.isabs(value):
        raise ValueError(f"设置 {key} 应为绝对路径，收到 {text!r}")
    return value


def _validate_folder_template(key: str, text: str) -> str:
    value = str(text).strip()
    if not value:
        raise ValueError(f"设置 {key} 不能为空")
    # 绝对路径（含 Windows 盘符 C:\ / C:/、UNC \\server、以及 / 开头）一律拒绝；
    # 只检查 startswith("/") 会漏掉盘符写法，拼接后可能写到下载根之外。
    normalized = value.replace("\\", "/")
    if (normalized.startswith("/")
            or re.match(r"^[A-Za-z]:", value)
            or ".." in Path(normalized).parts):
        raise ValueError(f"设置 {key} 不能是绝对路径，也不能包含 ..，收到 {text!r}")
    return value


def _validate_subdir(key: str, text: str) -> str:
    value = str(text).strip()
    if value in {"", "."}:
        return value
    if "/" in value or "\\" in value or value in {".."} or ".." in Path(value).parts:
        raise ValueError(f"设置 {key} 不能含路径分隔符或 ..，收到 {text!r}")
    return value


def _validate_lang(key: str, text: str) -> str:
    value = str(text).strip()
    if not value:
        return ""
    if not re.fullmatch(r"[a-z]{2,5}(-[A-Z]{2})?", value):
        raise ValueError(f"设置 {key} 应为语言代码（如 zh-CN），收到 {text!r}")
    return value


def _validate_text(key: str, text: str, limit: int = 4096) -> str:
    value = "" if text is None else str(text)
    if len(value) > limit:
        raise ValueError(f"设置 {key} 过长（最多 {limit} 字符）")
    return value


_INT_RANGES: dict[str, tuple[int, int]] = {
    # concurrency 上限放宽到 99：DownloadManager 本身会在 16 封顶，
    # 旧测试与用户沿用大值时由管理器兜底，而不是保存时直接拒绝。
    "concurrency": (1, 99),
    "site_concurrency": (0, 16),
    "max_speed_mbps": (0, 100000),
    "scan_workers": (1, 32),
    "incremental_pages": (0, 1000),
    "ph_max_pages": (0, 100000),
    "ph_min_duration": (0, 100000),
    "sub_workers": (1, 8),
    "sub_trans_workers": (1, 32),
    "sub_batch_lines": (1, 200),
    "sub_batch_chars": (100, 20000),
    "sub_asr_workers": (1, 8),
    "sub_asr_threads": (0, 64),
    "photo_workers": (1, 16),
    "photo_set_concurrency": (1, 10),
    "photo_scan_workers": (1, 32),
    "photo_detail_workers": (1, 32),
    "photo_merge_concurrency": (1, 8),
    "photo_max_pages": (0, 100000),
    "photo_pdf_workers": (1, 8),
    "photo_cbz_max_side": (0, 8000),   # 0=不压缩，永远原图直通
    "photo_cbz_quality": (1, 100),
    "photo_cover_width": (100, 4000),
    "photo_batch_limit": (0, 10000),
    "photo_auto_collect_limit": (0, 10000),
    "photo_tag_resync_days": (0, 3650),
    "comic_scan_workers": (1, 16),
    "comic_chapter_workers": (1, 8),
    "comic_page_workers": (1, 16),
    "comic_missing_page_tolerance": (0, 20),
    "comic_book_concurrency": (1, 8),
    "comic_pdf_workers": (1, 8),
    "comic_batch_limit": (0, 10000),
    "comic_auto_collect_limit": (0, 10000),
    "comic_cbz_max_side": (0, 8000),
    "comic_cbz_quality": (1, 100),
}

_FLOAT_RANGES: dict[str, tuple[float, float]] = {
    "min_free_gb": (0.0, 100000.0),
    "request_delay": (0.0, 120.0),
    "comic_scan_interval": (0.0, 10.0),
    "comic_block_cooldown": (0.0, 600.0),
    "comic_missing_page_ratio": (0.0, 10.0),
    "photo_wnacg_scan_interval": (0.0, 10.0),
    "photo_wnacg_block_cooldown": (0.0, 600.0),
}

_BOOL_KEYS = {
    "write_nfo", "write_fanart", "auto_tag_done", "hls_proxy", "translate_titles",
    "translate_sync_local", "translate_mymemory", "sub_auto", "photo_keep_images",
    "sub_queue_enabled",
    "photo_cbz_transcode", "photo_cbz_shrink",
    "comic_keep_images", "comic_cbz_transcode", "comic_cbz_shrink",
    "site_concurrency_migrated",
}

_ENUMS: dict[str, set[str]] = {
    "quality": {"hevc", "h264", "720p"},
    "sub_trans_engine": {"google", "llm"},
    "sub_trans_review": {"off", "suspect", "all"},
    "sub_asr_engine": {"auto", "local", "openai", "deepseek"},
    "sub_asr_local_model": {"tiny", "base", "small", "medium", "large-v3"},
}

_URL_KEYS = {
    "proxy", "translate_libre_url", "translate_llm_base", "sub_llm_base",
    "sub_asr_base", "ph_base", "xh_base", "sub_asr_hf_mirror",
}


def validate_setting(key: str, value) -> str:
    """校验单个设置值，返回入库用的规范化字符串；非法时抛 ValueError。"""
    text = "" if value is None else str(value)
    if key in _INT_RANGES:
        low, high = _INT_RANGES[key]
        return _validate_int(key, text, low, high)
    if key in _FLOAT_RANGES:
        low, high = _FLOAT_RANGES[key]
        return _validate_float(key, text, low, high)
    if key in _BOOL_KEYS:
        return _validate_bool(key, text)
    if key in _ENUMS:
        return _validate_enum(key, text, _ENUMS[key])
    if key in _URL_KEYS:
        return _validate_url(key, text)
    if key in {"download_root", "comic_root"}:
        return _validate_download_root(key, text)
    if key == "folder_template":
        return _validate_folder_template(key, text)
    if key == "photo_subdir":
        return _validate_subdir(key, text)
    if key == "comic_subdir":
        return _validate_subdir(key, text)
    if key in {"translate_target", "sub_asr_lang"}:
        return _validate_lang(key, text)
    if key == "cookie":
        return _validate_text(key, text, limit=65536)
    if key == "sub_glossary":
        return _validate_text(key, text, limit=100000)
    return _validate_text(key, text)


class Settings:
    """设置按分区存储。

    存储键为 ``"{group}/{key}"``：分区没有单独配置时回退到全局 ``key``，
    再回退到调用方默认值 / ``DEFAULT_SETTINGS``。未显式传 group 时使用当前线程的分区上下文。
    只有真正存进库里的键才算“已配置”（:attr:`_saved`），内置默认值不算。
    """

    def __init__(self, db: Database) -> None:
        self.db = db
        self.lock = threading.RLock()
        self._data: dict[str, str] = dict(DEFAULT_SETTINGS)
        saved = db.get_settings()
        # D2：启动时把历史上以明文保存的 Cookie / API Key 加密（幂等，未设密钥时不动数据）。
        migrate_plaintext_secrets(db, saved, is_sensitive_key)
        saved = self._decrypt_saved(saved)
        self._data.update(saved)
        self._saved: set[str] = set(saved)
        # 环境变量只进内置默认值（DEFAULT_SETTINGS 已在 config 里读过它），
        # 不再事后覆盖库里保存的值。见 download_root_source。
        self._migrate_legacy_site_concurrency()
        # H06 后续：把历史上按分区保存的下载并发键合并成一份全局值。
        self._migrate_pool_keys()
        # 2.3.10：旧默认 0.65 秒/6 并发在实测中会触发 429，自动升级一次。
        self._migrate_comic_scan_tuning()

    @staticmethod
    def _decrypt_saved(saved: dict[str, str]) -> dict[str, str]:
        """读库后解密敏感值；解不开时按「未配置」处理，且不覆盖库内原值。

        内存里始终持有明文，所以读取路径（get/all/configured_keys）无需关心加密。
        """
        result: dict[str, str] = {}
        for storage_key, value in saved.items():
            if is_sensitive_key(base_key(storage_key)) and is_encrypted(value):
                try:
                    result[storage_key] = decrypt_text(value)
                except SecretDecryptError:
                    logger.warning(
                        "敏感设置 %s 解密失败（密钥变更？），本次按未配置处理，"
                        "库内原值保留；请重新填写", storage_key,
                    )
                    result[storage_key] = ""
                continue
            result[storage_key] = value
        return result

    def _migrate_legacy_site_concurrency(self) -> None:
        """旧版默认把同站并发设成 1；升级后一次性解除，避免设 10 只跑 1。"""
        with self.lock:
            if str(self._data.get("site_concurrency_migrated") or "").strip() == "1":
                return
            changed = []
            for storage_key, text in list(self._data.items()):
                if storage_key != "site_concurrency" and not storage_key.endswith("/site_concurrency"):
                    continue
                try:
                    if int(float(str(text).strip())) != 1:
                        continue
                except (TypeError, ValueError):
                    continue
                self._data[storage_key] = "0"
                self.db.set_setting(storage_key, "0")
                self._saved.add(storage_key)
                changed.append(storage_key)
            self._data["site_concurrency_migrated"] = "1"
            self.db.set_setting("site_concurrency_migrated", "1")
            self._saved.add("site_concurrency_migrated")
            if changed:
                logger.warning("旧版同站并发=1 已自动解除：%s", ", ".join(changed))

    def _migrate_pool_keys(self) -> None:
        """把历史遗留的分区级下载并发键合并成一份全局值。

        下载 worker 池是全进程共享的，而旧版设置页按分区保存
        ``{group}/concurrency``；进程启动时 ``configured_workers`` 只读全局值，
        于是「在某个分区把下载并发设成 10」重启后又退回默认，用户看到的就是
        「设了 10 却只跑两三路」。这里启动时把各分区的值取最大提升到全局，
        并把分区行统一成同一份全局值，之后读写都只有一套值（幂等，可反复执行）。
        """
        with self.lock:
            for key in POOL_SCOPED_KEYS:
                group_keys: list[str] = []
                group_values: list[int] = []
                for storage_key, text in list(self._data.items()):
                    if storage_key == key or not storage_key.endswith("/" + key):
                        continue
                    group_keys.append(storage_key)
                    try:
                        group_values.append(int(float(str(text).strip() or 0)))
                    except (TypeError, ValueError):
                        continue
                if not group_keys:
                    continue
                current: int | None = None
                if key in self._saved:
                    try:
                        current = int(float(str(self._data.get(key) or 0)))
                    except (TypeError, ValueError):
                        current = None
                candidates = group_values + ([current] if current is not None else [])
                target = max(candidates) if candidates else 0
                if current != target:
                    self.db.set_setting(key, str(target))
                    self._data[key] = str(target)
                    self._saved.add(key)
                    logger.warning(
                        "下载并发配置已从分区值合并为全局 %s=%s（原值 %s）",
                        key, target, group_values,
                    )
                # 分区行统一改成同一份全局值：否则某个分区的旧值会盖住全局值，
                # 设置页显示的和真实并发对不上，保存该分区时还会把池子缩回去。
                for storage_key in group_keys:
                    try:
                        value = int(float(str(self._data.get(storage_key) or 0)))
                    except (TypeError, ValueError):
                        value = None
                    if value != target:
                        self.db.set_setting(storage_key, str(target))
                        self._data[storage_key] = str(target)
                        self._saved.add(storage_key)

    def _migrate_comic_scan_tuning(self) -> None:
        """2.3.10：把旧版漫画扫描默认值升级为实测安全值。

        设置页保存时会提交整页字段，所以旧默认 ``comic_scan_interval=0.65``
        和 ``comic_scan_workers=6`` 很可能已经写进库；只改内置默认不会生效。
        这里只迁移「恰好等于旧默认」的值，用户自定义的其它值保留；迁移只做
        一次，之后用户再改回 0.65/6 也不会被覆盖。
        """
        marker = "comic_scan_tuning_migrated_v2310"
        with self.lock:
            if str(self._data.get(marker) or "").strip() == "1":
                return
            changed: list[str] = []
            for storage_key, text in list(self._data.items()):
                key = base_key(storage_key)
                if key not in ("comic_scan_interval", "comic_scan_workers"):
                    continue
                try:
                    number = float(str(text).strip())
                except (TypeError, ValueError):
                    continue
                if key == "comic_scan_interval" and abs(number - 0.65) < 1e-6:
                    target = "1.5"
                elif key == "comic_scan_workers" and abs(number - 6.0) < 1e-6:
                    target = "3"
                else:
                    continue
                self._data[storage_key] = target
                self.db.set_setting(storage_key, target)
                self._saved.add(storage_key)
                changed.append(f"{storage_key}={text}→{target}")
            self._data[marker] = "1"
            self.db.set_setting(marker, "1")
            self._saved.add(marker)
            if changed:
                logger.warning("旧版漫画扫描限速已升级：%s", "，".join(changed))

    def reload(self) -> None:
        with self.lock:
            self._data = dict(DEFAULT_SETTINGS)
            saved = self.db.get_settings()
            # 重新加载时同样先迁移（幂等）再解密，保证设置页刷新后拿到明文。
            migrate_plaintext_secrets(self.db, saved, is_sensitive_key)
            saved = self._decrypt_saved(saved)
            self._data.update(saved)
            self._saved = set(saved)
            self._migrate_pool_keys()
            self._migrate_comic_scan_tuning()

    @property
    def download_root_source(self) -> str:
        """当前全局下载根的来源：saved（界面保存）/ env（环境变量默认值）/ default。"""
        if "download_root" in self._saved:
            return "saved"
        if os.environ.get("HUANGGUO_DOWNLOAD_ROOT"):
            return "env"
        return "default"

    @staticmethod
    def _resolve_group(group: str | None) -> str:
        return get_group() if group is None else (group or "")

    def _stored(self, storage_key: str) -> str | None:
        """只返回真正存进库里的值；没存过返回 None（内置默认值不算已配置）。"""
        if storage_key in self._saved:
            return self._data.get(storage_key)
        return None

    def get(self, key: str, default: str | None = None, group: str | None = None) -> str:
        group_key = self._resolve_group(group)
        with self.lock:
            if group_key:
                value = self._stored(f"{group_key}/{key}")
                if value is not None:
                    return value
            value = self._stored(key)
            if value is not None:
                return value
        # 调用方传了默认值就用调用方的，只有没传时才用内置默认值。
        if default is not None:
            return default
        return DEFAULT_SETTINGS.get(key, "")

    def get_effective(self, key: str, default: str | None = None,
                      group: str | None = None) -> str:
        """全局型功能（如字幕）用：当前分区 → 全局 → 调用方默认值 → 内置默认值。

        不再按字典序取任意分区的非空值：当前分区与全局都为空（或被清空）时，
        该键就是空。后台线程没有分区上下文时应显式传 group（见 groupctx），
        而不是靠这里去别的分区“借”值。
        """
        group_key = self._resolve_group(group)
        with self.lock:
            if group_key:
                value = self._stored(f"{group_key}/{key}")
                if value is not None:
                    return value
            value = self._stored(key)
            if value is not None:
                return value
        if default is not None:
            return default
        return DEFAULT_SETTINGS.get(key, "")

    def get_int(self, key: str, default: int = 0, group: str | None = None) -> int:
        try:
            return int(float(self.get(key, str(default), group=group)))
        except (TypeError, ValueError):
            return default

    def get_scoped_int(self, key: str, default: int = 0, group: str | None = None) -> int:
        """按分区取值：当前分区 → 全局 → 调用方默认值，不取其它分区的值，
        更不取所有分区的最大值（H06）。共享下载池的并发/同站上限由此取值。"""
        return self.get_int(key, default, group=group)

    def get_max_int(self, key: str, default: int = 0) -> int:
        """遗留接口：跨分区取最大值，仅供启动期兜底与兼容旧测试。

        新代码不要用它：一个分区调小会被其它分区的大值盖掉（H06）。
        并发/同站上限请用 :meth:`get_scoped_int` 按当前分区取值，
        设置保存后由 runtime.apply_download_concurrency 动态生效。
        """
        values: list[int] = []
        with self.lock:
            for storage_key, text in self._data.items():
                if storage_key != key and not storage_key.endswith("/" + key):
                    continue
                try:
                    values.append(int(float(text)))
                except (TypeError, ValueError):
                    continue
        return max(values) if values else default

    def get_float(self, key: str, default: float = 0.0, group: str | None = None) -> float:
        try:
            return float(self.get(key, str(default), group=group))
        except (TypeError, ValueError):
            return default

    def get_bool(self, key: str, default: bool = False, group: str | None = None) -> bool:
        value = self.get(key, "1" if default else "0", group=group).strip().lower()
        return value in {"1", "true", "yes", "on"}

    def update(self, values: dict, group: str | None = None) -> None:
        """原子保存一组设置。

        先全部校验（未知键、非法类型/范围直接抛 ValueError，什么都不写），
        再在同一个数据库事务里写库，写库成功后才更新内存；
        中途失败时库里回滚、内存保持原样，不留“一半内存一半库”的状态。
        """
        allowed = set(DEFAULT_SETTINGS.keys())
        unknown = [str(key) for key in values if str(key) not in allowed]
        if unknown:
            raise ValueError(f"未知设置键：{', '.join(sorted(unknown))}，已拒绝保存")
        validated = {str(key): validate_setting(str(key), value) for key, value in values.items()}
        group_key = self._resolve_group(group)
        # 库里存密文（敏感键 + 已启用加密时），内存里存明文：对外读写行为不变。
        storage = {
            (f"{group_key}/{key}" if group_key else key): text
            for key, text in validated.items()
        }
        stored = {
            storage_key: (encrypt_text(text) if is_sensitive_key(base_key(storage_key)) else text)
            for storage_key, text in storage.items()
        }
        with self.lock:
            try:
                with self.db.transaction():
                    for storage_key, text in stored.items():
                        self.db.set_setting(storage_key, text)
            except Exception:
                logger.exception("设置保存失败，已回滚，未改动内存中的设置")
                raise
            for storage_key, text in storage.items():
                self._data[storage_key] = text
                self._saved.add(storage_key)

    def all(self, group: str | None = None) -> dict[str, str]:
        return {key: self.get(key, group=group) for key in DEFAULT_SETTINGS}

    def all_redacted(self, group: str | None = None) -> dict[str, str]:
        """给 API 用的脱敏全量设置：敏感值返回空串，不泄露 Cookie / API Key。"""
        data = self.all(group=group)
        return {key: ("" if is_sensitive_key(key) else value) for key, value in data.items()}

    def configured_keys(self, group: str | None = None) -> dict[str, bool]:
        """每个键是否已配置（值非空即为已配置），供设置页显示“已配置”而不回显原值。"""
        group_key = self._resolve_group(group)
        result: dict[str, bool] = {}
        with self.lock:
            for key in DEFAULT_SETTINGS:
                value = None
                if group_key and f"{group_key}/{key}" in self._saved:
                    value = self._data.get(f"{group_key}/{key}")
                elif key in self._saved:
                    value = self._data.get(key)
                result[key] = bool((value or "").strip())
        return result

    def root_for(self, group: str | None = None) -> Path:
        raw = self.get("download_root", "", group=group) or DEFAULT_SETTINGS["download_root"]
        path = Path(raw).expanduser()
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def download_root(self) -> Path:
        return self.root_for()
