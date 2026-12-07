"""CBZ 打包与 PDF→CBZ 转换的测试。"""
from __future__ import annotations

import io
import tempfile
import unittest
import zipfile
from pathlib import Path

from PIL import Image

from app.convert_photo_cbz import convert_pdf, run
from app.photos_cbz import page_count, read_cbz, write_cbz
from app.photos_pdf import make_pdf


def _jpeg(color, size=(150, 225), quality=90) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "JPEG", quality=quality)
    return buf.getvalue()


class CbzWriteTest(unittest.TestCase):
    def test_roundtrip_keeps_order_and_comic_info(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "一本.cbz"
            entries = [(f"{i:03d}.jpg", _jpeg((i * 40, 60, 90))) for i in range(1, 4)]
            result = write_cbz(entries, out, title="测试套图")
            self.assertEqual(result["pages"], 3)
            self.assertTrue(out.is_file())

            pages, info = read_cbz(out)
            self.assertEqual([name for name, _ in pages], ["001.jpg", "002.jpg", "003.jpg"])
            self.assertEqual([data for _, data in pages], [data for _, data in entries])
            self.assertIn(b"<PageCount>3</PageCount>", info)
            self.assertIn("测试套图", info.decode("utf-8"))
            self.assertEqual(page_count(out), 3)

    def test_zip_is_stored_not_recompressed(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "a.cbz"
            write_cbz([("001.jpg", _jpeg((10, 20, 30)))], out)
            with zipfile.ZipFile(out) as zf:
                info = zf.getinfo("001.jpg")
                self.assertEqual(info.compress_type, zipfile.ZIP_STORED)


class ConvertTest(unittest.TestCase):
    def _make_pdf(self, folder: Path, name: str, colors) -> Path:
        paths = []
        stem = Path(name).stem
        for index, color in enumerate(colors):
            path = folder / f"{stem}_{index}.jpg"
            path.write_bytes(_jpeg(color))
            paths.append(path)
        target = folder / name
        make_pdf(paths, target)
        return target

    def test_convert_is_lossless_and_moves_pdf_to_trash(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pdf = self._make_pdf(root, "套图.pdf", [(200, 30, 30), (30, 200, 30)])
            original = [p for p in sorted(root.glob("套图_*.jpg"))]
            result = convert_pdf(pdf, root=root)
            self.assertEqual(result["status"], "converted")
            self.assertEqual(result["pages"], 2)

            cbz = root / "套图.cbz"
            self.assertTrue(cbz.is_file())
            self.assertFalse(pdf.exists())
            self.assertTrue((root / ".trash" / "pdf" / "套图.pdf").is_file())

            pages, _ = read_cbz(cbz)
            self.assertEqual([data for _, data in pages][0], original[0].read_bytes())

    def test_convert_twice_skips_second_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pdf = self._make_pdf(root, "再转.pdf", [(10, 10, 200)])
            convert_pdf(pdf, root=root)
            # 重新放一份同名 PDF（模拟又下了一遍），已有 CBZ 时不再覆盖
            pdf.write_bytes(b"%PDF-1.4 broken")
            again = convert_pdf(pdf, root=root)
            self.assertEqual(again["status"], "exists")
            self.assertEqual(page_count(root / "再转.cbz"), 1)

    def test_run_converts_all_and_reports(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._make_pdf(root, "a.pdf", [(1, 2, 3)])
            self._make_pdf(root, "b.pdf", [(4, 5, 6), (7, 8, 9)])
            stats = run(root, apply=True, workers=2)
            self.assertEqual(stats["total"], 2)
            self.assertEqual(stats["converted"], 2)
            self.assertEqual(stats["failed"], 0)
            self.assertEqual(stats["pages"], 3)
            self.assertTrue((root / "a.cbz").is_file())
            self.assertTrue((root / "b.cbz").is_file())
            self.assertEqual(list(root.glob("*.pdf")), [])

    def test_run_dry_run_only_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._make_pdf(root, "a.pdf", [(1, 2, 3)])
            stats = run(root, apply=False)
            self.assertEqual(stats["total"], 1)
            self.assertEqual(stats["converted"], 0)
            self.assertTrue((root / "a.pdf").is_file())
            self.assertFalse((root / "a.cbz").exists())


if __name__ == "__main__":
    unittest.main()
