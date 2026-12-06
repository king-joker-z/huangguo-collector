"""FastAPI 入口。"""
from __future__ import annotations

import hashlib
import logging
import threading
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from PIL import Image

from .api import router
from .config import AVATARS_DIR, COVERS_DIR, VERSION, WEB_DIR, ensure_dirs
from .logsetup import setup_logging
from .runtime import db, downloads, jobs, scheduler, settings

ensure_dirs()
setup_logging()
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("黄果采集器 v%s 启动；下载目录=%s；封面目录=%s；ffmpeg=%s",
                VERSION, settings.get("download_root"), COVERS_DIR, downloads.ffmpeg)
    downloads.start()
    scheduler.start()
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
        scheduler.stop()
        downloads.shutdown()
        jobs.shutdown()
        logger.info("黄果采集器 v%s 已停止", VERSION)


app = FastAPI(title="黄果短剧采集器", version=VERSION, lifespan=lifespan)
app.add_middleware(GZipMiddleware, minimum_size=600)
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
                img.thumbnail((width, width * 2), Image.Resampling.LANCZOS)
                tmp = thumb.with_suffix(".tmp")
                img.save(tmp, format="JPEG", quality=82, optimize=True)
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
    return FileResponse(WEB_DIR / "index.html", headers={"Cache-Control": "no-store"})


@app.get("/favicon.ico")
def favicon():
    path = WEB_DIR / "favicon.svg"
    if path.exists():
        return FileResponse(path)
    return Response(status_code=204)
