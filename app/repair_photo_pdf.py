"""扫描已下载的写真 PDF，修复「一页叠了两张图 / 页面被旋转 / 被拉伸」的页面。

背景：写真套图的 PDF 早期由别的工具（或更早的采集脚本）生成，常见毛病是
**一页里画了两张整页大图**（第二张还带一点旋转），看起来就是「两张图交叉、
斜了」；有的页还把 ``/Rotate`` 写成了 90/270。原图其实都是好的，坏在页面的
内容流上。

修复方式：逐页只保留「面积最大 / 最先画」的那张整页图，需要时按 ``/Rotate``
把像素转正，然后用项目自己的写入器重新生成一个干净 PDF——一页一张图、只有
一个 ``cm``、不写 ``/Rotate``。页数和页序保持不变，原子替换原文件。

用法（容器内，工作目录 /app）：

    python -m app.repair_photo_pdf --dry-run          # 只扫描，报告有多少本有问题
    python -m app.repair_photo_pdf --apply            # 扫描并就地修复
    python -m app.repair_photo_pdf --apply --limit 50 # 先拿 50 本试

扫描是只读的；``--apply`` 只重写「一页画了两张以上整页大图」的文件，其它
文件一个字节都不动。
"""

from __future__ import annotations

import argparse
import io
import logging
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Callable

from PIL import Image

from .photos_pdf import _page_geometry, write_pdf

logger = logging.getLogger(__name__)

# 一张「整页大图」至少要占页面面积的这个比例；小图标、水印、页码不算。
FULL_PAGE_RATIO = 0.35
SKIP_DIRS = {".work", "_pdf_repair", ".trash", "__pycache__"}

_TOKEN_RE = re.compile(
    rb"([-\d.]+)[ \t\r\n]+([-\d.]+)[ \t\r\n]+([-\d.]+)[ \t\r\n]+([-\d.]+)[ \t\r\n]+"
    rb"([-\d.]+)[ \t\r\n]+([-\d.]+)[ \t\r\n]+cm"
    rb"|/([A-Za-z0-9#_.+-]+)[ \t\r\n]+Do"
)
_JPEG_SOF = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}


def iter_pdfs(root: str | Path):
    """遍历写真根目录下的 PDF，跳过工作目录和隐藏目录。"""
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
        for name in filenames:
            if name.lower().endswith(".pdf"):
                yield Path(dirpath) / name


def _jpeg_size(data: bytes) -> tuple[int, int] | None:
    """从 JPEG 头里读宽高，避免为了量尺寸把整张图解一遍。"""
    if not data.startswith(b"\xff\xd8"):
        return None
    i = 2
    end = len(data) - 9
    while i < end:
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        seg = int.from_bytes(data[i + 2:i + 4], "big")
        if marker in _JPEG_SOF:
            height = int.from_bytes(data[i + 5:i + 7], "big")
            width = int.from_bytes(data[i + 7:i + 9], "big")
            return (width, height) if width and height else None
        i += 2 + seg
    return None


def _draws(content: bytes) -> list[tuple[str, float]]:
    """按内容流顺序返回 [(XObject 名, 绘制面积)]。"""
    out: list[tuple[str, float]] = []
    matrix: tuple[float, ...] | None = None
    for match in _TOKEN_RE.finditer(content or b""):
        if match.group(1) is not None:
            try:
                matrix = tuple(float(match.group(i)) for i in range(1, 7))
            except ValueError:
                matrix = None
            continue
        name = match.group(7).decode("latin-1")
        area = abs(matrix[0] * matrix[3] - matrix[1] * matrix[2]) if matrix else 0.0
        out.append((name, area))
    return out


def _page_area(page) -> float:
    try:
        box = page.mediabox
        return max(1.0, float(box.width) * float(box.height))
    except Exception:
        return 1.0


def _page_images(page) -> dict[str, object]:
    """XObject 名（不含 /）→ pypdf ImageFile；会抽出图片数据，修复时才用。"""
    out: dict[str, object] = {}
    try:
        for image in page.images:
            name = str(getattr(image, "name", "") or "")
            if name:
                out[os.path.splitext(name)[0]] = image
    except Exception:
        pass
    return out


def _has_xobject(page) -> bool:
    try:
        resources = page.get("/Resources")
        if not resources:
            return False
        return bool(resources.get("/XObject"))
    except Exception:
        return False


def _page_image_xobjects(page) -> list[tuple[str, object]]:
    """页面上 DCTDecode 的 /Image XObject，返回 [(名字, 对象)]。

    只读流里的原始字节，不解码像素；名字不带前导斜杠。
    """
    out: list[tuple[str, object]] = []
    try:
        resources = page.get("/Resources")
        xobjects = resources.get("/XObject") if resources else None
        if not xobjects:
            return out
        for key in list(xobjects.keys()):
            try:
                obj = xobjects[key].get_object()
            except Exception:
                continue
            if obj.get("/Subtype") != "/Image":
                continue
            filters = obj.get("/Filter")
            flist = filters if isinstance(filters, list) else [filters]
            if not any(str(f) == "/DCTDecode" for f in flist):
                continue
            out.append((str(key).lstrip("/"), obj))
    except Exception:
        return out
    return out


def _dim_mismatch(page) -> list[dict]:
    """找出「声明宽高 ≠ JPEG 真实宽高」的图片。

    这是「两张图斜着叠在一起」的真正病根：少数阅读器（NAS 自带预览、
    Komga 一类）按 /Width 取行宽去读 JPEG 数据，声明多 1px 就会让每一行
    错开 1px，整页被拉成斜的、还带一份重影——PC 上的 MuPDF / PDFium
    用 JPEG 自己的尺寸，所以看起来正常。
    """
    out: list[dict] = []
    for name, obj in _page_image_xobjects(page):
        try:
            declared = (int(obj.get("/Width")), int(obj.get("/Height")))
            data = bytes(obj.get_data())
        except Exception:
            continue
        actual = _jpeg_size(data)
        if not actual or actual == declared:
            continue
        out.append({"name": name, "declared": list(declared), "actual": list(actual)})
    return out


def inspect_pdf(path: str | Path) -> dict:
    """检查一本 PDF：返回页数、叠图页、旋转页、坏页数。"""
    from pypdf import PdfReader

    result = {
        "pages": 0, "multi_pages": [], "rotated_pages": [], "no_image_pages": [],
        "dim_pages": [], "dim_samples": [], "error": "",
    }
    try:
        reader = PdfReader(str(path), strict=False)
        if reader.is_encrypted:
            result["error"] = "encrypted"
            return result
        pages = list(reader.pages)
        result["pages"] = len(pages)
        for index, page in enumerate(pages, 1):
            try:
                rotation = int(page.rotation or 0) % 360
            except Exception:
                rotation = 0
            if rotation:
                result["rotated_pages"].append(index)
            try:
                content = page.get_contents()
                # ContentStream 的 __len__ 是 0（操作符还没解析），不能用 `if content`
                # 判空，否则会把整页内容当成空流。
                data = content.get_data() if content is not None else b""
            except Exception:
                data = b""
            # 只看有没有 XObject：page.images 会把每张图的数据都抽出来，扫描
            # 三万本时太慢；真正修复时才需要图片本体。
            if not _has_xobject(page):
                result["no_image_pages"].append(index)
            area = _page_area(page)
            big = [item for item in _draws(data) if item[1] >= area * FULL_PAGE_RATIO]
            # 只有「两张以上整页大图」才判为叠图；水印、logo 那种小图不算。
            if len(big) >= 2:
                result["multi_pages"].append(index)
            mismatch = _dim_mismatch(page)
            if mismatch:
                result["dim_pages"].append(index)
                if len(result["dim_samples"]) < 5:
                    result["dim_samples"].append({"page": index, **mismatch[0]})
    except Exception as exc:  # noqa: BLE001 - 单本坏文件不能打断整次扫描
        result["error"] = f"{type(exc).__name__}: {exc}"
    return result


def _pick_image(page):
    """挑这一页该保留的那张图：优先内容流里第一张整页大图。"""
    # page.images 会消费内容流，先解析绘制顺序再取图片。
    try:
        content = page.get_contents()
        draws = _draws(content.get_data() if content is not None else b"")
    except Exception:
        draws = []
    images = _page_images(page)
    if not images:
        return None
    area = _page_area(page)
    for name, draw_area in draws:
        if draw_area >= area * FULL_PAGE_RATIO and name in images:
            return images[name]
    # 回退：像素面积最大的那张。
    best = None
    best_px = -1
    for image in images.values():
        try:
            width, height = image.image.size
            px = width * height
        except Exception:
            continue
        if px > best_px:
            best, best_px = image, px
    return best


def _rotate_upright(image: Image.Image, rotation: int) -> Image.Image:
    rotation %= 360
    if rotation == 90:
        return image.transpose(Image.Transpose.ROTATE_90)
    if rotation == 180:
        return image.transpose(Image.Transpose.ROTATE_180)
    if rotation == 270:
        return image.transpose(Image.Transpose.ROTATE_270)
    return image


def _encode(image: Image.Image, quality: int = 92) -> bytes:
    if image.mode not in ("RGB", "L"):
        image = image.convert("RGB")
    buf = io.BytesIO()
    image.save(buf, "JPEG", quality=quality, optimize=False)
    return buf.getvalue()


def repair_pdf(path: str | Path, *, verify: bool = True) -> dict:
    """重写一本 PDF：一页只留一张图、像素转正、不写 /Rotate。"""
    from pypdf import PdfReader

    source = Path(path)
    reader = PdfReader(str(source), strict=False)
    if reader.is_encrypted:
        raise ValueError("PDF 已加密")
    title = ""
    try:
        title = str((reader.metadata or {}).get("/Title") or "")
    except Exception:
        title = ""

    parts: list[tuple[bytes, float, float, int, int]] = []
    for page in reader.pages:
        image = _pick_image(page)
        if image is None:
            raise ValueError(f"第 {len(parts) + 1} 页没有可用的图片")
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
            width, height = pil.size
        else:
            size = _jpeg_size(data)
            if size is None:
                try:
                    pil = Image.open(io.BytesIO(data))
                    pil.load()
                except Exception:
                    pil = image.image
                    pil.load()
                data = _encode(pil.convert("RGB") if pil.mode not in ("RGB", "L") else pil)
                width, height = pil.size
            else:
                width, height = size
        page_w, page_h = _page_geometry(width, height)
        parts.append((data, page_w, page_h, width, height))

    target = source.with_suffix(".pdf.repaired")
    write_pdf(parts, target, title or source.stem)
    if verify:
        check = inspect_pdf(target)
        if check["error"] or check["pages"] != len(parts) or check["multi_pages"]:
            target.unlink(missing_ok=True)
            raise ValueError(f"修复后校验失败：{check}")
    os.replace(target, source)
    return {"pages": len(parts), "size": source.stat().st_size}


def repair_dims(path: str | Path, *, verify: bool = True) -> dict:
    """只把「声明宽高」改成 JPEG 的真实宽高，不重编码像素。

    页面结构本来就干净（一页一张图、不带 /Rotate）的文件走这条快路径：
    图片字节原样搬过去，只改 /Width、/Height。损失为零，一本几十页不到 1 秒。
    """
    from pypdf import PdfReader

    source = Path(path)
    reader = PdfReader(str(source), strict=False)
    if reader.is_encrypted:
        raise ValueError("PDF 已加密")
    try:
        title = str((reader.metadata or {}).get("/Title") or "")
    except Exception:
        title = ""

    parts: list[tuple[bytes, float, float, int, int]] = []
    for index, page in enumerate(reader.pages, 1):
        images = _page_image_xobjects(page)
        if len(images) != 1:
            raise ValueError(f"第 {index} 页图片数为 {len(images)}，改走完整修复")
        data = bytes(images[0][1].get_data())
        size = _jpeg_size(data)
        if not size:
            raise ValueError(f"第 {index} 页读不到 JPEG 尺寸")
        width, height = size
        try:
            box = page.mediabox
            page_w, page_h = float(box.width), float(box.height)
        except Exception:
            page_w, page_h = _page_geometry(width, height)
        # 原页框和图片比例差得多时才按图片重算，否则保留原框，版式一像素不动。
        if page_w > 0 and page_h > 0:
            want = width / height
            have = page_w / page_h
            if abs(have - want) / want > 0.01:
                page_w, page_h = _page_geometry(width, height)
        else:
            page_w, page_h = _page_geometry(width, height)
        parts.append((data, page_w, page_h, width, height))

    target = source.with_suffix(".pdf.dims")
    write_pdf(parts, target, title or source.stem)
    if verify:
        check = inspect_pdf(target)
        if (check["error"] or check["pages"] != len(parts)
                or check["multi_pages"] or check["dim_pages"]):
            target.unlink(missing_ok=True)
            raise ValueError(
                f"重写后校验失败：{check['error'] or check['pages']} 页，"
                f"叠图 {len(check['multi_pages'])}，尺寸不符 {len(check['dim_pages'])}"
            )
    os.replace(target, source)
    return {"pages": len(parts), "size": source.stat().st_size}


def run(root: str | Path, *, apply: bool = False, limit: int = 0,
        workers: int = 4, progress: Callable[[dict], None] | None = None) -> dict:
    """扫描（并可选修复）写真根目录下的全部 PDF。"""
    files = list(iter_pdfs(root))
    if limit:
        files = files[:int(limit)]
    total = len(files)
    stats = {
        "scanned": 0, "total": total, "bad_files": 0, "repaired": 0,
        "bad_pages": 0, "rotated_files": 0, "rotated_pages": 0,
        "dim_files": 0, "dim_pages": 0,
        "no_image_files": 0, "errors": 0, "skipped": 0,
        "applied": bool(apply), "phase": "scan", "samples": [],
    }
    samples: list[dict] = []
    started = time.monotonic()
    last_emit = started
    last_log = started

    def emit(*, force: bool = False, log: bool = True) -> None:
        nonlocal last_emit, last_log
        now = time.monotonic()
        if progress is not None and (force or now - last_emit >= 1.0):
            last_emit = now
            try:
                progress(dict(stats))
            except Exception:
                pass
        if log and (force or now - last_log >= 3.0):
            last_log = now
            pct = (100 * stats["scanned"] // stats["total"]) if stats["total"] else 0
            logger.info(
                "PDF 扫描 %d/%d（%d%%）· 叠图 %d 本 · 尺寸不符 %d 本 · 已修 %d 本 · 用时 %.0fs",
                stats["scanned"], stats["total"], pct, stats["bad_files"],
                stats["dim_files"], stats["repaired"], now - started,
            )

    logger.info("PDF 叠图扫描开始：%d 本 · 模式=%s · 并发=%d",
                total, "修复" if apply else "预览", max(1, int(workers or 1)))
    if progress is not None:
        try:
            progress(dict(stats))
        except Exception:
            pass

    bad: list[tuple[Path, dict]] = []
    worker_count = max(1, min(int(workers or 1), 8))

    def check(path: Path):
        return path, inspect_pdf(path)

    if worker_count == 1:
        sequence = (check(path) for path in files)
        for item in sequence:
            path, report = item
            _collect(stats, bad, samples, path, report)
            stats["scanned"] += 1
            emit()
    else:
        with ThreadPoolExecutor(max_workers=worker_count, thread_name_prefix="pdf-scan") as pool:
            futures = [pool.submit(check, path) for path in files]
            for future in as_completed(futures):
                path, report = future.result()
                _collect(stats, bad, samples, path, report)
                stats["scanned"] += 1
                emit()

    stats["phase"] = "repair"
    stats["message"] = (
        f"扫描完成：{stats['bad_files']} 本叠图、{stats['dim_files']} 本尺寸不符" if apply else ""
    )
    emit(force=True)

    if apply and bad:
        for index, (path, report) in enumerate(bad, 1):
            try:
                # 只有叠图/旋转页才需要动像素；单纯尺寸声明不对走无损快路径。
                if report["multi_pages"] or report["rotated_pages"]:
                    repair_pdf(path)
                else:
                    repair_dims(path)
                stats["repaired"] += 1
            except Exception as exc:  # noqa: BLE001 - 单本失败不影响其它
                stats["errors"] += 1
                logger.warning("PDF 修复失败 path=%s：%s", path, exc)
            stats["message"] = f"修复中 {index}/{len(bad)}"
            if progress is not None:
                try:
                    progress(dict(stats))
                except Exception:
                    pass
            if index % 10 == 0 or index == len(bad):
                logger.info("PDF 修复进度 %d/%d · 成功 %d · 失败 %d",
                            index, len(bad), stats["repaired"], stats["errors"])

    stats["elapsed"] = round(time.monotonic() - started, 1)
    stats["message"] = _summary(stats)
    emit(force=True)
    logger.info("PDF 叠图扫描结束：%s", stats["message"])
    return stats


def _collect(stats: dict, bad: list, samples: list, path: Path, report: dict) -> None:
    if report["error"]:
        stats["errors"] += 1
        return
    if report["rotated_pages"]:
        stats["rotated_files"] += 1
        stats["rotated_pages"] += len(report["rotated_pages"])
    if report["no_image_pages"]:
        stats["no_image_files"] += 1
    dims = report.get("dim_pages") or []
    if dims:
        stats["dim_files"] += 1
        stats["dim_pages"] += len(dims)
    if report["multi_pages"]:
        stats["bad_files"] += 1
        stats["bad_pages"] += len(report["multi_pages"])
    if report["multi_pages"] or dims:
        bad.append((path, report))
        if len(samples) < 10:
            samples.append({
                "path": str(path),
                "pages": (report["multi_pages"] or dims)[:12],
                "page_count": report["pages"],
                "multi": len(report["multi_pages"]),
                "dims": len(dims),
                "dim_sample": (report.get("dim_samples") or [None])[0],
            })
        stats["samples"] = samples


def _summary(stats: dict) -> str:
    if not stats["applied"]:
        if not stats["bad_files"] and not stats["dim_files"]:
            return f"扫描 {stats['scanned']} 本，没有发现叠图或尺寸不符的页面"
        parts = []
        if stats["bad_files"]:
            parts.append(f"{stats['bad_files']} 本有叠图（共 {stats['bad_pages']} 页）")
        if stats["dim_files"]:
            parts.append(f"{stats['dim_files']} 本图片尺寸声明不符（共 {stats['dim_pages']} 页）")
        return f"扫描 {stats['scanned']} 本：" + "，".join(parts) + "，可执行修复"
    parts = [f"扫描 {stats['scanned']} 本"]
    if not stats["bad_files"] and not stats["dim_files"]:
        parts.append("没有发现叠图或尺寸不符的页面")
    else:
        if stats["bad_files"]:
            parts.append(f"发现 {stats['bad_files']} 本叠图")
        if stats["dim_files"]:
            parts.append(f"{stats['dim_files']} 本尺寸声明不符")
        if stats["repaired"]:
            parts.append(f"修复 {stats['repaired']} 本")
    if stats["errors"]:
        parts.append(f"失败 {stats['errors']} 本")
    if stats["rotated_files"]:
        parts.append(f"{stats['rotated_files']} 本含旋转页")
    return "，".join(parts)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="扫描并修复写真 PDF 的叠图/旋转页")
    parser.add_argument("--root", default="", help="写真根目录（默认取应用设置）")
    parser.add_argument("--apply", action="store_true", help="就地修复（默认只扫描）")
    parser.add_argument("--dry-run", action="store_true", help="只扫描，不写文件（默认）")
    parser.add_argument("--limit", type=int, default=0, help="只处理前 N 本")
    parser.add_argument("--workers", type=int, default=4, help="扫描并发数")
    args = parser.parse_args(argv)

    from .logsetup import setup_logging

    setup_logging()
    root = Path(args.root) if args.root else _default_root()
    stats = run(root, apply=bool(args.apply and not args.dry_run),
                limit=args.limit, workers=args.workers)
    print(_summary(stats))
    for sample in stats["samples"]:
        print(f"  - {sample['path']}（{sample['page_count']} 页，问题页 {sample['pages']}）")
    return 0


def _default_root() -> Path:
    from .runtime import photos

    return photos.root


if __name__ == "__main__":
    raise SystemExit(main())
