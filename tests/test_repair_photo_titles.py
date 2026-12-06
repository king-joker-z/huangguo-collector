"""写真标题乱码修复的回归测试。"""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app.repair_photo_titles import _safe_name, repair_text, run

ORIGINAL = "[YouMi] 2023.05.26 Vol.943 丝袜美腿写真"
GBK_ORIGINAL = "[YouMi] 2023.05.26 Vol.943 阿尔卑斯山的少女"


class RepairTextTest(unittest.TestCase):
    def test_mac_cyrillic_title(self) -> None:
        broken = ORIGINAL.encode("utf-8").decode("mac_cyrillic")
        fixed = repair_text(broken)
        self.assertIsNotNone(fixed)
        self.assertEqual(fixed[0], ORIGINAL)
        self.assertEqual(fixed[1], "mac_cyrillic")

    def test_latin1_title(self) -> None:
        broken = ORIGINAL.encode("utf-8").decode("latin1")
        fixed = repair_text(broken)
        self.assertIsNotNone(fixed)
        self.assertEqual(fixed[0], ORIGINAL)
        self.assertEqual(fixed[1], "latin1")

    def test_cp1251_title(self) -> None:
        broken = ORIGINAL.encode("utf-8").decode("cp1251")
        fixed = repair_text(broken)
        self.assertIsNotNone(fixed)
        self.assertEqual(fixed[0], ORIGINAL)

    def test_gb18030_origin(self) -> None:
        """页面本来是 GBK：UTF-8 解不出来时，第二档要能按 GB18030 还原。"""
        broken = GBK_ORIGINAL.encode("gb18030").decode("latin1")
        fixed = repair_text(broken)
        self.assertIsNotNone(fixed)
        self.assertEqual(fixed[0], GBK_ORIGINAL)

    def test_utf8_bytes_not_misread_as_gbk(self) -> None:
        """UTF-8 字节按 GB18030 解也能得到一串汉字（涓濊缇庤…），必须不选中它。"""
        broken = ORIGINAL.encode("utf-8").decode("mac_cyrillic")
        fixed = repair_text(broken)
        self.assertEqual(fixed[0], ORIGINAL)
        self.assertNotIn("涓", fixed[0])

    def test_normal_chinese_untouched(self) -> None:
        self.assertIsNone(repair_text(ORIGINAL))

    def test_latin_text_untouched(self) -> None:
        # 纯西文标题不能被硬翻成汉字。
        for text in ("Cafe Vol.1 2019", "Anna & Maria 2024 set", "café résumé 2023"):
            self.assertIsNone(repair_text(text))

    def test_filename_byte_limit(self) -> None:
        name = _safe_name("测" * 200)
        self.assertLessEqual(len(name.encode("utf-8")), 240)
        self.assertTrue(name)


class RunRepairTest(unittest.TestCase):
    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:")
        conn.execute(
            "CREATE TABLE photo_sets (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "title TEXT NOT NULL, pdf_path TEXT DEFAULT '', state TEXT DEFAULT 'new', "
            "tags_json TEXT DEFAULT '[]', category_label TEXT DEFAULT '', "
            "url TEXT DEFAULT '', updated_at TEXT NOT NULL)"
        )
        return conn

    def test_apply_fixes_title_and_renames_pdf(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            broken = ORIGINAL.encode("utf-8").decode("mac_cyrillic")
            old_pdf = root / (_safe_name(broken) + ".pdf")
            old_pdf.write_bytes(b"%PDF-1.4 test")

            conn = self._conn()
            conn.execute(
                "INSERT INTO photo_sets (title,pdf_path,state,updated_at) VALUES (?,?,?,?)",
                (broken, str(old_pdf), "done", "2026-01-01 00:00:00"),
            )

            dry = run(conn, apply=False)
            self.assertEqual(dry["suspect"], 1)
            self.assertEqual(dry["repaired"], 1)
            self.assertEqual(dry["renamed"], 1)
            self.assertTrue(old_pdf.exists())
            row = conn.execute("SELECT title,pdf_path FROM photo_sets").fetchone()
            self.assertEqual(row[0], broken)

            stats = run(conn, apply=True)
            self.assertEqual(stats["repaired"], 1)
            self.assertEqual(stats["errors"], 0)
            row = conn.execute("SELECT title,pdf_path FROM photo_sets").fetchone()
            self.assertEqual(row[0], ORIGINAL)
            new_pdf = Path(row[1])
            self.assertEqual(new_pdf.stem, _safe_name(ORIGINAL))
            self.assertTrue(new_pdf.exists())
            self.assertFalse(old_pdf.exists())

            again = run(conn, apply=True)
            self.assertEqual(again["repaired"], 0)
            self.assertEqual(again["renamed"], 0)

    def test_active_state_only_renames_title(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            broken = ORIGINAL.encode("utf-8").decode("mac_cyrillic")
            pdf = root / "busy.pdf"
            pdf.write_bytes(b"%PDF-1.4")

            conn = self._conn()
            conn.execute(
                "INSERT INTO photo_sets (title,pdf_path,state,updated_at) VALUES (?,?,?,?)",
                (broken, str(pdf), "merging", "2026-01-01 00:00:00"),
            )
            stats = run(conn, apply=True)
            self.assertEqual(stats["skipped_active"], 1)
            self.assertEqual(stats["renamed"], 0)
            self.assertTrue(pdf.exists())
            row = conn.execute("SELECT title FROM photo_sets").fetchone()
            self.assertEqual(row[0], broken)

    def test_preview_never_touches_filesystem(self) -> None:
        """预览必须完全不碰文件：NAS 上逐本 stat 会把 45 秒的请求超时吃穿。"""
        conn = self._conn()
        broken = ORIGINAL.encode("utf-8").decode("mac_cyrillic")
        conn.execute(
            "INSERT INTO photo_sets (title,pdf_path,state,updated_at) VALUES (?,?,?,?)",
            (broken, "/nonexistent/dir/x.pdf", "done", "2026-01-01 00:00:00"),
        )
        stats = run(conn, apply=False, check_files=False)
        self.assertEqual(stats["repaired"], 1)
        self.assertEqual(stats["with_pdf"], 1)
        self.assertEqual(stats["renamed"], 0)
        self.assertEqual(stats["missing_pdf"], 0)
        self.assertFalse(stats["check_files"])

    def test_limit_and_ids(self) -> None:
        conn = self._conn()
        broken = ORIGINAL.encode("utf-8").decode("mac_cyrillic")
        for _ in range(3):
            conn.execute(
                "INSERT INTO photo_sets (title,pdf_path,state,updated_at) VALUES (?,?,?,?)",
                (broken, "", "new", "2026-01-01 00:00:00"),
            )
        self.assertEqual(run(conn, apply=True, limit=2)["repaired"], 2)
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM photo_sets WHERE title=?", (ORIGINAL,)).fetchone()[0],
            2,
        )
        self.assertEqual(run(conn, apply=True, ids={3})["repaired"], 1)
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM photo_sets WHERE title=?", (ORIGINAL,)).fetchone()[0],
            3,
        )

    def test_tags_and_categories(self) -> None:
        conn = self._conn()
        broken_tag = "丝袜".encode("utf-8").decode("mac_cyrillic")
        broken_label = "美腿".encode("utf-8").decode("mac_cyrillic")
        conn.execute(
            "INSERT INTO photo_sets (title,pdf_path,state,tags_json,category_label,updated_at) "
            "VALUES (?,?,?,?,?,?)",
            (ORIGINAL, "", "new", f'["{broken_tag}"]', broken_label, "2026-01-01 00:00:00"),
        )
        # 标题本身是好的，也要能单独修标签/分类。
        self.assertEqual(run(conn)["suspect"], 0)
        stats = run(conn, apply=True, include_tags=True, include_categories=True)
        self.assertEqual(stats["tags_fixed"], 1)
        self.assertEqual(stats["categories_fixed"], 1)
        row = conn.execute("SELECT tags_json,category_label FROM photo_sets").fetchone()
        self.assertEqual(row[0], '["丝袜"]')
        self.assertEqual(row[1], "美腿")


class FetchRepairTest(unittest.TestCase):
    """离线还原不了时回源重抓：只对像乱码的行做，且受 fetch_limit 约束。"""

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:")
        conn.execute(
            "CREATE TABLE photo_sets (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "title TEXT NOT NULL, pdf_path TEXT DEFAULT '', state TEXT DEFAULT 'new', "
            "tags_json TEXT DEFAULT '[]', category_label TEXT DEFAULT '', "
            "url TEXT DEFAULT '', updated_at TEXT NOT NULL)"
        )
        return conn

    def _garbled(self) -> str:
        # 带替换字符的乱码：任何单字节编码都编不回去，离线一定失败，只能回源。
        return "[YouMi] ЖШЯЙ \ufffd\ufffd\ufffd 2023.05.26 Vol.943"

    def test_fetch_only_for_garbled_rows(self) -> None:
        conn = self._conn()
        broken = self._garbled()
        conn.execute(
            "INSERT INTO photo_sets (title,url,updated_at) VALUES (?,?,?)",
            (broken, "https://example.invalid/1", "2026-01-01 00:00:00"),
        )
        conn.execute(
            "INSERT INTO photo_sets (title,url,updated_at) VALUES (?,?,?)",
            (ORIGINAL, "https://example.invalid/2", "2026-01-01 00:00:00"),
        )
        with mock.patch("app.repair_photo_titles._fetch_title", return_value=ORIGINAL) as patched:
            stats = run(conn, apply=True, fetch=True)
        self.assertEqual(patched.call_count, 1)
        self.assertEqual(stats["fetch_used"], 1)
        rows = conn.execute("SELECT title FROM photo_sets ORDER BY id").fetchall()
        self.assertEqual([r[0] for r in rows], [ORIGINAL, ORIGINAL])

    def test_fetch_limit_blocks_extra_requests(self) -> None:
        conn = self._conn()
        for _ in range(2):
            conn.execute(
                "INSERT INTO photo_sets (title,url,updated_at) VALUES (?,?,?)",
                (self._garbled(), "https://example.invalid/x", "2026-01-01 00:00:00"),
            )
        with mock.patch("app.repair_photo_titles._fetch_title", return_value=ORIGINAL) as patched:
            stats = run(conn, apply=True, fetch=True, fetch_limit=1)
        self.assertEqual(patched.call_count, 1)
        self.assertEqual(stats["fetch_used"], 1)
        self.assertEqual(stats["fetch_skipped"], 1)

    def test_fetch_disabled_keeps_title(self) -> None:
        conn = self._conn()
        broken = self._garbled()
        conn.execute(
            "INSERT INTO photo_sets (title,url,updated_at) VALUES (?,?,?)",
            (broken, "https://example.invalid/1", "2026-01-01 00:00:00"),
        )
        with mock.patch("app.repair_photo_titles._fetch_title") as patched:
            stats = run(conn, apply=True, fetch=False)
        self.assertEqual(patched.call_count, 0)
        self.assertEqual(stats["needs_fetch"], 1)


class RunLoggingTest(unittest.TestCase):
    """扫几千本时日志不能只有首尾两行：要能看到「跑到哪了」。"""

    def _conn(self, rows: int) -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:")
        conn.execute(
            "CREATE TABLE photo_sets (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "title TEXT NOT NULL, pdf_path TEXT DEFAULT '', state TEXT DEFAULT 'new', "
            "tags_json TEXT DEFAULT '[]', category_label TEXT DEFAULT '', "
            "url TEXT DEFAULT '', updated_at TEXT NOT NULL)"
        )
        broken = ORIGINAL.encode("utf-8").decode("mac_cyrillic")
        conn.executemany(
            "INSERT INTO photo_sets (title,url,updated_at) VALUES (?,?,?)",
            [(broken, "", "2026-01-01 00:00:00")] * rows,
        )
        return conn

    def test_start_and_summary_logged(self) -> None:
        conn = self._conn(3)
        with self.assertLogs("app.repair_photo_titles", level="INFO") as cm:
            run(conn, apply=False)
        text = "\n".join(cm.output)
        self.assertIn("乱码扫描开始", text)
        self.assertIn("乱码扫描结束", text)

    def test_heartbeat_logged_during_long_scan(self) -> None:
        # 用假时钟把「每 3 秒一跳」逼出来，不真的等。
        clock = {"t": 0.0}

        def fake_monotonic() -> float:
            clock["t"] += 0.5
            return clock["t"]

        conn = self._conn(20)
        with mock.patch("app.repair_photo_titles.time.monotonic", fake_monotonic):
            with self.assertLogs("app.repair_photo_titles", level="INFO") as cm:
                run(conn, apply=False)
        beats = [line for line in cm.output if "扫描中" in line]
        self.assertGreaterEqual(len(beats), 2, cm.output)
        self.assertIn("/20", beats[0])

    def test_progress_total_respects_ids_filter(self) -> None:
        conn = self._conn(10)
        calls: list[dict] = []
        run(conn, apply=False, ids={1}, progress=calls.append)
        self.assertEqual(calls[0]["total"], 1)
        self.assertEqual(calls[-1]["scanned"], 1)


if __name__ == "__main__":
    unittest.main()
