import io
import tempfile
import unittest
from pathlib import Path

from PIL import Image

from app.photos_pdf import _page_geometry, make_pdf, page_count
from app.repair_photo_pdf import inspect_pdf, repair_dims, repair_pdf, run

PDF_HEAD = b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n"


def _jpeg(color, size=(120, 180), quality=90):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "JPEG", quality=quality)
    return buf.getvalue()


def _raw_pdf(path: Path, pages: list[dict], title: str = "测试") -> None:
    """按测试需要拼一个最小 PDF：一页可以画多张图、可以带 /Rotate。"""
    stream = io.BytesIO()
    stream.write(PDF_HEAD)
    offsets: list[int] = []
    objects: list[bytes] = []

    def add(body: bytes) -> int:
        objects.append(body)
        return len(objects)

    catalog_id = add(b"")  # 占位，最后回填
    pages_id = add(b"")
    page_entries = []
    for page in pages:
        page_id = len(objects) + 1
        content_id = page_id + 1
        page_entries.append((page_id, content_id, page))
        add(b"")
        add(b"")
        for _ in page["images"]:
            add(b"")
    add(b"")  # Info
    info_id = len(objects)

    objects[catalog_id - 1] = f"<< /Type /Catalog /Pages {pages_id} 0 R >>".encode("ascii")
    kids = " ".join(f"{pid} 0 R" for pid, _, _ in page_entries)
    objects[pages_id - 1] = f"<< /Type /Pages /Count {len(pages)} /Kids [{kids}] >>".encode("ascii")

    for page_id, content_id, page in page_entries:
        rotate = f" /Rotate {page['rotate']}" if page.get("rotate") else ""
        xobjects = []
        for index, item in enumerate(page["images"]):
            xobjects.append(f"/Im{index} {page_id + 2 + index} 0 R")
        objects[page_id - 1] = (
            f"<< /Type /Page /Parent {pages_id} 0 R "
            f"/MediaBox [0 0 {page['w']:.3f} {page['h']:.3f}] "
            f"/Resources << /XObject << {' '.join(xobjects)} >> >> "
            f"/Contents {content_id} 0 R{rotate} >>"
        ).encode("ascii")
        content = b"".join(b"q\n" + item[3] + b"cm\n/Im%d Do\nQ\n" % index
                           for index, item in enumerate(page["images"]))
        objects[content_id - 1] = (
            b"<< /Length %d >>\nstream\n" % len(content) + content + b"endstream"
        )
        for index, (jpeg, width, height, _matrix) in enumerate(page["images"]):
            header = (
                f"<< /Type /XObject /Subtype /Image /Width {width} /Height {height} "
                f"/ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /DCTDecode "
                f"/Length {len(jpeg)} >>"
            ).encode("ascii")
            objects[page_id + 1 + index] = header + b"\nstream\n" + jpeg + b"\nendstream"

    objects[info_id - 1] = b"<< /Producer (test) /Title (\xe6\xb5\x8b\xe8\xaf\x95) >>"

    for index, body in enumerate(objects, 1):
        offsets.append(stream.tell())
        stream.write(f"{index} 0 obj\n".encode("ascii") + body + b"\nendobj\n")
    xref_at = stream.tell()
    stream.write(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    stream.write(b"0000000000 65535 f \n")
    for offset in offsets:
        stream.write(f"{offset:010d} 00000 n \n".encode("ascii"))
    stream.write(
        f"trailer\n<< /Size {len(objects) + 1} /Root {catalog_id} 0 R /Info {info_id} 0 R >>\n"
        f"startxref\n{xref_at}\n%%EOF\n".encode("ascii")
    )
    path.write_bytes(stream.getvalue())


def _cm(scale: float) -> bytes:
    return f"{scale:.3f} 0 0 {scale:.3f} 0 0 ".encode("ascii")


def _tilted_cm(page_w: float, page_h: float) -> bytes:
    """整页大小、带约 5° 旋转的矩阵——模拟叠在上面的第二张图。"""
    a, b = 0.996 * page_w, 0.087 * page_w
    c, d = -0.087 * page_h, 0.996 * page_h
    return f"{a:.3f} {b:.3f} {c:.3f} {d:.3f} 4 2 ".encode("ascii")


class InspectTest(unittest.TestCase):
    def test_clean_make_pdf_has_no_issue(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            first, second = tmp / "1.jpg", tmp / "2.jpg"
            first.write_bytes(_jpeg((200, 30, 30)))
            second.write_bytes(_jpeg((30, 30, 200)))
            out = tmp / "clean.pdf"
            make_pdf([first, second], out, title="干净")
            report = inspect_pdf(out)
            self.assertEqual(report["pages"], 2)
            self.assertEqual(report["multi_pages"], [])
            self.assertEqual(report["rotated_pages"], [])
            self.assertFalse(report["error"])

    def test_detects_two_full_page_images(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            page_w, page_h = _page_geometry(120, 180)
            one, two = _jpeg((200, 30, 30)), _jpeg((30, 200, 30))
            path = tmp / "bad.pdf"
            _raw_pdf(path, [{
                "w": page_w, "h": page_h,
                "images": [
                    (one, 120, 180, _cm(page_w)),
                    (two, 120, 180, _tilted_cm(page_w, page_h)),
                ],
            }])
            report = inspect_pdf(path)
            self.assertEqual(report["multi_pages"], [1])

    def test_small_overlay_is_not_flagged(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            page_w, page_h = _page_geometry(120, 180)
            photo, logo = _jpeg((200, 30, 30)), _jpeg((255, 255, 255), size=(20, 20))
            path = tmp / "logo.pdf"
            _raw_pdf(path, [{
                "w": page_w, "h": page_h,
                "images": [
                    (photo, 120, 180, _cm(page_w)),
                    (logo, 20, 20, b"20 0 0 20 10 10 "),
                ],
            }])
            self.assertEqual(inspect_pdf(path)["multi_pages"], [])

    def test_detects_rotated_page(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            page_w, page_h = _page_geometry(120, 180)
            path = tmp / "rot.pdf"
            _raw_pdf(path, [{
                "w": page_w, "h": page_h, "rotate": 90,
                "images": [(_jpeg((10, 10, 10)), 120, 180, _cm(page_w))],
            }])
            self.assertEqual(inspect_pdf(path)["rotated_pages"], [1])

    def test_detects_declared_dim_mismatch(self):
        """声明 121×180、JPEG 实际 120×180 —— NAS/Komga 里「斜着叠图」的病根。"""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            page_w, page_h = _page_geometry(120, 180)
            path = tmp / "dims.pdf"
            _raw_pdf(path, [{
                "w": page_w, "h": page_h,
                "images": [(_jpeg((120, 60, 30)), 121, 180, _cm(page_w))],
            }])
            report = inspect_pdf(path)
            self.assertEqual(report["dim_pages"], [1])
            self.assertEqual(report["multi_pages"], [])
            self.assertEqual(report["dim_samples"][0]["declared"], [121, 180])
            self.assertEqual(report["dim_samples"][0]["actual"], [120, 180])

    def test_declared_match_is_not_flagged(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            page_w, page_h = _page_geometry(120, 180)
            path = tmp / "ok.pdf"
            _raw_pdf(path, [{
                "w": page_w, "h": page_h,
                "images": [(_jpeg((120, 60, 30)), 120, 180, _cm(page_w))],
            }])
            self.assertEqual(inspect_pdf(path)["dim_pages"], [])


class RepairTest(unittest.TestCase):
    def test_repair_keeps_first_full_page_image(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            page_w, page_h = _page_geometry(120, 180)
            keep = _jpeg((200, 30, 30))
            drop = _jpeg((30, 200, 30))
            path = tmp / "bad.pdf"
            _raw_pdf(path, [{
                "w": page_w, "h": page_h,
                "images": [
                    (keep, 120, 180, _cm(page_w)),
                    (drop, 120, 180, _tilted_cm(page_w, page_h)),
                ],
            }], title="叠图")
            result = repair_pdf(path)
            self.assertEqual(result["pages"], 1)
            report = inspect_pdf(path)
            self.assertEqual(report["multi_pages"], [])
            self.assertEqual(report["pages"], 1)
            self.assertEqual(page_count(path), 1)

            from pypdf import PdfReader
            reader = PdfReader(str(path))
            self.assertEqual(reader.pages[0].rotation, 0)
            self.assertEqual(reader.pages[0].images[0].data, keep)

    def test_repair_uprights_rotated_page(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            page_w, page_h = _page_geometry(120, 180)
            path = tmp / "rot.pdf"
            _raw_pdf(path, [{
                "w": page_w, "h": page_h, "rotate": 270,
                "images": [(_jpeg((90, 90, 90)), 120, 180, _cm(page_w))],
            }])
            repair_pdf(path)
            from pypdf import PdfReader
            reader = PdfReader(str(path))
            page = reader.pages[0]
            self.assertEqual(page.rotation, 0)
            image = page.images[0]
            self.assertEqual((image.image.width, image.image.height), (180, 120))

    def test_run_leaves_clean_files_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            source = tmp / "1.jpg"
            source.write_bytes(_jpeg((1, 2, 3)))
            clean = tmp / "clean.pdf"
            make_pdf([source], clean)
            before = clean.read_bytes()
            stats = run(tmp, apply=True, workers=1)
            self.assertEqual(stats["scanned"], 1)
            self.assertEqual(stats["bad_files"], 0)
            self.assertEqual(stats["dim_files"], 0)
            self.assertEqual(stats["repaired"], 0)
            self.assertEqual(clean.read_bytes(), before)

    def test_repair_dims_rewrites_without_reencoding(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            page_w, page_h = _page_geometry(120, 180)
            jpeg = _jpeg((20, 90, 160))
            path = tmp / "dims.pdf"
            _raw_pdf(path, [{
                "w": page_w, "h": page_h,
                "images": [(jpeg, 121, 180, _cm(page_w))],
            }])
            result = repair_dims(path)
            self.assertEqual(result["pages"], 1)
            report = inspect_pdf(path)
            self.assertEqual(report["dim_pages"], [])
            self.assertEqual(report["pages"], 1)
            self.assertEqual(page_count(path), 1)

            from pypdf import PdfReader
            reader = PdfReader(str(path))
            # 像素字节原样搬过去，不重编码
            self.assertEqual(reader.pages[0].images[0].data, jpeg)
            xo = reader.pages[0]["/Resources"]["/XObject"]["/Im0"].get_object()
            self.assertEqual((int(xo["/Width"]), int(xo["/Height"])), (120, 180))

    def test_run_repairs_dim_only_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            page_w, page_h = _page_geometry(120, 180)
            path = tmp / "dims.pdf"
            _raw_pdf(path, [{
                "w": page_w, "h": page_h,
                "images": [(_jpeg((9, 9, 200)), 119, 180, _cm(page_w))],
            }])
            stats = run(tmp, apply=True, workers=1)
            self.assertEqual(stats["dim_files"], 1)
            self.assertEqual(stats["bad_files"], 0)
            self.assertEqual(stats["repaired"], 1)
            self.assertEqual(inspect_pdf(path)["dim_pages"], [])

    def test_run_repairs_bad_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            page_w, page_h = _page_geometry(120, 180)
            path = tmp / "bad.pdf"
            _raw_pdf(path, [{
                "w": page_w, "h": page_h,
                "images": [
                    (_jpeg((10, 200, 10)), 120, 180, _cm(page_w)),
                    (_jpeg((200, 10, 10)), 120, 180, _cm(page_w)),
                ],
            }])
            stats = run(tmp, apply=True, workers=1)
            self.assertEqual(stats["bad_files"], 1)
            self.assertEqual(stats["repaired"], 1)
            self.assertEqual(inspect_pdf(path)["multi_pages"], [])


if __name__ == "__main__":
    unittest.main()
