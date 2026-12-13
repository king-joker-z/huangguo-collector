"""播放代理路由（拆分第二十步）。

`/api/watch/{drama_id}/{ep}`、`/api/stream` 整段搬出。
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Query, Request
from fastapi.responses import Response

from ..scraper import ScrapeError

router = APIRouter(tags=["playback"])
logger = logging.getLogger(__name__)


def _api():
    from .. import api

    return api


@router.get("/watch/{drama_id}/{ep}")
def watch(drama_id: int, ep: int, quality: str = ""):
    try:
        return _api().hls.manifest_response(drama_id, ep, quality=quality)
    except ScrapeError as exc:
        # 只有抓取类错误转成可播放器识别的 502 m3u8；其它异常交给全局处理，
        # 不再被 `except Exception` 吞成「播放失败」，便于定位真实问题。
        logger.warning("播放代理失败 drama=%s ep=%s: %s", drama_id, ep, exc)
        return Response(status_code=502, content=f"# playback error: {exc}\n",
                        media_type="application/vnd.apple.mpegurl")


@router.get("/stream")
def stream(request: Request, u: str = Query(...), t: str = Query(...)):
    return _api().hls.stream(u, t, request.headers.get("range", ""))
