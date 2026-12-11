"""剧集路由（拆分第四步）。

`/api/dramas*`、`/api/actor-options`、`/api/open-root`、`/api/dramas/batch`
整段搬出。`_drama_or_404` / `_ensure_episodes` / `_episode_numbers` /
`_estimate` / `_open_folder` 仍留在 api.py（订阅、重复项、播放等段落也在用），
这里通过运行时访问器调用；`list_dramas` / `list_drama_ids` 在 api.py 重新导出，
测试里的直接调用保持有效。
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Body

from .. import nfo
from ..actors import ensure_avatars
from ..api_common import fail, ok
from ..config import module_group
from ..covers import recollect_drama
from ..groupctx import group_scope
from ..scraper import ScrapeError

router = APIRouter(tags=["dramas"])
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


def _scan():
    return _api().scan


def _invalidate_stats() -> None:
    _api()._invalidate_stats()


@router.get("/dramas")
def list_dramas(
    module: str = "all",
    q: str = "",
    status: str = "all",
    tag: str = "",
    sort: str = "updated",
    page: int = 1,
    per_page: int = 40,
    score_min: float = 0,
    year: int = 0,
    site_tag: str = "",
    source: str = "",
    include_duplicates: bool = False,
    group: str = "",
    creator: str = "",
):
    return ok(**_db().list_dramas(
        module, q, status, tag, sort, page, per_page, score_min, year, site_tag,
        source, include_duplicates, group, creator,
    ))


@router.get("/actor-options")
def actor_options(group: str = ""):
    """演员筛选下拉：博主订阅 + 详情页演员名。"""
    return ok(items=_db().actor_options(group))


@router.get("/drama-ids")
def list_drama_ids(
    module: str = "all",
    q: str = "",
    status: str = "all",
    tag: str = "",
    sort: str = "updated",
    score_min: float = 0,
    year: int = 0,
    site_tag: str = "",
    source: str = "",
    include_duplicates: bool = False,
    group: str = "",
    creator: str = "",
):
    ids = _db().list_drama_ids(
        module, q, status, tag, sort, score_min, year, site_tag, source,
        include_duplicates, group, creator,
    )
    return ok(ids=ids, total=len(ids))


@router.get("/dramas/{drama_id}")
def drama_detail(drama_id: int):
    api = _api()
    data = _db().get_drama_detail(drama_id)
    if not data:
        fail("剧集不存在", 404)
    data["estimate"] = api._estimate(data.get("episodes", []), int(data.get("total_ep") or 0))
    data["folder"] = str(nfo.show_folder(_settings(), data))
    data["quality_label"] = {
        "hevc": "HEVC 原画 · 体积小，默认",
        "h264": "H264 原画 · 兼容性最好",
        "720p": "720P 压缩 · 转码较慢",
    }
    return ok(drama=data)


@router.post("/dramas/{drama_id}/scan")
def scan_drama(drama_id: int):
    api = _api()
    row = api._drama_or_404(drama_id)
    source = str(row.get("source") or "huangguo")
    site_scraper = api.scrapers.get(source) or api.scraper
    with group_scope(module_group(str(row.get("module") or ""))):
        try:
            detail = site_scraper.fetch_detail(str(row["site_id"]))
            ensure_avatars(site_scraper, detail)
            _db().apply_detail(str(row["site_id"]), detail)
            site_scraper.save_cover(str(row["site_id"]), detail.get("cover_url") or "")
            _scan().auto_download(drama_id)
        except ScrapeError as exc:
            fail(f"同步失败: {exc}", 502)
    data = _db().get_drama_detail(drama_id)
    return ok(drama=data, message="详情已更新")


@router.post("/dramas/{drama_id}/recollect")
def recollect_drama_api(drama_id: int, payload: dict | None = Body(None)):
    """单剧重采：重新抓详情、海报、分集封面，并重建已下载剧集的图片与 NFO。"""
    db = _db()
    force = bool((payload or {}).get("force"))
    result = recollect_drama(db, _settings(), _api().scrapers, drama_id, force=force)
    if not result.get("ok"):
        fail(str(result.get("error") or "重采失败"), 502)
    data = db.get_drama_detail(drama_id)
    bits: list[str] = []
    if result.get("cover"):
        bits.append("海报已更新")
    elif result.get("cover_kept"):
        bits.append("海报下载失败，已保留旧图")
    elif result.get("cover_missing"):
        bits.append("海报仍缺失（站点未返回原图）")
    saved = int(result.get("episodes_saved") or 0)
    failed = int(result.get("episodes_failed") or 0)
    if saved:
        bits.append(f"集封面 +{saved}")
    if failed:
        bits.append(f"集封面失败 {failed}")
    message = "重采完成：" + ("，".join(bits) if bits else "详情已更新")
    return ok(drama=data, message=message, **result)


@router.post("/dramas/{drama_id}/download")
def download_drama(drama_id: int, payload: dict | None = Body(None)):
    api = _api()
    db = _db()
    payload = payload or {}
    row = api._ensure_episodes(drama_id)
    scope = str(payload.get("scope") or "all")
    eps = payload.get("eps") or []
    drama_group = module_group(str(row.get("module") or ""))
    quality = str(payload.get("quality") or _settings().get("quality", group=drama_group))
    force = bool(payload.get("force"))
    numbers = api._episode_numbers(drama_id, scope, [int(e) for e in eps])
    if not numbers:
        return ok(queued=0, skipped=0, message="没有需要下载的分集")
    result = _downloads().enqueue(drama_id, numbers, quality, force=force)
    if result.get("error"):
        fail(str(result["error"]), 409)
    _invalidate_stats()
    return ok(
        **result,
        message=f"已加入队列 {result['queued']} 集，跳过 {result['skipped']} 集",
        total_ep=int(row.get("total_ep") or 0),
    )


@router.post("/dramas/{drama_id}/cancel")
def cancel_drama(drama_id: int):
    count = _downloads().cancel_drama(drama_id)
    _invalidate_stats()
    return ok(canceled=count, message=f"已取消 {count} 个下载任务")


@router.post("/dramas/{drama_id}/tags")
def set_tags(drama_id: int, payload: dict = Body(...)):
    api = _api()
    db = _db()
    row = api._drama_or_404(drama_id)
    group = module_group(str(row.get("module") or ""))
    db.set_drama_tags(
        drama_id,
        [str(t) for t in payload.get("add", [])],
        [str(t) for t in payload.get("remove", [])],
        group=group,
    )
    _invalidate_stats()
    return ok(tags=db.tags_for_drama(drama_id))


@router.post("/dramas/{drama_id}/favorite")
def favorite(drama_id: int, payload: dict | None = Body(None)):
    api = _api()
    db = _db()
    row = api._drama_or_404(drama_id)
    value = int((payload or {}).get("value", 0 if row["favorite"] else 1))
    db.set_drama_fields(drama_id, favorite=1 if value else 0)
    _invalidate_stats()
    return ok(favorite=bool(value))


@router.post("/dramas/{drama_id}/clear-update")
def clear_update(drama_id: int):
    api = _api()
    api._drama_or_404(drama_id)
    _db().clear_update(drama_id)
    _invalidate_stats()
    return ok(message="已标记更新为已处理")


@router.post("/dramas/{drama_id}/nfo")
def build_nfo(drama_id: int):
    data = _db().get_drama_detail(drama_id)
    if not data:
        fail("剧集不存在", 404)
    episodes = data.get("episodes", [])
    folder = nfo.prepare_show(_settings(), data, episodes)
    for ep in episodes:
        if ep.get("state") == "done":
            nfo.write_episode_nfo(_settings(), data, ep)
    return ok(folder=str(folder), message="NFO 与海报已生成")


@router.post("/dramas/{drama_id}/open-folder")
def open_folder(drama_id: int):
    data = _db().get_drama_detail(drama_id)
    if not data:
        fail("剧集不存在", 404)
    folder = nfo.show_folder(_settings(), data)
    return _api()._open_folder(folder)


@router.post("/open-root")
def open_root(group: str = ""):
    return _api()._open_folder(_settings().root_for(group))


@router.post("/dramas/batch")
def batch(payload: dict = Body(...)):
    api = _api()
    db = _db()
    downloads = _downloads()
    ids = [int(i) for i in payload.get("ids", [])]
    action = str(payload.get("action") or "")
    if not ids:
        fail("没有选择剧集")
    quality = str(payload.get("quality") or "")
    force = bool(payload.get("force"))

    def quality_for(drama_id: int) -> str:
        if quality in ("hevc", "h264", "720p"):
            return quality
        row = db.get_drama(drama_id)
        group = module_group(str(row["module"] or "")) if row else ""
        return _settings().get("quality", group=group)

    if action in ("download", "download_new"):
        # B06：批量下载逐部计失败，汇总数字与实际一致。
        result = _scan().download_batch(
            ids, action=action,
            quality=quality if quality in ("hevc", "h264", "720p") else None,
            force=force,
        )
        _invalidate_stats()
        return ok(**result)

    if action == "scan":
        # B06：批量同步详情复用 ScanManager 的任务记录/进度/取消，
        # 已有任务在跑时拒绝，重复点击不并发跑多份。
        started, message = _scan().start_batch_detail(ids)
        if not started:
            fail(message, 409)
        return ok(scan=_scan().status(), message=message)

    if action in ("subscribe", "unsubscribe"):
        auto = bool(payload.get("auto_download", True))
        download_now = bool(payload.get("download_now"))
        changed = skipped = queued = failed = 0
        for drama_id in ids:
            row = db.get_drama(drama_id)
            if not row or int(row["is_duplicate"] or 0) or db.is_tag_excluded(drama_id):
                skipped += 1
                continue
            if action == "unsubscribe":
                if db.get_subscription(drama_id):
                    db.delete_subscription(drama_id)
                    changed += 1
                else:
                    skipped += 1
                continue
            drama_quality = quality_for(drama_id)
            db.set_subscription(drama_id, True, drama_quality, auto)
            changed += 1
            if download_now:
                try:
                    api._ensure_episodes(drama_id)
                    result = downloads.enqueue_new(drama_id, drama_quality)
                    queued += int(result.get("queued") or 0)
                except Exception:
                    failed += 1
        if action == "unsubscribe":
            _invalidate_stats()
            return ok(changed=changed, skipped=skipped,
                      message=f"已取消 {changed} 部订阅，跳过 {skipped} 部")
        _invalidate_stats()
        return ok(
            changed=changed, skipped=skipped, queued=queued, failed=failed,
            quality=quality or "按分区默认", auto_download=auto,
            message=f"已订阅 {changed} 部，跳过 {skipped} 部" + (f"，入队 {queued} 集" if queued else ""),
        )

    if action == "tag":
        add = [str(t) for t in payload.get("add", [])]
        remove = [str(t) for t in payload.get("remove", [])]
        for drama_id in ids:
            row = db.get_drama(drama_id)
            drama_group = module_group(str(row["module"] or "")) if row else ""
            db.set_drama_tags(drama_id, add, remove, group=drama_group)
        _invalidate_stats()
        return ok(message=f"已更新 {len(ids)} 部剧集的标签")

    if action == "favorite":
        value = int(payload.get("value", 1))
        for drama_id in ids:
            db.set_drama_fields(drama_id, favorite=1 if value else 0)
        _invalidate_stats()
        return ok(message="已更新收藏")

    if action == "clear_update":
        for drama_id in ids:
            db.clear_update(drama_id)
        _invalidate_stats()
        return ok(message="已处理更新标记")

    fail("未知的批量操作")
