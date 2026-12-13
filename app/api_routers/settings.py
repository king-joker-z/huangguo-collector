"""设置 / 文件浏览路由（拆分第五步）。

`/api/settings`、`/api/settings/check-path`、`/api/fs/*` 及三个文件系统
辅助函数整段搬出。`_invalidate_stats` 仍留在 api.py（写入路径都在用），
这里通过运行时访问器调用；五个路由名在 api.py 重新导出，测试直接调用不变。
"""
from __future__ import annotations

import logging
import os
import shutil
from pathlib import Path

from fastapi import APIRouter, Body

from ..api_common import fail, ok
from ..config import DATA_DIR, MODULES
from ..runtime import apply_download_concurrency
from ..settings import is_sensitive_key

router = APIRouter(tags=["settings"])
logger = logging.getLogger(__name__)


def _api():
    from .. import api

    return api


def _settings():
    return _api().settings


def _invalidate_stats() -> None:
    _api()._invalidate_stats()


def _fs_roots(group: str = "") -> list[Path]:
    """文件浏览允许的根：当前分区下载根、全局下载根、数据目录（H01）。"""
    settings = _settings()
    roots: list[Path] = []
    for candidate in (settings.root_for(group), settings.root_for(""), DATA_DIR):
        try:
            resolved = Path(candidate).resolve()
        except OSError:
            continue
        if resolved not in roots:
            roots.append(resolved)
    return roots


def _fs_within(path: Path, roots: list[Path]) -> bool:
    try:
        resolved = path.resolve()
    except OSError:
        return False
    return any(resolved == root or root in resolved.parents for root in roots)


def _fs_resolve(raw: str, group: str = "") -> Path:
    """把用户给的路径解析进允许的根内；跑出根的直接 403，不静默回退。"""
    roots = _fs_roots(group)
    target = Path(raw).expanduser()
    try:
        resolved = target.resolve()
    except OSError:
        fail("路径无法解析", 400)
    if not _fs_within(resolved, roots):
        fail("只能在下载目录与数据目录内操作", 403)
    return resolved


@router.get("/settings")
def get_settings(group: str = ""):
    settings = _settings()
    # H01：敏感值（Cookie / 各 API Key / 代理口令）只返回是否已配置，不回显原值。
    return ok(
        settings=settings.all_redacted(group=group),
        settings_configured=settings.configured_keys(group=group),
        download_root_source=settings.download_root_source,
        download_root_note=(
            "下载根优先级：界面保存的值 > 环境变量 HUANGGUO_DOWNLOAD_ROOT（初始默认值）> 默认目录。"
            "界面保存过下载根后，环境变量不再覆盖它。"
        ),
        modules=list(MODULES.keys()),
        ffmpeg=bool(shutil.which("ffmpeg")),
        group=group,
    )


@router.post("/settings/check-path")
def check_download_path(payload: dict = Body(...)):
    text = str(payload.get("path") or "").strip()
    if not text:
        fail("路径不能为空")
    group = str(payload.get("group") or "")
    roots = _fs_roots(group)
    path = Path(text).expanduser()
    try:
        resolved = path.resolve()
    except OSError:
        fail("路径无法解析", 400)
    if _fs_within(resolved, roots):
        try:
            resolved.mkdir(parents=True, exist_ok=True)
            probe = resolved / ".huangguo_write_test"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink(missing_ok=True)
        except OSError as exc:
            fail(f"目录不可写: {exc}", 400)
        try:
            free = shutil.disk_usage(str(resolved)).free
        except OSError:
            free = 0
        return ok(path=str(resolved), free=free, message="目录可用")
    # H01：新下载根可能在现有根之外，允许手动输入路径，但只做只读检查，
    # 不建目录、不写探针文件，绝不向任意目录写文件。
    if resolved.exists() and resolved.is_dir():
        if not os.access(str(resolved), os.W_OK):
            fail("目录不可写", 400)
        try:
            free = shutil.disk_usage(str(resolved)).free
        except OSError:
            free = 0
        return ok(path=str(resolved), free=free, message="目录可用", outside_roots=True)
    parent = resolved.parent
    if not parent.exists() or not os.access(str(parent), os.W_OK):
        fail("目录不存在，且父目录不可写", 400)
    try:
        free = shutil.disk_usage(str(parent)).free
    except OSError:
        free = 0
    return ok(path=str(resolved), free=free,
              message="目录可用（父目录可写，保存后将创建）", outside_roots=True)


@router.get("/fs/list")
def fs_list(path: str = "", group: str = ""):
    settings = _settings()
    # H01：只能浏览下载根 / 数据目录内的目录，不能浏览任意目录。
    roots = _fs_roots(group)
    if path.strip():
        target = _fs_resolve(path.strip(), group)
    else:
        target = settings.root_for(group).resolve()
    if not target.exists() or not target.is_dir():
        fail("目录不存在", 404)
    dirs = []
    try:
        with os.scandir(target) as iterator:
            for entry in iterator:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        dirs.append({
                            "name": entry.name,
                            "path": str(Path(entry.path)),
                            "writable": os.access(entry.path, os.W_OK),
                        })
                except OSError:
                    continue
    except OSError as exc:
        fail(f"无法读取目录: {exc}", 400)
    dirs.sort(key=lambda item: item["name"].lower())
    parent = target.parent if _fs_within(target.parent, roots) else Path("")
    return ok(
        current=str(target),
        parent=str(parent) if str(parent) else "",
        dirs=dirs,
        drives=[],
        home="",
        writable=os.access(str(target), os.W_OK),
        separator=os.sep,
        roots=[str(root) for root in roots],
    )


@router.post("/fs/mkdir")
def fs_mkdir(payload: dict = Body(...)):
    parent = Path(str(payload.get("parent") or "")).expanduser()
    name = str(payload.get("name") or "").strip()
    if not name or any(ch in name for ch in '\\/:*?"<>|'):
        fail("文件夹名不合法")
    group = str(payload.get("group") or "")
    _fs_resolve(str(parent), group)
    target = parent / name
    if not _fs_within(target, _fs_roots(group)):
        fail("只能在下载目录与数据目录内创建文件夹", 403)
    try:
        target.mkdir(parents=False, exist_ok=False)
    except FileExistsError:
        fail("文件夹已存在")
    except OSError as exc:
        fail(f"创建失败: {exc}", 400)
    return ok(path=str(target.resolve()), message="文件夹已创建")


@router.put("/settings")
def update_settings(payload: dict = Body(...), group: str = ""):
    settings = _settings()
    payload = dict(payload or {})
    # 2.3.4 删除了这几个旧设置键；老浏览器缓存的 app.js 仍可能带上它们，
    # 不静默丢弃会让整次保存因「未知设置键」失败。这里直接忽略。
    for _legacy in ("photo_cbz_raw", "photo_pdf_quality", "photo_pdf_dpi"):
        payload.pop(_legacy, None)
    # H01 脱敏后的回写保护：GET 不再返回敏感值，前端保存时敏感字段是空串；
    # 空串表示“保持原值”，不要把它存成空而把 Cookie/Key 清掉。
    # 真想清空敏感值时，显式传 "__CLEAR__"。
    for key in list(payload):
        if is_sensitive_key(str(key)):
            if payload[key] == "":
                payload.pop(key)
            elif payload[key] == "__CLEAR__":
                payload[key] = ""
    try:
        settings.update(payload, group=group)
        # 下载并发 / 同站并发是「全进程单一 worker 池」的参数，必须写全局作用域。
        # 否则在某个分区页设的值只落到 {group}/concurrency，进程重启后
        # configured_workers 只读全局值又退回默认——这正是「设了 10 只跑两三路」
        # 的根因。这里显式再写一遍全局值，保证重启后依然生效。
        pool_payload = {key: payload[key] for key in ("concurrency", "site_concurrency")
                        if key in payload}
        if pool_payload:
            settings.update(pool_payload, group="")
    except ValueError as exc:
        fail(str(exc), 400)
    concurrency_result = None
    if "concurrency" in payload:
        # H06：并发改了立即生效（调大立即补 worker；调小空闲时重启 worker 池）。
        concurrency_result = apply_download_concurrency(_api().downloads, group=group or None)
    _invalidate_stats()
    comics = getattr(_api(), "comics", None)
    if comics is not None:
        try:
            comics.invalidate_paths()
        except Exception:
            pass
    return ok(
        settings=settings.all_redacted(group=group),
        settings_configured=settings.configured_keys(group=group),
        download_root_source=settings.download_root_source,
        concurrency=concurrency_result,
        message="设置已保存",
        group=group,
    )
