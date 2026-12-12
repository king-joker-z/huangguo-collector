"""CBZ 打包测试。"""
from __future__ import annotations

import io
import tempfile
import unittest
import zipfile
from pathlib import Path

from PIL import Image

from app.photos_cbz import page_count, read_cbz, write_cbz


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


if __name__ == "__main__":
    unittest.main()
