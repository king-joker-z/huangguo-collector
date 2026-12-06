"""SQLite 数据层：剧集、分集、标签、下载任务。"""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
import unicodedata
from datetime import datetime
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable

from .config import COVERS_DIR, DB_PATH, DEDUP_GROUP, MODULES, SOURCES, modules_in_group

logger = logging.getLogger(__name__)

BACKUP_KEEP = 7
BACKUP_HOUR = 4

SCHEMA = """
CREATE TABLE IF NOT EXISTS dramas (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    site_id TEXT NOT NULL UNIQUE,
    module TEXT NOT NULL,
    modules_json TEXT DEFAULT '[]',
    source TEXT DEFAULT 'huangguo',
    title_key TEXT DEFAULT '',
    duplicate_of INTEGER DEFAULT 0,
    is_duplicate INTEGER DEFAULT 0,
    manual_preferred INTEGER DEFAULT 0,
    keep_separate INTEGER DEFAULT 0,
    title TEXT NOT NULL,
    title_zh TEXT DEFAULT '',
    actors_json TEXT DEFAULT '[]',
    url TEXT NOT NULL,
    cover_url TEXT DEFAULT '',
    cover_path TEXT DEFAULT '',
    score REAL,
    total_ep INTEGER DEFAULT 0,
    duration INTEGER DEFAULT 0,
    description TEXT DEFAULT '',
    author TEXT DEFAULT '',
    status_text TEXT DEFAULT '',
    views TEXT DEFAULT '',
    premiered TEXT DEFAULT '',
    duration_text TEXT DEFAULT '',
    category_text TEXT DEFAULT '',
    tags_json TEXT DEFAULT '[]',
    badges_json TEXT DEFAULT '[]',
    year INTEGER,
    creator_key TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_scraped_at TEXT,
    detail_scraped_at TEXT,
    prev_total_ep INTEGER DEFAULT 0,
    has_update INTEGER DEFAULT 0,
    favorite INTEGER DEFAULT 0,
    notes TEXT DEFAULT '',
    excluded INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_dramas_module ON dramas(module);

-- modules_json 的关系化镜像：分区过滤走索引，不再对每一行 json_each。
CREATE TABLE IF NOT EXISTS drama_modules (
    drama_id INTEGER NOT NULL REFERENCES dramas(id) ON DELETE CASCADE,
    module TEXT NOT NULL,
    PRIMARY KEY (drama_id, module)
);
CREATE INDEX IF NOT EXISTS idx_drama_modules_module ON drama_modules(module, drama_id);

-- 模块镜像由触发器维护：任何写入路径（包括以后新增的）都不会漏同步，
-- 否则分区过滤会悄悄漏掉这些剧集，且很难排查。
CREATE TRIGGER IF NOT EXISTS trg_dramas_modules_ins AFTER INSERT ON dramas
BEGIN
  INSERT OR IGNORE INTO drama_modules(drama_id, module)
  SELECT new.id, value FROM json_each(
    CASE WHEN new.modules_json IS NULL OR new.modules_json=''
         THEN json_array(new.module) ELSE new.modules_json END);
END;
CREATE TRIGGER IF NOT EXISTS trg_dramas_modules_upd
AFTER UPDATE OF modules_json, module ON dramas
BEGIN
  DELETE FROM drama_modules WHERE drama_id=new.id;
  INSERT OR IGNORE INTO drama_modules(drama_id, module)
  SELECT new.id, value FROM json_each(
    CASE WHEN new.modules_json IS NULL OR new.modules_json=''
         THEN json_array(new.module) ELSE new.modules_json END);
END;
CREATE INDEX IF NOT EXISTS idx_dramas_update ON dramas(has_update);
CREATE INDEX IF NOT EXISTS idx_dramas_score ON dramas(score);
CREATE INDEX IF NOT EXISTS idx_dramas_last_scraped ON dramas(last_scraped_at DESC);
CREATE INDEX IF NOT EXISTS idx_dramas_updated ON dramas(updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_dramas_update_updated ON dramas(has_update, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_dramas_favorite ON dramas(favorite);
CREATE INDEX IF NOT EXISTS idx_dramas_year ON dramas(year);

CREATE TABLE IF NOT EXISTS episodes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    drama_id INTEGER NOT NULL REFERENCES dramas(id) ON DELETE CASCADE,
    ep INTEGER NOT NULL,
    site_video_id TEXT DEFAULT '',
    title TEXT DEFAULT '',
    synopsis TEXT DEFAULT '',
    duration INTEGER DEFAULT 0,
    state TEXT DEFAULT 'pending',
    file_path TEXT DEFAULT '',
    file_size INTEGER DEFAULT 0,
    cover_url TEXT DEFAULT '',
    cover_path TEXT DEFAULT '',
    downloaded_at TEXT,
    UNIQUE(drama_id, ep)
);
CREATE INDEX IF NOT EXISTS idx_episodes_drama ON episodes(drama_id);
CREATE INDEX IF NOT EXISTS idx_episodes_state ON episodes(state);
CREATE INDEX IF NOT EXISTS idx_episodes_drama_state ON episodes(drama_id, state);

CREATE TABLE IF NOT EXISTS tags (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    color TEXT DEFAULT '#e5484d',
    kind TEXT DEFAULT 'custom',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS drama_tags (
    drama_id INTEGER NOT NULL REFERENCES dramas(id) ON DELETE CASCADE,
    tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
    PRIMARY KEY (drama_id, tag_id)
);
CREATE INDEX IF NOT EXISTS idx_drama_tags_tag ON drama_tags(tag_id);

CREATE TABLE IF NOT EXISTS group_tags (
    group_key TEXT NOT NULL,
    tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    PRIMARY KEY (group_key, tag_id)
);
CREATE INDEX IF NOT EXISTS idx_group_tags_group ON group_tags(group_key);

CREATE TABLE IF NOT EXISTS excluded_tags (
    name TEXT PRIMARY KEY,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    drama_id INTEGER NOT NULL REFERENCES dramas(id) ON DELETE CASCADE,
    ep INTEGER NOT NULL,
    quality TEXT DEFAULT 'hevc',
    state TEXT DEFAULT 'queued',
    priority INTEGER DEFAULT 0,
    progress REAL DEFAULT 0,
    speed REAL DEFAULT 0,
    size INTEGER DEFAULT 0,
    error TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    UNIQUE(drama_id, ep)
);
CREATE INDEX IF NOT EXISTS idx_tasks_state ON tasks(state);
CREATE INDEX IF NOT EXISTS idx_tasks_state_drama ON tasks(state, drama_id);
CREATE INDEX IF NOT EXISTS idx_tasks_drama_state ON tasks(drama_id, state);
CREATE INDEX IF NOT EXISTS idx_tasks_updated ON tasks(updated_at DESC);

CREATE TABLE IF NOT EXISTS subscriptions (
    drama_id INTEGER PRIMARY KEY REFERENCES dramas(id) ON DELETE CASCADE,
    enabled INTEGER DEFAULT 1,
    quality TEXT DEFAULT 'hevc',
    auto_download INTEGER DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_auto_at TEXT,
    last_auto_count INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_subscriptions_enabled ON subscriptions(enabled);

-- 演员订阅（博主 / 创作者页面）：欧美影视分区的采集入口。
-- 一个演员订阅对应博主页 URL，扫描时作为该模块的一个「列表」采集。
CREATE TABLE IF NOT EXISTS creator_subs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL DEFAULT 'ph',
    creator_key TEXT NOT NULL,
    name TEXT DEFAULT '',
    page_url TEXT NOT NULL,
    avatar_url TEXT DEFAULT '',
    avatar_path TEXT DEFAULT '',
    enabled INTEGER DEFAULT 1,
    auto_download INTEGER DEFAULT 1,
    quality TEXT DEFAULT '',
    max_pages INTEGER DEFAULT 0,
    last_scan_at TEXT,
    last_new_count INTEGER DEFAULT 0,
    last_auto_at TEXT,
    last_auto_count INTEGER DEFAULT 0,
    video_count INTEGER DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(source, creator_key)
);
CREATE INDEX IF NOT EXISTS idx_creator_subs_enabled ON creator_subs(enabled);

CREATE TABLE IF NOT EXISTS schedules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    enabled INTEGER DEFAULT 1,
    time TEXT NOT NULL,
    weekdays TEXT DEFAULT '0,1,2,3,4,5,6',
    modules_json TEXT DEFAULT '["original","duanju","manju","yeguo"]',
    photo_exclude_json TEXT DEFAULT '[]',
    details INTEGER DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_run_at TEXT,
    next_run_at TEXT,
    last_status TEXT DEFAULT '',
    last_message TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS subtitle_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    drama_id INTEGER NOT NULL,
    ep INTEGER NOT NULL,
    video_path TEXT NOT NULL,
    state TEXT DEFAULT 'queued',
    stage TEXT DEFAULT '',
    source_kind TEXT DEFAULT '',
    total_cues INTEGER DEFAULT 0,
    done_cues INTEGER DEFAULT 0,
    out_path TEXT DEFAULT '',
    message TEXT DEFAULT '',
    error TEXT DEFAULT '',
    attempts INTEGER DEFAULT 0,
    created_at TEXT,
    updated_at TEXT,
    started_at TEXT,
    finished_at TEXT,
    UNIQUE(drama_id, ep)
);
CREATE INDEX IF NOT EXISTS idx_subtitle_jobs_state ON subtitle_jobs(state);
-- 领取任务：WHERE state='queued' ORDER BY id LIMIT 1，复合索引可直接取到，不必回表排序。
CREATE INDEX IF NOT EXISTS idx_subtitle_jobs_state_id ON subtitle_jobs(state, id);
-- (drama_id, ep) 已有 UNIQUE 约束自带的索引，不再重复建；清掉中间版本误建的冗余索引。
DROP INDEX IF EXISTS idx_subtitle_jobs_drama_ep;

CREATE TABLE IF NOT EXISTS subtitle_tm (
    hash TEXT PRIMARY KEY,
    source TEXT,
    target TEXT,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS scan_marks (
    module TEXT PRIMARY KEY,
    full_at TEXT,
    last_at TEXT,
    last_pages INTEGER DEFAULT 0,
    last_mode TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS scan_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    module TEXT,
    state TEXT,
    found INTEGER DEFAULT 0,
    new_count INTEGER DEFAULT 0,
    updated_count INTEGER DEFAULT 0,
    message TEXT DEFAULT '',
    options_json TEXT DEFAULT '{}',
    resumed_from INTEGER DEFAULT 0,
    started_at TEXT,
    finished_at TEXT
);

CREATE TABLE IF NOT EXISTS translations (
    source_hash TEXT PRIMARY KEY,
    source_text TEXT NOT NULL,
    target TEXT NOT NULL,
    translated TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""

VISIBLE_VIEW = """
CREATE VIEW IF NOT EXISTS visible_dramas AS
SELECT d.* FROM dramas d
WHERE d.is_duplicate=0 AND d.excluded=0
"""


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def title_key(title: str) -> str:
    """跨站点同名判断：全角转半角、去空白和标点、忽略大小写。"""
    text = unicodedata.normalize("NFKC", str(title or "")).lower()
    return re.sub(r"[\s\W_]+", "", text, flags=re.UNICODE)


def normalize_tag(name: str) -> str:
    return unicodedata.normalize("NFKC", str(name or "")).strip()


def json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def translation_hash(source_text: str, target: str) -> str:
    return hashlib.sha1(f"{target}\x00{source_text}".encode("utf-8")).hexdigest()


MODULE_ORDER = ("original", "duanju", "manju", "yeguo", "yz_drama", "yz_swap", "yz_adult")

# 参与同名去重的模块（短剧分区）。欧美影视等其它分区的剧集一律独立展示，
# 即使与其它影片同名也不会被标记为重复。
DEDUP_MODULES = tuple(modules_in_group(DEDUP_GROUP))
_DEDUP_MODULE_SET = frozenset(DEDUP_MODULES)


def dedup_scope_sql(alias: str = "d") -> tuple[str, list[str]]:
    """返回 (SQL 片段, 参数)：剧集属于参与同名去重的分区（短剧）。

    模块镜像表 drama_modules 走索引；参数是模块列表的一份。
    """
    mods = list(DEDUP_MODULES)
    if not mods:
        return ("0=1", [])
    marks = ",".join("?" for _ in mods)
    return (
        f"({alias}.module IN ({marks}) OR {alias}.id IN ("
        f"SELECT drama_id FROM drama_modules WHERE module IN ({marks})))",
        mods + mods,
    )


def row_in_dedup_scope(row: Any) -> bool:
    """判断一条剧集记录（sqlite3.Row 或 dict）是否属于参与同名去重的分区（短剧）。"""
    mods = {str(row["module"] or "")}
    try:
        mods |= {str(m) for m in json.loads(row["modules_json"] or "[]")}
    except Exception:
        pass
    return bool(mods & _DEDUP_MODULE_SET)


def ordered_modules(modules: Any) -> list[str]:
    values = {str(m) for m in (modules or []) if str(m)}
    ordered = [m for m in MODULE_ORDER if m in values]
    ordered.extend(sorted(values - set(ordered)))
    return ordered


class Database:
    def __init__(self, path=DB_PATH) -> None:
        self.lock = threading.RLock()
        self._scope_views: set[str] = set()
        self._stats_lock = threading.Lock()
        self._stats_cache: dict[str, tuple[float, dict]] = {}
        self._stats_refreshing: set[str] = set()
        self._overview_refreshing = False
        try:
            path_obj = Path(path)
            self._overview_file = path_obj.parent / "cache" / "overview.json" if str(path_obj) != ":memory:" else None
        except (TypeError, ValueError):
            self._overview_file = None
        self.conn = sqlite3.connect(str(path), check_same_thread=False, timeout=60)
        self.conn.row_factory = sqlite3.Row
        self._txn_depth = 0
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA busy_timeout=30000")
        # NAS 默认 2MB 页缓存偏小：视图物化与排序的临时表会落盘。
        # cache_size 为负值表示 KiB（32MB）；mmap 只读映射 256MB，减少 read 系统调用。
        if str(path) != ":memory:":
            for pragma in (
                "PRAGMA cache_size=-32768",
                "PRAGMA mmap_size=268435456",
                "PRAGMA temp_store=MEMORY",
            ):
                try:
                    self.conn.execute(pragma)
                except sqlite3.DatabaseError:
                    pass
        with self.lock:
            self.conn.executescript(SCHEMA)
            columns = {row["name"] for row in self.conn.execute("PRAGMA table_info(dramas)")}
            if "modules_json" not in columns:
                self.conn.execute("ALTER TABLE dramas ADD COLUMN modules_json TEXT DEFAULT '[]'")
            if "source" not in columns:
                self.conn.execute("ALTER TABLE dramas ADD COLUMN source TEXT DEFAULT 'huangguo'")
            if "title_key" not in columns:
                self.conn.execute("ALTER TABLE dramas ADD COLUMN title_key TEXT DEFAULT ''")
            if "duplicate_of" not in columns:
                self.conn.execute("ALTER TABLE dramas ADD COLUMN duplicate_of INTEGER DEFAULT 0")
            if "is_duplicate" not in columns:
                self.conn.execute("ALTER TABLE dramas ADD COLUMN is_duplicate INTEGER DEFAULT 0")
            if "manual_preferred" not in columns:
                self.conn.execute("ALTER TABLE dramas ADD COLUMN manual_preferred INTEGER DEFAULT 0")
            if "keep_separate" not in columns:
                self.conn.execute("ALTER TABLE dramas ADD COLUMN keep_separate INTEGER DEFAULT 0")
            if "title_zh" not in columns:
                self.conn.execute("ALTER TABLE dramas ADD COLUMN title_zh TEXT DEFAULT ''")
            if "actors_json" not in columns:
                self.conn.execute("ALTER TABLE dramas ADD COLUMN actors_json TEXT DEFAULT '[]'")
            if "creator_key" not in columns:
                self.conn.execute("ALTER TABLE dramas ADD COLUMN creator_key TEXT DEFAULT ''")
            if "duration" not in columns:
                self.conn.execute("ALTER TABLE dramas ADD COLUMN duration INTEGER DEFAULT 0")
            if "excluded" not in columns:
                self.conn.execute("ALTER TABLE dramas ADD COLUMN excluded INTEGER DEFAULT 0")
            task_columns = {row["name"] for row in self.conn.execute("PRAGMA table_info(tasks)")}
            if "priority" not in task_columns:
                self.conn.execute("ALTER TABLE tasks ADD COLUMN priority INTEGER DEFAULT 0")
            schedule_columns = {row["name"] for row in self.conn.execute("PRAGMA table_info(schedules)")}
            if "photo_exclude_json" not in schedule_columns:
                self.conn.execute("ALTER TABLE schedules ADD COLUMN photo_exclude_json TEXT DEFAULT '[]'")
            # 欧美影视每部影片只有 1 集：缺时长时用分集时长回填，
            # 让「自动下载最短时长」对历史影片也生效（幂等）。
            self.conn.execute(
                "UPDATE dramas AS d SET duration=COALESCE(("
                "SELECT MAX(e.duration) FROM episodes e WHERE e.drama_id=d.id),0) "
                "WHERE d.source='ph' AND (d.duration IS NULL OR d.duration=0)"
            )
            self.conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_dramas_creator ON dramas(creator_key)"
            )
            creator_columns = {row["name"] for row in self.conn.execute("PRAGMA table_info(creator_subs)")}
            if "quality" not in creator_columns:
                # 旧版本 creator_subs 没有 quality 列时补齐（幂等）。
                self.conn.execute("ALTER TABLE creator_subs ADD COLUMN quality TEXT DEFAULT ''")
            if "last_auto_at" not in creator_columns:
                self.conn.execute("ALTER TABLE creator_subs ADD COLUMN last_auto_at TEXT")
            if "last_auto_count" not in creator_columns:
                self.conn.execute("ALTER TABLE creator_subs ADD COLUMN last_auto_count INTEGER DEFAULT 0")
            episode_columns = {row["name"] for row in self.conn.execute("PRAGMA table_info(episodes)")}
            if "cover_url" not in episode_columns:
                self.conn.execute("ALTER TABLE episodes ADD COLUMN cover_url TEXT DEFAULT ''")
            if "cover_path" not in episode_columns:
                self.conn.execute("ALTER TABLE episodes ADD COLUMN cover_path TEXT DEFAULT ''")
            scan_columns = {row["name"] for row in self.conn.execute("PRAGMA table_info(scan_runs)")}
            if "options_json" not in scan_columns:
                self.conn.execute("ALTER TABLE scan_runs ADD COLUMN options_json TEXT DEFAULT '{}'")
            if "resumed_from" not in scan_columns:
                self.conn.execute("ALTER TABLE scan_runs ADD COLUMN resumed_from INTEGER DEFAULT 0")
            self.conn.execute(
                "UPDATE dramas SET modules_json=json_array(module) "
                "WHERE modules_json IS NULL OR modules_json='' OR modules_json='[]'"
            )
            # 旧版视图定义含 json_each 排除逻辑；CREATE VIEW IF NOT EXISTS 不会覆盖，必须先 DROP。
            self.conn.execute("DROP VIEW IF EXISTS visible_dramas")
            self.conn.execute(VISIBLE_VIEW)
            # 媒体库默认列表的排序/过滤索引；旧库补列后再建。
            self.conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_dramas_visible "
                "ON dramas(is_duplicate, excluded, last_scraped_at DESC)"
            )
            # 关系化镜像一次性回填（幂等）：之后由 upsert_card / apply_detail 同步维护。
            if not self.conn.execute("SELECT 1 FROM drama_modules LIMIT 1").fetchone():
                self.conn.execute(
                    "INSERT OR IGNORE INTO drama_modules(drama_id, module) "
                    "SELECT d.id, jm.value FROM dramas d, json_each(d.modules_json) jm"
                )
            self._recompute_excluded_all(commit=False)
            self.conn.execute(
                "UPDATE dramas SET source='huangguo' WHERE source IS NULL OR source=''"
            )
            rows = self.conn.execute(
                "SELECT id,title FROM dramas WHERE title_key IS NULL OR title_key=''"
            ).fetchall()
            for row in rows:
                self.conn.execute(
                    "UPDATE dramas SET title_key=? WHERE id=?",
                    (title_key(row["title"]), row["id"]),
                )
            self.conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_dramas_source ON dramas(source)"
            )
            self.conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_dramas_title_key ON dramas(title_key)"
            )
            self.conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_dramas_duplicate ON dramas(is_duplicate)"
            )
            self.conn.execute(VISIBLE_VIEW)
            # 去重只作用于短剧分区：清掉欧美影视等其它分区历史遗留的重复标记，
            # 被隐藏的同名影片会重新出现在媒体库与演员订阅下载中。
            scope_sql, scope_params = dedup_scope_sql("d")
            self.conn.execute(
                "UPDATE dramas AS d SET duplicate_of=0,is_duplicate=0,manual_preferred=0,keep_separate=0 "
                f"WHERE (d.duplicate_of<>0 OR d.is_duplicate<>0 OR d.manual_preferred<>0 OR d.keep_separate<>0) "
                f"AND NOT {scope_sql}",
                scope_params,
            )
            self.conn.commit()
            self.resolve_all_duplicates()
        self._load_overview_snapshot()

    # ------------------------------------------------------------------ basic
    def execute(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        with self.lock:
            cur = self.conn.execute(sql, tuple(params))
            self._commit()
            return cur

    def _commit(self) -> None:
        """批量事务内不逐条提交，退出 transaction() 时一次性提交。"""
        if not self._txn_depth:
            self.conn.commit()

    @contextmanager
    def transaction(self):
        """把一批写操作包进一个事务：扫描入库每页几百条 UPDATE 不再逐条提交。"""
        with self.lock:
            self._txn_depth += 1
            try:
                yield
            except BaseException:
                try:
                    self.conn.rollback()
                except sqlite3.DatabaseError:
                    pass
                raise
            finally:
                self._txn_depth -= 1
                if not self._txn_depth:
                    self.conn.commit()

    def query(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        with self.lock:
            return list(self.conn.execute(sql, tuple(params)).fetchall())

    def query_one(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Row | None:
        with self.lock:
            return self.conn.execute(sql, tuple(params)).fetchone()

    # --------------------------------------------------------------- settings
    def backup(self, keep: int = BACKUP_KEEP) -> Path | None:
        """VACUUM INTO 生成一份可直接打开的压缩快照；保留最近 keep 份。

        数据库是单副本放在 data/ 里，损坏后要全量重扫；每天一份快照是最低成本的保险。
        内存库或路径不可用时静默跳过。
        """
        if self._overview_file is None:
            return None
        target_dir = self._overview_file.parent / "backup"
        target = target_dir / f"huangguo-{datetime.now().strftime('%Y%m%d')}.db"
        if target.is_file() and target.stat().st_size > 0:
            return target
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            tmp = target.with_suffix(".tmp")
            tmp.unlink(missing_ok=True)
            with self.lock:
                self.conn.execute("VACUUM INTO ?", (str(tmp),))
            tmp.replace(target)
            backups = sorted(target_dir.glob("huangguo-*.db"))
            for stale in backups[:-keep] if keep > 0 else backups:
                stale.unlink(missing_ok=True)
            logger.info("数据库快照已生成：%s（%.1f MB）", target, target.stat().st_size / 1024 / 1024)
            return target
        except (sqlite3.DatabaseError, OSError) as exc:
            logger.warning("生成数据库快照失败：%s", exc)
            return None

    def get_settings(self) -> dict[str, str]:
        rows = self.query("SELECT key,value FROM settings")
        return {r["key"]: r["value"] for r in rows}

    def set_setting(self, key: str, value: str) -> None:
        self.execute(
            "INSERT INTO settings(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )

    # ----------------------------------------------------------------- dramas
    def get_drama_by_site_id(self, site_id: str) -> sqlite3.Row | None:
        return self.query_one("SELECT * FROM dramas WHERE site_id=?", (site_id,))

    def get_drama(self, drama_id: int) -> sqlite3.Row | None:
        return self.query_one("SELECT * FROM dramas WHERE id=?", (drama_id,))

    def upsert_card(self, card: dict) -> tuple[int, bool, bool]:
        """写入列表卡片。返回 (drama_id, is_new, has_update)。"""
        site_id = str(card["site_id"])
        source = str(card.get("source") or "huangguo")
        key = title_key(card.get("title") or "")
        total = int(card.get("total_ep") or 0)
        ts = now_str()
        with self.lock:
            row = self.conn.execute(
                "SELECT id,total_ep,detail_scraped_at,module,modules_json,source,title_key "
                "FROM dramas WHERE site_id=?",
                (site_id,),
            ).fetchone()
            if row is None:
                cur = self.conn.execute(
                    """INSERT INTO dramas(site_id,module,modules_json,source,title_key,title,url,cover_url,score,total_ep,
                       duration,duration_text,views,tags_json,badges_json,creator_key,created_at,updated_at,last_scraped_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        site_id,
                        card["module"],
                        json_dumps([card["module"]]),
                        source,
                        key,
                        card["title"],
                        card["url"],
                        card.get("cover_url", ""),
                        card.get("score"),
                        total,
                        int(card.get("duration") or 0),
                        str(card.get("duration_text") or ""),
                        card.get("views", ""),
                        json_dumps(card.get("tags", [])),
                        json_dumps(card.get("badges", [])),
                        str(card.get("creator_key") or ""),
                        ts,
                        ts,
                        ts,
                    ),
                )
                self.conn.commit()
                drama_id = int(cur.lastrowid)
                # 模块镜像由 trg_dramas_modules_* 触发器维护，这里只管排除标记。
                self._sync_drama_excluded(drama_id, commit=True)
                self.resolve_title_group(key)
                return drama_id, True, False

            try:
                modules = set(json.loads(row["modules_json"] or "[]"))
            except Exception:
                modules = set()
            modules.add(card["module"])
            ordered = ordered_modules(modules)
            primary = ordered[0]
            old_total = int(row["total_ep"] or 0)
            new_total = max(old_total, total)
            has_update = 1 if old_total > 0 and total > old_total else 0
            old_key = str(row["title_key"] or "")
            card_creator = str(card.get("creator_key") or "").strip()
            self.conn.execute(
                """UPDATE dramas SET module=?,modules_json=?,source=?,title_key=?,title=?,url=?,cover_url=?,score=?,
                   total_ep=?,views=?,tags_json=?,badges_json=?,
                   duration=CASE WHEN (duration IS NULL OR duration=0) THEN ? ELSE duration END,
                   creator_key=CASE WHEN ?<>'' THEN ? ELSE creator_key END,
                   last_scraped_at=?,
                   prev_total_ep=CASE WHEN ?=1 THEN ? ELSE prev_total_ep END,
                   has_update=CASE WHEN ?=1 THEN 1 ELSE has_update END
                   WHERE id=?""",
                (
                    primary,
                    json_dumps(ordered),
                    source,
                    key,
                    card["title"],
                    card["url"],
                    card.get("cover_url", ""),
                    card.get("score"),
                    new_total,
                    card.get("views", ""),
                    json_dumps(card.get("tags", [])),
                    json_dumps(card.get("badges", [])),
                    int(card.get("duration") or 0),
                    card_creator,
                    card_creator,
                    ts,
                    1 if has_update else 0,
                    old_total,
                    1 if has_update else 0,
                    row["id"],
                ),
            )
            # 模块镜像由 trg_dramas_modules_* 触发器维护。
            self._sync_drama_excluded(int(row["id"]), commit=True)
            self.resolve_title_group(key)
            if old_key and old_key != key:
                self.resolve_title_group(old_key)
            return int(row["id"]), False, bool(has_update)

    def apply_detail(self, site_id: str, detail: dict) -> tuple[int, bool]:
        """写入详情页数据与分集。返回 (drama_id, has_update)。"""
        ts = now_str()
        with self.lock:
            row = self.conn.execute(
                "SELECT id,total_ep,detail_scraped_at,title_key,title,views,duration FROM dramas WHERE site_id=?",
                (site_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"drama {site_id} not found")
            old_total = int(row["total_ep"] or 0)
            old_key = str(row["title_key"] or "")
            new_total = max(old_total, int(detail.get("total_ep") or 0))
            incoming_title = str(detail.get("title") or row["title"] or "")
            key = title_key(incoming_title)
            has_update = old_total > 0 and int(detail.get("total_ep") or 0) > old_total
            creator_key = str(detail.get("creator_key") or "").strip()
            episodes = detail.get("episodes") or []
            detail_duration = int(detail.get("duration") or 0)
            if not detail_duration and episodes:
                detail_duration = int((episodes[0] or {}).get("duration") or 0)
            self.conn.execute(
                """UPDATE dramas SET title=?,title_key=?,description=?,cover_url=?,score=?,total_ep=?,
                   author=?,status_text=?,views=?,premiered=?,duration_text=?,category_text=?,
                   duration=CASE WHEN ?>0 THEN ? ELSE duration END,
                   tags_json=?,year=?,updated_at=?,detail_scraped_at=?,
                   creator_key=CASE WHEN ?<>'' THEN ? ELSE creator_key END,
                   prev_total_ep=CASE WHEN ?=1 THEN ? ELSE prev_total_ep END,
                   has_update=CASE WHEN ?=1 THEN 1 ELSE has_update END
                   WHERE id=?""",
                (
                    incoming_title,
                    key,
                    detail.get("description") or "",
                    detail.get("cover_url") or "",
                    detail.get("score"),
                    new_total,
                    detail.get("author") or "",
                    detail.get("status_text") or "",
                    detail.get("views") or row["views"] or "",
                    detail.get("premiered") or "",
                    detail.get("duration_text") or "",
                    detail.get("category_text") or "",
                    detail_duration,
                    detail_duration,
                    json_dumps(detail.get("tags") or []),
                    detail.get("year"),
                    ts,
                    ts,
                    creator_key,
                    creator_key,
                    1 if has_update else 0,
                    old_total,
                    1 if has_update else 0,
                    row["id"],
                ),
            )
            actors = detail.get("actors")
            if actors is not None:
                self.conn.execute(
                    "UPDATE dramas SET actors_json=? WHERE id=?",
                    (json_dumps(actors), row["id"]),
                )
            for ep in episodes:
                self.conn.execute(
                    """INSERT INTO episodes(drama_id,ep,site_video_id,title,synopsis,duration,cover_url)
                       VALUES(?,?,?,?,?,?,?)
                       ON CONFLICT(drama_id,ep) DO UPDATE SET
                         site_video_id=CASE WHEN excluded.site_video_id<>'' THEN excluded.site_video_id ELSE episodes.site_video_id END,
                         title=CASE WHEN excluded.title<>'' THEN excluded.title ELSE episodes.title END,
                         synopsis=CASE WHEN excluded.synopsis<>'' THEN excluded.synopsis ELSE episodes.synopsis END,
                         duration=CASE WHEN excluded.duration>0 THEN excluded.duration ELSE episodes.duration END,
                         cover_url=CASE WHEN excluded.cover_url<>'' THEN excluded.cover_url ELSE episodes.cover_url END""",
                    (
                        row["id"],
                        int(ep["ep"]),
                        ep.get("site_video_id") or "",
                        ep.get("title") or "",
                        ep.get("synopsis") or "",
                        int(ep.get("duration") or 0),
                        ep.get("cover_url") or "",
                    ),
                )
            self._sync_drama_excluded(int(row["id"]), commit=True)
            self.resolve_title_group(key)
            if old_key and old_key != key:
                self.resolve_title_group(old_key)
            return int(row["id"]), bool(has_update)

    def resolve_title_group(self, key: str) -> None:
        """同名跨站点去重（仅短剧分区）：集数最多者为主版本，其他来源标记为重复。

        欧美影视等非短剧分区不参与去重：同名影片各自展示，
        历史遗留的重复标记会在这一步被清除。
        """
        if not key:
            return
        rows = self.query(
            "SELECT id,module,modules_json,total_ep,manual_preferred,keep_separate,is_duplicate "
            "FROM dramas WHERE title_key=? ORDER BY keep_separate DESC, manual_preferred DESC, total_ep DESC, id ASC",
            (key,),
        )
        if not rows:
            return
        eligible = [row for row in rows if row_in_dedup_scope(row)]
        ineligible = [row for row in rows if not row_in_dedup_scope(row)]
        for row in ineligible:
            self.execute(
                "UPDATE dramas SET duplicate_of=0,is_duplicate=0,manual_preferred=0,keep_separate=0 "
                "WHERE id=? AND (duplicate_of<>0 OR is_duplicate<>0 OR manual_preferred<>0 OR keep_separate<>0)",
                (int(row["id"]),),
            )
        if not eligible:
            return
        kept = [row for row in eligible if int(row["keep_separate"] or 0)]
        non_kept = [row for row in eligible if not int(row["keep_separate"] or 0)]
        manual = next((row for row in eligible if int(row["manual_preferred"] or 0)), None)
        # 手动保留的版本可以同时显示；如果保留的是当前主版本，不要再把其他版本
        # 提升为可见；如果保留的是隐藏版本，则原主版本继续显示。
        if manual:
            preferred = manual
        elif any(int(row["is_duplicate"] or 0) == 0 for row in kept):
            preferred = next(row for row in kept if int(row["is_duplicate"] or 0) == 0)
        elif non_kept:
            preferred = non_kept[0]
        elif kept:
            preferred = kept[0]
        else:
            preferred = eligible[0]
        visible_ids = {int(row["id"]) for row in kept}
        visible_ids.add(int(preferred["id"]))
        for row in eligible:
            is_dup = 0 if int(row["id"]) in visible_ids else 1
            dup_of = 0 if is_dup == 0 else int(preferred["id"])
            self.execute(
                "UPDATE dramas SET duplicate_of=?,is_duplicate=? "
                "WHERE id=? AND (duplicate_of<>? OR is_duplicate<>?)",
                (dup_of, is_dup, row["id"], dup_of, is_dup),
            )

    def resolve_all_duplicates(self) -> None:
        scope_sql, scope_params = dedup_scope_sql("d")
        rows = self.query(
            f"SELECT title_key FROM dramas d WHERE d.title_key<>'' AND {scope_sql} "
            "GROUP BY title_key HAVING COUNT(*)>1",
            scope_params,
        )
        for row in rows:
            self.resolve_title_group(str(row["title_key"]))

    def list_duplicate_groups(self, scope: str = "") -> list[dict]:
        outer_sql, outer_params = dedup_scope_sql("d")
        inner_sql, inner_params = dedup_scope_sql("x")
        sql = f"""SELECT d.*,
                 (SELECT COUNT(*) FROM episodes e WHERE e.drama_id=d.id AND e.state='done') AS done_ep,
                 (SELECT COUNT(*) FROM episodes e WHERE e.drama_id=d.id) AS ep_rows,
                 (SELECT COUNT(*) FROM subscriptions s WHERE s.drama_id=d.id AND s.enabled=1) AS subscribed_flag,
                 (SELECT s.quality FROM subscriptions s WHERE s.drama_id=d.id LIMIT 1) AS sub_quality,
                 (SELECT s.auto_download FROM subscriptions s WHERE s.drama_id=d.id LIMIT 1) AS sub_auto
               FROM dramas d
               WHERE d.title_key<>'' AND {outer_sql} AND d.title_key IN (
                 SELECT x.title_key FROM dramas x
                 WHERE x.title_key<>'' AND {inner_sql}
                 GROUP BY x.title_key HAVING COUNT(*)>1
               )"""
        params: list[Any] = [*outer_params, *inner_params]
        if scope:
            modules = modules_in_group(scope)
            if not modules:
                return []
            placeholders = ",".join("?" for _ in modules)
            sql += (
                " AND d.id IN (SELECT drama_id FROM drama_modules WHERE module IN "
                f"({placeholders}))"
            )
            params.extend(modules)
        sql += " ORDER BY d.title_key, d.is_duplicate, d.manual_preferred DESC, d.total_ep DESC, d.id"
        rows = self.query(sql, params)
        groups: dict[str, dict] = {}
        for row in rows:
            item = self._drama_dict(row)
            item["manual_preferred"] = bool(row["manual_preferred"])
            key = str(row["title_key"])
            group = groups.setdefault(key, {"key": key, "title": item["title"], "items": []})
            group["items"].append(item)
        out = []
        for group in groups.values():
            visible = [i for i in group["items"] if not i["is_duplicate"]]
            hidden = [i for i in group["items"] if i["is_duplicate"]]
            preferred = visible[0] if visible else (group["items"][0] if group["items"] else None)
            if not preferred:
                continue
            group["preferred"] = preferred
            group["duplicates"] = hidden
            group["manual"] = bool(preferred.get("manual_preferred"))
            out.append(group)
        out.sort(key=lambda g: (not g["manual"], -len(g["items"]), g["title"]))
        return out

    def duplicate_groups_page(self, scope: str = "", page: int = 1, per_page: int = 30,
                              q: str = "") -> dict:
        """分页返回同名去重组，避免一次构造几千组、几 MB JSON。"""
        page = max(1, int(page or 1))
        per_page = max(1, min(100, int(per_page or 30)))
        outer_sql, outer_params = dedup_scope_sql("d")
        where = [f"d.title_key<>''", outer_sql]
        params: list[Any] = [*outer_params]
        if q.strip():
            needle = f"%{q.strip()}%"
            where.append("(d.title LIKE ? OR d.title_zh LIKE ? OR d.title_key LIKE ?)")
            params.extend([needle, needle, needle])
        if scope:
            modules = modules_in_group(scope)
            if not modules:
                return {"groups": [], "total": 0, "page": 1, "pages": 0, "per_page": per_page}
            placeholders = ",".join("?" for _ in modules)
            where.append(
                "d.id IN (SELECT drama_id FROM drama_modules WHERE module IN "
                f"({placeholders}))"
            )
            params.extend(modules)
        where_sql = " AND ".join(where)
        key_rows = self.query(
            f"""SELECT d.title_key AS title_key, COUNT(*) AS n,
                       MAX(d.manual_preferred) AS manual
                FROM dramas d WHERE {where_sql}
                GROUP BY d.title_key HAVING COUNT(*)>1
                ORDER BY manual DESC, n DESC, d.title_key""",
            params,
        )
        total = len(key_rows)
        pages = (total + per_page - 1) // per_page if total else 0
        page = min(page, max(1, pages))
        selected = key_rows[(page - 1) * per_page: page * per_page]
        keys = [str(r["title_key"]) for r in selected]
        if not keys:
            return {"groups": [], "total": total, "page": page, "pages": pages, "per_page": per_page}
        marks = ",".join("?" for _ in keys)
        rows = self.query(
            f"""SELECT d.*,
                 (SELECT COUNT(*) FROM episodes e WHERE e.drama_id=d.id AND e.state='done') AS done_ep,
                 (SELECT COUNT(*) FROM episodes e WHERE e.drama_id=d.id) AS ep_rows,
                 (SELECT COUNT(*) FROM subscriptions s WHERE s.drama_id=d.id AND s.enabled=1) AS subscribed_flag,
                 (SELECT s.quality FROM subscriptions s WHERE s.drama_id=d.id LIMIT 1) AS sub_quality,
                 (SELECT s.auto_download FROM subscriptions s WHERE s.drama_id=d.id LIMIT 1) AS sub_auto
               FROM dramas d
               WHERE d.title_key IN ({marks}) AND {where_sql}
               ORDER BY d.title_key, d.is_duplicate, d.manual_preferred DESC, d.total_ep DESC, d.id""",
            [*keys, *params],
        )
        groups: dict[str, dict] = {}
        for row in rows:
            item = self._drama_dict(row)
            # 去重页只渲染这些字段，裁掉演员/标签/简介可把响应从几 MB 降到几百 KB。
            item = {
                k: item.get(k) for k in (
                    "id", "title", "title_original", "title_zh", "source", "source_label",
                    "module", "module_label", "raw_site_id", "cover", "is_duplicate",
                    "keep_separate", "manual_preferred", "done_ep", "total_ep", "ep_rows",
                    "subscribed", "sub_quality", "sub_auto",
                )
            }
            key = str(row["title_key"])
            group = groups.setdefault(key, {"key": key, "title": item["title"], "items": []})
            group["items"].append(item)
        out = []
        for key in keys:
            group = groups.get(key)
            if not group or not group["items"]:
                continue
            visible = [i for i in group["items"] if not i["is_duplicate"]]
            group["preferred"] = visible[0] if visible else group["items"][0]
            group["duplicates"] = [i for i in group["items"] if i["is_duplicate"]]
            group["manual"] = bool(group["preferred"].get("manual_preferred"))
            out.append(group)
        return {"groups": out, "total": total, "page": page, "pages": pages, "per_page": per_page}

    def prefer_duplicate(self, drama_id: int, merge_metadata: bool = True) -> str:
        row = self.get_drama(drama_id)
        if not row:
            raise KeyError("剧集不存在")
        if not row_in_dedup_scope(row):
            raise ValueError("欧美影视不参与同名去重")
        key = str(row["title_key"] or "")
        if not key:
            raise ValueError("该剧没有可合并的同名分组")
        scope_sql, scope_params = dedup_scope_sql("d")
        group = [dict(r) for r in self.query(
            f"SELECT id,title FROM dramas d WHERE d.title_key=? AND {scope_sql}",
            (key, *scope_params),
        )]
        if len(group) < 2:
            raise ValueError("该剧没有其他同名版本")
        self.execute(
            "UPDATE dramas SET manual_preferred=CASE WHEN id=? THEN 1 ELSE 0 END "
            "WHERE title_key=?",
            (drama_id, key),
        )
        if merge_metadata:
            other_ids = [int(r["id"]) for r in group if int(r["id"]) != int(drama_id)]
            if other_ids:
                placeholders = ",".join("?" for _ in other_ids)
                self.execute(
                    f"""INSERT OR IGNORE INTO drama_tags(drama_id,tag_id)
                        SELECT ?, tag_id FROM drama_tags WHERE drama_id IN ({placeholders})""",
                    (drama_id, *other_ids),
                )
                self.execute(
                    f"UPDATE dramas SET favorite=1 WHERE id=? AND EXISTS "
                    f"(SELECT 1 FROM dramas WHERE id IN ({placeholders}) AND favorite=1)",
                    (drama_id, *other_ids),
                )
        self.resolve_title_group(key)
        return key

    def set_duplicate_keep(self, drama_id: int, keep: bool = True) -> str:
        row = self.get_drama(drama_id)
        if not row:
            raise KeyError("剧集不存在")
        if not row_in_dedup_scope(row):
            raise ValueError("欧美影视不参与同名去重")
        key = str(row["title_key"] or "")
        if not key:
            raise ValueError("该剧没有同名分组")
        self.execute(
            "UPDATE dramas SET keep_separate=? WHERE id=?",
            (1 if keep else 0, int(drama_id)),
        )
        self.resolve_title_group(key)
        return key

    def reset_duplicate_preference(self, drama_id: int) -> str:
        row = self.get_drama(drama_id)
        if not row:
            raise KeyError("剧集不存在")
        if not row_in_dedup_scope(row):
            raise ValueError("欧美影视不参与同名去重")
        key = str(row["title_key"] or "")
        if not key:
            raise ValueError("该剧没有同名分组")
        self.execute("UPDATE dramas SET manual_preferred=0 WHERE title_key=?", (key,))
        self.resolve_title_group(key)
        return key

    def mark_detail_error(self, site_id: str) -> None:
        self.execute("UPDATE dramas SET detail_scraped_at=? WHERE site_id=?", (now_str(), site_id))

    def set_drama_fields(self, drama_id: int, **fields: Any) -> None:
        if not fields:
            return
        allowed = {"favorite", "notes", "has_update", "prev_total_ep", "cover_path", "cover_url"}
        parts, params = [], []
        for key, value in fields.items():
            if key not in allowed:
                continue
            parts.append(f"{key}=?")
            params.append(value)
        if not parts:
            return
        params.append(drama_id)
        self.execute(f"UPDATE dramas SET {', '.join(parts)} WHERE id=?", params)

    def clear_update(self, drama_id: int) -> None:
        self.execute("UPDATE dramas SET has_update=0, prev_total_ep=total_ep WHERE id=?", (drama_id,))

    # ------------------------------------------------------------- translation
    def set_title_zh(self, drama_id: int, value: str) -> None:
        self.execute(
            "UPDATE dramas SET title_zh=?,updated_at=? WHERE id=?", (value, now_str(), drama_id)
        )

    def set_actors(self, drama_id: int, actors: list[dict]) -> None:
        self.execute("UPDATE dramas SET actors_json=? WHERE id=?", (json_dumps(actors), drama_id))

    def get_translation(self, source_text: str, target: str) -> str:
        row = self.query_one(
            "SELECT translated FROM translations WHERE source_hash=?",
            (translation_hash(source_text, target),),
        )
        return str(row["translated"]) if row else ""

    def save_translation(self, source_text: str, target: str, translated: str) -> None:
        self.execute(
            "INSERT INTO translations(source_hash,source_text,target,translated,created_at) "
            "VALUES(?,?,?,?,?) ON CONFLICT(source_hash) DO UPDATE SET "
            "translated=excluded.translated,created_at=excluded.created_at",
            (translation_hash(source_text, target), source_text, target, translated, now_str()),
        )

    def dramas_needing_translation(self, ids: list[int] | None = None,
                                   group: str = "",
                                   creator_keys: list[str] | None = None) -> list[dict]:
        """还没译名的影片。可按分区、也可按演员订阅（creator_key）限定范围。"""
        table = self._scope_table(group)
        sql = (f"SELECT d.id,d.title,d.module,d.creator_key FROM {table} d "
               "WHERE COALESCE(d.title_zh,'')=''")
        params: list[Any] = []
        if ids:
            sql += f" AND d.id IN ({','.join('?' for _ in ids)})"
            params.extend(ids)
        keys = [str(k) for k in (creator_keys or []) if k]
        if keys:
            sql += f" AND d.creator_key IN ({','.join('?' for _ in keys)})"
            params.extend(keys)
        sql += " ORDER BY d.id"
        return [dict(row) for row in self.query(sql, params)]

    def need_detail(self, site_id: str) -> bool:
        row = self.get_drama_by_site_id(site_id)
        if not row:
            return True
        return not row["detail_scraped_at"] or not row["description"]

    # --------------------------------------------------------------- episodes
    def get_episodes(self, drama_id: int) -> list[sqlite3.Row]:
        return self.query("SELECT * FROM episodes WHERE drama_id=? ORDER BY ep", (drama_id,))

    def get_episode(self, drama_id: int, ep: int) -> sqlite3.Row | None:
        return self.query_one("SELECT * FROM episodes WHERE drama_id=? AND ep=?", (drama_id, ep))

    def set_episode_state(self, drama_id: int, ep: int, state: str,
                          file_path: str = "", file_size: int = 0) -> None:
        if state == "done":
            self.execute(
                "UPDATE episodes SET state=?,file_path=?,file_size=?,downloaded_at=? WHERE drama_id=? AND ep=?",
                (state, file_path, file_size, now_str(), drama_id, ep),
            )
        else:
            self.execute(
                "UPDATE episodes SET state=? WHERE drama_id=? AND ep=?",
                (state, drama_id, ep),
            )

    def set_episode_cover(self, drama_id: int, ep: int, cover_path: str, cover_url: str = "") -> None:
        self.execute(
            "UPDATE episodes SET cover_path=?,cover_url=? WHERE drama_id=? AND ep=?",
            (cover_path, cover_url, drama_id, ep),
        )

    def refresh_drama_progress(self, drama_id: int) -> dict:
        row = self.query_one(
            """SELECT d.total_ep,
                      (SELECT COUNT(*) FROM episodes e WHERE e.drama_id=d.id AND e.state='done') AS done_ep
               FROM dramas d WHERE d.id=?""",
            (drama_id,),
        )
        total = int(row["total_ep"] or 0) if row else 0
        done = int(row["done_ep"] or 0) if row else 0
        if total > 0 and done >= total:
            self.clear_update(drama_id)
        return {"total_ep": total, "done_ep": done}

    # ------------------------------------------------------------------- tags
    def excluded_tag_names(self) -> list[str]:
        return [str(r["name"]) for r in self.query("SELECT name FROM excluded_tags ORDER BY name")]

    def list_excluded_tags(self) -> list[dict]:
        return [dict(r) for r in self.query(
            "SELECT name,created_at FROM excluded_tags ORDER BY created_at DESC"
        )]

    def add_excluded_tag(self, name: str) -> None:
        name = normalize_tag(name)
        if not name:
            raise ValueError("标签名不能为空")
        self.execute(
            "INSERT OR IGNORE INTO excluded_tags(name,created_at) VALUES(?,?)",
            (name, now_str()),
        )
        self._recompute_excluded_all()
        self.invalidate_stats()

    def remove_excluded_tag(self, name: str) -> None:
        self.execute("DELETE FROM excluded_tags WHERE name=?", (normalize_tag(name),))
        self._recompute_excluded_all()
        self.invalidate_stats()

    def invalidate_stats(self) -> None:
        with self._stats_lock:
            self._stats_cache = {}

    # ------------------------------------------------- 关系化镜像（模块 / 排除标记）
    # 排除标签与分区过滤以前靠每行 json_each 计算，6 万行时每次列表、每次轮询都要全表扫。
    # 现在把结果物化到 dramas.excluded 和 drama_modules，写入时同步维护，读取走索引。
    _EXCLUDED_SQL = """EXISTS (
            SELECT 1 FROM json_each(
              CASE WHEN d.tags_json IS NULL OR d.tags_json='' THEN '[]' ELSE d.tags_json END
            ) je JOIN excluded_tags et ON et.name=je.value
          ) OR EXISTS (
            SELECT 1 FROM drama_tags dt JOIN tags t ON t.id=dt.tag_id
            JOIN excluded_tags et ON et.name=t.name WHERE dt.drama_id=d.id
          )"""

    def _recompute_excluded_all(self, commit: bool = True) -> None:
        """全量重算 dramas.excluded。排除标签增删、自建标签删除时调用（低频操作）。"""
        with self.lock:
            self.conn.execute(
                f"UPDATE dramas AS d SET excluded=CASE WHEN {self._EXCLUDED_SQL} THEN 1 ELSE 0 END"
            )
            if commit:
                self.conn.commit()

    def _sync_drama_excluded(self, drama_id: int, commit: bool = False) -> None:
        """单条剧集的排除标记重算；须在持有 self.lock 时调用。"""
        row = self.conn.execute(
            f"SELECT CASE WHEN {self._EXCLUDED_SQL} THEN 1 ELSE 0 END AS hit FROM dramas d WHERE d.id=?",
            (drama_id,),
        ).fetchone()
        self.conn.execute(
            "UPDATE dramas SET excluded=? WHERE id=? AND excluded<>?",
            (int(row["hit"]) if row else 0, drama_id, int(row["hit"]) if row else 0),
        )
        if commit:
            self._commit()

    def _excluded_clause(self, alias: str = "d") -> tuple[str, list[str]]:
        return f"{alias}.excluded=0", []

    def is_tag_excluded(self, drama_id: int) -> bool:
        row = self.query_one("SELECT excluded FROM dramas WHERE id=?", (drama_id,))
        return bool(row and int(row["excluded"] or 0))

    def ensure_tag(self, name: str, color: str = "#e5484d", kind: str = "custom",
                   group: str = "") -> int:
        row = self.query_one("SELECT id FROM tags WHERE name=?", (name,))
        if row:
            tag_id = int(row["id"])
        else:
            cur = self.execute(
                "INSERT INTO tags(name,color,kind,created_at) VALUES(?,?,?,?)",
                (name, color, kind, now_str()),
            )
            tag_id = int(cur.lastrowid)
        if group:
            self.execute(
                "INSERT OR IGNORE INTO group_tags(group_key,tag_id,created_at) VALUES(?,?,?)",
                (group, tag_id, now_str()),
            )
        return tag_id

    def list_tags(self, group: str = "") -> list[dict]:
        table = self._scope_table(group)
        rows = self.query(
            f"""SELECT t.*, (SELECT COUNT(*) FROM drama_tags dt
                     JOIN {table} d ON d.id=dt.drama_id
                     WHERE dt.tag_id=t.id) AS count
               FROM tags t ORDER BY t.kind='system' DESC, t.id"""
        )
        excluded = set(self.excluded_tag_names())
        items = [{**dict(r), "excluded": str(r["name"]) in excluded} for r in rows]
        if group:
            # 分区隔离：只显示本分区创建或本分区有剧集使用的标签。
            owned = {
                int(r["tag_id"])
                for r in self.query(
                    "SELECT tag_id FROM group_tags WHERE group_key=?", (group,)
                )
            }
            items = [
                item for item in items
                if int(item["id"]) in owned or int(item.get("count") or 0) > 0
            ]
        return items

    def tags_for_drama(self, drama_id: int) -> list[dict]:
        rows = self.query(
            """SELECT t.* FROM tags t JOIN drama_tags dt ON dt.tag_id=t.id
               WHERE dt.drama_id=? ORDER BY t.id""",
            (drama_id,),
        )
        return [dict(r) for r in rows]

    def tags_for_dramas(self, ids: list[int]) -> dict[int, list[dict]]:
        if not ids:
            return {}
        placeholders = ",".join("?" for _ in ids)
        rows = self.query(
            f"""SELECT dt.drama_id, t.id, t.name, t.color, t.kind
                FROM drama_tags dt JOIN tags t ON t.id=dt.tag_id
                WHERE dt.drama_id IN ({placeholders}) ORDER BY t.id""",
            ids,
        )
        out: dict[int, list[dict]] = {i: [] for i in ids}
        for r in rows:
            out[int(r["drama_id"])].append(
                {"id": r["id"], "name": r["name"], "color": r["color"], "kind": r["kind"]}
            )
        return out

    def add_tag_to_drama(self, drama_id: int, tag_id: int) -> None:
        self.execute(
            "INSERT OR IGNORE INTO drama_tags(drama_id,tag_id) VALUES(?,?)", (drama_id, tag_id)
        )
        self._refresh_excluded_for(drama_id)

    def remove_tag_from_drama(self, drama_id: int, tag_id: int) -> None:
        self.execute("DELETE FROM drama_tags WHERE drama_id=? AND tag_id=?", (drama_id, tag_id))
        self._refresh_excluded_for(drama_id)

    def delete_tag(self, tag_id: int) -> None:
        # 自建标签被删除后，原本因它被排除的剧集要重新可见。
        self.execute("DELETE FROM tags WHERE id=?", (tag_id,))
        self._recompute_excluded_all()

    def _refresh_excluded_for(self, drama_id: int) -> None:
        """自建标签变化后重算单条排除标记（持锁执行，单条 UPDATE）。"""
        with self.lock:
            self._sync_drama_excluded(drama_id, commit=True)

    def set_drama_tags(self, drama_id: int, add: list[str], remove: list[str],
                       group: str = "") -> None:
        for name in add:
            name = name.strip()
            if not name:
                continue
            tag_id = self.ensure_tag(name, group=group)
            self.add_tag_to_drama(drama_id, tag_id)
        for name in remove:
            row = self.query_one("SELECT id FROM tags WHERE name=?", (name.strip(),))
            if row:
                self.remove_tag_from_drama(drama_id, int(row["id"]))

    # ----------------------------------------------------------- subscriptions
    def get_subscription(self, drama_id: int) -> sqlite3.Row | None:
        return self.query_one("SELECT * FROM subscriptions WHERE drama_id=?", (drama_id,))

    def set_subscription(self, drama_id: int, enabled: bool = True, quality: str = "hevc",
                         auto_download: bool = True) -> None:
        ts = now_str()
        self.execute(
            """INSERT INTO subscriptions(drama_id,enabled,quality,auto_download,created_at,updated_at)
               VALUES(?,?,?,?,?,?)
               ON CONFLICT(drama_id) DO UPDATE SET
                 enabled=excluded.enabled,
                 quality=excluded.quality,
                 auto_download=excluded.auto_download,
                 updated_at=excluded.updated_at""",
            (drama_id, 1 if enabled else 0, quality, 1 if auto_download else 0, ts, ts),
        )

    def delete_subscription(self, drama_id: int) -> None:
        self.execute("DELETE FROM subscriptions WHERE drama_id=?", (drama_id,))

    def mark_subscription_auto(self, drama_id: int, count: int) -> None:
        self.execute(
            "UPDATE subscriptions SET last_auto_at=?,last_auto_count=? WHERE drama_id=?",
            (now_str(), int(count), drama_id),
        )

    def list_subscriptions(self, group: str = "", page: int = 1, per_page: int = 50,
                           q: str = "") -> list[dict]:
        table = self._scope_table(group)
        where: list[str] = []
        params: list[Any] = []
        if q.strip():
            needle = f"%{q.strip()}%"
            where.append("(d.title LIKE ? OR d.title_zh LIKE ? OR d.site_id LIKE ? OR d.creator_key LIKE ?)")
            params.extend([needle] * 4)
        where_sql = (" WHERE " + " AND ".join(where)) if where else ""
        page = max(1, int(page or 1))
        per_page = max(1, min(100, int(per_page or 50)))
        rows = self.query(
            f"""SELECT d.*,
                 s.quality AS sub_quality,
                 s.auto_download AS sub_auto,
                 s.enabled AS sub_enabled,
                 s.created_at AS sub_created_at,
                 s.updated_at AS sub_updated_at,
                 s.last_auto_at,
                 s.last_auto_count,
                 1 AS subscribed_flag,
                 (SELECT COUNT(*) FROM episodes e WHERE e.drama_id=d.id AND e.state='done') AS done_ep,
                 (SELECT COUNT(*) FROM episodes e WHERE e.drama_id=d.id) AS ep_rows,
                 (SELECT COUNT(*) FROM tasks t WHERE t.drama_id=d.id AND t.state IN ('queued','downloading')) AS active_tasks
               FROM subscriptions s JOIN {table} d ON d.id=s.drama_id
               {where_sql}
               ORDER BY d.has_update DESC, s.created_at DESC
               LIMIT ? OFFSET ?""",
            [*params, per_page, (page - 1) * per_page],
        )
        items = [self._drama_dict(r) for r in rows]
        tag_map = self.tags_for_dramas([int(r["id"]) for r in rows])
        for item in items:
            item["tags"] = tag_map.get(item["id"], [])
        return items

    def count_subscriptions(self, group: str = "", q: str = "") -> int:
        table = self._scope_table(group)
        where: list[str] = []
        params: list[Any] = []
        if q.strip():
            needle = f"%{q.strip()}%"
            where.append("(d.title LIKE ? OR d.title_zh LIKE ? OR d.site_id LIKE ? OR d.creator_key LIKE ?)")
            params.extend([needle] * 4)
        where_sql = (" WHERE " + " AND ".join(where)) if where else ""
        row = self.query_one(
            f"SELECT COUNT(*) n FROM subscriptions s JOIN {table} d ON d.id=s.drama_id {where_sql}",
            params,
        )
        return int((row and row["n"]) or 0)

    def subscription_stats(self, group: str = "", q: str = "") -> dict:
        table = self._scope_table(group)
        where: list[str] = []
        params: list[Any] = []
        if q.strip():
            needle = f"%{q.strip()}%"
            where.append("(d.title LIKE ? OR d.title_zh LIKE ? OR d.site_id LIKE ? OR d.creator_key LIKE ?)")
            params.extend([needle] * 4)
        row = self.query_one(
            f"""SELECT COUNT(*) AS total,
                       COALESCE(SUM(CASE WHEN d.has_update=1 THEN 1 ELSE 0 END),0) AS updates,
                       COALESCE(SUM(CASE WHEN s.auto_download=1 THEN 1 ELSE 0 END),0) AS auto
                FROM subscriptions s JOIN {table} d ON d.id=s.drama_id
                {('WHERE ' + ' AND '.join(where)) if where else ''}""",
            params,
        )
        return {
            "total": int((row and row["total"]) or 0),
            "updates": int((row and row["updates"]) or 0),
            "auto": int((row and row["auto"]) or 0),
        }

    # ------------------------------------------------------------- creator subs
    def actor_options(self, group: str = "") -> list[dict]:
        """「按演员筛选」下拉数据：博主订阅在前，再补详情页抓到的演员名。"""
        items: list[dict] = []
        seen: set[str] = set()
        # 一次聚合出所有订阅的数量，避免对 2800+ 个订阅逐个 COUNT。
        counts = {
            (str(row["source"] or ""), str(row["creator_key"] or "")): int(row["n"] or 0)
            for row in self.query(
                "SELECT source, creator_key, COUNT(*) AS n FROM dramas "
                "WHERE is_duplicate=0 GROUP BY source, creator_key"
            )
        }
        for sub in self.query(
            "SELECT source,creator_key,name FROM creator_subs ORDER BY id"
        ):
            key = str(sub["creator_key"] or "").strip()
            if not key:
                continue
            label = str(sub["name"] or key).strip() or key
            if label.lower() in seen:
                continue
            seen.add(label.lower())
            items.append({
                "value": f"creator:{key}", "label": label, "kind": "creator",
                "count": counts.get((str(sub["source"] or "ph"), key), 0),
            })

        sql = (
            "SELECT json_extract(je.value,'$.name') AS name, COUNT(DISTINCT d.id) AS n "
            "FROM dramas d, json_each(d.actors_json) je "
            "WHERE d.is_duplicate=0 "
            "AND json_extract(je.value,'$.name') IS NOT NULL "
            "AND trim(json_extract(je.value,'$.name'))<>''"
        )
        params: list[Any] = []
        group_modules = modules_in_group(group) if group else []
        if group_modules:
            placeholders = ",".join("?" for _ in group_modules)
            sql += (
                " AND d.id IN (SELECT drama_id FROM drama_modules WHERE module IN "
                f"({placeholders}))"
            )
            params.extend(group_modules)
        sql += " GROUP BY name ORDER BY n DESC, name COLLATE NOCASE ASC LIMIT 300"
        for row in self.query(sql, params):
            name = str(row["name"] or "").strip()
            if not name or name.lower() in seen:
                continue
            seen.add(name.lower())
            items.append({
                "value": f"actor:{name}", "label": name, "kind": "actor",
                "count": int(row["n"] or 0),
            })
        return items

    def list_creator_subs(self, source: str = "ph", enabled_only: bool = False) -> list[dict]:
        sql = "SELECT * FROM creator_subs"
        params: list[Any] = []
        if source:
            sql += " WHERE source=?"
            params.append(source)
            if enabled_only:
                sql += " AND enabled=1"
        elif enabled_only:
            sql += " WHERE enabled=1"
        sql += " ORDER BY id"
        return [dict(row) for row in self.query(sql, params)]

    def get_creator_sub(self, creator_id: int) -> dict | None:
        row = self.query_one("SELECT * FROM creator_subs WHERE id=?", (int(creator_id),))
        return dict(row) if row else None

    def get_creator_sub_by_key(self, source: str, creator_key: str) -> dict | None:
        if not creator_key:
            return None
        row = self.query_one(
            "SELECT * FROM creator_subs WHERE source=? AND creator_key=?",
            (str(source), str(creator_key)),
        )
        return dict(row) if row else None

    def insert_creator_sub(self, source: str, creator_key: str, name: str, page_url: str,
                           avatar_url: str = "", avatar_path: str = "",
                           auto_download: bool = True, quality: str = "",
                           max_pages: int = 0, enabled: bool = True) -> int:
        ts = now_str()
        cur = self.execute(
            """INSERT INTO creator_subs(source,creator_key,name,page_url,avatar_url,avatar_path,
               enabled,auto_download,quality,max_pages,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(source,creator_key) DO UPDATE SET
                 name=excluded.name,page_url=excluded.page_url,
                 avatar_url=excluded.avatar_url,updated_at=excluded.updated_at""",
            (
                str(source), str(creator_key), str(name or ""), str(page_url),
                str(avatar_url or ""), str(avatar_path or ""),
                1 if enabled else 0, 1 if auto_download else 0,
                str(quality or ""), int(max_pages or 0), ts, ts,
            ),
        )
        return int(cur.lastrowid)

    def update_creator_sub(self, creator_id: int, **fields: Any) -> None:
        allowed = {
            "name", "page_url", "avatar_url", "avatar_path", "creator_key",
            "enabled", "auto_download", "quality", "max_pages",
        }
        parts, params = [], []
        for key, value in fields.items():
            if key not in allowed:
                continue
            if isinstance(value, bool):
                value = 1 if value else 0
            parts.append(f"{key}=?")
            params.append(value)
        if not parts:
            return
        parts.append("updated_at=?")
        params.append(now_str())
        params.append(int(creator_id))
        self.execute(
            f"UPDATE creator_subs SET {', '.join(parts)} WHERE id=?", params
        )

    def delete_creator_sub(self, creator_id: int) -> None:
        self.execute("DELETE FROM creator_subs WHERE id=?", (int(creator_id),))

    def mark_creator_scanned(self, creator_id: int, new_count: int, video_count: int) -> None:
        self.execute(
            "UPDATE creator_subs SET last_scan_at=?,last_new_count=?,video_count=?,updated_at=? WHERE id=?",
            (now_str(), int(new_count), int(video_count), now_str(), int(creator_id)),
        )

    def mark_creator_auto(self, creator_id: int, count: int) -> None:
        self.execute(
            "UPDATE creator_subs SET last_auto_at=?,last_auto_count=?,updated_at=? WHERE id=?",
            (now_str(), int(count), now_str(), int(creator_id)),
        )

    def creator_video_stats(self, source: str, creator_key: str) -> dict:
        """统计某个博主的影片数与已下载数（creator_key 为 '' 时全部为 0）。"""
        if not creator_key:
            return {"videos": 0, "done": 0, "downloading": 0}
        rows = self.query(
            """SELECT
                 COUNT(*) AS videos,
                 SUM(CASE WHEN (SELECT COUNT(*) FROM episodes e
                          WHERE e.drama_id=d.id AND e.state='done')>0 THEN 1 ELSE 0 END) AS done,
                 SUM(CASE WHEN (SELECT COUNT(*) FROM tasks t
                          WHERE t.drama_id=d.id AND t.state IN ('queued','downloading'))>0 THEN 1 ELSE 0 END) AS downloading
               FROM dramas d WHERE d.source=? AND d.creator_key=?""",
            (str(source), str(creator_key)),
        )
        row = rows[0] if rows else None
        return {
            "videos": int((row and row["videos"]) or 0),
            "done": int((row and row["done"]) or 0),
            "downloading": int((row and row["downloading"]) or 0),
        }

    def creator_video_stats_map(self, source: str) -> dict[str, dict]:
        """一次聚合所有博主的影片/已下载/下载中数量，避免逐博主 N+1。"""
        rows = self.query(
            """SELECT d.creator_key AS creator_key,
                      COUNT(*) AS videos,
                      SUM(CASE WHEN COALESCE(e.done_ep,0)>0 THEN 1 ELSE 0 END) AS done,
                      SUM(CASE WHEN COALESCE(t.active_tasks,0)>0 THEN 1 ELSE 0 END) AS downloading
               FROM dramas d
               LEFT JOIN (
                 SELECT drama_id, COUNT(*) AS done_ep FROM episodes
                 WHERE state='done' GROUP BY drama_id
               ) e ON e.drama_id=d.id
               LEFT JOIN (
                 SELECT drama_id, COUNT(*) AS active_tasks FROM tasks
                 WHERE state IN ('queued','downloading') GROUP BY drama_id
               ) t ON t.drama_id=d.id
               WHERE d.source=? AND COALESCE(d.creator_key,'')<>''
               GROUP BY d.creator_key""",
            (str(source),),
        )
        return {
            str(row["creator_key"]): {
                "videos": int(row["videos"] or 0),
                "done": int(row["done"] or 0),
                "downloading": int(row["downloading"] or 0),
            }
            for row in rows
        }

    # --------------------------------------------------------------- schedules
    def list_schedules(self, group: str = "") -> list[dict]:
        rows = self.query("SELECT * FROM schedules ORDER BY id")
        out = []
        for row in rows:
            item = dict(row)
            try:
                item["modules"] = json.loads(item.pop("modules_json", "[]") or "[]")
            except Exception:
                item["modules"] = []
            try:
                item["photo_exclude"] = json.loads(item.pop("photo_exclude_json", "[]") or "[]")
            except Exception:
                item["photo_exclude"] = []
            try:
                item["weekdays"] = [int(x) for x in str(item.get("weekdays") or "").split(",") if x != ""]
            except Exception:
                item["weekdays"] = []
            out.append(item)
        if group:
            allowed = set(modules_in_group(group))
            out = [item for item in out if allowed & set(item.get("modules") or [])]
        return out

    def get_schedule(self, schedule_id: int) -> dict | None:
        for item in self.list_schedules():
            if int(item["id"]) == int(schedule_id):
                return item
        return None

    def create_schedule(self, name: str, time_text: str, weekdays: list[int], modules: list[str],
                        details: bool, enabled: bool, next_run_at: str,
                        photo_exclude: list[str] | None = None) -> int:
        ts = now_str()
        cur = self.execute(
            """INSERT INTO schedules(name,enabled,time,weekdays,modules_json,photo_exclude_json,details,
               created_at,updated_at,next_run_at,last_status)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (
                name, 1 if enabled else 0, time_text,
                ",".join(str(int(d)) for d in weekdays),
                json_dumps(modules), json_dumps(photo_exclude or []), 1 if details else 0,
                ts, ts, next_run_at, "等待执行",
            ),
        )
        return int(cur.lastrowid)

    def update_schedule(self, schedule_id: int, **fields: Any) -> None:
        allowed = {
            "name", "enabled", "time", "weekdays", "details", "next_run_at",
            "last_run_at", "last_status", "last_message",
        }
        parts, params = [], []
        for key, value in fields.items():
            if key == "modules":
                parts.append("modules_json=?")
                params.append(json_dumps(value))
            elif key == "photo_exclude":
                parts.append("photo_exclude_json=?")
                params.append(json_dumps(value))
            elif key == "weekdays":
                parts.append("weekdays=?")
                params.append(",".join(str(int(d)) for d in value))
            elif key in allowed:
                parts.append(f"{key}=?")
                params.append(1 if key == "enabled" and value else (0 if key == "enabled" else value))
        if not parts:
            return
        parts.append("updated_at=?")
        params.append(now_str())
        params.append(schedule_id)
        self.execute(f"UPDATE schedules SET {', '.join(parts)} WHERE id=?", params)

    def delete_schedule(self, schedule_id: int) -> None:
        self.execute("DELETE FROM schedules WHERE id=?", (schedule_id,))

    # -------------------------------------------------------------------- tasks
    def upsert_task(self, drama_id: int, ep: int, quality: str, force: bool = False) -> int | None:
        ts = now_str()
        with self.lock:
            row = self.conn.execute(
                "SELECT id,state FROM tasks WHERE drama_id=? AND ep=?", (drama_id, ep)
            ).fetchone()
            if row is None:
                cur = self.conn.execute(
                    """INSERT INTO tasks(drama_id,ep,quality,state,created_at,updated_at)
                       VALUES(?,?,?,'queued',?,?)""",
                    (drama_id, ep, quality, ts, ts),
                )
                self.conn.commit()
                return int(cur.lastrowid)
            if row["state"] in ("queued", "downloading"):
                return None
            if row["state"] == "done" and not force:
                return None
            self.conn.execute(
                """UPDATE tasks SET quality=?,state='queued',priority=0,progress=0,speed=0,size=0,error='',
                   updated_at=?,started_at=NULL,finished_at=NULL WHERE id=?""",
                (quality, ts, row["id"]),
            )
            self.conn.commit()
            return int(row["id"])

    def get_task(self, task_id: int) -> sqlite3.Row | None:
        return self.query_one("SELECT * FROM tasks WHERE id=?", (task_id,))

    def update_task(self, task_id: int, **fields: Any) -> None:
        allowed = {"state", "progress", "speed", "size", "error", "started_at", "finished_at", "quality"}
        parts, params = [], []
        for key, value in fields.items():
            if key in allowed:
                parts.append(f"{key}=?")
                params.append(value)
        if not parts:
            return
        parts.append("updated_at=?")
        params.append(now_str())
        params.append(task_id)
        self.execute(f"UPDATE tasks SET {', '.join(parts)} WHERE id=?", params)

    def set_task_priority(self, task_id: int, priority: int = 100) -> None:
        self.execute(
            "UPDATE tasks SET priority=?, updated_at=? WHERE id=?",
            (int(priority), now_str(), int(task_id)),
        )

    # 队列排序口径统一放这里：失败最先看到，正在下载的在上，排队的按入队先后（FIFO），
    # 其余（完成/取消）按时间倒序，避免「几百条排队把失败顶到看不见」。
    TASK_ORDER_AUTO = (
        "CASE t.state WHEN 'failed' THEN 0 WHEN 'downloading' THEN 1 WHEN 'paused' THEN 2 "
        "WHEN 'queued' THEN 3 WHEN 'done' THEN 4 ELSE 5 END, "
        "t.priority DESC, "
        "CASE WHEN t.state IN ('queued','downloading','paused') THEN t.id ELSE -t.id END ASC"
    )
    TASK_ORDERS = {"auto": TASK_ORDER_AUTO, "new": "t.id DESC",
                   "title": "d.title COLLATE NOCASE ASC, t.ep ASC"}

    def _task_filter(self, states: list[str] | None, group: str, q: str):
        table = self._scope_table(group)
        where: list[str] = []
        params: list[Any] = []
        if states:
            where.append(f"t.state IN ({','.join('?' for _ in states)})")
            params.extend(states)
        q = (q or "").strip()
        if q:
            where.append("(d.title LIKE ? OR d.site_id LIKE ?)")
            like = f"%{q}%"
            params.extend([like, like])
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        return table, clause, params

    def list_tasks(self, states: list[str] | None = None, limit: int = 300,
                   group: str = "", offset: int = 0, q: str = "",
                   sort: str = "auto") -> list[dict]:
        table, clause, params = self._task_filter(states, group, q)
        order = self.TASK_ORDERS.get(str(sort or "auto"), self.TASK_ORDER_AUTO)
        sql = f"""SELECT t.*, d.title AS drama_title, d.site_id, d.module
                 FROM tasks t JOIN dramas d ON d.id=t.drama_id
                 JOIN {table} s ON s.id=d.id
                 {clause} ORDER BY {order} LIMIT ? OFFSET ?"""
        params = params + [max(1, int(limit)), max(0, int(offset))]
        return [dict(r) for r in self.query(sql, params)]

    def count_tasks(self, states: list[str] | None = None, group: str = "",
                    q: str = "") -> int:
        table, clause, params = self._task_filter(states, group, q)
        row = self.query_one(
            f"""SELECT COUNT(*) AS n FROM tasks t JOIN dramas d ON d.id=t.drama_id
                JOIN {table} s ON s.id=d.id {clause}""",
            params,
        )
        return int(row["n"] or 0) if row else 0

    def task_state_counts(self, group: str = "") -> dict[str, int]:
        table = self._scope_table(group)
        rows = self.query(
            f"""SELECT t.state AS state, COUNT(*) AS n FROM tasks t
                JOIN dramas d ON d.id=t.drama_id JOIN {table} s ON s.id=d.id
                GROUP BY t.state"""
        )
        counts = {str(r["state"] or ""): int(r["n"] or 0) for r in rows}
        counts["all"] = sum(counts.values())
        return counts

    def failure_summary(self, group: str = "", top: int = 3) -> dict:
        """失败任务按错误末行聚合，避免同一站点错误铺满整个列表。"""
        table, clause, params = self._task_filter(["failed"], group, "")
        rows = self.query(
            f"""SELECT t.error AS error FROM tasks t
                JOIN dramas d ON d.id=t.drama_id JOIN {table} s ON s.id=d.id
                {clause}""",
            params,
        )
        counts: dict[str, int] = {}
        for row in rows:
            lines = [part.strip() for part in str(row["error"] or "").splitlines() if part.strip()]
            text = (lines[-1] if lines else "未知错误")[:200]
            counts[text] = counts.get(text, 0) + 1
        errors = [
            {"text": text, "count": n}
            for text, n in sorted(counts.items(), key=lambda item: (-item[1], item[0]))[:max(1, int(top))]
        ]
        return {"total": len(rows), "errors": errors}

    def active_tasks(self, group: str = "", drama_id: int = 0) -> list[dict]:
        """当前活跃任务。详情页只传 drama_id，避免每次拉全库 500 条。"""
        table = self._scope_table(group)
        where = "t.state IN ('queued','downloading')"
        params: list[Any] = []
        if drama_id:
            where += " AND t.drama_id=?"
            params.append(int(drama_id))
        rows = self.query(
            f"""SELECT t.*, d.title AS drama_title, d.site_id, d.module
                FROM tasks t JOIN dramas d ON d.id=t.drama_id
                JOIN {table} s ON s.id=d.id
                WHERE {where}
                ORDER BY CASE t.state WHEN 'downloading' THEN 0 ELSE 1 END,
                         t.updated_at DESC LIMIT 500""",
            params,
        )
        return [dict(r) for r in rows]

    def clear_finished_tasks(self) -> None:
        self.execute("DELETE FROM tasks WHERE state IN ('done','canceled')")

    def clear_tasks(self, states: list[str], group: str = "",
                    ids: list[int] | None = None) -> None:
        allowed = {"done", "canceled", "failed"}
        states = [s for s in states if s in allowed]
        ids = [int(i) for i in (ids or []) if str(i).strip().isdigit()]
        if not states and not ids:
            return
        clauses: list[str] = []
        params: list[Any] = []
        if ids:
            clauses.append(f"id IN ({','.join('?' for _ in ids)})")
            params.extend(ids)
        if states:
            clauses.append(f"state IN ({','.join('?' for _ in states)})")
            params.extend(states)
        where = " AND ".join(clauses)
        if not ids and group:
            table = self._scope_table(group)
            self.execute(
                f"DELETE FROM tasks WHERE {where} AND drama_id IN (SELECT id FROM {table})",
                params,
            )
            return
        self.execute(f"DELETE FROM tasks WHERE {where}", params)

    def reset_running_tasks(self) -> None:
        self.execute("UPDATE tasks SET state='queued' WHERE state='downloading'")

    # ------------------------------------------------------------------ lists
    def list_dramas(
        self,
        module: str = "all",
        q: str = "",
        status: str = "all",
        tag: str = "",
        sort: str = "updated",
        page: int = 1,
        per_page: int = 40,
        score_min: float = 0,
        year: int = 0,
        site_tag: str = "",
        source: str = "",
        include_duplicates: bool = False,
        group: str = "",
        creator: str = "",
        ids_only: bool = False,
    ) -> dict | list[int]:
        where: list[str] = []
        params: list[Any] = []
        if group:
            group_modules = modules_in_group(group)
            if not group_modules:
                per_page = max(1, min(200, per_page))
                if ids_only:
                    return []
                return {"items": [], "total": 0, "page": 1, "pages": 1, "per_page": per_page}
            placeholders = ",".join("?" for _ in group_modules)
            where.append(f"d.id IN (SELECT drama_id FROM drama_modules WHERE module IN ({placeholders}))")
            params.extend(group_modules)
        if not include_duplicates:
            where.append("d.is_duplicate=0")
        else:
            excluded_clause, excluded_params = self._excluded_clause("d")
            if excluded_clause:
                where.append(excluded_clause)
                params.extend(excluded_params)
        if source in SOURCES:
            where.append("d.source=?")
            params.append(source)
        if module in MODULES:
            where.append("EXISTS (SELECT 1 FROM drama_modules dm WHERE dm.drama_id=d.id AND dm.module=?)")
            params.append(module)
        if creator:
            # creator:KEY 按博主订阅精确匹配；actor:NAME 按详情页演员名匹配；
            # 裸字符串两种都试一次。
            value = str(creator).strip()
            actor_exists = (
                "EXISTS (SELECT 1 FROM json_each(d.actors_json) je "
                "WHERE json_extract(je.value,'$.name')=?)"
            )
            if value.startswith("creator:"):
                where.append("d.creator_key=?")
                params.append(value[len("creator:"):])
            elif value.startswith("actor:"):
                where.append(actor_exists)
                params.append(value[len("actor:"):])
            else:
                where.append(f"(d.creator_key=? OR {actor_exists})")
                params.extend([value, value])
        if q:
            where.append(
                "(d.title LIKE ? OR d.tags_json LIKE ? OR EXISTS ("
                "SELECT 1 FROM drama_tags dt JOIN tags t ON t.id=dt.tag_id "
                "WHERE dt.drama_id=d.id AND t.name LIKE ?) OR EXISTS ("
                "SELECT 1 FROM json_each(d.actors_json) je "
                "WHERE json_extract(je.value,'$.name') LIKE ?))"
            )
            params.extend([f"%{q}%", f"%{q}%", f"%{q}%", f"%{q}%"])
        if status == "done":
            where.append("COALESCE(e.done_ep,0)>=d.total_ep AND d.total_ep>0")
        elif status == "partial":
            where.append("COALESCE(e.done_ep,0)>0 AND COALESCE(e.done_ep,0)<d.total_ep")
        elif status == "none":
            # 「未下载」只算真正没动过的：排除正在下载/排队的，二者要分开看。
            # 用 NOT EXISTS 而不是全表聚合：命中第一条就停，走 (drama_id,state) 索引。
            where.append(
                "NOT EXISTS (SELECT 1 FROM episodes e WHERE e.drama_id=d.id AND e.state='done') "
                "AND NOT EXISTS (SELECT 1 FROM tasks t WHERE t.drama_id=d.id "
                "AND t.state IN ('queued','downloading'))"
            )
        elif status == "update":
            where.append("d.has_update=1")
        elif status == "downloading":
            where.append(
                "EXISTS (SELECT 1 FROM tasks t WHERE t.drama_id=d.id "
                "AND t.state IN ('queued','downloading'))"
            )
        elif status == "favorite":
            where.append("d.favorite=1")
        elif status == "subscribed":
            where.append("EXISTS (SELECT 1 FROM subscriptions s WHERE s.drama_id=d.id AND s.enabled=1)")
        if tag:
            where.append(
                "EXISTS (SELECT 1 FROM drama_tags dt JOIN tags t ON t.id=dt.tag_id "
                "WHERE dt.drama_id=d.id AND t.name=?)"
            )
            params.append(tag)
        if site_tag:
            where.append(
                "EXISTS (SELECT 1 FROM json_each(d.tags_json) je WHERE je.value=?)"
            )
            params.append(site_tag)
        if score_min:
            where.append("COALESCE(d.score,0)>=?")
            params.append(float(score_min))
        if year:
            where.append("d.year=?")
            params.append(int(year))

        sort_sql = {
            "updated": "d.last_scraped_at DESC, d.id DESC",
            "added": "d.id DESC",
            "score": "COALESCE(d.score,0) DESC, d.id DESC",
            "episodes": "d.total_ep DESC, d.id DESC",
            "title": "d.title COLLATE NOCASE ASC",
            "progress": "CASE WHEN d.total_ep>0 THEN COALESCE(e.done_ep,0)*1.0/d.total_ep ELSE 0 END DESC, d.id DESC",
        }.get(sort, "d.last_scraped_at DESC, d.id DESC")

        # 「已下载 / 部分」需要分集计数、「按进度」排序需要计数，其余状态用 EXISTS 即可，
        # 不必把 episodes / tasks 全表聚合一遍。
        needs_progress = status in ("done", "partial") or sort == "progress"
        base_table = "dramas" if include_duplicates else "visible_dramas"
        joins = ""
        if needs_progress:
            joins = (
                " LEFT JOIN (SELECT drama_id, SUM(state='done') AS done_ep, COUNT(*) AS ep_rows "
                "FROM episodes GROUP BY drama_id) e ON e.drama_id=d.id"
                " LEFT JOIN (SELECT drama_id, COUNT(*) AS active_tasks FROM tasks "
                "WHERE state IN ('queued','downloading') GROUP BY drama_id) t ON t.drama_id=d.id"
            )
        where_sql = (" WHERE " + " AND ".join(where)) if where else ""
        count_row = self.query_one(
            f"SELECT COUNT(*) AS n FROM {base_table} d{joins}{where_sql}", params
        )
        total = int(count_row["n"]) if count_row else 0
        per_page = max(1, min(200, per_page))
        pages = max(1, (total + per_page - 1) // per_page)
        page = max(1, min(page, pages))
        offset = (page - 1) * per_page
        if ids_only:
            # 「全选筛选结果」只要 ID，一条查询拿完，不再按 200 条翻页重复 COUNT。
            rows = self.query(
                f"SELECT d.id FROM {base_table} d{joins}{where_sql} ORDER BY {sort_sql}", params
            )
            return [int(r["id"]) for r in rows]
        # 先排序+分页再算展示用的相关子查询：只为当前页的几十行付费。
        inner = (
            f"SELECT d.*{', COALESCE(e.done_ep,0) AS done_ep' if needs_progress else ''}"
            f"{', COALESCE(e.ep_rows,0) AS ep_rows' if needs_progress else ''}"
            f"{', COALESCE(t.active_tasks,0) AS active_tasks' if needs_progress else ''} "
            f"FROM {base_table} d{joins}{where_sql} ORDER BY {sort_sql} LIMIT ? OFFSET ?"
        )
        page_sql = f"""
            SELECT d.*,
                (SELECT COUNT(*) FROM episodes e WHERE e.drama_id=d.id AND e.state='done') AS _done_ep,
                (SELECT COUNT(*) FROM episodes e WHERE e.drama_id=d.id) AS _ep_rows,
                (SELECT COUNT(*) FROM tasks t WHERE t.drama_id=d.id AND t.state IN ('queued','downloading')) AS _active_tasks,
                (SELECT COUNT(*) FROM subscriptions s WHERE s.drama_id=d.id AND s.enabled=1) AS subscribed_flag,
                (SELECT s.quality FROM subscriptions s WHERE s.drama_id=d.id LIMIT 1) AS sub_quality,
                (SELECT s.auto_download FROM subscriptions s WHERE s.drama_id=d.id LIMIT 1) AS sub_auto
            FROM ({inner}) d
        """
        rows = self.query(page_sql, [*params, per_page, offset])
        items = []
        for r in rows:
            row = dict(r)
            row["done_ep"] = row.pop("_done_ep", row.get("done_ep", 0))
            row["ep_rows"] = row.pop("_ep_rows", row.get("ep_rows", 0))
            row["active_tasks"] = row.pop("_active_tasks", row.get("active_tasks", 0))
            items.append(self._drama_dict_row(row))
        tag_map = self.tags_for_dramas([int(r["id"]) for r in rows])
        for item in items:
            item["tags"] = tag_map.get(item["id"], [])
        return {"items": items, "total": total, "page": page, "pages": pages, "per_page": per_page}

    def _drama_dict_row(self, row: dict) -> dict:
        """把 dict 形式的剧集行整理成 API 结构（与 _drama_dict 共用后续处理）。"""
        return self._drama_dict_finish(row)

    def list_drama_ids(
        self,
        module: str = "all",
        q: str = "",
        status: str = "all",
        tag: str = "",
        sort: str = "updated",
        score_min: float = 0,
        year: int = 0,
        site_tag: str = "",
        source: str = "",
        include_duplicates: bool = False,
        group: str = "",
        creator: str = "",
    ) -> list[int]:
        """返回当前筛选条件下的全部剧集 ID，供“全选筛选结果”使用。"""
        result = self.list_dramas(
            module=module, q=q, status=status, tag=tag, sort=sort,
            page=1, per_page=200, score_min=score_min, year=year,
            site_tag=site_tag, source=source,
            include_duplicates=include_duplicates, group=group,
            creator=creator, ids_only=True,
        )
        return [int(item) for item in result]

    def get_drama_detail(self, drama_id: int) -> dict | None:
        row = self.query_one(
            """SELECT d.*,
                (SELECT COUNT(*) FROM episodes e WHERE e.drama_id=d.id AND e.state='done') AS done_ep,
                (SELECT COUNT(*) FROM episodes e WHERE e.drama_id=d.id) AS ep_rows,
                (SELECT COUNT(*) FROM subscriptions s WHERE s.drama_id=d.id AND s.enabled=1) AS subscribed_flag,
                (SELECT s.quality FROM subscriptions s WHERE s.drama_id=d.id LIMIT 1) AS sub_quality,
                (SELECT s.auto_download FROM subscriptions s WHERE s.drama_id=d.id LIMIT 1) AS sub_auto
               FROM dramas d WHERE d.id=?""",
            (drama_id,),
        )
        if not row:
            return None
        data = self._drama_dict(row)
        data["tag_excluded"] = self.is_tag_excluded(drama_id)
        eps = [dict(e) for e in self.get_episodes(drama_id)]
        for e in eps:
            e["file_name"] = e["file_path"].replace("\\", "/").rsplit("/", 1)[-1] if e["file_path"] else ""
            if e.get("cover_path"):
                e["thumb"] = f"/covers/episodes/{data.get('site_id')}_{e['ep']}.jpg"
            else:
                e["thumb"] = ""
        data["episodes"] = eps
        data["tags"] = self.tags_for_drama(drama_id)
        if data.get("is_duplicate") and data.get("duplicate_of"):
            preferred = self.get_drama(int(data["duplicate_of"]))
            if preferred:
                data["duplicate_preferred"] = {
                    "id": int(preferred["id"]),
                    "title": preferred["title"],
                    "total_ep": int(preferred["total_ep"] or 0),
                    "source": preferred["source"] or "huangguo",
                }
        data["tasks"] = [
            dict(t) for t in self.query(
                "SELECT * FROM tasks WHERE drama_id=? AND state IN ('queued','downloading')", (drama_id,)
            )
        ]
        return data

    @staticmethod
    def _cover_src(d: dict) -> str:
        """本地封面文件真的存在才发本地地址，否则退回站点原图，避免整页都是灰块。

        这里不能对每张卡片调 Path.resolve()：它在 Windows 上每次都是一次
        _getfinalpathname 系统调用，40 张卡片就是 80 次，占列表接口 90% 的耗时。
        封面路径由本程序自己写入，词法规范化足以判断是否在封面目录内。
        """
        text = str(d.get("cover_path") or "").strip()
        if text:
            try:
                if os.stat(text).st_size > 0:
                    rel = os.path.relpath(os.path.normcase(os.path.normpath(text)),
                                          os.path.normcase(os.path.normpath(str(COVERS_DIR))))
                    if not rel.startswith("..") and rel != ".":
                        return f"/covers/{rel.replace(os.sep, '/')}"
            except (OSError, ValueError):
                pass
        site_id = str(d.get("site_id") or "")
        if site_id:
            candidate = COVERS_DIR / f"{site_id}.jpg"
            try:
                if candidate.is_file() and candidate.stat().st_size > 0:
                    return f"/covers/{site_id}.jpg"
            except OSError:
                pass
        return str(d.get("cover_url") or "")

    def _drama_dict(self, row: sqlite3.Row) -> dict:
        return self._drama_dict_finish(dict(row))

    def _drama_dict_finish(self, d: dict) -> dict:
        try:
            d["tags_site"] = json.loads(d.pop("tags_json", "[]") or "[]")
        except Exception:
            d["tags_site"] = []
        try:
            d["actors"] = json.loads(d.pop("actors_json", "[]") or "[]")
        except Exception:
            d["actors"] = []
        # 翻译只影响展示：DB 里的 title 始终保留站点原文，title_key 去重不受影响。
        original_title = str(d.get("title") or "")
        zh_title = str(d.get("title_zh") or "").strip()
        d["title_original"] = original_title
        if zh_title and zh_title != original_title:
            d["title"] = zh_title
            d["title_translated"] = True
        else:
            d["title_translated"] = False
        try:
            d["badges"] = json.loads(d.pop("badges_json", "[]") or "[]")
        except Exception:
            d["badges"] = []
        try:
            d["modules"] = json.loads(d.pop("modules_json", "[]") or "[]")
        except Exception:
            d["modules"] = []
        if not d["modules"]:
            d["modules"] = [d.get("module", "")]
        d["module"] = d.get("module") or d["modules"][0]
        d["module_label"] = MODULES.get(d.get("module", ""), {}).get("label", d.get("module", ""))
        d["module_labels"] = [MODULES.get(m, {}).get("label", m) for m in d["modules"]]
        d["source"] = d.get("source") or "huangguo"
        d["source_label"] = SOURCES.get(d["source"], {}).get("label", d["source"])
        raw_site_id = str(d.get("site_id") or "")
        if d["source"] == "yeguo" and raw_site_id.startswith("yeguo_"):
            raw_site_id = raw_site_id[len("yeguo_"):]
        d["raw_site_id"] = raw_site_id
        d["is_duplicate"] = bool(d.get("is_duplicate"))
        d["duplicate_of"] = int(d.get("duplicate_of") or 0)
        d["manual_preferred"] = bool(d.get("manual_preferred"))
        d["keep_separate"] = bool(d.get("keep_separate"))
        d["subscribed"] = bool(d.pop("subscribed_flag", 0))
        d["sub_quality"] = d.pop("sub_quality", "") or ""
        d["sub_auto"] = bool(d.pop("sub_auto", 1))
        total = int(d.get("total_ep") or 0)
        done = int(d.get("done_ep") or 0)
        d["done_ep"] = done
        if total > 0 and done >= total:
            d["download_state"] = "done"
        elif done > 0:
            d["download_state"] = "partial"
        elif d.get("active_tasks"):
            d["download_state"] = "downloading"
        else:
            d["download_state"] = "none"
        d["cover"] = self._cover_src(d)
        return d

    # ----------------------------------------------------------- group scoping
    def _scope_table(self, group: str) -> str:
        """按分区建立临时视图，统计与列表查询共用同一套隔离口径。

        视图名按分区固定（scoped_<group>），内容由 MODULES 配置决定；
        进程内只建一次，避免每次任务列表/统计都 DROP+CREATE 临时视图。
        """
        if not group:
            return "visible_dramas"
        name = "scoped_" + (re.sub(r"\W+", "_", group).strip("_") or "group")
        if name in self._scope_views:
            return name
        modules = modules_in_group(group)
        with self.lock:
            if name in self._scope_views:
                return name
            self.conn.execute(f"DROP VIEW IF EXISTS {name}")
            if not modules:
                self.conn.execute(
                    f"CREATE TEMP VIEW {name} AS SELECT * FROM visible_dramas WHERE 0"
                )
            else:
                values = ",".join("'" + str(m).replace("'", "''") + "'" for m in modules)
                self.conn.execute(
                    f"CREATE TEMP VIEW {name} AS SELECT * FROM visible_dramas d "
                    f"WHERE d.id IN (SELECT drama_id FROM drama_modules WHERE module IN ({values}))"
                )
            self.conn.commit()
            self._scope_views.add(name)
        return name

    def scope_table(self, group: str) -> str:
        """公开作用域视图名，供封面补全等子系统复用。"""
        return self._scope_table(group)

    def updates(self, limit: int = 100, group: str = "") -> list[dict]:
        table = self._scope_table(group)
        rows = self.query(
            f"""SELECT d.*,
                (SELECT COUNT(*) FROM episodes e WHERE e.drama_id=d.id AND e.state='done') AS done_ep,
                (SELECT COUNT(*) FROM subscriptions s WHERE s.drama_id=d.id AND s.enabled=1) AS subscribed_flag,
                (SELECT s.quality FROM subscriptions s WHERE s.drama_id=d.id LIMIT 1) AS sub_quality,
                (SELECT s.auto_download FROM subscriptions s WHERE s.drama_id=d.id LIMIT 1) AS sub_auto
               FROM {table} d WHERE d.has_update=1
               ORDER BY d.updated_at DESC LIMIT ?""",
            (limit,),
        )
        items = [self._drama_dict(r) for r in rows]
        tag_map = self.tags_for_dramas([int(r["id"]) for r in rows])
        for item in items:
            item["tags"] = tag_map.get(item["id"], [])
        return items

    def overview(self, ttl: float = 300.0, stale: float = 86400.0) -> dict:
        """导航页轻量概览：只算分区/模块数量，不做下载状态和分集聚合。

        先返回上次快照，再在后台刷新，避免 NAS 满负载时首页等 8 秒。
        """
        cache_key = "__overview__"
        if ttl <= 0:
            data = self._compute_overview()
            self._store_overview(data)
            return data
        now_mono = time.monotonic()
        with self._stats_lock:
            cached = self._stats_cache.get(cache_key)
        if cached:
            age = now_mono - cached[0]
            if age < ttl:
                return copy.deepcopy(cached[1])
            if age < stale:
                self._refresh_overview_async()
                return copy.deepcopy(cached[1])
        data = self._compute_overview()
        self._store_overview(data)
        return data

    def _compute_overview(self) -> dict:
        by_module = {
            str(r["module"]): int(r["n"])
            for r in self.query(
                "SELECT dm.module AS module, COUNT(*) AS n "
                "FROM drama_modules dm JOIN visible_dramas d ON d.id=dm.drama_id GROUP BY dm.module"
            )
        }
        group_modules_map: dict[str, list[str]] = {}
        for module_key, meta in MODULES.items():
            group_modules_map.setdefault(str(meta.get("group") or "duanju"), []).append(module_key)
        by_group: dict[str, int] = {}
        for group_key, group_modules in group_modules_map.items():
            placeholders = ",".join("?" for _ in group_modules)
            row = self.query_one(
                "SELECT COUNT(DISTINCT dm.drama_id) AS n FROM drama_modules dm "
                f"JOIN visible_dramas d ON d.id=dm.drama_id WHERE dm.module IN ({placeholders})",
                group_modules,
            )
            by_group[group_key] = int(row["n"]) if row else 0
        last_row = self.query_one("SELECT MAX(last_scraped_at) AS t FROM visible_dramas")
        return {
            "by_group": by_group,
            "by_module": by_module,
            "last_scraped_at": (last_row["t"] if last_row and last_row["t"] else ""),
        }

    def _store_overview(self, data: dict) -> None:
        with self._stats_lock:
            self._stats_cache["__overview__"] = (time.monotonic(), copy.deepcopy(data))
        if not self._overview_file:
            return
        try:
            self._overview_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._overview_file.with_suffix(".tmp")
            tmp.write_text(json.dumps({"saved_at": time.time(), "data": data}, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self._overview_file)
        except OSError:
            pass

    def _refresh_overview_async(self) -> None:
        with self._stats_lock:
            if self._overview_refreshing:
                return
            self._overview_refreshing = True

        def refresh() -> None:
            try:
                self._store_overview(self._compute_overview())
            finally:
                with self._stats_lock:
                    self._overview_refreshing = False

        threading.Thread(target=refresh, name="overview-refresh", daemon=True).start()

    def _load_overview_snapshot(self) -> None:
        if not self._overview_file or not self._overview_file.is_file():
            return
        try:
            raw = json.loads(self._overview_file.read_text(encoding="utf-8"))
            data = raw.get("data")
            saved_at = float(raw.get("saved_at") or 0)
            if not isinstance(data, dict):
                return
            age = max(0.0, time.time() - saved_at)
            self._stats_cache["__overview__"] = (time.monotonic() - age, data)
        except (OSError, ValueError, TypeError):
            pass

    def stats(self, ttl: float = 2.0, group: str = "", include_groups: bool = True) -> dict:
        # 写真分区只有 photo_* 表，没有剧集；不要为了零行去扫 6 万条 dramas。
        if group == "photo":
            return {
                "total": 0, "group": "photo", "by_module": {}, "by_group": {},
                "by_source": {}, "duplicates": 0, "cross_listed": 0,
                "status": {"all": 0, "downloading": 0, "done": 0, "partial": 0,
                           "none": 0, "update": 0, "favorite": 0, "subscribed": 0},
                "done": 0, "partial": 0, "updates": 0, "episodes_done": 0,
                "episodes_total": 0, "total_ep_sum": 0, "storage_bytes": 0,
                "active_tasks": 0, "subscriptions": 0, "subscription_updates": 0,
                "last_scraped_at": "", "years": [], "site_tags": [],
            }
        table = self._scope_table(group)
        cache_key = group or "*"
        if not include_groups:
            cache_key += "|nogroups"
        now_mono = time.monotonic()
        cached = None
        if ttl > 0:
            with self._stats_lock:
                cached = self._stats_cache.get(cache_key)
            if cached and now_mono - cached[0] < ttl:
                return copy.deepcopy(cached[1])
            if cached:
                # 先返回旧统计，后台再算；满负载时接口不再把 9 秒查询压到用户身上。
                self._refresh_stats_async(cache_key, group, include_groups)
                return copy.deepcopy(cached[1])
        total = int(self.query_one(f"SELECT COUNT(*) n FROM {table}")["n"])
        by_module = {
            r["module"]: int(r["n"])
            for r in self.query(
                "SELECT dm.module AS module, COUNT(*) AS n "
                f"FROM drama_modules dm JOIN {table} d ON d.id=dm.drama_id GROUP BY dm.module"
            )
        }
        by_source = {
            r["source"]: int(r["n"])
            for r in self.query(
                f"SELECT source, COUNT(*) AS n FROM {table} GROUP BY source"
            )
        }
        # 导航页需要看到所有分区的数量，因此这份统计始终跨分区计算。
        group_modules_map: dict[str, list[str]] = {}
        for module_key, meta in MODULES.items():
            group_modules_map.setdefault(str(meta.get("group") or "duanju"), []).append(module_key)
        group_totals: dict[str, int] = {}
        if include_groups:
            for group_key, group_modules in group_modules_map.items():
                placeholders = ",".join("?" for _ in group_modules)
                row = self.query_one(
                    "SELECT COUNT(DISTINCT dm.drama_id) AS n FROM drama_modules dm "
                    f"JOIN visible_dramas d ON d.id=dm.drama_id WHERE dm.module IN ({placeholders})",
                    group_modules,
                )
                group_totals[group_key] = int(row["n"]) if row else 0
        status_row = self.query_one(
            f"""SELECT
                 COALESCE(SUM(CASE WHEN COALESCE(t.active_tasks,0)>0 THEN 1 ELSE 0 END),0) AS downloading,
                 COALESCE(SUM(CASE WHEN COALESCE(t.active_tasks,0)=0 AND d.total_ep>0
                                   AND COALESCE(e.done_ep,0)>=d.total_ep THEN 1 ELSE 0 END),0) AS done,
                 COALESCE(SUM(CASE WHEN COALESCE(t.active_tasks,0)=0 AND COALESCE(e.done_ep,0)>0
                                   AND COALESCE(e.done_ep,0)<d.total_ep THEN 1 ELSE 0 END),0) AS partial,
                 COALESCE(SUM(CASE WHEN COALESCE(t.active_tasks,0)=0 AND COALESCE(e.done_ep,0)=0
                                   THEN 1 ELSE 0 END),0) AS none,
                 COALESCE(SUM(CASE WHEN d.has_update=1 THEN 1 ELSE 0 END),0) AS upd,
                 COALESCE(SUM(CASE WHEN d.favorite=1 THEN 1 ELSE 0 END),0) AS favorite,
                 COALESCE(SUM(d.total_ep),0) AS total_ep_sum
               FROM {table} d
               LEFT JOIN (
                 SELECT drama_id, COUNT(*) AS done_ep FROM episodes
                 WHERE state='done' GROUP BY drama_id
               ) e ON e.drama_id=d.id
               LEFT JOIN (
                 SELECT drama_id, COUNT(*) AS active_tasks FROM tasks
                 WHERE state IN ('queued','downloading') GROUP BY drama_id
               ) t ON t.drama_id=d.id"""
        )
        status = {
            "all": total,
            "downloading": int(status_row["downloading"] or 0),
            "done": int(status_row["done"] or 0),
            "partial": int(status_row["partial"] or 0),
            "none": int(status_row["none"] or 0),
            "update": int(status_row["upd"] or 0),
            "favorite": int(status_row["favorite"] or 0),
        }
        done = status["done"]
        partial = status["partial"]
        updates = status["update"]
        episode_row = self.query_one(
            f"""SELECT COUNT(*) AS total,
                       COALESCE(SUM(CASE WHEN e.state='done' THEN 1 ELSE 0 END),0) AS done,
                       COALESCE(SUM(CASE WHEN e.state='done' THEN e.file_size ELSE 0 END),0) AS bytes
                FROM episodes e JOIN {table} d ON d.id=e.drama_id"""
        )
        episodes_done = int(episode_row["done"] or 0)
        episodes_total = int(episode_row["total"] or 0)
        storage = int(episode_row["bytes"] or 0)
        active = int(self.query_one(
            f"SELECT COUNT(*) n FROM tasks t JOIN {table} d ON d.id=t.drama_id "
            "WHERE t.state IN ('queued','downloading')"
        )["n"])
        subscribed = int(self.query_one(
            f"SELECT COUNT(*) n FROM subscriptions s JOIN {table} d ON d.id=s.drama_id "
            "WHERE s.enabled=1"
        )["n"])
        sub_updates = int(self.query_one(
            f"SELECT COUNT(*) n FROM {table} d WHERE d.has_update=1 AND EXISTS "
            "(SELECT 1 FROM subscriptions s WHERE s.drama_id=d.id AND s.enabled=1)"
        )["n"])
        if group:
            modules = modules_in_group(group)
            if modules:
                placeholders = ",".join("?" for _ in modules)
                duplicates = int(self.query_one(
                    "SELECT COUNT(*) n FROM dramas d WHERE d.is_duplicate=1 AND d.id IN "
                    f"(SELECT drama_id FROM drama_modules WHERE module IN ({placeholders}))",
                    modules,
                )["n"])
            else:
                duplicates = 0
        else:
            duplicates = int(self.query_one(
                "SELECT COUNT(*) n FROM dramas WHERE is_duplicate=1"
            )["n"])
        status["subscribed"] = subscribed
        last_row = self.query_one(f"SELECT MAX(last_scraped_at) AS t FROM {table}")
        years = [
            {"year": int(r["year"]), "count": int(r["n"])}
            for r in self.query(
                f"SELECT year, COUNT(*) n FROM {table} WHERE year IS NOT NULL "
                "GROUP BY year ORDER BY year DESC LIMIT 12"
            )
        ]
        site_tags = [
            {"name": r["name"], "count": int(r["count"])}
            for r in self.query(
                f"""SELECT je.value AS name, COUNT(*) AS count
                   FROM {table} d, json_each(d.tags_json) je
                   WHERE d.tags_json IS NOT NULL AND d.tags_json <> ''
                   GROUP BY je.value ORDER BY count DESC, je.value LIMIT 48"""
            )
        ]
        result = {
            "total": total,
            "group": group,
            "by_module": by_module,
            "by_group": group_totals,
            "by_source": by_source,
            "duplicates": duplicates,
            "cross_listed": max(0, sum(by_module.values()) - total),
            "status": status,
            "done": done,
            "partial": partial,
            "updates": updates,
            "episodes_done": episodes_done,
            "episodes_total": episodes_total,
            "total_ep_sum": int(status_row["total_ep_sum"] or 0),
            "storage_bytes": storage,
            "active_tasks": active,
            "subscriptions": subscribed,
            "subscription_updates": sub_updates,
            "last_scraped_at": (last_row["t"] if last_row and last_row["t"] else ""),
            "years": years,
            "site_tags": site_tags,
        }
        with self._stats_lock:
            self._stats_cache[cache_key] = (now_mono, copy.deepcopy(result))
        return result

    def _refresh_stats_async(self, cache_key: str, group: str, include_groups: bool) -> None:
        with self._stats_lock:
            if cache_key in self._stats_refreshing:
                return
            self._stats_refreshing.add(cache_key)

        def refresh() -> None:
            try:
                self.stats(ttl=0, group=group, include_groups=include_groups)
            finally:
                with self._stats_lock:
                    self._stats_refreshing.discard(cache_key)

        threading.Thread(target=refresh, name="stats-refresh", daemon=True).start()

    # ------------------------------------------------------------- 字幕任务队列
    def enqueue_subtitle_job(self, drama_id: int, ep: int, video_path: str,
                             force: bool = False) -> bool:
        ts = now_str()
        row = self.query_one(
            "SELECT id,state FROM subtitle_jobs WHERE drama_id=? AND ep=?", (drama_id, ep)
        )
        if row:
            state = str(row["state"] or "")
            if state in ("queued", "running"):
                return False
            if state == "done" and not force:
                return False
            self.execute(
                """UPDATE subtitle_jobs SET state='queued',stage='',video_path=?,done_cues=0,
                   total_cues=0,out_path='',message='排队中',error='',updated_at=?,
                   started_at=NULL,finished_at=NULL WHERE id=?""",
                (video_path, ts, int(row["id"])),
            )
            return True
        self.execute(
            """INSERT INTO subtitle_jobs(drama_id,ep,video_path,state,message,created_at,updated_at)
               VALUES(?,?,?,'queued','排队中',?,?)""",
            (drama_id, ep, video_path, ts, ts),
        )
        return True

    def enqueue_subtitle_jobs(self, items: list[tuple[int, int, str]]) -> int:
        """批量入队：一个事务内完成，几千条也只提交一次。

        单条 enqueue_subtitle_job 每条都要 commit 一次，几千条在 NAS 上会跑到超时。
        """
        if not items:
            return 0
        ts = now_str()
        queued = 0
        with self.transaction():
            for drama_id, ep, video_path in items:
                cur = self.conn.execute(
                    """INSERT INTO subtitle_jobs(drama_id,ep,video_path,state,message,created_at,updated_at)
                       VALUES(?,?,?,'queued','排队中',?,?)
                       ON CONFLICT(drama_id,ep) DO UPDATE SET
                         state='queued',stage='',video_path=excluded.video_path,
                         done_cues=0,total_cues=0,out_path='',message='排队中',error='',
                         updated_at=excluded.updated_at,started_at=NULL,finished_at=NULL
                       WHERE subtitle_jobs.state NOT IN ('queued','running')""",
                    (drama_id, ep, video_path, ts, ts),
                )
                if cur.rowcount:
                    queued += 1
        return queued

    def subtitle_jobs(self, limit: int = 60, states: list[str] | None = None) -> list[dict]:
        sql = ("SELECT j.*, d.title AS drama_title, d.module AS drama_module "
               "FROM subtitle_jobs j LEFT JOIN dramas d ON d.id=j.drama_id")
        params: list = []
        if states:
            sql += f" WHERE j.state IN ({','.join('?' for _ in states)})"
            params.extend(states)
        sql += " ORDER BY j.id DESC LIMIT ?"
        params.append(max(1, min(int(limit or 60), 500)))
        return [dict(r) for r in self.query(sql, params)]

    def subtitle_jobs_page(self, state: str = "", q: str = "", limit: int = 50,
                           offset: int = 0) -> list[dict]:
        """字幕队列分页：可只看某状态、按标题/消息搜索；运行中与排队优先。"""
        sql = ("SELECT j.*, d.title AS drama_title, d.module AS drama_module "
               "FROM subtitle_jobs j LEFT JOIN dramas d ON d.id=j.drama_id WHERE 1=1")
        params: list = []
        if state:
            sql += " AND j.state=?"
            params.append(state)
        q = str(q or "").strip()
        if q:
            sql += " AND (d.title LIKE ? OR j.video_path LIKE ? OR j.message LIKE ? OR j.error LIKE ?)"
            like = f"%{q}%"
            params.extend([like, like, like, like])
        sql += (" ORDER BY CASE j.state WHEN 'running' THEN 0 WHEN 'failed' THEN 1"
                " WHEN 'queued' THEN 2 ELSE 3 END, j.id DESC LIMIT ? OFFSET ?")
        params.extend([max(1, min(int(limit or 50), 200)), max(0, int(offset or 0))])
        return [dict(r) for r in self.query(sql, params)]

    def subtitle_jobs_count(self, state: str = "", q: str = "") -> int:
        sql = ("SELECT COUNT(*) AS n FROM subtitle_jobs j "
               "LEFT JOIN dramas d ON d.id=j.drama_id WHERE 1=1")
        params: list = []
        if state:
            sql += " AND j.state=?"
            params.append(state)
        q = str(q or "").strip()
        if q:
            sql += " AND (d.title LIKE ? OR j.video_path LIKE ? OR j.message LIKE ? OR j.error LIKE ?)"
            like = f"%{q}%"
            params.extend([like, like, like, like])
        row = self.query_one(sql, params)
        return int(row["n"] or 0) if row else 0

    def clear_subtitle_jobs(self, states: list[str]) -> int:
        """只允许清掉已结束的任务，排队/运行中的必须走取消。"""
        states = [s for s in states if s in ("done", "canceled", "skipped", "failed")]
        if not states:
            return 0
        marks = ",".join("?" for _ in states)
        cur = self.execute(f"DELETE FROM subtitle_jobs WHERE state IN ({marks})", states)
        return int(cur.rowcount or 0)

    def subtitle_pending_count(self, group: str = "") -> int:
        """待生成字幕的集数（纯 SQL，不碰文件系统）。

        以前这个数字是 len(pending_episodes())，即把全部已下载集查出来再逐集做两次
        文件系统检查；几千集时轮询接口会被拖到超时。这里只做数据库判断：已有任务
        （排队/运行/已完成）或已判定无人声的集不计入，数值与真实待处理量基本一致。
        """
        table = self._scope_table(group)
        row = self.query_one(
            f"""SELECT COUNT(*) AS n FROM episodes e JOIN {table} d ON d.id=e.drama_id
                WHERE e.state='done' AND e.file_path<>''
                  AND NOT EXISTS (
                    SELECT 1 FROM subtitle_jobs j
                    WHERE j.drama_id=e.drama_id AND j.ep=e.ep
                      AND (j.state IN ('queued','running','done')
                           OR (j.state='skipped' AND j.error='nospeech'))
                  )"""
        )
        return int(row["n"] or 0) if row else 0

    def subtitle_is_nospeech(self, drama_id: int, ep: int) -> bool:
        """该集是否已被判定为无人声（单条查询，避免逐集拉全表）。"""
        row = self.query_one(
            "SELECT 1 AS hit FROM subtitle_jobs WHERE drama_id=? AND ep=? "
            "AND state='skipped' AND error='nospeech'",
            (int(drama_id), int(ep)),
        )
        return bool(row)

    def subtitle_path_busy(self, video_path: str) -> bool:
        """同一个视频文件是否已有排队/运行中的任务。"""
        if not str(video_path or "").strip():
            return False
        row = self.query_one(
            "SELECT 1 AS hit FROM subtitle_jobs WHERE video_path=? "
            "AND state IN ('queued','running') LIMIT 1",
            (str(video_path),),
        )
        return bool(row)

    def subtitle_nospeech_pairs(self) -> set[tuple[int, int]]:
        """上次判定为「无人声/纯音乐」而跳过的集，普通入队不再重复识别。"""
        rows = self.query(
            "SELECT drama_id,ep FROM subtitle_jobs WHERE state='skipped' AND error='nospeech'"
        )
        return {(int(r["drama_id"]), int(r["ep"])) for r in rows}

    def subtitle_job_paths(self, states: list[str]) -> set[str]:
        """队列里（含正在跑）的视频路径集合，用来按文件去重。"""
        if not states:
            return set()
        rows = self.query(
            f"SELECT video_path FROM subtitle_jobs WHERE state IN ({','.join('?' for _ in states)})",
            states,
        )
        return {str(r["video_path"]) for r in rows if str(r["video_path"] or "").strip()}

    def subtitle_job_pairs(self, states: list[str]) -> set[tuple[int, int]]:
        if not states:
            return set()
        rows = self.query(
            f"SELECT drama_id,ep FROM subtitle_jobs WHERE state IN ({','.join('?' for _ in states)})",
            states,
        )
        return {(int(r["drama_id"]), int(r["ep"])) for r in rows}

    def get_subtitle_job(self, job_id: int) -> sqlite3.Row | None:
        return self.query_one("SELECT * FROM subtitle_jobs WHERE id=?", (int(job_id),))

    def next_queued_subtitle_job(self) -> sqlite3.Row | None:
        return self.query_one(
            "SELECT * FROM subtitle_jobs WHERE state='queued' ORDER BY id LIMIT 1"
        )

    def claim_next_subtitle_job(self) -> sqlite3.Row | None:
        """原子领取一条队列任务（多线程消费时防重复）。"""
        with self.lock:
            row = self.query_one(
                "SELECT id FROM subtitle_jobs WHERE state='queued' ORDER BY id LIMIT 1"
            )
            if not row:
                return None
            job_id = int(row["id"])
            cur = self.conn.execute(
                "UPDATE subtitle_jobs SET state='running', started_at=?, message='开始处理…' "
                "WHERE id=? AND state='queued'", (now_str(), job_id),
            )
            self.conn.commit()
            if cur.rowcount != 1:
                return None
            return self.get_subtitle_job(job_id)

    def update_subtitle_job(self, job_id: int, **fields: Any) -> None:
        allowed = {
            "state", "stage", "source_kind", "total_cues", "done_cues", "out_path",
            "message", "error", "attempts", "started_at", "finished_at",
        }
        parts, params = [], []
        for key, value in fields.items():
            if key in allowed:
                parts.append(f"{key}=?")
                params.append(value)
        if not parts:
            return
        parts.append("updated_at=?")
        params.append(now_str())
        params.append(int(job_id))
        self.execute(f"UPDATE subtitle_jobs SET {', '.join(parts)} WHERE id=?", params)

    def cancel_subtitle_job(self, job_id: int) -> bool:
        row = self.get_subtitle_job(job_id)
        if not row:
            return False
        if str(row["state"]) in ("done", "canceled"):
            return False
        self.update_subtitle_job(int(job_id), state="canceled", message="已取消")
        return True

    def retry_subtitle_jobs(self, job_id: int | None = None) -> int:
        params: list = []
        sql = "UPDATE subtitle_jobs SET state='queued',stage='',message='重试排队中',error='',updated_at=? WHERE state IN ('failed','canceled','skipped')"
        params.append(now_str())
        if job_id:
            sql += " AND id=?"
            params.append(int(job_id))
        cur = self.execute(sql, params)
        return int(cur.rowcount or 0)

    def requeue_running_subtitles(self) -> None:
        self.execute(
            """UPDATE subtitle_jobs SET state='queued',stage='',message='程序重启，重新排队',
               updated_at=? WHERE state='running'""",
            (now_str(),),
        )

    def subtitle_avg_seconds(self, sample: int = 20) -> float:
        """最近若干条完成任务的平均耗时（秒），用于估算剩余时间。"""
        rows = self.query(
            """SELECT (julianday(finished_at)-julianday(started_at))*86400 AS s
               FROM subtitle_jobs
               WHERE state='done' AND finished_at<>'' AND started_at<>''
               ORDER BY id DESC LIMIT ?""",
            (max(1, int(sample)),),
        )
        values = [float(r["s"]) for r in rows if r["s"] and float(r["s"]) > 0]
        return sum(values) / len(values) if values else 0.0

    def subtitle_counts(self) -> dict:
        rows = self.query("SELECT state,COUNT(*) AS n FROM subtitle_jobs GROUP BY state")
        data = {str(r["state"] or ""): int(r["n"] or 0) for r in rows}
        return {
            "queued": data.get("queued", 0),
            "running": data.get("running", 0),
            "done": data.get("done", 0),
            "failed": data.get("failed", 0),
            "canceled": data.get("canceled", 0),
            "skipped": data.get("skipped", 0),
            "total": sum(data.values()),
        }

    def tm_get(self, key: str) -> str:
        row = self.query_one("SELECT target FROM subtitle_tm WHERE hash=?", (key,))
        return str(row["target"]) if row else ""

    def tm_set(self, key: str, source: str, target: str) -> None:
        if not target:
            return
        self.execute(
            """INSERT INTO subtitle_tm(hash,source,target,updated_at) VALUES(?,?,?,?)
               ON CONFLICT(hash) DO UPDATE SET target=excluded.target,updated_at=excluded.updated_at""",
            (key, str(source)[:2000], str(target)[:2000], now_str()),
        )

    # ------------------------------------------------------------- scan 覆盖记录
    def scan_mark(self, module: str) -> dict:
        row = self.query_one("SELECT * FROM scan_marks WHERE module=?", (module,))
        if not row:
            return {"module": module, "full_at": "", "last_at": "", "last_pages": 0,
                    "last_mode": ""}
        return dict(row)

    def scan_marks(self) -> list[dict]:
        return [dict(r) for r in self.query("SELECT * FROM scan_marks ORDER BY module")]

    def mark_scan(self, module: str, pages: int, mode: str, full: bool) -> None:
        """记录一次模块扫描；``full=True`` 表示这次把整个模块翻完了。"""
        ts = now_str()
        if full:
            self.execute(
                """INSERT INTO scan_marks(module,full_at,last_at,last_pages,last_mode)
                   VALUES(?,?,?,?,?)
                   ON CONFLICT(module) DO UPDATE SET
                     full_at=COALESCE(NULLIF(excluded.full_at,''), scan_marks.full_at),
                     last_at=excluded.last_at, last_pages=excluded.last_pages,
                     last_mode=excluded.last_mode""",
                (module, ts, ts, int(pages), mode),
            )
        else:
            self.execute(
                """INSERT INTO scan_marks(module,full_at,last_at,last_pages,last_mode)
                   VALUES(?,?,?,?,?)
                   ON CONFLICT(module) DO UPDATE SET
                     last_at=excluded.last_at, last_pages=excluded.last_pages,
                     last_mode=excluded.last_mode""",
                (module, "", ts, int(pages), mode),
            )

    def has_full_scan(self, module: str) -> bool:
        row = self.scan_mark(module)
        return bool(str(row.get("full_at") or "").strip())

    def create_scan_run(self, modules: list[str], details: bool, max_pages: int | None,
                        refresh: bool, resumed_from: int = 0, tab: str = "",
                        incremental: bool = False) -> int:
        options = {
            "modules": modules,
            "details": bool(details),
            "max_pages": max_pages,
            "refresh": bool(refresh),
        }
        if incremental:
            options["incremental"] = True
        if tab:
            options["tab"] = str(tab)
        cur = self.execute(
            """INSERT INTO scan_runs(module,state,message,options_json,resumed_from,started_at)
               VALUES(?,?,?,?,?,?)""",
            (",".join(modules), "running", "准备开始", json_dumps(options), int(resumed_from), now_str()),
        )
        return int(cur.lastrowid)

    def finish_scan_run(self, run_id: int, state: str, found: int, new_count: int,
                        updated_count: int, message: str) -> None:
        self.execute(
            """UPDATE scan_runs SET state=?,found=?,new_count=?,updated_count=?,message=?,finished_at=?
               WHERE id=?""",
            (state, int(found), int(new_count), int(updated_count), message, now_str(), int(run_id)),
        )

    def mark_interrupted_scan_runs(self) -> None:
        self.execute(
            "UPDATE scan_runs SET state='interrupted',message='程序重启前扫描未完成',finished_at=? "
            "WHERE state='running'",
            (now_str(),),
        )

    def list_scan_runs(self, limit: int = 50, group: str = "") -> list[dict]:
        rows = self.query("SELECT * FROM scan_runs ORDER BY id DESC LIMIT ?", (int(limit),))
        out = []
        for row in rows:
            item = dict(row)
            try:
                item["options"] = json.loads(item.pop("options_json", "{}") or "{}")
            except Exception:
                item["options"] = {}
            out.append(item)
        if group:
            allowed = set(modules_in_group(group))
            out = [
                item for item in out
                if allowed & set((item.get("options") or {}).get("modules") or [])
            ]
        return out

    def get_scan_run(self, run_id: int) -> dict | None:
        for item in self.list_scan_runs(500):
            if int(item["id"]) == int(run_id):
                return item
        return None

    def recent_activity(self, limit: int = 20, group: str = "",
                        offset: int = 0, q: str = "") -> list[dict]:
        table = self._scope_table(group)
        where = ["e.state='done'", "e.downloaded_at IS NOT NULL"]
        params: list[Any] = []
        q = (q or "").strip()
        if q:
            where.append("(d.title LIKE ? OR d.site_id LIKE ?)")
            like = f"%{q}%"
            params.extend([like, like])
        rows = self.query(
            f"""SELECT e.downloaded_at, e.ep, e.file_size, e.file_path,
                   d.id AS drama_id, d.title, d.site_id, d.module
               FROM episodes e JOIN {table} d ON d.id=e.drama_id
               WHERE {' AND '.join(where)}
               ORDER BY e.downloaded_at DESC, e.ep DESC
               LIMIT ? OFFSET ?""",
            params + [max(1, int(limit)), max(0, int(offset))],
        )
        return [dict(r) for r in rows]

    def recent_activity_count(self, group: str = "", q: str = "") -> int:
        table = self._scope_table(group)
        where = ["e.state='done'", "e.downloaded_at IS NOT NULL"]
        params: list[Any] = []
        q = (q or "").strip()
        if q:
            where.append("(d.title LIKE ? OR d.site_id LIKE ?)")
            like = f"%{q}%"
            params.extend([like, like])
        row = self.query_one(
            f"""SELECT COUNT(*) AS n FROM episodes e JOIN {table} d ON d.id=e.drama_id
                WHERE {' AND '.join(where)}""",
            params,
        )
        return int(row["n"] or 0) if row else 0

