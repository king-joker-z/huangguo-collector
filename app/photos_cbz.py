"""把图片列表打成 CBZ（就是 zip），极空间 / Komga / 各种漫画阅读器都认。

CBZ 和 PDF 的区别就是「不用排版」：一张图一个文件，阅读器自己缩放、
支持双页、翻页也快，不会出现按 `/Width` 取行宽那种兼容问题。

压缩方式用 ``ZIP_STORED``：JPEG 本身已经压过，再 deflate 只多花 CPU、
体积几乎不变。里面额外放一份 ``ComicInfo.xml``，Komga 会用它显示标题和页数。
"""
from __future__ import annotations

import io
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape

COMIC_INFO = "ComicInfo.xml"


def comic_info_xml(title: str, pages: int, series: str = "") -> bytes:
    name = escape(str(title or "").strip())
    series_name = escape(str(series or title or "").strip())
    body = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<ComicInfo xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
        'xmlns:xsd="http://www.w3.org/2001/XMLSchema">\n'
        f"  <Title>{name}</Title>\n"
        f"  <Series>{series_name}</Series>\n"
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
        # 写完先自检：条目数对得上、没有坏块，才允许替换原文件。
        with zipfile.ZipFile(temp) as check:
            names = [n for n in check.namelist() if n.lower() != COMIC_INFO.lower()]
            if len(names) != len(entries):
                raise ValueError(f"CBZ 页数校验失败：{len(names)} != {len(entries)}")
            if check.testzip() is not None:
                raise ValueError("CBZ 里有损坏的条目")
        temp.replace(out)
    except Exception:
        temp.unlink(missing_ok=True)
        raise
    return {"path": str(out), "size": out.stat().st_size, "pages": len(entries)}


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
