"""CBZ 直通打包：下载到的图原样进 zip，不重编码。

回归点：曾经 CBZ 和 PDF 共用 render_pages()，每页都解码、缩放到 A4 版心、
再按 quality(=70) 重编码一次。CBZ 只是装图片的 zip，这层完全没必要。
"""
from __future__ import annotations

import io
import tempfile
import unittest
import zipfile
from pathlib import Path

from PIL import Image

from app.photos_cbz import (
    COMIC_INFO, page_count, read_cbz, sniff_image_ext, write_cbz_from_files,
)


def _jpeg(size=(640, 960), seed: int = 0) -> bytes:
    image = Image.effect_noise(size, 64 + seed)
    buf = io.BytesIO()
    image.save(buf, "JPEG", quality=95)
    return buf.getvalue()


def _png(size=(300, 400)) -> bytes:
    image = Image.new("RGB", size, (10, 120, 200))
    buf = io.BytesIO()
    image.save(buf, "PNG")
    return buf.getvalue()


def _webp(size=(200, 300)) -> bytes:
    image = Image.new("RGB", size, (200, 30, 30))
    buf = io.BytesIO()
    image.save(buf, "WEBP", quality=90)
    return buf.getvalue()


class SniffExtTests(unittest.TestCase):
    def test_detects_common_formats(self):
        self.assertEqual(sniff_image_ext(_jpeg()[:32]), ".jpg")
        self.assertEqual(sniff_image_ext(_png()[:32]), ".png")
        self.assertEqual(sniff_image_ext(_webp()[:32]), ".webp")
        self.assertEqual(sniff_image_ext(b"\x00" * 32, fallback=".jpg"), ".jpg")


class WriteFromFilesTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _work_files(self) -> tuple[list[Path], list[bytes]]:
        """模拟工作目录里只有编号的 .img 文件。"""
        blobs = [_jpeg(seed=i) for i in range(3)] + [_png()]
        files = []
        for index, blob in enumerate(blobs, 1):
            path = self.root / f".work/{index:04d}.img"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(blob)
            files.append(path)
        return files, blobs

    def test_pages_are_byte_identical_to_source(self):
        files, blobs = self._work_files()
        target = self.root / "out.cbz"
        seen: list[tuple[int, int]] = []

        result = write_cbz_from_files(files, target, title="测试套图",
                                      progress=lambda done, total: seen.append((done, total)))

        self.assertEqual(result["pages"], 4)
        self.assertEqual(seen[-1], (4, 4), "每页都要回调进度，进度条不能停在 0")
        pages, info = read_cbz(target)
        # 关键断言：字节完全一致 → 没有解码、缩放、重编码。
        for (name, data), source in zip(pages, blobs):
            self.assertEqual(data, source, f"{name} 被重新编码过")
        self.assertEqual([name for name, _ in pages],
                         ["001.jpg", "002.jpg", "003.jpg", "004.png"])
        self.assertIn(b"<PageCount>4</PageCount>", info)

    def test_cbz_is_stored_zip_with_one_file_per_page(self):
        files, _ = self._work_files()
        target = self.root / "out.cbz"
        write_cbz_from_files(files, target, title="x")
        with zipfile.ZipFile(target) as zf:
            infos = {item.filename: item.compress_type for item in zf.infolist()}
        self.assertEqual(page_count(target), 4)
        # 图片本身已压缩，再 deflate 只浪费 CPU。
        self.assertEqual(zf_compress(infos, "001.jpg"), zipfile.ZIP_STORED)
        self.assertEqual(zf_compress(infos, COMIC_INFO), zipfile.ZIP_DEFLATED)

    def test_transcode_only_for_non_universal_format(self):
        blobs = [_jpeg(), _webp()]
        files = []
        for index, blob in enumerate(blobs, 1):
            path = self.root / f"{index:04d}.img"
            path.write_bytes(blob)
            files.append(path)
        calls: list[str] = []

        def transcode(path: Path, ext: str):
            calls.append(ext)
            with Image.open(path) as image:
                buf = io.BytesIO()
                image.convert("RGB").save(buf, "JPEG", quality=95)
            return ".jpg", buf.getvalue()

        target = self.root / "mix.cbz"
        write_cbz_from_files(files, target, title="x", transcode=transcode)

        self.assertEqual(calls, [".webp"], "JPEG 页不该触发转码")
        pages, _ = read_cbz(target)
        self.assertEqual([name for name, _ in pages], ["001.jpg", "002.jpg"])
        self.assertEqual(pages[0][1], blobs[0], "JPEG 页仍应原样拷贝")
        with Image.open(io.BytesIO(pages[1][1])) as image:
            self.assertEqual(image.format, "JPEG")

    def test_failure_leaves_no_partial_file(self):
        target = self.root / "bad.cbz"
        with self.assertRaises(ValueError):
            write_cbz_from_files([], target, title="x")
        self.assertFalse(target.exists())
        self.assertFalse(target.with_suffix(".cbz.part").exists())


def zf_compress(infos: dict[str, int], name: str) -> int:
    return infos[name]


if __name__ == "__main__":
    unittest.main()
