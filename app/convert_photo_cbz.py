"""把写真目录里已下载的 PDF 全量转成 CBZ（zip 打包的图片集）。

为什么要转：PDF 的页图要经过阅读器的 PDF 渲染器，`/Width` 之类的一个字段写错
（例如声明 1120、JPEG 实际 1119）就会被某些渲染器按行错误拼出「斜着叠图」；
CBZ 没有排版层，阅读器只管一张张显示图片，没这类坑，极空间 / Komga 都直接认。

转换是无损的：PDF 里本来就是 JPEG 的页原样搬进 zip，只有带 ``/Rotate`` 或
不是 JPEG 的页才会重编码。转换成功后原 PDF 移到 ``<root>/.trash/pdf/`` 下，
不会直接删掉，误操作还能捞回来。
"""

from __future__ import annotations

import io
import logging
import os
import shutil
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Callable

from PIL import Image

from .photos_cbz import page_count as cbz_page_count
from .photos_cbz import page_name, write_cbz
from .repair_photo_pdf import _jpeg_size, _pick_image, _rotate_upright, iter_pdfs

logger = logging.getLogger(__name__)

TRASH_DIR = ".trash"


def _encode(image: Image.Image, quality: int = 92) -> bytes:
    if image.mode not in ("RGB", "L"):
        image = image.convert("RGB")
    buf = io.BytesIO()
    image.save(buf, "JPEG", quality=quality, optimize=False)
    return buf.getvalue()


def pdf_pages_to_entries(path: str | Path) -> list[tuple[str, bytes]]:
    """读 PDF 每一页，产出 [(001.jpg, 字节)]。JPEG 页不重编码。"""
    from pypdf import PdfReader

    reader = PdfReader(str(path), strict=False)
    if reader.is_encrypted:
        raise ValueError("PDF 已加密")
    entries: list[tuple[str, bytes]] = []
    total_pages = len(reader.pages)
    for page in reader.pages:
        image = _pick_image(page)
        if image is None:
            raise ValueError(f"第 {len(entries) + 1} 页没有可用图片")
        try:
            rotation = int(page.rotation or 0) % 360
        except Exception:
            rotation = 0
        data = bytes(image.data)
        if rotation:
            pil = Image.open(io.BytesIO(data))
            pil.load()
            pil = _rotate_upright(pil, rotation)
            data = _encode(pil)
        elif _jpeg_size(data) is None:
            pil = Image.open(io.BytesIO(data))
            pil.load()
            data = _encode(pil)
        entries.append((page_name(len(entries) + 1, total_pages, ".jpg"), data))
    return entries


def convert_pdf(path: str | Path, *, root: str | Path | None = None,
                keep_pdf: bool = False) -> dict:
    """把一本 PDF 转成同名 CBZ；成功后把 PDF 挪进 .trash（或按参数保留）。"""
    source = Path(path)
    target = source.with_suffix(".cbz")
    if target.exists() and cbz_page_count(target):
        return {"path": str(target), "status": "exists", "pages": cbz_page_count(target)}

    entries = pdf_pages_to_entries(source)
    if not entries:
        raise ValueError("PDF 里没有页面")
    source_size = source.stat().st_size
    result = write_cbz(entries, target, title=source.stem)
    written_pages = cbz_page_count(target)
    if written_pages != len(entries):
        target.unlink(missing_ok=True)
        raise ValueError(f"CBZ 页数校验失败：{written_pages} != {len(entries)}")

    if not keep_pdf:
        base = Path(root) if root else source.parent
        try:
            trash = base / TRASH_DIR / "pdf" / source.parent.relative_to(base)
        except ValueError:
            trash = source.parent / TRASH_DIR / "pdf"
        trash.mkdir(parents=True, exist_ok=True)
        shutil.move(str(source), str(trash / source.name))
    return {
        "path": str(target),
        "status": "converted",
        "pages": len(entries),
        "size": int(result["size"]),
        "source_size": source_size,
    }


def run(root: str | Path, *, apply: bool = True, limit: int = 0, workers: int = 4,
        keep_pdf: bool = False, progress: Callable[[dict], None] | None = None) -> dict:
    """扫描写真根目录下的所有 PDF：没有同名 CBZ 的就转一本。"""
    root_path = Path(root)
    files = [p for p in iter_pdfs(root_path) if p.suffix.lower() == ".pdf"]
    if limit:
        files = files[:int(limit)]
    total = len(files)
    stats = {
        "total": total, "scanned": 0, "converted": 0, "skipped": 0, "failed": 0,
        "pages": 0, "bytes": 0, "applied": bool(apply), "phase": "convert",
        "samples": [], "errors": [],
    }
    started = time.monotonic()
    last_emit = started
    last_log = started

    def emit(*, force: bool = False) -> None:
        nonlocal last_emit, last_log
        now = time.monotonic()
        if progress is not None and (force or now - last_emit >= 0.8):
            last_emit = now
            try:
                progress(dict(stats))
            except Exception:
                pass
        if force or now - last_log >= 3.0:
            last_log = now
            pct = (100 * stats["scanned"] // total) if total else 0
            logger.info(
                "PDF→CBZ %d/%d（%d%%）· 已转 %d · 跳过 %d · 失败 %d · %.0fs",
                stats["scanned"], total, pct, stats["converted"], stats["skipped"],
                stats["failed"], now - started,
            )

    logger.info("PDF→CBZ 开始：%d 本 · 并发 %d", total, max(1, int(workers or 1)))
    emit(force=True)

    if not total:
        stats["message"] = "写真目录里没有 PDF"
        emit(force=True)
        return stats

    if not apply:
        for sample in files[:10]:
            stats["samples"].append({"path": str(sample)})
        stats["message"] = f"共 {total} 本 PDF 可转 CBZ"
        emit(force=True)
        return stats

    def work(path: Path) -> tuple[Path, dict]:
        try:
            return path, convert_pdf(path, root=root_path, keep_pdf=keep_pdf)
        except Exception as exc:  # noqa: BLE001 - 单本失败不能打断整轮
            logger.warning("PDF→CBZ 失败 path=%s：%s", path, exc)
            return path, {"status": "failed", "pages": 0, "error": f"{type(exc).__name__}: {exc}"}

    worker_count = max(1, min(int(workers or 1), 6))
    with ThreadPoolExecutor(max_workers=worker_count, thread_name_prefix="pdf2cbz") as pool:
        futures = [pool.submit(work, path) for path in files]
        for future in as_completed(futures):
            path, detail = future.result()
            stats["scanned"] += 1
            status = detail.get("status")
            if status == "failed":
                stats["failed"] += 1
                if len(stats["errors"]) < 5:
                    stats["errors"].append(f"{path.name}: {detail.get('error')}")
            else:
                stats["pages"] += int(detail.get("pages") or 0)
                stats["bytes"] += int(detail.get("size") or 0)
                if status == "exists":
                    stats["skipped"] += 1
                else:
                    stats["converted"] += 1
            emit()
    stats["elapsed"] = round(time.monotonic() - started, 1)
    stats["message"] = (f"扫描 {total} 本：转换 {stats['converted']} 本、"
                        f"已有 CBZ 跳过 {stats['skipped']} 本、失败 {stats['failed']} 本")
    if stats["errors"]:
        stats["message"] += f"；首个错误：{stats['errors'][0]}"
    emit(force=True)
    logger.info("PDF→CBZ 结束：%s", stats["message"])
    return stats


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="把写真目录里的 PDF 转成 CBZ")
    parser.add_argument("--root", default="", help="写真根目录（默认取应用设置）")
    parser.add_argument("--apply", action="store_true", help="真的转换（默认只看数量）")
    parser.add_argument("--limit", type=int, default=0, help="只处理前 N 本")
    parser.add_argument("--workers", type=int, default=4, help="并发数")
    parser.add_argument("--keep-pdf", action="store_true", help="保留原 PDF（默认挪进 .trash/pdf）")
    args = parser.parse_args(argv)

    from .logsetup import setup_logging

    setup_logging()
    root = Path(args.root) if args.root else _default_root()
    stats = run(root, apply=bool(args.apply), limit=args.limit,
                workers=args.workers, keep_pdf=args.keep_pdf)
    print(stats["message"])
    return 0


def _default_root() -> Path:
    from .runtime import photos

    return photos.root


if __name__ == "__main__":
    raise SystemExit(main())
