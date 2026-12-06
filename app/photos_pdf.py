"""把图片列表合成 PDF（不依赖 reportlab / img2pdf）。

每张图先按 A4 版心缩放并压成 JPEG，再写入一个最小 PDF 文件。这样 75 张
1440×1920 的套图不会一次性在内存里展开成 75 个 RGB 页面，NAS 上更稳。
"""
from __future__ import annotations

import io
import os
import re
from pathlib import Path
from typing import Callable

from PIL import Image, ImageOps

A4_PORTRAIT = (595.28, 841.89)
MARGIN = 18.0
DPI = 150.0
RESAMPLE = Image.Resampling.BICUBIC


def _pdf_text(value: str) -> bytes:
    text = str(value or "")
    try:
        raw = text.encode("ascii")
        escaped = raw.replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)")
        return b"(" + escaped + b")"
    except UnicodeEncodeError:
        hexed = text.encode("utf-16-be").hex().upper()
        return f"<FEFF{hexed}>".encode("ascii")


def _page_geometry(width: int, height: int) -> tuple[float, float]:
    landscape = width > height
    max_w = (A4_PORTRAIT[1] if landscape else A4_PORTRAIT[0]) - MARGIN * 2
    max_h = (A4_PORTRAIT[0] if landscape else A4_PORTRAIT[1]) - MARGIN * 2
    scale = min(max_w / width, max_h / height, 1.0)
    return max(1.0, width * scale), max(1.0, height * scale)


def _page_jpeg(image: Image.Image, quality: int, dpi: float = DPI) -> tuple[bytes, float, float, int, int]:
    # 只有带 EXIF 旋转标记时才复制像素；普通 JPEG 直接复用。
    if image.getexif().get(274, 1) not in (0, 1):
        image = ImageOps.exif_transpose(image)
    if image.mode not in ("RGB", "L"):
        image = image.convert("RGB")
    elif image.mode == "L":
        image = image.convert("RGB")
    width, height = image.size
    if width <= 0 or height <= 0:
        raise ValueError("图片尺寸为 0")
    page_w, page_h = _page_geometry(width, height)
    # PDF 内按 dpi 取样，但不放大原图。
    px_w = max(1, min(width, int(page_w / 72.0 * dpi)))
    px_h = max(1, min(height, int(page_h / 72.0 * dpi)))
    resized = image.resize((px_w, px_h), RESAMPLE)
    buf = io.BytesIO()
    # optimize=True 对 JPEG 只多花 CPU，体积几乎不变；关闭后 NAS 上合并快约一倍。
    resized.save(buf, "JPEG", quality=max(40, min(int(quality or 82), 95)), optimize=False)
    return buf.getvalue(), page_w, page_h, px_w, px_h


def make_pdf(image_paths: list[str | Path], out_path: str | Path, title: str = "",
             quality: int = 82, dpi: int = 150,
             progress: Callable[[int, int], None] | None = None) -> dict:
    paths = [Path(p) for p in image_paths if Path(p).is_file()]
    if not paths:
        raise ValueError("没有可合并的图片")
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    parts: list[tuple[bytes, float, float, int, int]] = []
    try:
        total = len(paths)
        quality = max(40, min(int(quality or 82), 95))
        target_dpi = max(72, min(int(dpi or 150), 240))
        for index, path in enumerate(paths, 1):
            with Image.open(path) as image:
                width, height = image.size
                orientation = image.getexif().get(274, 1)
                # 原始 JPEG 已经接近目标分辨率时直接嵌入，不再解码/缩放/重编码。
                raw = path.stat().st_size
                if (
                    image.format == "JPEG" and image.mode == "RGB"
                    and orientation in (0, 1)
                    and quality >= 78 and target_dpi >= 150
                    and width * height <= 4_200_000 and raw <= 1_500_000
                ):
                    data = path.read_bytes()
                    if data.startswith(b"\xff\xd8"):
                        page_w, page_h = _page_geometry(width, height)
                        parts.append((data, page_w, page_h, width, height))
                        if progress:
                            progress(index, total)
                        continue
                image.load()
                parts.append(_page_jpeg(image, quality, target_dpi))
            if progress:
                progress(index, total)
    except Exception as exc:
        raise ValueError(f"图片转 PDF 失败：{path.name}: {exc}") from exc

    n = len(parts)
    total_objects = 2 + n * 3 + 1
    info_id = total_objects
    offsets: list[int] = [0] * (total_objects + 1)
    stream = io.BytesIO()
    stream.write(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")

    def write_obj(obj_id: int, body: bytes) -> None:
        offsets[obj_id] = stream.tell()
        stream.write(f"{obj_id} 0 obj\n".encode("ascii"))
        stream.write(body)
        stream.write(b"\nendobj\n")

    write_obj(1, b"<< /Type /Catalog /Pages 2 0 R >>")
    kids = []
    for i in range(n):
        page_id = 3 + i * 3
        kids.append(f"{page_id} 0 R")
    write_obj(2, f"<< /Type /Pages /Count {n} /Kids [{' '.join(kids)}] >>".encode("ascii"))

    for i, (jpeg, page_w, page_h, px_w, px_h) in enumerate(parts):
        page_id = 3 + i * 3
        content_id = page_id + 1
        image_id = page_id + 2
        page_body = (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {page_w:.3f} {page_h:.3f}] "
            f"/Resources << /XObject << /Im0 {image_id} 0 R >> >> "
            f"/Contents {content_id} 0 R >>"
        ).encode("ascii")
        write_obj(page_id, page_body)
        content = f"q\n{page_w:.3f} 0 0 {page_h:.3f} 0 0 cm\n/Im0 Do\nQ\n".encode("ascii")
        write_obj(content_id, b"<< /Length %d >>\nstream\n" % len(content) + content + b"endstream")
        image_header = (
            f"<< /Type /XObject /Subtype /Image /Width {px_w} /Height {px_h} "
            f"/ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /DCTDecode /Length {len(jpeg)} >>"
        ).encode("ascii")
        write_obj(image_id, image_header + b"\nstream\n" + jpeg + b"\nendstream")

    info = (
        f"<< /Producer (Huangguo Collector) /Title {_pdf_text(title).decode('latin-1')} >>"
    ).encode("latin-1", errors="replace")
    write_obj(info_id, info)

    xref_at = stream.tell()
    stream.write(f"xref\n0 {total_objects + 1}\n".encode("ascii"))
    stream.write(b"0000000000 65535 f \n")
    for obj_id in range(1, total_objects + 1):
        stream.write(f"{offsets[obj_id]:010d} 00000 n \n".encode("ascii"))
    stream.write(
        f"trailer\n<< /Size {total_objects + 1} /Root 1 0 R /Info {info_id} 0 R >>\n"
        f"startxref\n{xref_at}\n%%EOF\n".encode("ascii")
    )
    data = stream.getvalue()
    temp = out.with_suffix(out.suffix + ".part")
    temp.write_bytes(data)
    temp.replace(out)
    return {"path": str(out), "size": len(data), "pages": n}


def page_count(path: str | Path) -> int:
    """轻量读取 PDF 页数，用于校验；不依赖第三方库。"""
    try:
        with open(path, "rb") as handle:
            head = handle.read(65536)
            match = re.search(rb"/Type\s*/Pages\b[^>]*?/Count\s+(\d+)", head)
            if match:
                return int(match.group(1))
            raw = head + handle.read()
    except OSError:
        return 0
    return len(re.findall(rb"/Type\s+/Page\b", raw))
