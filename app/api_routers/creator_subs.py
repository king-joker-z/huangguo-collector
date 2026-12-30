"""博主订阅与欧美影视路由（拆分第六步）。

`/api/creator-subs*`、`/api/creator-subs/download`、`/api/film/video` 整段搬出，
含诊断用的 `_creator_sub_probe_body`。`film_video_add` 在 api.py 重新导出，
测试里的直接调用保持有效。
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Body, Query

from ..api_common import fail, ok
from ..config import CREATOR_SOURCES, creator_module_for_source
from ..creators import CreatorNameConflict, skip_short_video
from ..groupctx import group_scope
from ..scraper import ScrapeError

router = APIRouter(tags=["creator-subs"])
logger = logging.getLogger(__name__)


def _api():
    from .. import api

    return api


def _db():
    return _api().db


def _creators():
    return _api().creators


def _translator():
    return _api().translator


def _scrapers():
    return _api().scrapers


def _scan():
    return _api().scan


def _settings():
    return _api().settings


def _downloads():
    return _api().downloads


def _invalidate_stats() -> None:
    _api()._invalidate_stats()


@router.get("/creator-subs")
def creator_subs(group: str = ""):
    creators = _creators()
    translator = _translator()
    db = _db()
    items = creators.list()
    # 每位演员名下还有多少标题真正需要翻译（纯中文标题不计入）。
    # 一次取全部待译候选再按 creator_key 汇总，避免 74 次逐演员查询。
    lang = translator.target_for("film")
    pending: dict[str, int] = {}
    src_marks = ",".join("?" for _ in CREATOR_SOURCES)
    for row in db.query(
        f"SELECT creator_key, title FROM dramas WHERE source IN ({src_marks}) AND COALESCE(title_zh,'')=''",
        list(CREATOR_SOURCES),
    ):
        title = str(row["title"] or "")
        if translator.title_needs_translation(title, lang):
            key = str(row["creator_key"] or "")
            pending[key] = pending.get(key, 0) + 1
    for item in items:
        item["translate_pending"] = pending.get(str(item.get("creator_key") or ""), 0)
    return ok(
        items=items,
        total=len(items),
        enabled=sum(1 for item in items if item.get("enabled")),
        auto=sum(1 for item in items if item.get("auto_download")),
        translate_pending=sum(int(item.get("translate_pending") or 0) for item in items),
        base=str((_scrapers().get("ph").site_base if _scrapers().get("ph") else "") or ""),
        group=group,
    )


@router.post("/creator-subs")
def creator_sub_add(payload: dict = Body(...)):
    url = str(payload.get("url") or "").strip()
    if not url:
        fail("请填写博主页地址")
    try:
        item, warning = _creators().add(
            url,
            auto_download=bool(payload.get("auto_download", True)),
            quality=str(payload.get("quality") or ""),
            max_pages=int(payload.get("max_pages") or 0),
            enabled=bool(payload.get("enabled", True)),
            video_sources=payload.get("video_sources"),
        )
    except CreatorNameConflict as exc:
        fail(str(exc), 409)
    except ScrapeError as exc:
        fail(str(exc), 502)
    except Exception as exc:
        fail(f"添加演员订阅失败: {exc}", 502)
    message = f"已订阅博主「{item.get('name') or item.get('creator_key')}」"
    if warning:
        message += f"；{warning}"
    return ok(creator=item, message=message, warning=warning)


@router.put("/creator-subs/{creator_id}")
def creator_sub_update(creator_id: int, payload: dict = Body(...)):
    try:
        item = _creators().update(creator_id, **(payload or {}))
    except KeyError:
        fail("演员订阅不存在", 404)
    except ScrapeError as exc:
        fail(str(exc), 502)
    return ok(creator=item, message="演员订阅已更新")


@router.delete("/creator-subs/{creator_id}")
def creator_sub_delete(creator_id: int):
    item = _db().get_creator_sub(creator_id) or {}
    try:
        result = _creators().delete(creator_id)
    except KeyError:
        fail("演员订阅不存在", 404)
    cancelled = int((result or {}).get("cancelled") or 0) if isinstance(result, dict) else 0
    if item:
        try:
            rows = _db().query(
                "SELECT id FROM dramas WHERE source=? AND creator_key=?",
                (str(item.get("source") or "ph"), str(item.get("creator_key") or "")),
            )
            _api().scan.drop_pending_auto([r["id"] for r in rows])
        except Exception:
            pass
    message = "已删除演员订阅"
    if cancelled:
        message += f"，并取消该博主 {cancelled} 个待下载任务"
    return ok(message=message, cancelled=cancelled)


@router.post("/creator-subs/{creator_id}/refresh")
def creator_sub_refresh(creator_id: int):
    try:
        item, message = _creators().refresh(creator_id)
    except KeyError:
        fail("演员订阅不存在", 404)
    except ScrapeError as exc:
        fail(str(exc), 502)
    return ok(creator=item, message=message)


@router.post("/creator-subs/{creator_id}/scan")
def creator_sub_scan(creator_id: int):
    item = _db().get_creator_sub(creator_id)
    if not item:
        fail("演员订阅不存在", 404)
    started, message = _scan().start(
        [creator_module_for_source(str(item.get("source") or "ph"))],
        details=True, tab=f"sub:{int(creator_id)}"
    )
    if not started:
        fail(message, 409)
    return ok(scan=_scan().status(), message=f"开始采集「{item.get('name') or item.get('creator_key')}」")


@router.get("/creator-subs/{creator_id}/probe")
def creator_sub_probe(creator_id: int, page: int = Query(1), source: str = Query("")):
    """抓一页博主页并返回解析统计，用于排查「视频很多但只入库几条」。"""
    item = _db().get_creator_sub(creator_id)
    if not item:
        fail("演员订阅不存在", 404)
    sub_source = str(item.get("source") or "ph")
    adapter = _scrapers().get(sub_source)
    if adapter is None:
        fail("欧美影视采集器未就绪", 500)
    tab = f"sub:{int(creator_id)}"
    if str(source or "").strip().lower() == "upload":
        tab += ":upload"
    with group_scope("film"):
        return _creator_sub_probe_body(
            adapter, creator_id, page, tab, module=creator_module_for_source(sub_source)
        )


def _creator_sub_probe_body(adapter, creator_id: int, page: int, tab: str,
                            module: str = "ph_creator"):
    try:
        import re

        from bs4 import BeautifulSoup

        url = adapter.list_url(tab, int(page))
        html = adapter._get_text(url)  # noqa: SLF001 诊断用，直接看原始页面
        soup = BeautifulSoup(html, "lxml")
        all_viewkeys = {
            m.group(1) for a in soup.find_all("a", href=True)
            if (m := re.search(r"viewkey=([A-Za-z0-9_-]+)", a.get("href", "")))
        }
        scope = adapter._scope_main_list(soup)  # noqa: SLF001
        scope_viewkeys = adapter._viewkey_count(scope)
        cards = adapter.parse_listing(html, module, page_url=url)
        pages = adapter.parse_pages(html)
    except ScrapeError as exc:
        fail(str(exc), 502)
    return ok(
        url=url,
        html_bytes=len(html),
        page_viewkeys=len(all_viewkeys) or len(cards),
        main_list_viewkeys=scope_viewkeys or len(cards),
        parsed=len(cards),
        pages=pages,
        titles=[str(card.get("title") or "")[:40] for card in cards[:12]],
        message=f"第{page}页：整页 {len(all_viewkeys)} 个视频链接，主列表 {scope_viewkeys} 个，解析 {len(cards)} 条",
    )


@router.post("/creator-subs/download")
def creator_subs_download(payload: dict = None):
    """把演员订阅博主的全部未下载影片加入队列（跳过低于最短时长的影片）。"""
    db = _db()
    settings = _settings()
    downloads = _downloads()
    payload = payload or {}
    ids = [int(i) for i in (payload.get("ids") or [])]
    items = _creators().list()
    if ids:
        items = [item for item in items if int(item["id"]) in ids]
    queued = skipped_short = 0
    for item in items:
        if not item.get("enabled"):
            continue
        creator_key = str(item.get("creator_key") or "")
        item_source = str(item.get("source") or "ph")
        rows = db.query(
            "SELECT id,duration FROM dramas WHERE source=? AND creator_key=? AND is_duplicate=0",
            (item_source, creator_key),
        )
        quality = str(item.get("quality") or "") or settings.get("quality", group="film")
        for row in rows:
            if skip_short_video(settings, int(row["duration"] or 0)):
                skipped_short += 1
                continue
            queued += downloads.enqueue_new(int(row["id"]), quality)["queued"]
    _invalidate_stats()
    message = f"已加入队列 {queued} 部"
    if skipped_short:
        message += f"，跳过 {skipped_short} 部低于最短时长"
    return ok(queued=queued, skipped_short=skipped_short, message=message)


@router.post("/film/video")
def film_video_add(payload: dict = Body(...)):
    """欧美影视：粘贴视频详情页地址，添加单个影片（无需订阅博主）。"""
    url = str(payload.get("url") or "").strip()
    if not url:
        fail("请填写影片地址")
    try:
        drama_id, created, message = _creators().add_video(url)
    except ScrapeError as exc:
        fail(str(exc), 502)
    except Exception as exc:
        fail(f"添加影片失败: {exc}", 502)
    if created:
        try:
            _translator().maybe_translate_drama(drama_id)
        except Exception:
            pass
    return ok(drama_id=drama_id, created=created, message=message)
