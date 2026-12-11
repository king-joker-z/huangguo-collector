"""重复版本路由（拆分第九步）。

`/api/duplicates*` 5 个路由整段搬出。`_ensure_episodes` 仍在 api.py（其它段落
也在用），通过运行时访问器调用。
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Body

from ..api_common import fail, ok
from ..config import module_group

router = APIRouter(tags=["duplicates"])
logger = logging.getLogger(__name__)


def _api():
    from .. import api

    return api


def _db():
    return _api().db


def _settings():
    return _api().settings


def _downloads():
    return _api().downloads


def _invalidate_stats() -> None:
    _api()._invalidate_stats()


def _duplicate_page(group: str, page: int, per_page: int, q: str) -> dict:
    return _db().duplicate_groups_page(scope=group, page=page, per_page=per_page, q=q)


@router.get("/duplicates")
def duplicates(group: str = "", page: int = 1, per_page: int = 30, q: str = ""):
    return ok(**_duplicate_page(group, page, per_page, q), group=group)


@router.post("/duplicates/batch")
def batch_duplicates(payload: dict = Body(...)):
    api = _api()
    db = _db()
    settings = _settings()
    downloads = _downloads()
    ids = [int(i) for i in payload.get("ids", [])]
    action = str(payload.get("action") or "")
    if not ids:
        fail("没有选择版本")
    if action not in ("keep", "unkeep", "subscribe", "download"):
        fail("未知的批量操作")
    scope = str(payload.get("group") or "")
    quality = str(payload.get("quality") or "")
    auto = bool(payload.get("auto_download", True))
    changed = skipped = queued = failed = 0
    for drama_id in ids:
        row = db.get_drama(drama_id)
        if not row or db.is_tag_excluded(drama_id):
            skipped += 1
            continue
        drama_group = module_group(str(row["module"] or ""))
        drama_quality = quality if quality in ("hevc", "h264", "720p") else settings.get(
            "quality", group=drama_group
        )
        try:
            if action in ("keep", "unkeep"):
                db.set_duplicate_keep(drama_id, action == "keep")
                changed += 1
            elif action == "subscribe":
                if int(row["is_duplicate"] or 0):
                    db.set_duplicate_keep(drama_id, True)
                db.set_subscription(drama_id, True, drama_quality, auto)
                changed += 1
            elif action == "download":
                if int(row["is_duplicate"] or 0):
                    db.set_duplicate_keep(drama_id, True)
                api._ensure_episodes(drama_id)
                result = downloads.enqueue_all(drama_id, drama_quality)
                queued += int(result.get("queued") or 0)
                changed += 1
        except Exception:
            failed += 1
    if action == "keep":
        message = f"已独立保留 {changed} 个版本，跳过 {skipped} 个"
    elif action == "unkeep":
        message = f"已取消独立 {changed} 个版本，跳过 {skipped} 个"
    elif action == "subscribe":
        message = f"已订阅 {changed} 个版本，跳过 {skipped} 个"
    else:
        message = f"已入队 {queued} 集，处理 {changed} 个版本" + (f"，失败 {failed} 个" if failed else "")
    return ok(
        changed=changed, skipped=skipped, queued=queued, failed=failed,
        message=message,
    )


@router.post("/duplicates/{drama_id}/prefer")
def prefer_duplicate(drama_id: int, payload: dict | None = Body(None)):
    payload = payload or {}
    scope = str(payload.get("group") or "")
    try:
        _db().prefer_duplicate(drama_id, merge_metadata=bool(payload.get("merge_metadata", True)))
    except KeyError as exc:
        fail(str(exc), 404)
    except ValueError as exc:
        fail(str(exc))
    return ok(message="已设为主版本")


@router.post("/duplicates/{drama_id}/keep")
def keep_duplicate(drama_id: int, payload: dict | None = Body(None)):
    payload = payload or {}
    scope = str(payload.get("group") or "")
    try:
        _db().set_duplicate_keep(drama_id, keep=bool(payload.get("keep", True)))
    except KeyError as exc:
        fail(str(exc), 404)
    except ValueError as exc:
        fail(str(exc))
    return ok(message="已更新独立保留状态")


@router.post("/duplicates/{drama_id}/auto")
def reset_duplicate(drama_id: int, payload: dict | None = Body(None)):
    payload = payload or {}
    scope = str(payload.get("group") or "")
    try:
        _db().reset_duplicate_preference(drama_id)
    except KeyError as exc:
        fail(str(exc), 404)
    except ValueError as exc:
        fail(str(exc))
    return ok(message="已恢复自动选择")
