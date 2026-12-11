"""FastAPI 入口。"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import threading
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from PIL import Image

from .api import router
from .config import AVATARS_DIR, COVERS_DIR, VERSION, WEB_DIR, ensure_dirs, env_flag
from .logsetup import setup_logging
from .runtime import (
    db,
    downloads,
    scheduler,
    settings,
    shutdown_background_services,
    start_background_services,
)

ensure_dirs()
setup_logging()
logger = logging.getLogger(__name__)


def resolve_bind_host() -> str:
    """服务监听地址（H01）：默认只绑本机 127.0.0.1。

    - ``HUANGGUO_BIND_HOST=0.0.0.0``：明确允许局域网访问；
    - ``ALLOW_LAN=1``：同上（兼容旧用法）。
    不设置时一律只监听本机。注意容器内入口仍需监听 0.0.0.0 才能被
    端口映射接到，局域网暴露与否由 docker-compose 的宿主机侧绑定
    （``${HUANGGUO_BIND_HOST:-127.0.0.1}:8765:8765``）控制。
    ``python -m app``（app/__main__.py）已默认 127.0.0.1。
    """
    host = os.environ.get("HUANGGUO_BIND_HOST", "").strip()
    if host:
        return host
    if env_flag("ALLOW_LAN", False):
        return "0.0.0.0"
    return "127.0.0.1"


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("黄果采集器 v%s 启动；绑定=%s；下载目录=%s；封面目录=%s；ffmpeg=%s",
                VERSION, resolve_bind_host(), settings.get("download_root"),
                COVERS_DIR, downloads.ffmpeg)
    downloads.start()
    scheduler.start()
    # I01：字幕队列与写真恢复在 lifespan 里统一启动，不在模块导入时启动。
    start_background_services()
    # 后台预热首页快照：首个请求可以直接用旧快照，不必在满负载时现算。
    threading.Thread(target=lambda: db.overview(ttl=0), name="overview-warm", daemon=True).start()

    def warm_stats() -> None:
        for group in ("duanju", "film"):
            try:
                db.stats(ttl=0, group=group, include_groups=False)
            except Exception:
                pass

    threading.Thread(target=warm_stats, name="stats-warm", daemon=True).start()
    try:
        yield
    finally:
        # I01：停机收尾全部后台线程，不只停调度器/下载/维护任务。
        shutdown_background_services()
        logger.info("黄果采集器 v%s 已停止", VERSION)


app = FastAPI(title="黄果短剧采集器", version=VERSION, lifespan=lifespan)


class SelectiveGZipMiddleware(GZipMiddleware):
    """对二进制下载/视频流直接透传，不压缩。

    PDF/CBZ 本身已是压缩格式，再经 gzip 只会白烧 CPU，并让
    Content-Length/Range 失真（大 PDF 下载在 NAS 上尤其明显）。这里按路径
    跳过，而不是依赖新版 Starlette 才有的 exclude_content_types 参数，
    保证 fastapi>=0.115 允许的旧 Starlette 也不会在导入时炸掉。

    B5：level 从默认 9 降到 4。JS/JSON 在 level 4 与 level 9 的压缩率差距
    只有几个百分点，CPU 开销却差 3-5 倍；前端秒级轮询时这个差异非常明显。
    """

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http":
            path = str(scope.get("path") or "")
            if path.startswith("/api/stream") or path.endswith("/pdf"):
                await self.app(scope, receive, send)
                return
        await super().__call__(scope, receive, send)


app.add_middleware(SelectiveGZipMiddleware, minimum_size=600, compresslevel=4)


class OriginGuardMiddleware:
    """无鉴权服务的 CSRF 兜底（纯 ASGI）。

    浏览器发起的跨站请求一定会带 ``Origin``；本服务没有登录态，攻击面就是
    「任意网页用简单请求触发状态变更」。策略：POST/PUT/PATCH/DELETE 若带
    ``Origin`` 且其 host 与请求 ``Host`` 不一致，直接 403。同源请求、纯
    curl/脚本（不带 Origin）不受影响，测试的 TestClient 也不受影响。
    """

    _MUTATING = {"POST", "PUT", "PATCH", "DELETE"}

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http" or scope.get("method", "").upper() not in self._MUTATING:
            await self.app(scope, receive, send)
            return
        headers = {k.lower(): v for k, v in (scope.get("headers") or [])}
        origin = headers.get(b"origin")
        if origin:
            from urllib.parse import urlparse
            origin_host = (urlparse(origin.decode("latin-1")).hostname or "").lower()
            host_raw = headers.get(b"host", b"").decode("latin-1")
            req_host = (urlparse("//" + host_raw).hostname or "").lower()
            if origin_host and req_host and origin_host != req_host:
                body = '{"ok": false, "error": "跨站请求被拒绝"}'.encode("utf-8")
                await send({
                    "type": "http.response.start", "status": 403,
                    "headers": [(b"content-type", b"application/json; charset=utf-8"),
                                (b"content-length", str(len(body)).encode())],
                })
                await send({"type": "http.response.body", "body": body})
                return
        await self.app(scope, receive, send)


class SlowRequestMiddleware:
    """纯 ASGI 中间件：记录超过 2 秒的 /api 请求，不包裹流式响应，没有额外拷贝。"""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = str(scope.get("path") or "")
        # 大文件传输会持续几十秒到几分钟，不该按「慢请求」记日志。
        watch = (path.startswith("/api/") and "/stream" not in path
                 and not path.endswith("/pdf") and not path.endswith("/cbz"))
        started = time.perf_counter() if watch else 0.0
        await self.app(scope, receive, send)
        if watch:
            elapsed = (time.perf_counter() - started) * 1000
            if elapsed > 2000:
                logger.warning(
                    "慢请求 %.0f ms %s %s?%s", elapsed, scope.get("method"), path,
                    (scope.get("query_string") or b"").decode("utf-8", "replace")[:120],
                )


class ApiTokenMiddleware:
    """D3：``/api`` 写操作可选 Bearer Token 鉴权（``HUANGGUO_API_TOKEN``）。

    - 未设置环境变量 = 关闭，行为与升级前完全一致（默认关闭，不影响现有部署）。
    - 只拦写操作（POST/PUT/PATCH/DELETE），读接口继续开放，避免网页端全挂。
    - 网页端同源请求（带同源 ``Origin`` 或 ``Sec-Fetch-Site: same-origin``）放行，
      由 OriginGuardMiddleware 负责拦跨站；外部脚本 / curl 必须带 token。
    - 同时接受 ``Authorization: Bearer <token>`` 与 ``X-API-Token: <token>``。
    """

    _MUTATING = {"POST", "PUT", "PATCH", "DELETE"}

    def __init__(self, app) -> None:
        self.app = app

    @staticmethod
    def _token() -> str:
        return (os.environ.get("HUANGGUO_API_TOKEN") or "").strip()

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http" or scope.get("method", "").upper() not in self._MUTATING:
            await self.app(scope, receive, send)
            return
        if not str(scope.get("path") or "").startswith("/api"):
            await self.app(scope, receive, send)
            return
        token = self._token()
        if not token:
            await self.app(scope, receive, send)
            return
        headers = {k.lower(): v for k, v in (scope.get("headers") or [])}
        if self._same_origin_browser(headers):
            await self.app(scope, receive, send)
            return
        supplied = ""
        auth = headers.get(b"authorization", b"").decode("latin-1")
        if auth.lower().startswith("bearer "):
            supplied = auth[7:].strip()
        if not supplied:
            supplied = headers.get(b"x-api-token", b"").decode("latin-1").strip()
        if supplied and hmac.compare_digest(supplied, token):
            await self.app(scope, receive, send)
            return
        body = '{"ok": false, "error": "需要 API Token"}'.encode("utf-8")
        await send({
            "type": "http.response.start", "status": 401,
            "headers": [(b"content-type", b"application/json; charset=utf-8"),
                        (b"content-length", str(len(body)).encode())],
        })
        await send({"type": "http.response.body", "body": body})

    @staticmethod
    def _same_origin_browser(headers: dict[bytes, bytes]) -> bool:
        from urllib.parse import urlparse

        site = headers.get(b"sec-fetch-site", b"").decode("latin-1").lower()
        if site in {"same-origin", "none"}:
            return True
        origin = headers.get(b"origin")
        if not origin:
            return False
        origin_host = (urlparse(origin.decode("latin-1")).hostname or "").lower()
        host_raw = headers.get(b"host", b"").decode("latin-1")
        req_host = (urlparse("//" + host_raw).hostname or "").lower()
        return bool(origin_host) and origin_host == req_host


app.add_middleware(OriginGuardMiddleware)
app.add_middleware(SlowRequestMiddleware)
app.add_middleware(ApiTokenMiddleware)
app.include_router(router)

THUMB_DIR = COVERS_DIR.parent / "cache" / "cover_thumbs"


@app.get("/cover-thumb/{name:path}")
def cover_thumb(name: str, w: int = 360):
    """按需生成列表缩略图；同一张图只生成一次，详情页仍用原图。"""
    root = COVERS_DIR.resolve()
    source = (COVERS_DIR / name).resolve()
    try:
        source.relative_to(root)
    except ValueError:
        return Response(status_code=404)
    if not source.is_file():
        return Response(status_code=404)
    width = max(120, min(720, int(w or 360)))
    digest = hashlib.md5(str(source.relative_to(root)).encode("utf-8")).hexdigest()[:12]
    thumb = THUMB_DIR / f"{width}-{digest}.jpg"
    try:
        if (not thumb.is_file()) or thumb.stat().st_mtime < source.stat().st_mtime:
            THUMB_DIR.mkdir(parents=True, exist_ok=True)
            with Image.open(source) as img:
                img = img.convert("RGB")
                # 列表缩略图 360px 用 BILINEAR 足够；LANCZOS + optimize 在 NAS 上
                # 首次浏览 40 张封面要串行做 40 次高成本缩放，和首屏加载抢 CPU。
                img.thumbnail((width, width * 2), Image.Resampling.BILINEAR)
                tmp = thumb.with_suffix(".tmp")
                img.save(tmp, format="JPEG", quality=82)
                tmp.replace(thumb)
        return FileResponse(thumb, media_type="image/jpeg",
                            headers={"Cache-Control": "public, max-age=2592000"})
    except Exception:
        # 生成失败时回退原图，不能因为缩略图把封面弄丢。
        return FileResponse(source, headers={"Cache-Control": "public, max-age=86400"})


app.mount("/covers", StaticFiles(directory=str(COVERS_DIR)), name="covers")
app.mount("/avatars", StaticFiles(directory=str(AVATARS_DIR)), name="avatars")
app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")


@app.get("/")
def index():
    """首页：把 `__VERSION__` 换成 config.py 的版本号再返回。

    以前 `?v=2.0.2` 和侧栏版本是手工维护的，升级时经常忘改一处，
    浏览器就一直拿旧 app.js（2.0.2 更新日志里记录过这个问题）。
    现在静态资源缓存键只有一个来源：`app/config.py:VERSION`。
    """
    html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    html = html.replace("__VERSION__", VERSION)
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


@app.get("/favicon.ico")
def favicon():
    path = WEB_DIR / "favicon.svg"
    if path.exists():
        return FileResponse(path)
    return Response(status_code=204)
