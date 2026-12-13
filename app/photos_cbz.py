"""把图片列表打成 CBZ（就是 zip），极空间 / Komga / 各种漫画阅读器都认。

CBZ 和 PDF 的区别就是「不用排版」：一张图一个文件，阅读器自己缩放、
支持双页、翻页也快，不会出现按 `/Width` 取行宽那种兼容问题。

压缩方式用 ``ZIP_STORED``：JPEG 本身已经压过，再 deflate 只多花 CPU、
体积几乎不变。里面额外放一份 ``ComicInfo.xml``，Komga 会用它显示标题和页数。
"""
from __future__ import annotations

import io
import logging
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable
from xml.sax.saxutils import escape

from .heavy import heavy_slot

logger = logging.getLogger(__name__)

COMIC_INFO = "ComicInfo.xml"

# 写完后做完整性自检时，超过这个体积就不再全量复读 CRC：写入时已经算过
# 一遍 CRC，几百 MB 的直通包再读一遍纯属浪费 NAS 的 IO（实测很拖时间）。
_VERIFY_MAX_BYTES = 64 * 1024 * 1024

# 阅读器（极空间、群晖相册、老版 Komga/Tachiyomi）几乎都认 JPEG/PNG，
# 其它格式不保证，只有这类页才需要兜底转码。
UNIVERSAL_EXTS = frozenset({".jpg", ".png"})

_EXT_BY_MAGIC = (
    (b"\xff\xd8\xff", ".jpg"),
    (b"\x89PNG\r\n\x1a\n", ".png"),
    (b"GIF87a", ".gif"),
    (b"GIF89a", ".gif"),
    (b"BM", ".bmp"),
)


def sniff_image_ext(head: bytes, fallback: str = ".jpg") -> str:
    """按文件头猜真实格式。下载的 `.img` 只有编号，扩展名得自己嗅。"""
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp"
    if head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in (b"avif", b"avis"):
            return ".avif"
        if brand in (b"heic", b"heix", b"mif1", b"msf1"):
            return ".heic"
    for magic, ext in _EXT_BY_MAGIC:
        if head.startswith(magic):
            return ext
    return fallback


def page_name(index: int, total: int, ext: str) -> str:
    """页码文件名：按总页数补零。

    以前固定 ``:03d``，超过 999 页时 ``1000.jpg`` 会按字典序排在 ``999.jpg``
    前面，阅读器里页序直接乱掉。这里按总页数决定宽度（最少 3 位）。
    """
    width = max(3, len(str(max(1, int(total)))))
    return f"{int(index):0{width}d}{ext}"


def _verify_cbz(path: Path, expected_pages: int) -> None:
    """写入后的自检：页数必须对得上；小包再做一次全量 CRC 校验。"""
    with zipfile.ZipFile(path) as check:
        names = [
            n for n in check.namelist()
            if not n.endswith("/") and n.lower() != COMIC_INFO.lower()
        ]
        if len(names) != expected_pages:
            raise ValueError(f"CBZ 页数校验失败：{len(names)} != {expected_pages}")
        try:
            small = path.stat().st_size <= _VERIFY_MAX_BYTES
        except OSError:
            small = True
        if small and check.testzip() is not None:
            raise ValueError("CBZ 里有损坏的条目")


def comic_info_xml(title: str, pages: int, series: str = "",
                  meta: dict | None = None) -> bytes:
    name = escape(str(title or "").strip())
    series_name = escape(str(series or title or "").strip())
    extra = ""
    meta = meta or {}
    writer = escape(str(meta.get("writer") or "").strip())
    summary = escape(str(meta.get("summary") or "").strip())
    tags = meta.get("tags") or []
    if isinstance(tags, list):
        genre = escape(", ".join(str(tag).strip() for tag in tags if str(tag).strip()))
    else:
        genre = escape(str(tags).strip())
    web = escape(str(meta.get("web") or "").strip())
    if writer:
        extra += f"  <Writer>{writer}</Writer>\n"
    if summary:
        extra += f"  <Summary>{summary}</Summary>\n"
    if genre:
        extra += f"  <Genre>{genre}</Genre>\n"
    if web:
        extra += f"  <Web>{web}</Web>\n"
    body = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<ComicInfo xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
        'xmlns:xsd="http://www.w3.org/2001/XMLSchema">\n'
        f"  <Title>{name}</Title>\n"
        f"  <Series>{series_name}</Series>\n"
        f"{extra}"
        f"  <PageCount>{int(pages)}</PageCount>\n"
        "  <LanguageISO>zh</LanguageISO>\n"
        "  <Manga>No</Manga>\n"
        "</ComicInfo>\n"
    )
    return body.encode("utf-8")


def write_cbz(entries: list[tuple[str, bytes]], out_path: str | Path, title: str = "") -> dict:
    """entries 是 [(页文件名, JPEG 字节)]，按顺序写成一页一个文件。"""
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    if not entries:
        raise ValueError("没有可写入的页面")
    temp = out.with_suffix(out.suffix + ".part")
    try:
        with zipfile.ZipFile(temp, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as zf:
            for name, data in entries:
                zf.writestr(name, data, compress_type=zipfile.ZIP_STORED)
            zf.writestr(COMIC_INFO, comic_info_xml(title or out.stem, len(entries)),
                        compress_type=zipfile.ZIP_DEFLATED)
        _verify_cbz(temp, len(entries))
        temp.replace(out)
    except Exception:
        temp.unlink(missing_ok=True)
        raise
    return {"path": str(out), "size": out.stat().st_size, "pages": len(entries)}


def write_cbz_from_files(files: list[str | Path], out_path: str | Path, title: str = "",
                         progress=None, transcode=None, shrink=None,
                         max_workers: int = 1,
                         cancel: Callable[[], bool] | None = None,
                         meta: dict | None = None) -> dict:
    """把下载到的原始图片直接打进 CBZ：不缩放、不改 DPI、不重新编码。

    CBZ 本来就是「一堆图片装进 zip」，阅读器自己负责缩放和翻页，没有 PDF
    那种按页面尺寸排版的需要。所以这里按字节流直接拷贝，画质零损失，
    速度只受磁盘带宽限制（重编码是纯 CPU 活，慢几十倍）。

    ``transcode(路径, 真实扩展名) -> (新扩展名, 字节)``：只对阅读器不认的
    格式（webp/avif/heic 等）注入兜底转码；不传则原样打包。

    ``shrink(路径, 扩展名, 当前字节或 None) -> (扩展名, 字节) | None``：只对
    「太占地方」的页做限边长重编码，返回 None 表示原样直通。原图已经很小
    （下载站普遍预压过）时重编码反而会长大——实测 315KB 的图按 q88 重编成
    337KB，白掉画质还更占地方，所以阈值判断必须交给调用方。

    ``max_workers``：需要解码/重编码的页并行处理（Pillow 在 C 层，线程能真正
    并行）。zip 写入仍按顺序进行以保证页序；只对「要缩放的页」并行，纯直通页
    还是流式拷贝，不额外占内存。这样一本 127 页的套图合并能从「单核逐页缩」
    变成「多核并行缩」，快 2~4 倍，画质参数完全不变。
    """
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    files = [Path(f) for f in files]
    if not files:
        raise ValueError("没有可写入的页面")
    total = len(files)
    workers = max(1, min(int(max_workers or 1), 8, total))
    # 每次只预取这么一批页，既让 CPU 并行起来，又把内存峰值控住
    # （每批最多 workers*2 张解码后的图）。
    chunk_size = max(4, workers * 2)

    def prepare(path: Path) -> tuple[str, bytes | None]:
        with open(path, "rb") as fh:
            ext = sniff_image_ext(fh.read(32))
        data = None
        if transcode is not None and ext not in UNIVERSAL_EXTS:
            try:
                ext, data = transcode(path, ext)
            except Exception:
                # 单页兜底转码失败（坏图/解码不支持）不能连累整本：
                # 退回原图打包并留 warning，其余页照常。
                logger.warning("CBZ 兜底转码失败，按原图打包：%s", path, exc_info=True)
                data = None
        if shrink is not None:
            shrunk = shrink(path, ext, data)
            if shrunk is not None:
                ext, data = shrunk
        return ext, data

    written = 0
    temp = out.with_suffix(out.suffix + ".part")
    try:
        # P2：CBZ 的缩放/兜底转码是纯 Pillow CPU 活，必须和下载转码、字幕
        # ASR 共用全局重型闸门，否则「闸门只限 2 个」时写真还能再开 2 本 ×
        # 每本 8 个页线程，低配 NAS 会互相拖慢。等待期间支持取消（stop_merge）。
        with heavy_slot(cancel=cancel):
            with zipfile.ZipFile(temp, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as zf:
                for start in range(0, total, chunk_size):
                    chunk = files[start:start + chunk_size]
                    if workers > 1 and len(chunk) > 1:
                        with ThreadPoolExecutor(
                            max_workers=min(workers, len(chunk)),
                            thread_name_prefix="cbz-page",
                        ) as pool:
                            prepared = list(pool.map(prepare, chunk))
                    else:
                        prepared = [prepare(path) for path in chunk]
                    for offset, (path, (ext, data)) in enumerate(zip(chunk, prepared)):
                        index = start + offset + 1
                        name = page_name(index, total, ext)
                        if data is None:
                            # zf.write 是流式拷贝，不会把整本图读进内存。
                            zf.write(path, arcname=name, compress_type=zipfile.ZIP_STORED)
                        else:
                            zf.writestr(name, data, compress_type=zipfile.ZIP_STORED)
                        written += 1
                        if progress is not None:
                            progress(written, total)
                zf.writestr(COMIC_INFO, comic_info_xml(title or out.stem, written, meta=meta),
                            compress_type=zipfile.ZIP_DEFLATED)
            _verify_cbz(temp, written)
        temp.replace(out)
    except Exception:
        temp.unlink(missing_ok=True)
        raise
    return {"path": str(out), "size": out.stat().st_size, "pages": written}


def read_cbz(path: str | Path) -> tuple[list[tuple[str, bytes]], bytes]:
    """读回 CBZ：返回（页文件名+字节, ComicInfo 原始字节）。测试和校验用。"""
    pages: list[tuple[str, bytes]] = []
    info = b""
    with zipfile.ZipFile(path) as zf:
        for name in zf.namelist():
            if name.lower() == COMIC_INFO.lower():
                info = zf.read(name)
                continue
            if name.endswith("/"):
                continue
            pages.append((name, zf.read(name)))
    return pages, info


def page_count(path: str | Path) -> int:
    """CBZ 里有多少页图（不含 ComicInfo.xml）。"""
    try:
        with zipfile.ZipFile(path) as zf:
            return len([
                n for n in zf.namelist()
                if not n.endswith("/") and n.lower() != COMIC_INFO.lower()
            ])
    except (OSError, zipfile.BadZipFile):
        return 0


def is_cbz(path: str | Path) -> bool:
    try:
        return zipfile.is_zipfile(path)
    except OSError:
        return False
