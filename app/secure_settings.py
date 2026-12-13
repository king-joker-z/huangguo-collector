"""敏感设置的落库加密（D2）。

为什么这么设计（保证不破坏已有用户的 Cookie / API Key）：

- **默认明文**：只有显式设置了密钥环境变量才启用加密。没设密钥的部署行为与升级前
  完全一致，库里的数据一个字节都不改，只打一条提示日志。
- **密钥优先级**：``HUANGGUO_SECRET_KEY`` 优先，``HUANGGUO_SECRET`` 仅作旧文档兼容
  兜底；两者都没设等价于「关闭加密」。
- **向后兼容**：密文带 ``enc:v1:`` 前缀，读取时按前缀判断；明文值原样返回，所以
  加密前后、加密与未加密的分区可以混存，不要求一次性全量迁移。
- **幂等迁移**：启动时扫描 settings 表，只处理「敏感键 + 非空 + 无前缀」的明文记录，
  已加密的跳过；重复启动不会重复加密，也不会把密文再加密一遍。
- **迁移前备份 + 失败回滚**：迁移前用 SQLite 在线备份 API 复制一份
  ``huangguo.db.bak-secrets-<时间戳>``；写入在一个事务里完成，任一条失败则整体回滚，
  库内仍是明文，程序继续以明文模式运行，不影响登录态。写入前还会做一次
  「解密回读比对」，避免密钥派生出错时把 Cookie 写成解不开的垃圾。
"""
from __future__ import annotations

import base64
import hashlib
import logging
import os
import sqlite3
import time
from pathlib import Path

logger = logging.getLogger(__name__)

# 密文标记：v1 = AES-256-GCM + urlsafe base64(nonce||ciphertext||tag)。
ENC_PREFIX = "enc:v1:"
# 密钥来源优先级（新变量优先，旧变量只是兼容）。
KEY_ENV_NAMES = ("HUANGGUO_SECRET_KEY", "HUANGGUO_SECRET")
_NONCE_BYTES = 12
_AAD = b"huangguo-settings-v1"

try:  # cryptography 已在 requirements 里，缺失时降级为明文而不是让服务起不来
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
except Exception:  # pragma: no cover - 仅在精简安装环境触发
    AESGCM = None  # type: ignore[assignment]

_warned_plaintext = False
_warned_no_crypto = False


class SecretDecryptError(RuntimeError):
    """密文无法解密（密钥缺失/变更/数据损坏）。"""


def key_material() -> str:
    """当前生效的密钥原文（未设置返回空串）。"""
    for name in KEY_ENV_NAMES:
        value = os.environ.get(name)
        if value and value.strip():
            return value.strip()
    return ""


def encryption_enabled() -> bool:
    """是否启用加密：有密钥且加密库可用。"""
    if AESGCM is None:
        global _warned_no_crypto
        if key_material() and not _warned_no_crypto:
            _warned_no_crypto = True
            logger.warning("已设置 %s，但缺少 cryptography 依赖，敏感设置继续以明文保存",
                           "/".join(KEY_ENV_NAMES))
        return False
    return bool(key_material())


def _derive_key() -> bytes:
    # 固定盐派生 32 字节 AES 密钥；换密钥等于换盐，天然区分不同密钥批次。
    return hashlib.sha256(_AAD + b"|" + key_material().encode("utf-8")).digest()


def is_encrypted(value: object) -> bool:
    return isinstance(value, str) and value.startswith(ENC_PREFIX)


def base_key(storage_key: object) -> str:
    """分区存储键 ``group/key`` 取最后一段，用于判断是否敏感键。"""
    return str(storage_key or "").rsplit("/", 1)[-1]


def encrypt_text(text: str) -> str:
    """加密一个值；未启用加密时原样返回（保证升级前后行为一致）。"""
    if not encryption_enabled():
        return text
    plain = str(text)
    if not plain:
        return plain  # 空串保持空串，避免「已配置」判断被密文干扰
    nonce = os.urandom(_NONCE_BYTES)
    cipher = AESGCM(_derive_key()).encrypt(nonce, plain.encode("utf-8"), _AAD)
    return ENC_PREFIX + base64.urlsafe_b64encode(nonce + cipher).decode("ascii")


def decrypt_text(value: str) -> str:
    """解密一个值；明文原样返回，解密失败抛 :class:`SecretDecryptError`。"""
    if not is_encrypted(value):
        return value
    if AESGCM is None:
        raise SecretDecryptError("缺少 cryptography 依赖，无法解密敏感设置")
    try:
        raw = base64.urlsafe_b64decode(value[len(ENC_PREFIX):].encode("ascii"))
        nonce, cipher = raw[:_NONCE_BYTES], raw[_NONCE_BYTES:]
        return AESGCM(_derive_key()).decrypt(nonce, cipher, _AAD).decode("utf-8")
    except Exception as exc:  # noqa: BLE001 - 统一转成可识别的领域异常
        raise SecretDecryptError("敏感设置解密失败（密钥变更或数据损坏）") from exc


def backup_database(db, tag: str = "secrets") -> Path | None:
    """用 SQLite 在线备份 API 复制库文件；内存库或失败返回 None。"""
    path = getattr(db, "path", None)
    if not path or str(path) == ":memory:":
        return None
    stamp = time.strftime("%Y%m%d-%H%M%S")
    source = Path(str(path))
    target = source.with_name(f"{source.name}.bak-{tag}-{stamp}")
    try:
        dest = sqlite3.connect(str(target))
        try:
            lock = getattr(db, "lock", None)
            if lock is None:
                db.conn.backup(dest)
            else:
                with lock:
                    db.conn.backup(dest)
        finally:
            dest.close()
        return target
    except Exception:  # noqa: BLE001 - 备份失败不致命，但不能冒险继续迁移
        logger.exception("敏感设置迁移前备份失败，本次跳过加密迁移")
        return None


def migrate_plaintext_secrets(db, raw: dict[str, str], is_sensitive) -> int:
    """把库里仍是明文的敏感值加密成密文，返回处理条数。

    幂等：已是 ``enc:v1:`` 的记录直接跳过，重复启动不会二次加密。
    安全：先备份 → 事务内写入 → 失败整体回滚，库内保持明文。
    """
    if not raw:
        return 0
    sensitive_plain = {
        key: value for key, value in raw.items()
        if value and str(value).strip() and not is_encrypted(value) and is_sensitive(base_key(key))
    }
    if not encryption_enabled():
        global _warned_plaintext
        if sensitive_plain and not _warned_plaintext:
            _warned_plaintext = True
            logger.warning(
                "检测到 %d 条明文敏感设置（Cookie / API Key），未设置 %s，按明文保存"
                "（与升级前一致）；如需加密请设置密钥后重启，会自动备份并迁移",
                len(sensitive_plain), "/".join(KEY_ENV_NAMES),
            )
        return 0
    if not sensitive_plain:
        return 0
    backup = backup_database(db)
    if backup is None:
        logger.error("敏感设置加密迁移已跳过（备份不可用），库内数据保持明文")
        return 0
    encrypted: dict[str, str] = {}
    try:
        for key, value in sensitive_plain.items():
            cipher = encrypt_text(value)
            # 写库前先自校验：派生密钥/加密库异常时宁可失败，也不写坏用户 Cookie。
            if decrypt_text(cipher) != value:
                raise SecretDecryptError(f"敏感设置 {base_key(key)} 加密自校验失败")
            encrypted[key] = cipher
    except SecretDecryptError:
        logger.exception("敏感设置加密自校验失败，已放弃迁移；备份：%s", backup)
        return 0
    try:
        with db.transaction():
            for key, cipher in encrypted.items():
                db.set_setting(key, cipher)
    except Exception:  # noqa: BLE001 - 失败回滚，保持明文可用
        logger.exception("敏感设置加密迁移失败，事务已回滚，库内仍为明文；备份：%s", backup)
        return 0
    logger.info("已加密 %d 条敏感设置，备份文件：%s", len(encrypted), backup)
    # 迁移成功：这份备份里是迁移前的**明文** Cookie/Key，继续留着等于把
    # 加密又旁路了。删掉；删不掉至少提示人工清理。
    try:
        backup.unlink(missing_ok=True)
    except OSError:
        logger.warning("敏感设置迁移成功，但删除明文备份失败，请手动删除：%s", backup)
    return len(encrypted)
