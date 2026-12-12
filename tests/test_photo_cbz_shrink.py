"""CBZ 直通的按需压缩：只有"太大"的页才限边长重编，其余原样直通。

回归点：直通保住了画质和速度，但体积等于原图总和（实测 127 页 2000x3000
高码率原图能到 626MB）。这里补一层取舍：长边超过阈值的页按设定质量缩一次，
把体积压到可接受范围，同时保住长宽比；已经压过的小图坚决不碰——对 315KB
的图按 q88 重编会变成 337KB，既掉画质又更占地方。
"""
from __future__ import annotations

import io
import tempfile
import zipfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from PIL import Image

from app.photos import PhotoManager
from app.photos_cbz import write_cbz_from_files


class _FakeSettings:
    """只实现 _cbz_page_shrink 用到的那一个读法。"""

    def __init__(self, values: dict | None = None) -> None:
        self.values = values or {}

    def get_int(self, key: str, default: int = 0, group: str | None = None) -> int:
        return int(self.values.get(key, default))


def _manager(values: dict | None = None) -> SimpleNamespace:
    """不跑完整 __init__，只借出方法本体需要的 settings。"""
    return SimpleNamespace(
        settings=_FakeSettings(values),
        _CBZ_SHRINK_MIN_BYTES=PhotoManager._CBZ_SHRINK_MIN_BYTES,
    )


def _big_jpeg(path: Path, size=(2000, 3000), quality: int = 96) -> bytes:
    """高码率大图：噪点图压缩率低，稳定超过 400KB 门槛。"""
    image = Image.effect_noise(size, 70).convert("RGB")
    buf = io.BytesIO()
    image.save(buf, "JPEG", quality=quality)
    path.write_bytes(buf.getvalue())
    return buf.getvalue()


class PageShrinkTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_oversized_page_is_downscaled_and_keeps_ratio(self) -> None:
        path = self.dir / "big.jpg"
        source = _big_jpeg(path)
        self.assertGreater(len(source), PhotoManager._CBZ_SHRINK_MIN_BYTES)

        result = PhotoManager._cbz_page_shrink(_manager(), path, ".jpg", None)

        self.assertIsNotNone(result)
        ext, data = result
        self.assertEqual(ext, ".jpg")
        self.assertLess(len(data), len(source))
        with Image.open(io.BytesIO(data)) as image:
            self.assertEqual(max(image.size), 1800)
            # 2000x3000 是 2:3，缩小后比例不能被拉歪。
            self.assertAlmostEqual(image.size[0] / image.size[1], 2000 / 3000, places=2)

    def test_small_page_is_left_alone(self) -> None:
        path = self.dir / "small.jpg"
        image = Image.new("RGB", (2400, 3200), (10, 120, 200))
        buf = io.BytesIO()
        image.save(buf, "JPEG", quality=88)
        path.write_bytes(buf.getvalue())
        self.assertLess(len(buf.getvalue()), PhotoManager._CBZ_SHRINK_MIN_BYTES)

        self.assertIsNone(PhotoManager._cbz_page_shrink(_manager(), path, ".jpg", None))

    def test_page_within_max_side_is_left_alone(self) -> None:
        path = self.dir / "wide.jpg"
        _big_jpeg(path, size=(1500, 1500))

        self.assertIsNone(PhotoManager._cbz_page_shrink(_manager(), path, ".jpg", None))

    def test_max_side_zero_disables_shrink(self) -> None:
        path = self.dir / "big.jpg"
        _big_jpeg(path)

        manager = _manager({"photo_cbz_max_side": 0})
        self.assertIsNone(PhotoManager._cbz_page_shrink(manager, path, ".jpg", None))

    def test_custom_threshold_and_quality_are_used(self) -> None:
        path = self.dir / "big.jpg"
        _big_jpeg(path)

        manager = _manager({"photo_cbz_max_side": 1200, "photo_cbz_quality": 80})
        ext, data = PhotoManager._cbz_page_shrink(manager, path, ".jpg", None)

        self.assertEqual(ext, ".jpg")
        with Image.open(io.BytesIO(data)) as image:
            self.assertEqual(max(image.size), 1200)

    def test_corrupt_page_falls_back_to_original(self) -> None:
        path = self.dir / "broken.jpg"
        path.write_bytes(b"\xff\xd8\xff" + b"0" * (600 * 1024))

        self.assertIsNone(PhotoManager._cbz_page_shrink(_manager(), path, ".jpg", None))


class WriteWithShrinkTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_shrink_result_replaces_page_bytes(self) -> None:
        big = self.dir / "001.jpg"
        _big_jpeg(big)
        small = self.dir / "002.jpg"
        image = Image.new("RGB", (400, 600), (30, 30, 30))
        buf = io.BytesIO()
        image.save(buf, "JPEG", quality=85)
        small.write_bytes(buf.getvalue())

        seen: list[str] = []

        def shrink(path: Path, ext: str, data: bytes | None):
            seen.append(path.name)
            if path.name != "001.jpg":
                return None
            return ".jpg", b"shrunk-" + b"0" * 100

        out = self.dir / "out.cbz"
        result = write_cbz_from_files([big, small], out, title="t", shrink=shrink)

        self.assertEqual(result["pages"], 2)
        self.assertEqual(seen, ["001.jpg", "002.jpg"])
        with zipfile.ZipFile(out) as zf:
            pages = {n: zf.read(n) for n in zf.namelist() if not n.endswith(".xml")}
        self.assertEqual(pages["001.jpg"], b"shrunk-" + b"0" * 100)
        # 没被 shrink 的页仍然是原字节，走的是流式拷贝。
        self.assertEqual(pages["002.jpg"], small.read_bytes())

    def test_shrink_none_keeps_stream_copy(self) -> None:
        path = self.dir / "001.jpg"
        raw = _big_jpeg(path)
        out = self.dir / "raw.cbz"

        write_cbz_from_files([path], out, title="t", shrink=lambda *_: None)

        with zipfile.ZipFile(out) as zf:
            self.assertEqual(zf.read("001.jpg"), raw)

    def test_parallel_shrink_keeps_order_and_output(self) -> None:
        # 多线程并行缩放不能打乱页序，输出也要和串行一致。
        files = []
        for index in range(6):
            path = self.dir / f"{index + 1:03d}.jpg"
            _big_jpeg(path, size=(1200 + index * 100, 1800 + index * 100))
            files.append(path)

        def shrink(path: Path, ext: str, data):
            return ".jpg", b"page-" + path.name.encode()

        serial = self.dir / "serial.cbz"
        parallel = self.dir / "parallel.cbz"
        write_cbz_from_files(files, serial, title="t", shrink=shrink, max_workers=1)
        write_cbz_from_files(files, parallel, title="t", shrink=shrink, max_workers=4)

        with zipfile.ZipFile(serial) as a, zipfile.ZipFile(parallel) as b:
            names_a = [n for n in a.namelist() if not n.endswith(".xml")]
            names_b = [n for n in b.namelist() if not n.endswith(".xml")]
            self.assertEqual(names_a, [f"{i:03d}.jpg" for i in range(1, 7)])
            self.assertEqual(names_a, names_b)
            for name in names_a:
                self.assertEqual(a.read(name), b.read(name))


if __name__ == "__main__":
    unittest.main()
