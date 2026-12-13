"""标题翻译路由（拆分第十九步）。

`/api/translate`、`/api/dramas/{id}/translate`、`/api/translate/test` 整段搬出。
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Body

from ..api_common import fail, ok
from ..config import module_group
from ..groupctx import group_scope

router = APIRouter(tags=["title-translate"])
logger = logging.getLogger(__name__)


def _api():
    from .. import api

    return api


def _db():
    return _api().db


def _title_translate():
    return _api().title_translate


def _translator():
    return _api().translator


@router.get("/translate")
def translate_status(group: str = ""):
    return ok(
        translate=_title_translate().status(),
        enabled=_translator().enabled_for(group),
        target=_translator().target_for(group),
        group=group,
    )


@router.post("/translate")
def translate_titles(payload: dict | None = Body(None)):
    payload = payload or {}
    ids = [int(i) for i in (payload.get("ids") or [])]
    group = str(payload.get("group") or "")
    creator_keys: list[str] = []
    for creator_id in payload.get("creator_ids") or []:
        row = _db().get_creator_sub(int(creator_id))
        key = str((row or {}).get("creator_key") or "").strip()
        if key:
            creator_keys.append(key)
    if "creator_key" in payload and str(payload.get("creator_key") or "").strip():
        creator_keys.append(str(payload["creator_key"]).strip())
    started, message = _title_translate().start(
        ids or None, force=bool(payload.get("force")), group=group,
        creator_keys=creator_keys,
    )
    if not started:
        fail(message, 409)
    return ok(translate=_title_translate().status(), message=message)


@router.post("/translate/stop")
def translate_stop():
    stopped = _title_translate().stop()
    return ok(message="正在停止翻译" if stopped else "当前没有运行中的翻译任务",
              translate=_title_translate().status())


@router.post("/dramas/{drama_id}/translate")
def translate_one(drama_id: int):
    row = _api()._drama_or_404(drama_id)
    with group_scope(module_group(str(row.get("module") or ""))):
        try:
            value = _translator().translate_drama(drama_id, force=True)
        except Exception as exc:
            fail(f"翻译失败: {exc}", 502)
    if not value:
        return ok(title_zh="", message="该标题无需翻译")
    return ok(title_zh=value, drama=_db().get_drama_detail(drama_id), message="标题已翻译")


@router.post("/translate/test")
def translate_test(payload: dict | None = Body(None)):
    """设置页「测试翻译源」：走一遍完整链路，告诉用户当前哪个源能出译文。"""
    text = str((payload or {}).get("text") or "Amateur Blonde Video").strip()
    with group_scope("film"):
        try:
            value = _translator().translate(text)
        except Exception as exc:
            return ok(available=False, value="", error=str(exc)[:400])
    return ok(
        available=bool(value),
        value=value or "",
        error="" if value else "没有返回译文（标题可能已被判定为无需翻译）",
    )
