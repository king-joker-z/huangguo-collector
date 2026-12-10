"""db 层数据身份与入库修复（A01-A06、I03、I04）回归测试。

编号以审计文档 huangguo-logic-errors.pdf 为准。
"""
import shutil
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

from app.db import SCHEMA, Database, title_key


def card(site_id, source, module, title, total, **kw):
    data = {
        "site_id": site_id,
        "source": source,
        "module": module,
        "title": title,
        "url": f"https://example/video/{site_id}/",
        "cover_url": kw.pop("cover_url", ""),
        "score": kw.pop("score", None),
        "total_ep": total,
        "views": kw.pop("views", ""),
        "tags": kw.pop("tags", []),
        "badges": kw.pop("badges", []),
    }
    data.update(kw)
    return data


def detail(title, total, year=None, episodes=None, **kw):
    data = {
        "title": title,
        "description": kw.pop("description", "简介"),
        "cover_url": kw.pop("cover_url", ""),
        "score": kw.pop("score", None),
        "total_ep": total,
        "tags": kw.pop("tags", []),
        "year": year,
        "episodes": episodes if episodes is not None else [
            {"ep": i, "title": f"第{i}集", "duration": 60}
            for i in range(1, total + 1)
        ],
    }
    data.update(kw)
    return data


class IdentityFixTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = Database(self.root / "test.db")

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def _make(self, site_id, source, module, title, total, year=None):
        drama_id, _, _ = self.db.upsert_card(
            card(site_id, source, module, title, total)
        )
        if year is not None or total:
            self.db.apply_detail(
                site_id, detail(title, total, year=year), source=source
            )
        return drama_id

    # ------------------------------------------------------------- A01
    def test_a01_same_site_id_different_source_are_separate_rows(self):
        hg, _, _ = self.db.upsert_card(card("777", "huangguo", "duanju", "黄果版", 5))
        yg, _, _ = self.db.upsert_card(card("777", "yeguo", "yeguo", "野果版", 8))
        self.assertNotEqual(hg, yg)
        self.assertEqual(self.db.get_drama(hg)["title"], "黄果版")
        self.assertEqual(self.db.get_drama(yg)["title"], "野果版")
        # 按 (source, site_id) 各取各的；不传 source 时退回第一行（兼容旧调用）
        self.assertEqual(
            self.db.get_drama_by_site_id("777", source="yeguo")["id"], yg
        )
        self.assertEqual(
            self.db.get_drama_by_site_id("777", source="huangguo")["id"], hg
        )
        self.assertEqual(len(self.db.get_dramas_by_site_id("777")), 2)
        # 详情写到野果行，不会覆盖黄果行
        self.db.apply_detail(
            "777", detail("野果版详情", 8, description="野果简介"), source="yeguo"
        )
        self.assertEqual(self.db.get_drama(hg)["description"] or "", "")
        self.assertEqual(self.db.get_drama(yg)["description"], "野果简介")
        # 复合唯一约束真实存在：同一 (source, site_id) 再插应失败
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute(
                "INSERT INTO dramas(site_id,module,source,title,url,created_at,updated_at)"
                " VALUES('777','duanju','huangguo','重复','u','n','n')"
            )

    def test_a01_adapter_prefix_not_doubled(self):
        drama_id, _, _ = self.db.upsert_card(
            card("yeguo_10010", "yeguo", "yeguo", "野果剧", 3)
        )
        row = self.db.get_drama(drama_id)
        self.assertEqual(row["site_id"], "yeguo_10010")
        self.assertNotIn("yeguo_yeguo_", row["site_id"])
        detail_data = self.db.get_drama_detail(drama_id, reconcile_files=False)
        self.assertEqual(detail_data["raw_site_id"], "10010")
        # 柚子前缀同理
        yz, _, _ = self.db.upsert_card(
            card("yz_drama_42", "youzi", "yz_drama", "柚子剧", 2)
        )
        self.assertEqual(self.db.get_drama(yz)["site_id"], "yz_drama_42")

    def test_a01_migration_from_legacy_global_unique(self):
        """旧库副本迁移：全局 UNIQUE -> (source, site_id)，行 / 分集 / 订阅不丢。"""
        legacy = self.root / "legacy.db"
        old_schema = SCHEMA.replace(
            "    site_id TEXT NOT NULL,", "    site_id TEXT NOT NULL UNIQUE,"
        ).replace(
            "    excluded INTEGER DEFAULT 0,\n"
            "    -- A01：表级约束必须放在全部列定义之后（否则 SQLite 报 no such column）。\n"
            "    UNIQUE(source, site_id)\n",
            "    excluded INTEGER DEFAULT 0\n",
        ).replace(
            "CREATE INDEX IF NOT EXISTS idx_dramas_source_site ON dramas(source, site_id);\n",
            "",
        )
        conn = sqlite3.connect(str(legacy))
        conn.executescript(old_schema)
        conn.execute(
            "INSERT INTO dramas(site_id,module,modules_json,source,title_key,title,url,"
            "created_at,updated_at,total_ep) VALUES"
            "('90001','duanju','[\"duanju\"]','huangguo','k1','黄果旧','u','n','n',2),"
            "('yeguo_90001','yeguo','[\"yeguo\"]','yeguo','k2','野果旧','u','n','n',3)"
        )
        hg_id = conn.execute(
            "SELECT id FROM dramas WHERE site_id='90001'").fetchone()[0]
        yg_id = conn.execute(
            "SELECT id FROM dramas WHERE site_id='yeguo_90001'").fetchone()[0]
        conn.execute(
            "INSERT INTO episodes(drama_id,ep,state) VALUES(?,1,'pending'),(?,1,'done')",
            (hg_id, yg_id),
        )
        conn.execute(
            "INSERT INTO subscriptions(drama_id,enabled,created_at,updated_at) VALUES(?,1,'n','n')",
            (hg_id,),
        )
        # 真实旧库一定有 visible_dramas 视图（它引用 dramas，迁移必须先 DROP 它）
        conn.execute(
            "CREATE VIEW visible_dramas AS SELECT d.* FROM dramas d "
            "WHERE d.is_duplicate=0 AND d.excluded=0"
        )
        conn.commit()
        before = {
            "dramas": conn.execute("SELECT COUNT(*) FROM dramas").fetchone()[0],
            "episodes": conn.execute("SELECT COUNT(*) FROM episodes").fetchone()[0],
            "subs": conn.execute("SELECT COUNT(*) FROM subscriptions").fetchone()[0],
        }
        conn.close()
        copy_path = self.root / "legacy-copy.db"
        shutil.copy(str(legacy), str(copy_path))
        migrated = Database(copy_path)
        try:
            self.assertTrue(migrated.last_site_id_migration["migrated"])
            after = {
                "dramas": migrated.query_one("SELECT COUNT(*) n FROM dramas")["n"],
                "episodes": migrated.query_one("SELECT COUNT(*) n FROM episodes")["n"],
                "subs": migrated.query_one("SELECT COUNT(*) n FROM subscriptions")["n"],
            }
            self.assertEqual(after, before)
            self.assertEqual(migrated.get_drama(hg_id)["title"], "黄果旧")
            self.assertEqual(migrated.get_drama(yg_id)["title"], "野果旧")
            # 迁移后跨来源同 ID 可以共存：黄果 90001 已有，野果 90001 新建一行
            new_id, is_new, _ = migrated.upsert_card(
                card("90001", "yeguo", "yeguo", "野果同ID", 4)
            )
            self.assertTrue(is_new)
            self.assertNotEqual(new_id, hg_id)
            self.assertEqual(migrated.get_drama(new_id)["source"], "yeguo")
        finally:
            migrated.conn.close()

    def test_a01_migration_renames_exact_duplicates_without_losing_rows(self):
        """精确重复 (source, site_id) 改名保留，不静默删行；跨来源同 ID 保留。"""
        fixture = self.root / "dup.db"
        no_unique = SCHEMA.replace(
            "    excluded INTEGER DEFAULT 0,\n"
            "    -- A01：表级约束必须放在全部列定义之后（否则 SQLite 报 no such column）。\n"
            "    UNIQUE(source, site_id)\n",
            "    excluded INTEGER DEFAULT 0\n",
        )
        conn = sqlite3.connect(str(fixture))
        conn.executescript(no_unique)
        conn.execute(
            "INSERT INTO dramas(site_id,module,modules_json,source,title_key,title,url,"
            "created_at,updated_at) VALUES"
            "('dup1','duanju','[\"duanju\"]','huangguo','a','甲','u','n','n'),"
            "('dup1','duanju','[\"duanju\"]','huangguo','b','乙','u','n','n'),"
            "('dup1','yeguo','[\"yeguo\"]','yeguo','c','丙','u','n','n')"
        )
        conn.execute(
            "CREATE VIEW visible_dramas AS SELECT d.* FROM dramas d "
            "WHERE d.is_duplicate=0 AND d.excluded=0"
        )
        conn.commit()
        conn.close()
        db = Database(fixture)
        try:
            self.assertTrue(db.last_site_id_migration["migrated"])
            self.assertEqual(len(db.last_site_id_migration["renamed"]), 1)
            renamed = db.last_site_id_migration["renamed"][0]
            self.assertTrue(renamed["new_site_id"].startswith("dup1__dup"))
            rows = db.query("SELECT * FROM dramas ORDER BY id")
            self.assertEqual(len(rows), 3)
            self.assertEqual(
                {r["title"] for r in rows}, {"甲", "乙", "丙"}
            )
            # 精确重复只剩一行用原 site_id，跨来源同 ID 的丙原样保留
            self.assertEqual(
                len([r for r in rows if r["site_id"] == "dup1"]), 2
            )
        finally:
            db.conn.close()

    # ------------------------------------------------------------- A02
    def test_a02_total_ep_can_shrink_and_ghost_episodes_cleaned(self):
        drama_id = self._make("a02", "huangguo", "duanju", "收缩剧", 10)
        # 第 9 集已下载（真实文件），第 10 集从未下载
        real = self.root / "ep9.mp4"
        real.write_bytes(b"video")
        self.db.set_episode_state(drama_id, 9, "done", str(real), 5)
        # 站点纠正为 8 集，详情带完整分集表 1..8
        _, has_update = self.db.apply_detail(
            "a02", detail("收缩剧", 8, episodes=[
                {"ep": i, "title": f"第{i}集", "duration": 60} for i in range(1, 9)
            ])
        )
        self.assertTrue(has_update)
        self.assertEqual(int(self.db.get_drama(drama_id)["total_ep"]), 8)
        # 从未下载的第 10 集被删，已下载的第 9 集保留
        self.assertIsNone(self.db.get_episode(drama_id, 10))
        self.assertIsNotNone(self.db.get_episode(drama_id, 9))
        self.assertIn("保留已下载幽灵分集", self.db.get_drama(drama_id)["notes"])
        # 卡片总集也可以收缩
        self.db.upsert_card(card("a02", "huangguo", "duanju", "收缩剧", 6))
        self.assertEqual(int(self.db.get_drama(drama_id)["total_ep"]), 6)
        # 全部已下载后进度能到 100%：把 1..6 标 done（第 9 集是保留的已下载
        # 幽灵集，也计入 done，所以 done_ep=7 >= total_ep=6）
        for ep in range(1, 7):
            self.db.set_episode_state(drama_id, ep, "done", str(real), 5)
        progress = self.db.refresh_drama_progress(drama_id)
        self.assertEqual(progress["total_ep"], 6)
        self.assertGreaterEqual(progress["done_ep"], 6)
        self.assertEqual(int(self.db.get_drama(drama_id)["has_update"]), 0)

    def test_a02_zero_total_never_shrinks(self):
        drama_id = self._make("a02z", "huangguo", "duanju", "零集剧", 5)
        self.db.upsert_card(card("a02z", "huangguo", "duanju", "零集剧", 0))
        self.assertEqual(int(self.db.get_drama(drama_id)["total_ep"]), 5)

    # ------------------------------------------------------------- A03
    def test_a03_empty_values_do_not_overwrite_metadata(self):
        drama_id = self._make("a03", "huangguo", "duanju", "元数据剧", 3, year=2024)
        self.db.apply_detail(
            "a03",
            detail("元数据剧", 3, year=2024, description="好简介",
                   cover_url="https://example/cover.jpg", score=8.5,
                   author="作者A", status_text="完结", tags=["都市"]),
        )
        # 卡片空值：标题/封面/评分/标签/浏览量全部为空
        self.db.upsert_card({
            "site_id": "a03", "source": "huangguo", "module": "duanju",
            "title": "", "url": "", "cover_url": "", "score": None,
            "total_ep": 3, "views": "", "tags": [], "badges": [],
        })
        row = self.db.get_drama(drama_id)
        self.assertEqual(row["title"], "元数据剧")
        self.assertEqual(row["cover_url"], "https://example/cover.jpg")
        self.assertEqual(float(row["score"]), 8.5)
        # 详情空值：简介/封面/作者/状态/年份/标签全部为空
        self.db.apply_detail(
            "a03",
            detail("元数据剧", 3, year=None, description="", cover_url="",
                   score=None, author="", status_text="", tags=[]),
        )
        row = self.db.get_drama(drama_id)
        self.assertEqual(row["description"], "好简介")
        self.assertEqual(row["cover_url"], "https://example/cover.jpg")
        self.assertEqual(row["author"], "作者A")
        self.assertEqual(row["status_text"], "完结")
        self.assertEqual(int(row["year"]), 2024)
        self.assertEqual(float(row["score"]), 8.5)
        self.assertIn("都市", row["tags_json"])

    # ------------------------------------------------------------- A04
    def test_a04_primary_module_and_source_are_stable(self):
        drama_id = self._make("a04", "huangguo", "original", "模块剧", 2)
        # 同来源新模块：可并入集合，但主模块不变
        self.db.upsert_card(card("a04", "huangguo", "duanju", "模块剧", 2))
        row = self.db.get_drama(drama_id)
        self.assertEqual(row["module"], "original")
        self.assertIn("duanju", row["modules_json"])
        self.assertEqual(row["source"], "huangguo")
        # 不相关模块（野果模块配黄果来源）：忽略，不改主模块/来源/集合
        self.db.upsert_card(card("a04", "huangguo", "yeguo", "模块剧", 2))
        row = self.db.get_drama(drama_id)
        self.assertEqual(row["module"], "original")
        self.assertEqual(row["source"], "huangguo")
        self.assertNotIn("yeguo", row["modules_json"])

    # ------------------------------------------------------------- A05
    def test_a05_same_title_different_year_not_duplicate(self):
        first = self._make("a05y1", "huangguo", "duanju", "同名不同年", 5, year=2024)
        second = self._make("a05y2", "yeguo", "yeguo", "同名不同年", 8, year=2025)
        self.assertFalse(bool(self.db.get_drama(first)["is_duplicate"]))
        self.assertFalse(bool(self.db.get_drama(second)["is_duplicate"]))
        self.assertEqual(self.db.list_duplicate_groups(), [])

    def test_a05_preferred_by_downloads_not_just_total_and_sub_follows(self):
        old = self._make("a05a", "huangguo", "duanju", "主版本剧", 10, year=2026)
        new = self._make("a05b", "yeguo", "yeguo", "主版本剧", 6, year=2026)
        # 旧主版本（集数多）先被订阅
        self.db.set_subscription(old, quality="hevc")
        self.assertEqual(self.db.get_drama(new)["is_duplicate"], 1)
        # 新版本实际下载了 5 集：已下载压过集数与订阅，成为主版本
        for ep in range(1, 6):
            self.db.set_episode_state(new, ep, "done", "", 1)
        self.db.resolve_title_group(title_key("主版本剧"))
        self.assertEqual(self.db.get_drama(new)["is_duplicate"], 0)
        self.assertEqual(self.db.get_drama(old)["is_duplicate"], 1)
        # 订阅跟随主版本走
        self.assertIsNotNone(self.db.get_subscription(new))
        self.assertIsNone(self.db.get_subscription(old))
        self.assertEqual(self.db.get_preferred_drama(old)["id"], new)

    def test_a05_same_title_same_year_still_dedups(self):
        first = self._make("a05s1", "huangguo", "duanju", "同名同年", 5, year=2026)
        second = self._make("a05s2", "yeguo", "yeguo", "同名同年", 10, year=2026)
        self.assertEqual(self.db.get_drama(first)["is_duplicate"], 1)
        self.assertEqual(self.db.get_drama(second)["is_duplicate"], 0)
        self.assertEqual(len(self.db.list_duplicate_groups()), 1)

    # ------------------------------------------------------------- A06
    def test_a06_transaction_rollback_on_error(self):
        with self.assertRaises(RuntimeError):
            with self.db.transaction():
                self.db.upsert_card(card("a06", "huangguo", "duanju", "事务剧", 2))
                raise RuntimeError("boom")
        self.assertIsNone(self.db.get_drama_by_site_id("a06", source="huangguo"))

    def test_a06_upsert_does_not_commit_inside_transaction(self):
        """事务内的 upsert 在提交前对其它连接不可见，提交后才可见。"""
        raw = sqlite3.connect(str(self.root / "test.db"))
        try:
            with self.db.transaction():
                self.db.upsert_card(card("a06b", "huangguo", "duanju", "未提交剧", 1))
                visible_inside = raw.execute(
                    "SELECT COUNT(*) FROM dramas WHERE site_id='a06b'"
                ).fetchone()[0]
                self.assertEqual(visible_inside, 0)
            visible_after = raw.execute(
                "SELECT COUNT(*) FROM dramas WHERE site_id='a06b'"
            ).fetchone()[0]
            self.assertEqual(visible_after, 1)
        finally:
            raw.close()

    def test_a06_reads_not_blocked_by_transaction(self):
        """事务进行中，另一线程的读操作仍能返回（不全程持大锁）。"""
        entered = threading.Event()
        release = threading.Event()
        result: dict = {}

        def reader():
            entered.wait(timeout=5)
            result["rows"] = self.db.query("SELECT COUNT(*) n FROM dramas")

        with self.db.transaction():
            self.db.upsert_card(card("a06c", "huangguo", "duanju", "读剧", 1))
            thread = threading.Thread(target=reader, daemon=True)
            thread.start()
            entered.set()
            thread.join(timeout=5)
            result["blocked"] = thread.is_alive()
        self.assertFalse(result.get("blocked"), "读操作被事务全程阻塞")
        self.assertEqual(result["rows"][0]["n"], 1)

    def test_a06_page_upsert_is_atomic(self):
        good = card("a06p1", "huangguo", "duanju", "页内剧1", 1)
        bad = {"site_id": "a06p2", "source": "huangguo"}  # 缺 module/title
        with self.assertRaises(Exception):
            self.db.upsert_cards_page([good, bad])
        self.assertIsNone(self.db.get_drama_by_site_id("a06p1", source="huangguo"))
        self.assertIsNone(self.db.get_drama_by_site_id("a06p2", source="huangguo"))

    # ------------------------------------------------------------- I04
    def test_i04_missing_file_no_longer_counts_as_done_and_can_requeue(self):
        drama_id = self._make("i04", "huangguo", "duanju", "丢文件剧", 1)
        video = self.root / "ep1.mp4"
        video.write_bytes(b"video")
        self.db.set_episode_state(drama_id, 1, "done", str(video), 5)
        task_id = self.db.upsert_task(drama_id, 1, "hevc")
        self.db.update_task(task_id, state="done")
        video.unlink()
        # 详情页默认只读库状态、不改写（本地改名同步的滞后路径不能误判），
        # 但 file_missing 标记要能看出来
        data = self.db.get_drama_detail(drama_id)
        self.assertEqual(data["done_ep"], 1)
        self.assertTrue(data["episodes"][0]["file_missing"])
        self.assertEqual(self.db.get_episode(drama_id, 1)["state"], "done")
        # 显式对账：打回待下载
        result = self.db.reconcile_episode_files(drama_id)
        self.assertEqual(result["reset"], 1)
        self.assertEqual(result["missing"][0]["ep"], 1)
        self.assertEqual(self.db.get_episode(drama_id, 1)["state"], "pending")
        self.assertFalse(self.db.is_episode_downloaded(drama_id, 1, check_file=True))
        # 详情页显式对账后不再判为已下载，且可重新入队（任务已从 done 打回 failed）
        data = self.db.get_drama_detail(drama_id, reconcile_files=True)
        self.assertEqual(data["done_ep"], 0)
        self.assertTrue(data["episodes"][0]["file_missing"])
        self.assertEqual(self.db.get_task(task_id)["state"], "failed")
        # 重新入队：磁盘守卫置 0 后 DownloadManager 能再次排队
        from app.downloader import DownloadManager
        from app.settings import Settings
        settings = Settings(self.db)
        settings.update({"min_free_gb": "0"})
        settings.reload()
        manager = DownloadManager(self.db, settings, None)
        try:
            queued = manager.enqueue_new(drama_id, "hevc")
            self.assertEqual(queued["queued"], 1)
        finally:
            manager.shutdown()

    def test_i04_empty_path_done_episode_is_not_flipped(self):
        drama_id = self._make("i04e", "huangguo", "duanju", "空路径剧", 1)
        self.db.set_episode_state(drama_id, 1, "done", "", 0)
        result = self.db.reconcile_episode_files(drama_id)
        self.assertEqual(result["reset"], 0)
        self.assertEqual(self.db.get_episode(drama_id, 1)["state"], "done")

    def test_i04_stats_reconcile_option(self):
        drama_id = self._make("i04s", "huangguo", "duanju", "统计剧", 1)
        video = self.root / "gone.mp4"
        video.write_bytes(b"x")
        self.db.set_episode_state(drama_id, 1, "done", str(video), 1)
        video.unlink()
        self.assertEqual(self.db.stats(ttl=0)["episodes_done"], 1)
        stats = self.db.stats(ttl=0, reconcile_files=True)
        self.assertEqual(stats["episodes_done"], 0)

    # ------------------------------------------------------------- I03
    def test_i03_hidden_and_excluded_tasks_stay_visible(self):
        hidden = self._make("i03h", "huangguo", "duanju", "隐藏任务剧", 5, year=2026)
        visible = self._make("i03v", "yeguo", "yeguo", "隐藏任务剧", 10, year=2026)
        self.assertEqual(self.db.get_drama(hidden)["is_duplicate"], 1)
        hidden_task = self.db.upsert_task(hidden, 1, "hevc")
        self.assertIsNotNone(hidden_task)
        # 被排除标签的剧：任务同样要可见
        excluded = self._make("i03e", "huangguo", "duanju", "排除任务剧", 1)
        self.db.add_excluded_tag("屏蔽词")
        self.db.execute(
            "UPDATE dramas SET tags_json=? WHERE id=?", ('["屏蔽词"]', excluded)
        )
        self.db._recompute_excluded_all()
        self.assertTrue(self.db.is_tag_excluded(excluded))
        excluded_task = self.db.upsert_task(excluded, 1, "hevc")
        self.assertIsNotNone(excluded_task)

        self.assertEqual(self.db.count_tasks(), 2)
        self.assertEqual(len(self.db.list_tasks()), 2)
        self.assertEqual(self.db.task_state_counts()["all"], 2)
        active = {int(t["drama_id"]) for t in self.db.active_tasks()}
        self.assertEqual(active, {hidden, excluded})
        # 旧行为（只要可见）下两者都消失——确认新旧口径确实不同
        self.assertEqual(self.db.count_tasks(include_hidden=False), 0)
        self.assertEqual(len(self.db.list_tasks(include_hidden=False)), 0)
        # stats 活跃任务数也计入隐藏任务
        self.assertEqual(self.db.stats(ttl=0)["active_tasks"], 2)


if __name__ == "__main__":
    unittest.main()
