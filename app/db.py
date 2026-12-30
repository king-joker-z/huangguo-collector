"""SQLite 数据层：剧集、分集、标签、下载任务。"""
from __future__ import annotations

import copy
import functools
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
# 统计缓存：数据变更后才重算，且两次重算至少间隔这么久（避免高频轮询在 NAS 上打满核）。
STATS_REFRESH_MIN_SECONDS = 30.0


def _write_gated(method):
    """D1：给「直接用 self.conn 写库」的方法加写者门闸。

    这些方法没有走 ``execute()``，若不加门闸，它们的写会并进别的线程正在开的
    事务里、随对方回滚一起丢。装饰器保证：先拿 ``_write_lock`` 再进方法体
    （方法体内再拿 ``self.lock``，锁序固定）；事务内（同线程）重入不加锁。
    """
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        if self._txn_depth_local():
            return method(self, *args, **kwargs)
        if not self._write_lock.acquire(timeout=self.WRITE_WAIT_SECONDS):
            logger.warning(
                "写入门闸等待超时：%s 等待 %.1fs 未取得写锁，放弃本次写入",
                method.__name__, self.WRITE_WAIT_SECONDS,
            )
            raise TimeoutError(
                f"写入门闸等待超时：{method.__name__} 等待 "
                f"{self.WRITE_WAIT_SECONDS:.1f}s 仍未取得写锁"
            )
        try:
            return method(self, *args, **kwargs)
        finally:
            self._write_lock.release()

    return wrapper

SCHEMA = """
CREATE TABLE IF NOT EXISTS dramas (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    -- A01：site_id 只在同一来源内唯一。跨来源同 ID（如黄果 10010 与野果 10010）
    -- 是两部不同的剧，必须各占一行；以前的全局 UNIQUE 会把后者合并进前者。
    -- 适配器手工加的前缀（yeguo_ / yz_drama_ 等）保持原样，db 层不再另加前缀，
    -- 避免出现 yeguo_yeguo_ 之类的双重前缀。
    site_id TEXT NOT NULL,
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
    excluded INTEGER DEFAULT 0,
    -- A01：表级约束必须放在全部列定义之后（否则 SQLite 报 no such column）。
    UNIQUE(source, site_id)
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
CREATE INDEX IF NOT EXISTS idx_dramas_site_id ON dramas(site_id);
CREATE INDEX IF NOT EXISTS idx_dramas_source_site ON dramas(source, site_id);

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
    video_sources TEXT NOT NULL DEFAULT 'tagged',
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
-- 字幕按文件去重：WHERE video_path=? AND state IN('queued','running')，避免每次入队全表扫。
CREATE INDEX IF NOT EXISTS idx_subtitle_jobs_video_state ON subtitle_jobs(video_path, state);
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


def dedup_partition_key(row: Any) -> Any:
    """A05：同名去重的分组键是 (title_key, 年份)，不是只看标题。

    同名不同年份（不同季 / 重拍 / 同名不同作品）不判重复；年份为空的行自成
    一组，只与同样无年份的行比较——宁可漏合并，不可错合并。
    返回值是年份（int）或 None（无年份）。
    """
    try:
        year = row["year"]
    except Exception:
        year = None
    if year is None or year == "":
        return None
    try:
        return int(year)
    except (TypeError, ValueError):
        return None


def _credible_total(old_total: int, new_total: int, episode_count: int = 0) -> int:
    """A02：新集数可信时取新值（允许收缩），而不是永远取 max。

    - 新值 <= 0：不可信（解析失败 / 字段缺失），保留旧值；
    - 新值 >= 旧值：取新值；
    - 新值 < 旧值：站点纠正集数 / 合并季 / 误抓数字被修正时收缩。
      详情带了完整分集表（episode_count 与新值一致）时最可信；卡片只有
      总集数字时也允许收缩——卡片总集就是站点当前展示的集数，长期虚高
      的代价（进度永远不到 100%、幽灵分集反复入队失败）更大。
      极端误抓（如把推荐位数字当集数）仍可能误缩，靠分集清理只删
      从未下载过的分集兜底，已下载的分集永远保留。
    """
    old_total = int(old_total or 0)
    new_total = int(new_total or 0)
    if new_total <= 0:
        return old_total
    return new_total


class _ReadConnRegistry:
    """C1：只读连接登记簿。

    只读连接是线程局部的，但关闭必须能跨线程做：测试里常见的写法是
    ``db.conn.close()`` 之后立刻删临时目录，而建过只读连接的线程（例如
    统计刷新线程）可能早已跑完、连接还挂在 registry 里，Windows 下就会
    因为文件占用删不掉。所以统一登记，主连接 close 时一并关掉。

    P0 修复：登记簿加上限并做 LRU 淘汰。临时线程池（扫描/详情/标签）每次
    换一批线程都会新建连接，如果只登记不回收，十几万本的大库会累积上万条
    SQLite 连接，先把 NAS 的 fd 上限打爆。淘汰时只关「当前没人用」的连接；
    被淘汰线程下次查询发现锁已不在登记簿，会重建连接（见 ``_read_conn``）。
    """

    MAX_CONNS = 128

    def __init__(self, max_conns: int = MAX_CONNS) -> None:
        self._lock = threading.Lock()
        # 连接 -> [互斥锁, 最近使用时间]。close_all 必须等「别的线程正在这条
        # 连接上跑的语句」结束再关，否则边执行边 close 在 Windows 上会直接
        # 把进程打成 STATUS_ACCESS_VIOLATION（实测统计刷新线程撞上关闭）。
        self._conns: dict[sqlite3.Connection, list] = {}
        self._max_conns = max(0, int(max_conns or 0))
        self._closed = False

    @property
    def closed(self) -> bool:
        return self._closed

    def add(self, conn: sqlite3.Connection) -> tuple[bool, sqlite3.Connection | None]:
        """登记新连接，返回 ``(是否登记成功, 被淘汰的连接)``。

        登记失败时调用方负责关掉这条连接。被淘汰的连接已经移出登记簿，
        调用方可以在锁外安全关闭。
        """
        evicted: sqlite3.Connection | None = None
        with self._lock:
            if self._closed:
                return False, None
            if self._max_conns and len(self._conns) >= self._max_conns:
                # 按最近使用时间从旧到新找一条空闲连接。拿不到锁说明正在查询，
                # 跳过它换下一条，不能把正在跑的连接关掉。
                for candidate, entry in sorted(
                    self._conns.items(), key=lambda item: item[1][1]
                ):
                    clock = entry[0]
                    if not clock.acquire(blocking=False):
                        continue
                    try:
                        self._conns.pop(candidate, None)
                        evicted = candidate
                    finally:
                        clock.release()
                    break
                if evicted is None:
                    # 全都在忙：拒绝新连接，调用方回退主连接，宁可慢也不无限涨。
                    return False, None
            self._conns[conn] = [threading.Lock(), time.monotonic()]
            return True, evicted

    def lock_for(self, conn: sqlite3.Connection) -> threading.Lock | None:
        """取这条连接的互斥锁（执行语句时必须持有），同时刷新 LRU 时间。"""
        with self._lock:
            entry = self._conns.get(conn)
            if entry is None:
                return None
            entry[1] = time.monotonic()
            return entry[0]

    def forget(self, conn: sqlite3.Connection) -> threading.Lock | None:
        with self._lock:
            entry = self._conns.pop(conn, None)
            return entry[0] if entry else None

    def close_all(self) -> None:
        with self._lock:
            self._closed = True
            items = [(conn, entry[0]) for conn, entry in self._conns.items()]
            self._conns.clear()
        for conn, conn_lock in items:
            # 拿不到锁说明有语句正在跑：宁可不关（交给 GC）也不能并发 close。
            if not conn_lock.acquire(timeout=5):
                logger.warning("只读连接仍在使用，跳过强制关闭")
                continue
            try:
                conn.close()
            except Exception:  # 已关闭 / 状态异常，都不该影响主流程
                pass
            finally:
                conn_lock.release()


class _MainConnection(sqlite3.Connection):
    """C1：主连接。``close()`` 时连带关闭所有只读连接。

    运行时代码与测试都习惯直接 ``db.conn.close()``，只读连接必须跟着关，
    否则文件句柄泄漏（Windows 下临时目录删不掉、备份重命名失败）。
    """

    read_registry: _ReadConnRegistry | None = None
    db_lock = None

    def close(self) -> None:
        registry = getattr(self, "read_registry", None)
        # 关主连接必须和「正在跑的查询」互斥：后台统计刷新线程用 self.lock 保护
        # 主连接上的查询，直接 db.conn.close() 不拿这把锁的话，会出现边查边关，
        # Windows 上直接是访问违例（faulthandler 实测）。RLock 可重入，
        # Database.close() 持锁再进到这里不会自锁。
        lock = getattr(self, "db_lock", None)
        if lock is None:
            if registry is not None:
                registry.close_all()
            super().close()
            return
        with lock:
            if registry is not None:
                registry.close_all()
            super().close()


class Database:
    def __init__(self, path=DB_PATH) -> None:
        self.lock = threading.RLock()
        self._scope_views: set[str] = set()
        self._stats_lock = threading.Lock()
        self._stats_cache: dict[str, tuple[float, dict]] = {}
        self._stats_refreshing: set[str] = set()
        # 统计改为「按变更失效」：epoch 每次写入自增，缓存记录它基于哪个 epoch。
        # 空闲（无写入、无下载任务）时 epoch 不变且无活跃任务 → 绝不后台重算，
        # 这是 NAS 大库上空载仍占 30% CPU 的主要来源（旧实现每 2 秒无条件重算）。
        self._stats_epoch = 0
        self._stats_built_epoch: dict[str, int] = {}
        self._stats_last_refresh: dict[str, float] = {}
        self._overview_refreshing = False
        # 对外暴露库文件路径：HLS 签名密钥、敏感设置迁移备份都要按库所在目录定位。
        self.path = str(path)
        try:
            path_obj = Path(path)
            self._overview_file = path_obj.parent / "cache" / "overview.json" if str(path_obj) != ":memory:" else None
            self._stats_file = path_obj.parent / "cache" / "stats.json" if str(path_obj) != ":memory:" else None
        except (TypeError, ValueError):
            self._overview_file = None
            self._stats_file = None
        # C1：只读连接。单连接 + 单把 lock 的写法让读也被串行化，WAL 的并发读优势
        # 完全没用上（一个慢聚合查询就能把所有页面请求堵住）。这里给读路径开
        # 线程局部的只读连接：``mode=ro`` 保证写不进去，``query_only=1`` 双保险。
        # 内存库（:memory:）没有可共享的文件，直接不启用。
        self._read_uri = self._make_readonly_uri(path)
        self._read_local = threading.local()
        self._read_registry = _ReadConnRegistry()
        self.conn = sqlite3.connect(str(path), check_same_thread=False, timeout=60,
                                    factory=_MainConnection)
        self.conn.read_registry = self._read_registry
        # 让主连接 close 时能等到在跑的查询结束，见 _MainConnection.close。
        self.conn.db_lock = self.lock
        self.conn.row_factory = sqlite3.Row
        self._txn_depth = 0
        # A06：事务深度是线程局部的（每个线程自己的嵌套层数），事务是否
        # 正在进行是全局的（任何线程的事务进行中时，别的线程不得提前提交）。
        self._txn_local = threading.local()
        self._txn_lock = threading.RLock()
        self._txn_state_lock = threading.Lock()
        self._txn_active = 0
        # D1（模块隔离）：写者门闸（独立于 self.lock 的一把 RLock）。
        # 单连接下事务不会自动隔离——任何线程的写都可能并进别人正在开的事务，
        # 对方回滚时这些「已经返回成功」的写会被静默丢掉（字幕重复认领、进度
        # 错乱都由此而来）。所以事务整段持有这把门闸；其它线程的写要拿门闸，
        # 只能等事务结束，绝不会并进去；事务线程自己的写是重入的。
        # 读（query/query_one）只拿 self.lock、不拿门闸，所以事务进行中读仍能
        # 插空执行（保住 A06 的「扫描不卡读」）。锁序固定为「先门闸后 self.lock」。
        self._write_lock = threading.RLock()
        self.WRITE_WAIT_SECONDS = 30.0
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
            # A01：旧库 dramas.site_id 是全局 UNIQUE，新库是 (source, site_id)。
            # 必须在其它初始化逻辑之前迁移，否则后续写入仍会把跨来源同 ID 合并。
            self._migrate_site_id_unique()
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
            if "video_sources" not in creator_columns:
                # 演员订阅采集哪些视频列表：tagged（标记）/ upload（上传）/ both。
                # 老订阅默认 tagged，与升级前只扫 /videos 的行为一致。
                self.conn.execute(
                    "ALTER TABLE creator_subs ADD COLUMN video_sources TEXT NOT NULL DEFAULT 'tagged'"
                )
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
        # C2：再把上次的统计快照读回缓存，首屏不必等全量重算。
        self._load_stats_snapshot()

    # ------------------------------------------------------- A01 迁移：site_id 按来源唯一
    def _migrate_site_id_unique(self) -> dict:
        """把旧库 ``dramas.site_id`` 全局 UNIQUE 迁移为 ``UNIQUE(source, site_id)``。

        向后兼容，须在 ``__init__`` 持锁期间调用（此时还没有外层事务）。

        - 已迁移（新 SCHEMA 建的库）：什么都不做。
        - 旧库：重建 dramas 表（保留全部行与 id；episodes / tasks /
          subscriptions 按 drama_id 外键关联，id 不变即记录不丢）。
        - 精确重复 ``(source, site_id)``（旧约束下本不应出现，但手工导入 /
          约束被绕过时可能出现）：保留第一行，其余行改名
          ``<site_id>__dup<drama_id>``，绝不静默删行；改名后逐行记日志。
        - 跨来源同 ``site_id``（如黄果 10010 与野果 10010）：迁移后本来就
          是合法的两行，原样保留，不改名、不合并。
        - 适配器前缀（yeguo_ / yz_drama_ 等）是 site_id 的一部分，原样保留，
          迁移不加、也不剥前缀。
        返回 ``{"migrated": bool, "renamed": [...], "cross_source_rows": int}``。
        """
        self.last_site_id_migration: dict = {
            "migrated": False, "renamed": [], "cross_source_rows": 0,
        }
        row = self.conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='dramas'"
        ).fetchone()
        if not row or not row[0]:
            return self.last_site_id_migration
        compact = re.sub(r"\s+", "", str(row[0]).lower())
        if "unique(source,site_id)" in compact:
            return self.last_site_id_migration
        cols = list(self.conn.execute("PRAGMA table_info(dramas)").fetchall())
        if not cols:
            return self.last_site_id_migration
        col_names = [str(c["name"]) for c in cols]
        if "source" not in col_names:
            self.conn.execute(
                "ALTER TABLE dramas ADD COLUMN source TEXT DEFAULT 'huangguo'"
            )
            self.conn.execute(
                "UPDATE dramas SET source='huangguo' WHERE source IS NULL OR source=''"
            )
            cols = list(self.conn.execute("PRAGMA table_info(dramas)").fetchall())
            col_names = [str(c["name"]) for c in cols]
        # 精确重复：同一 (source, site_id) 出现多次时，只改名，不删行。
        renamed: list[dict] = []
        dup_groups = list(self.conn.execute(
            "SELECT source, site_id, GROUP_CONCAT(id) AS ids, COUNT(*) AS n "
            "FROM dramas GROUP BY source, site_id HAVING COUNT(*)>1"
        ).fetchall())
        for group in dup_groups:
            ids = sorted(int(x) for x in str(group["ids"] or "").split(",") if x.strip())
            if len(ids) < 2:
                continue
            for drama_id in ids[1:]:
                base = str(group["site_id"] or "")
                candidate = f"{base}__dup{drama_id}"
                suffix = 2
                while self.conn.execute(
                    "SELECT 1 FROM dramas WHERE source=? AND site_id=?",
                    (group["source"], candidate),
                ).fetchone():
                    candidate = f"{base}__dup{drama_id}_{suffix}"
                    suffix += 1
                self.conn.execute(
                    "UPDATE dramas SET site_id=? WHERE id=?", (candidate, drama_id)
                )
                renamed.append({
                    "drama_id": drama_id, "source": str(group["source"]),
                    "old_site_id": base, "new_site_id": candidate,
                })
                logger.warning(
                    "A01 迁移：精确重复 (source=%s, site_id=%s) 的剧集 #%s 改名为 %s（保留该行）",
                    group["source"], base, drama_id, candidate,
                )
        cross_row = self.conn.execute(
            "SELECT COUNT(*) AS n FROM ("
            "SELECT site_id FROM dramas GROUP BY site_id HAVING COUNT(DISTINCT source)>1)"
        ).fetchone()
        cross_source_rows = int((cross_row and cross_row["n"]) or 0)
        # 重建表：列定义取自 PRAGMA（旧库列集合可能少于新 SCHEMA，照抄最稳妥），
        # 唯一约束改为 (source, site_id)。
        col_defs: list[str] = []
        for col in cols:
            name = str(col["name"])
            ctype = str(col["type"] or "TEXT")
            pk = int(col["pk"] or 0)
            notnull = int(col["notnull"] or 0)
            dflt = col["dflt_value"]
            parts = [f'"{name}" {ctype}']
            if pk and ctype.upper() == "INTEGER":
                parts.append("PRIMARY KEY AUTOINCREMENT")
            elif pk:
                parts.append("PRIMARY KEY")
            elif notnull:
                parts.append("NOT NULL")
            if dflt is not None:
                parts.append(f"DEFAULT {dflt}")
            col_defs.append(" ".join(parts))
        col_defs.append("UNIQUE(source, site_id)")
        col_list = ", ".join(f'"{name}"' for name in col_names)
        try:
            self.conn.execute("PRAGMA foreign_keys=OFF")
            self.conn.execute("DROP TRIGGER IF EXISTS trg_dramas_modules_ins")
            self.conn.execute("DROP TRIGGER IF EXISTS trg_dramas_modules_upd")
            # visible_dramas 视图引用 dramas：不先 DROP 它，DROP TABLE /
            # RENAME 时 SQLite 会因视图悬空而报错（真实旧库必有此视图，
            # 只含 SCHEMA 的测试库没有——这是之前全量测试在 collection
            # 阶段失败的原因）。__init__ 随后会重建该视图。
            self.conn.execute("DROP VIEW IF EXISTS visible_dramas")
            self.conn.execute(
                f"CREATE TABLE dramas_migrated ({', '.join(col_defs)})"
            )
            self.conn.execute(
                f"INSERT INTO dramas_migrated ({col_list}) SELECT {col_list} FROM dramas"
            )
            self.conn.execute("DROP TABLE dramas")
            self.conn.execute("ALTER TABLE dramas_migrated RENAME TO dramas")
            # 索引 / 触发器 / 视图随旧表一起被删掉，重新执行 SCHEMA 补回
            # （CREATE TABLE IF NOT EXISTS 不会动已有的表）。
            self.conn.executescript(SCHEMA)
            self.conn.execute("PRAGMA foreign_keys=ON")
            bad_fk = list(self.conn.execute("PRAGMA foreign_key_check").fetchall())
            if bad_fk:
                logger.warning("A01 迁移后外键检查发现 %d 条异常：%s", len(bad_fk), bad_fk[:5])
            self.conn.commit()
        except sqlite3.DatabaseError:
            try:
                self.conn.execute("PRAGMA foreign_keys=ON")
                self.conn.rollback()
            except sqlite3.DatabaseError:
                pass
            raise
        self.last_site_id_migration = {
            "migrated": True, "renamed": renamed,
            "cross_source_rows": cross_source_rows,
        }
        logger.info(
            "A01 迁移完成：dramas.site_id 已改为 (source, site_id) 唯一；"
            "精确重复改名 %d 行，跨来源同 site_id 保留 %d 组",
            len(renamed), cross_source_rows,
        )
        return self.last_site_id_migration

    def close(self) -> None:
        """关闭数据库连接（第二道防线）。

        持 ``self.lock`` 再关连接，使关库与正在执行的查询互斥：若某线程
        正持锁在 ``query_one`` / ``execute`` 里做 sqlite3 调用，close()
        会等它做完再关，不会在查询中途关掉正在使用的连接。注意这只是
        兜底——真正的安全仍靠各管理器先停线程再关库（例如
        ``SubtitleManager.stop()`` 会 join worker）；只调 close() 而不
        停线程时，之后再有查询仍会因连接已关而报错，但不会段错误。
        """
        with self.lock:
            # C1：只读连接是线程局部的，必须在这里一并关掉，否则句柄泄漏。
            try:
                self._read_registry.close_all()
            except Exception:
                pass
            try:
                self.conn.close()
            except Exception:
                pass

    # ------------------------------------------------------------------ basic
    @contextmanager
    def _write_turn(self):
        """写者门闸（D1）：事务进行中时，其它线程的单条写必须等待。

        同线程在 ``transaction()`` 内部写时直接重入，不重复加锁。
        等待超过 ``WRITE_WAIT_SECONDS`` 说明出现了跨线程依赖：以前会「告警后
        放行」，让这条写并进别人的事务里（对方一回滚就静默丢数据，且会让
        SQLite 读锁长时间堆积）。现在改为抛 ``TimeoutError``，把问题暴露成
        可见的错误，而不是用一致性换可用性。
        """
        if self._txn_depth_local():
            yield
            return
        if not self._write_lock.acquire(timeout=self.WRITE_WAIT_SECONDS):
            logger.warning(
                "等待数据库写入门闸超过 %.0fs，放弃本次写操作（不再降级放行）",
                self.WRITE_WAIT_SECONDS,
            )
            raise TimeoutError(
                f"等待数据库写入门闸超过 {self.WRITE_WAIT_SECONDS:.1f}s，未执行本次写操作"
            )
        try:
            yield
        finally:
            self._write_lock.release()

    def execute(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        # D1：写操作必须过一次门闸，不能并进别的线程正在开的事务。
        with self._write_turn():
            with self.lock:
                cur = self.conn.execute(sql, tuple(params))
                self._txn_checkpoint()
                self._commit()
                return cur

    def _txn_depth_local(self) -> int:
        return int(getattr(self._txn_local, "depth", 0) or 0)

    def _txn_checkpoint(self) -> None:
        """C4：长事务按小批提交，避免整段持写锁把写路径堵死。

        只有调用方显式用 ``transaction(batch_size=N)`` 时才生效；默认事务仍
        是「退出时一次提交、异常整段回滚」，语义完全不变。

        注意代价：批提交后，之前批次的数据已经落盘，中途异常只回滚当前这一
        批。所以只能在「每条写互不依赖、失败重跑幂等」的批量场景用（例如
        字幕批量入队），需要整段原子性的场景（每页卡片入库）绝不能开。
        """
        limit = int(getattr(self._txn_local, "batch", 0) or 0)
        if not limit or self._txn_depth_local() != 1:
            return
        count = int(getattr(self._txn_local, "writes", 0) or 0) + 1
        self._txn_local.writes = count
        if count % limit:
            return
        with self.lock:
            try:
                self.conn.commit()
            except sqlite3.DatabaseError as exc:
                logger.warning("长事务批提交失败（下一批继续尝试）：%s", exc)

    def _commit(self) -> None:
        """批量事务内不逐条提交，退出 transaction() 时一次性提交。

        A06：内部写方法一律走这里，不要直接调 ``conn.commit()``——直接
        commit 会打穿外层 transaction()，让“每页一个事务”变成逐条提交，
        页内失败也无法整体回滚。事务进行中（本线程或其它线程）时不提交。
        D1：提交也要过写者门闸——否则可能把别的线程正在开的事务一起提交。
        """
        if self._txn_depth_local():
            return
        if not self._write_lock.acquire(timeout=self.WRITE_WAIT_SECONDS):
            logger.warning("写入门闸等待超时，跳过本次提交（等下一批写一起提交）")
            return
        try:
            with self._txn_state_lock:
                if self._txn_active:
                    return
            self.conn.commit()
        finally:
            self._write_lock.release()

    @contextmanager
    def transaction(self, batch_size: int = 0):
        """把一批写操作包进一个事务：扫描入库每页几百条 UPDATE 不再逐条提交。

        C4：``batch_size`` 为 0（默认）时行为与以前完全一致——退出时一次提交、
        异常整段回滚。传了 ``batch_size`` 则是「长事务小批提交」：每写满
        ``batch_size`` 条就提交一次，避免几千条的一整段一直占着写者门闸
        （旧实现里几千条字幕入队会持锁十几秒，期间所有写操作都在排队）。
        这种模式下前面已提交的批次是持久的，中途异常只回滚当前批，因此只
        用于条目互不依赖的批量插入。

        D1：``yield`` 期间整段持有写者门闸 ``_write_lock``（读不拿它）。
        其它线程的 ``transaction()``、单条 ``execute``、以及所有直接写库的
        方法都要先过门闸，因此绝不会并入本事务、也不会在本事务回滚时跟着
        一起被抹掉——这正是修复「扫描页事务回滚把别的线程已返回成功的写
        一起丢掉」的关键；同时事务期间读仍能插空（不持 ``self.lock``）。
        异常从 ``with`` 块里抛出来时整页回滚；调用方自己吞掉单条错误时，
        只提交成功的那部分——扫描想让“页内失败回滚该页”，就不要在页内
        吞异常，改用 ``upsert_cards_page(atomic=True)``。
        """
        if self._txn_depth_local():
            # 同线程嵌套：沿用外层事务，不重复加锁 / 提交。
            self._txn_local.depth = self._txn_depth_local() + 1
            try:
                yield
            finally:
                self._txn_local.depth = self._txn_depth_local() - 1
            return
        # D1：整段持有写者门闸，其它线程的单条写只能等、不能并进本事务。
        with self._write_lock:
            with self._txn_state_lock:
                self._txn_active += 1
            self._txn_local.depth = 1
            self._txn_local.batch = max(0, int(batch_size or 0))
            self._txn_local.writes = 0
            try:
                yield
            except BaseException:
                with self.lock:
                    try:
                        self.conn.rollback()
                    except sqlite3.DatabaseError:
                        pass
                raise
            else:
                with self.lock:
                    self.conn.commit()
            finally:
                self._txn_local.depth = 0
                self._txn_local.batch = 0
                self._txn_local.writes = 0
                with self._txn_state_lock:
                    self._txn_active -= 1

    @staticmethod
    def _make_readonly_uri(path) -> str | None:
        """C1：把库文件路径转成 ``file:...?mode=ro`` 的只读 URI。

        返回 None 表示无法/不需要只读连接（内存库、路径异常）。
        """
        text = str(path)
        if not text or text == ":memory:" or text.startswith("file:"):
            return None
        try:
            posix = Path(text).absolute().as_posix()
        except (TypeError, ValueError, OSError):
            return None
        # 显式 mode=ro：即使上层的 query_only 判断被绕过，文件级也只允许读。
        # Windows 下 URI 形如 file:D:/data/app.db?mode=ro，SQLite 直接认这种写法。
        return "file:" + posix + "?mode=ro"

    def _read_conn(self) -> sqlite3.Connection | None:
        """C1：取本线程的只读连接（懒建；不可用时返回 None 表示回退主连接）。"""
        if self._read_uri is None or self._read_registry.closed:
            return None
        conn = getattr(self._read_local, "conn", None)
        if conn is not None:
            conn_lock = self._read_registry.lock_for(conn)
            if conn_lock is not None:
                self._read_local.lock = conn_lock
                return conn
            # 两条路径会走到这里：线程结束前主动 close；或 registry 满 128 条
            # 被 LRU 淘汰。旧句柄已经不在登记簿，关掉重建，绝不能继续用。
            try:
                conn.close()
            except Exception:
                pass
            self._read_local.conn = None
            self._read_local.lock = None
        try:
            conn = sqlite3.connect(self._read_uri, uri=True, timeout=5,
                                   check_same_thread=False)
            conn.row_factory = sqlite3.Row
            # query_only 是双保险：即使某条语句意外带了写，也会被拒绝而不是
            # 写进另一个连接的事务里。
            conn.execute("PRAGMA query_only=1")
            conn.execute("PRAGMA busy_timeout=5000")
        except sqlite3.Error as exc:
            # 打不开（例如网络盘不支持 WAL 共享内存）就永久关掉这条优化路径：
            # 宁可慢一点，也不能因为优化让功能坏掉。
            logger.warning("只读连接不可用，读操作全部回退主连接：%s", exc)
            self._read_uri = None
            return None
        registered, evicted = self._read_registry.add(conn)
        if evicted is not None:
            try:
                evicted.close()
            except Exception:
                pass
        if not registered:
            try:
                conn.close()
            except Exception:
                pass
            return None
        self._read_local.conn = conn
        self._read_local.lock = self._read_registry.lock_for(conn)
        return conn

    def close_thread_read_conn(self) -> None:
        """关闭当前线程的只读连接（线程池 worker 退出前调用，防登记簿膨胀）。

        注意只关只读连接，不动主连接；线程下次再查询会重新懒建一条。
        """
        conn = getattr(self._read_local, "conn", None)
        if conn is None:
            return
        self._read_local.conn = None
        self._read_local.lock = None
        conn_lock = self._read_registry.forget(conn)
        if conn_lock is None:
            # 已被 LRU 淘汰/登记簿关闭：句柄可能已关，直接再关一次是幂等的。
            try:
                conn.close()
            except Exception:
                pass
            return
        if conn_lock.acquire(timeout=2.0):
            try:
                conn.close()
            except Exception:
                pass
            finally:
                conn_lock.release()
        # 拿不到锁说明有语句在跑（同线程通常不会发生）：交给 GC，不并发 close。

    def _readonly_sql_ok(self, sql: str) -> bool:
        """C1：判断这条读能否走只读连接（不能判准就一律回退主连接）。

        只读连接是**另一条连接**，它看不到主连接的私有状态，因此以下情况
        必须回退，否则会改变事务可见性语义或直接报 no such table：

        - 本线程正在事务中：事务内的读必须看到自己未提交的写；
        - 其它线程正在事务中：旧实现是单连接，这些读本来就能看到未提交数据，
          改走只读连接会从「看得到」静默变成「看不到」；
        - PRAGMA：本来就该读主连接的实际配置；
        - 临时表 / 临时视图（``scoped_*`` 分区视图只在主连接上创建）；
        - 非纯读语句（只放行 SELECT / WITH 开头的查询）。
        """
        if self._read_uri is None or self._read_registry.closed:
            return False
        if self._txn_depth_local() or self._txn_active:
            return False
        text = sql.lstrip()
        if not text[:6].upper().startswith(("SELECT", "WITH")):
            return False
        upper = text.upper()
        if "PRAGMA" in upper or "SQLITE_TEMP_MASTER" in upper or "TEMP." in upper:
            return False
        for name in self._scope_views:  # 分区临时视图只在主连接上
            if name in text:
                return False
        return True

    def _read_fetch(self, sql: str, params, one: bool):
        """C1：读路径统一入口。返回 (rows, ok)；ok=False 时调用方回退主连接。"""
        if not self._readonly_sql_ok(sql):
            return None, False
        conn = self._read_conn()
        if conn is None:
            return None, False
        # 执行期间必须持有这条连接的锁：主连接 close 时会在同一个锁上等语句
        # 结束再关，避免「边跑边关」把进程打崩。
        conn_lock = getattr(self._read_local, "lock", None)
        if conn_lock is None:
            return None, False
        try:
            with conn_lock:
                cur = conn.execute(sql, tuple(params))
                return (cur.fetchone() if one else list(cur.fetchall())), True
        except sqlite3.Error as exc:
            # 只读连接上看不到的对象（如判定逻辑没覆盖到的临时对象）不应该变成
            # 用户可见的失败：记日志后回退主连接再试一次，语义与旧实现一致。
            logger.debug("只读连接执行失败，回退主连接：%s", exc)
            return None, False

    def query(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        # 参数先固化成元组：只读连接失败时要拿同一份参数回主连接重试，
        # 否则传进来的生成器已被第一次执行消耗，重试会变成「无参数」查询。
        args = tuple(params or ())
        rows, ok = self._read_fetch(sql, args, False)
        if ok:
            return rows
        with self.lock:
            return list(self.conn.execute(sql, args).fetchall())

    def query_one(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Row | None:
        args = tuple(params or ())
        row, ok = self._read_fetch(sql, args, True)
        if ok:
            return row
        with self.lock:
            return self.conn.execute(sql, args).fetchone()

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
    def get_drama_by_site_id(
        self, site_id: str, source: str | None = None
    ) -> sqlite3.Row | None:
        """按 (source, site_id) 取剧集（A01）。

        ``source`` 为空时退回旧行为：按 site_id 取第一行（id 最小），供
        只知道 site_id 的旧调用方兼容；跨来源同 ID 时请务必传 source，
        否则可能取到另一个来源的同 ID 剧集。新增调用方请传 source。
        """
        if source:
            return self.query_one(
                "SELECT * FROM dramas WHERE site_id=? AND source=? ORDER BY id ASC",
                (str(site_id), str(source)),
            )
        return self.query_one(
            "SELECT * FROM dramas WHERE site_id=? ORDER BY id ASC", (str(site_id),)
        )

    def get_dramas_by_site_id(self, site_id: str) -> list[sqlite3.Row]:
        """A01：取全部与该 site_id 同 ID 的剧集（跨来源各一行）。"""
        return self.query(
            "SELECT * FROM dramas WHERE site_id=? ORDER BY source, id", (str(site_id),)
        )

    def get_drama(self, drama_id: int) -> sqlite3.Row | None:
        return self.query_one("SELECT * FROM dramas WHERE id=?", (drama_id,))

    @_write_gated
    def upsert_card(self, card: dict) -> tuple[int, bool, bool]:
        """写入列表卡片。返回 (drama_id, is_new, has_update)。

        A01：按 (source, site_id) 查找，跨来源同 ID 各占一行，不合并。
        A02：新集数可信时取新值（允许收缩），见 ``_credible_total``。
        A03：空值不覆盖已有元数据（标题 / 封面 / 评分 / 标签 / 简介等）。
        A04：主模块保持首次入库时的值，不随最后一次扫描改写；新模块只有
        在属于同一来源时才并入 modules_json，来源本身绝不被改写。
        A06：内部不再直接 ``conn.commit()``，走 ``_commit()``，外层
        ``transaction()`` 内不提前提交。
        """
        site_id = str(card["site_id"])
        source = str(card.get("source") or "huangguo")
        key = title_key(card.get("title") or "")
        total = int(card.get("total_ep") or 0)
        ts = now_str()
        with self.lock:
            row = self.conn.execute(
                "SELECT id,total_ep,detail_scraped_at,module,modules_json,source,title_key,"
                "title,url,cover_url,score,views,tags_json,badges_json "
                "FROM dramas WHERE site_id=? AND source=?",
                (site_id, source),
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
                self._commit()
                drama_id = int(cur.lastrowid)
                # 模块镜像由 trg_dramas_modules_* 触发器维护，这里只管排除标记。
                self._sync_drama_excluded(drama_id, commit=True)
                self.resolve_title_group(key)
                return drama_id, True, False

            try:
                modules = set(json.loads(row["modules_json"] or "[]"))
            except Exception:
                modules = set()
            # A04：只有属于同一来源的模块才并入集合。模块在 MODULES 里登记
            # 的来源与本条来源不一致时（如把野果模块的卡片写到黄果条目上），
            # 忽略该模块，不改主模块、不改来源，并记日志。
            card_module = str(card["module"])
            module_source = str(MODULES.get(card_module, {}).get("source") or "")
            if module_source and module_source != str(row["source"] or ""):
                logger.warning(
                    "A04：卡片模块 %s（来源 %s）与剧集 #%s 来源 %s 不一致，"
                    "忽略该模块，不改主模块/来源",
                    card_module, module_source, row["id"], row["source"],
                )
            else:
                modules.add(card_module)
            ordered = ordered_modules(modules)
            # A04：主模块保持首次入库时的值（row["module"]），不按固定顺序
            # 重选、不随最后一次扫描改写；分区设置与下载目录认主模块。
            primary = str(row["module"] or ordered[0])
            old_total = int(row["total_ep"] or 0)
            new_total = _credible_total(old_total, total)
            has_update = 1 if old_total > 0 and total > 0 and total != old_total else 0
            old_key = str(row["title_key"] or "")
            card_creator = str(card.get("creator_key") or "").strip()
            # A03：空则保留——逐字段取“新值非空则用新值，否则用旧值”。
            new_title = str(card.get("title") or "").strip()
            title = new_title or str(row["title"] or "")
            eff_key = title_key(title) if new_title else old_key
            new_url = str(card.get("url") or "").strip()
            url = new_url or str(row["url"] or "")
            new_cover = str(card.get("cover_url") or "").strip()
            cover_url = new_cover or str(row["cover_url"] or "")
            score = card.get("score") if card.get("score") is not None else row["score"]
            new_views = str(card.get("views") or "").strip()
            views = new_views or str(row["views"] or "")
            new_tags = card.get("tags")
            tags_json = (
                json_dumps(new_tags)
                if isinstance(new_tags, list) and new_tags
                else str(row["tags_json"] or "[]")
            )
            new_badges = card.get("badges")
            badges_json = (
                json_dumps(new_badges)
                if isinstance(new_badges, list) and new_badges
                else str(row["badges_json"] or "[]")
            )
            self.conn.execute(
                """UPDATE dramas SET module=?,modules_json=?,title_key=?,title=?,url=?,cover_url=?,score=?,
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
                    eff_key,
                    title,
                    url,
                    cover_url,
                    score,
                    new_total,
                    views,
                    tags_json,
                    badges_json,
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
            self.resolve_title_group(eff_key)
            if old_key and old_key != eff_key:
                self.resolve_title_group(old_key)
            return int(row["id"]), False, bool(has_update)

    def upsert_cards_page(self, cards: list[dict]) -> list[tuple[int, bool, bool]]:
        """A06：扫描“每页一个事务”的 db 层入口。

        整页卡片包进一个事务：任一卡片写入失败即抛异常、整页回滚，
        不会留下半页。调用方（scan.py）不要在页内吞掉单条错误再指望
        回滚——想逐条容错就不要用这个方法，改用逐条 ``upsert_card``。
        返回每张卡片的 ``upsert_card`` 结果。
        """
        results: list[tuple[int, bool, bool]] = []
        with self.transaction():
            for card in cards:
                results.append(self.upsert_card(card))
        return results

    @_write_gated
    def apply_detail(self, site_id: str, detail: dict, source: str | None = None) -> tuple[int, bool]:
        """写入详情页数据与分集。返回 (drama_id, has_update)。

        A01：``source`` 优先取显式参数，其次取 ``detail["source"]``；
        都没有时退回按 site_id 取第一行（旧调用方兼容，见
        ``get_drama_by_site_id``）。scan.py 的 ``_detail_one`` 目前只传
        site_id，跨来源同 ID 的详情在未传 source 时仍可能落到第一行——
        需要 scan 分队把 ``row["source"]`` 传进来（已在汇报里注明）。
        A02：总集数允许收缩；分集表完整时清理幽灵分集（只删从未下载过的）。
        A03：空值不覆盖已有元数据。
        A06：内部不再直接 ``conn.commit()``。
        """
        ts = now_str()
        eff_source = str(source or detail.get("source") or "").strip() or None
        with self.lock:
            if eff_source:
                row = self.conn.execute(
                    "SELECT id,total_ep,detail_scraped_at,title_key,title,views,duration,"
                    "description,cover_url,score,author,status_text,premiered,"
                    "duration_text,category_text,tags_json,year,notes "
                    "FROM dramas WHERE site_id=? AND source=?",
                    (str(site_id), eff_source),
                ).fetchone()
            else:
                row = self.conn.execute(
                    "SELECT id,total_ep,detail_scraped_at,title_key,title,views,duration,"
                    "description,cover_url,score,author,status_text,premiered,"
                    "duration_text,category_text,tags_json,year,notes "
                    "FROM dramas WHERE site_id=? ORDER BY id ASC",
                    (str(site_id),),
                ).fetchone()
            if row is None:
                raise KeyError(f"drama {site_id} not found")
            old_total = int(row["total_ep"] or 0)
            old_key = str(row["title_key"] or "")
            episodes = detail.get("episodes") or []
            incoming_total = int(detail.get("total_ep") or 0)
            if not incoming_total and episodes:
                incoming_total = len(episodes)
            new_total = _credible_total(old_total, incoming_total, len(episodes))
            incoming_title = str(detail.get("title") or row["title"] or "")
            key = title_key(incoming_title)
            # 集数增或减都是更新（收缩后进度才能到 100%，自动标签才触发）。
            has_update = old_total > 0 and incoming_total > 0 and incoming_total != old_total
            creator_key = str(detail.get("creator_key") or "").strip()
            detail_duration = int(detail.get("duration") or 0)
            if not detail_duration and episodes:
                detail_duration = int((episodes[0] or {}).get("duration") or 0)
            # A03：空则保留。
            def _keep(new_value: Any, old_value: Any) -> Any:
                if new_value is None:
                    return old_value
                if isinstance(new_value, str) and not new_value.strip():
                    return old_value
                return new_value

            new_tags = detail.get("tags")
            tags_json = (
                json_dumps(new_tags)
                if isinstance(new_tags, list) and new_tags
                else str(row["tags_json"] or "[]")
            )
            new_year = detail.get("year")
            year = new_year if new_year not in (None, 0, "") else row["year"]
            score = (
                detail.get("score") if detail.get("score") is not None else row["score"]
            )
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
                    _keep(detail.get("description"), row["description"]),
                    _keep(detail.get("cover_url"), row["cover_url"]),
                    score,
                    new_total,
                    _keep(detail.get("author"), row["author"]),
                    _keep(detail.get("status_text"), row["status_text"]),
                    _keep(detail.get("views"), row["views"]),
                    _keep(detail.get("premiered"), row["premiered"]),
                    _keep(detail.get("duration_text"), row["duration_text"]),
                    _keep(detail.get("category_text"), row["category_text"]),
                    detail_duration,
                    detail_duration,
                    tags_json,
                    year,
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
            if actors:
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
            # A02：幽灵分集清理。分集表完整（集数与新总集一致）时，删掉
            # 不在本次详情里的分集行；总集收缩时，删掉超出新总集的分集行。
            # 只删从未下载过的（state<>'done'），已下载的分集保留并记日志
            # 与备注，见 prune_ghost_episodes()。
            if episodes:
                incoming_eps = {int(ep["ep"]) for ep in episodes if ep.get("ep") is not None}
                complete = len(incoming_eps) >= new_total > 0
                self.prune_ghost_episodes(
                    int(row["id"]), total_ep=new_total,
                    known_eps=incoming_eps if complete else None,
                )
            elif new_total < old_total:
                self.prune_ghost_episodes(int(row["id"]), total_ep=new_total)
            self._sync_drama_excluded(int(row["id"]), commit=True)
            self.resolve_title_group(key)
            if old_key and old_key != key:
                self.resolve_title_group(old_key)
            return int(row["id"]), bool(has_update)

    @_write_gated
    def prune_ghost_episodes(
        self, drama_id: int, total_ep: int | None = None,
        known_eps: set[int] | None = None,
    ) -> dict:
        """A02：清理不存在的分集（幽灵分集）。

        只删除从未下载过的分集行（``state<>'done'`` 且无已下载文件）；
        已下载的分集即使超出新总集也保留，并在日志里说明，同时在
        dramas.notes 里追加一条备注（去重后只留一条），避免用户以为
        数据丢了。返回 ``{"deleted": [...], "kept_downloaded": [...]}``。
        ``known_eps`` 给出时：不在该集合里的分集也视为不存在；
        否则只清理超出 ``total_ep`` 的分集。
        """
        drama = self.get_drama(drama_id)
        if not drama:
            return {"deleted": [], "kept_downloaded": []}
        total = int(total_ep if total_ep is not None else drama["total_ep"] or 0)
        with self.lock:
            rows = list(self.conn.execute(
                "SELECT id,ep,state,file_path FROM episodes WHERE drama_id=?",
                (int(drama_id),),
            ).fetchall())
            deleted: list[int] = []
            kept: list[int] = []
            for ep_row in rows:
                ep_no = int(ep_row["ep"])
                beyond = total > 0 and ep_no > total
                unknown = known_eps is not None and ep_no not in known_eps
                if not (beyond or unknown):
                    continue
                if str(ep_row["state"] or "") == "done":
                    kept.append(ep_no)
                    continue
                self.conn.execute("DELETE FROM episodes WHERE id=?", (int(ep_row["id"]),))
                # 幽灵分集上挂着的排队任务一并清理，避免入队后下载不存在的集。
                self.conn.execute(
                    "DELETE FROM tasks WHERE drama_id=? AND ep=? "
                    "AND state IN ('queued','failed','canceled','paused')",
                    (int(drama_id), ep_no),
                )
                deleted.append(ep_no)
            if deleted:
                logger.info(
                    "A02：剧集 #%s 清理幽灵分集 %s（总集 %s，从未下载）",
                    drama_id, deleted, total,
                )
            if kept:
                note = (
                    f"保留已下载幽灵分集 {sorted(kept)}：站点总集数已缩至 {total}，"
                    "已下载文件未删除"
                )
                logger.warning("A02：剧集 #%s %s", drama_id, note)
                old_notes = str(drama["notes"] or "")
                if "保留已下载幽灵分集" not in old_notes:
                    new_notes = f"{old_notes}\n{note}".strip() if old_notes else note
                    self.conn.execute(
                        "UPDATE dramas SET notes=? WHERE id=?", (new_notes, int(drama_id))
                    )
            if deleted or kept:
                self._commit()
            return {"deleted": deleted, "kept_downloaded": kept}

    def resolve_title_group(self, key: str) -> None:
        """同名跨站点去重（仅短剧分区）。

        A05：去重键是 (title_key, 年份)，不是只看标题——同名不同年份
        （不同季 / 重拍）不判重复，各自可见。年份为空的行只与同样无年份
        的行比较。主版本不再只按集数选：手动指定 > 已下载集数 > 已订阅 >
        总集数 > 先入库；切换主版本时订阅迁移到新主版本（见
        ``_migrate_subscription_to_preferred``），扫描自动下载不再因
        “订阅留在隐藏版本上”而跳过主版本。
        欧美影视等非短剧分区不参与去重：同名影片各自展示，
        历史遗留的重复标记会在这一步被清除。
        """
        if not key:
            return
        rows = self.query(
            "SELECT d.id,d.module,d.modules_json,d.total_ep,d.manual_preferred,"
            "d.keep_separate,d.is_duplicate,d.year,"
            "(SELECT COUNT(*) FROM episodes e WHERE e.drama_id=d.id AND e.state='done') AS done_ep,"
            "(SELECT COUNT(*) FROM subscriptions s WHERE s.drama_id=d.id AND s.enabled=1) AS subscribed_flag "
            "FROM dramas d WHERE d.title_key=? "
            "ORDER BY keep_separate DESC, manual_preferred DESC, total_ep DESC, id ASC",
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
        # 按年份分区：不同年份互不去重。
        partitions: dict[Any, list] = {}
        for row in eligible:
            partitions.setdefault(dedup_partition_key(row), []).append(row)
        for partition_rows in partitions.values():
            self._resolve_dedup_partition(partition_rows)

    @staticmethod
    def _dedup_rank(row: Any) -> tuple:
        """A05 主版本排序键：手动 > 已下载集数 > 已订阅 > 总集数 > 先入库。

        以前只按总集数选主版本，已下载 50 集的版本会被只有 60 集标题的
        空版本顶掉。已下载集数是用户已投入的成果，最重；已订阅是明确
        意图，次之；总集数只是站点完整度。订阅排在总集数之前，但排在
        已下载之后——这样旧主版本被新版本在“已下载”上反超、主版本切换
        时，订阅才能通过 ``_migrate_subscription_to_preferred`` 跟过去。
        """
        return (
            int(row["manual_preferred"] or 0),
            int(row["done_ep"] or 0),
            int(row["subscribed_flag"] or 0),
            int(row["total_ep"] or 0),
            -int(row["id"] or 0),
        )

    def _resolve_dedup_partition(self, eligible: list) -> None:
        """解析一个 (title_key, 年份) 分区内的主版本与重复标记。"""
        if len(eligible) == 1:
            row = eligible[0]
            self.execute(
                "UPDATE dramas SET duplicate_of=0,is_duplicate=0 "
                "WHERE id=? AND (duplicate_of<>0 OR is_duplicate<>0)",
                (int(row["id"]),),
            )
            return
        kept = [row for row in eligible if int(row["keep_separate"] or 0)]
        non_kept = [row for row in eligible if not int(row["keep_separate"] or 0)]
        manual = next((row for row in eligible if int(row["manual_preferred"] or 0)), None)
        ranked = sorted(non_kept, key=self._dedup_rank, reverse=True)
        # 手动保留的版本可以同时显示；如果保留的是当前主版本，不要再把其他版本
        # 提升为可见；如果保留的是隐藏版本，则原主版本继续显示。
        if manual:
            preferred = manual
        elif any(int(row["is_duplicate"] or 0) == 0 for row in kept):
            preferred = next(row for row in kept if int(row["is_duplicate"] or 0) == 0)
        elif ranked:
            preferred = ranked[0]
        elif kept:
            preferred = sorted(kept, key=self._dedup_rank, reverse=True)[0]
        else:
            preferred = eligible[0]
        # A05：主版本切换前记下旧主版本，切换后把订阅迁过去。
        old_preferred = next(
            (row for row in eligible
             if int(row["is_duplicate"] or 0) == 0 and not int(row["keep_separate"] or 0)),
            None,
        )
        old_preferred_id = int(old_preferred["id"]) if old_preferred is not None else 0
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
        if old_preferred_id and old_preferred_id != int(preferred["id"]):
            self._migrate_subscription_to_preferred(old_preferred_id, int(preferred["id"]))

    def _migrate_subscription_to_preferred(self, old_id: int, new_id: int) -> None:
        """A05：订阅跟随主版本走。

        旧主版本上的订阅移到新主版本；新主版本已有订阅时合并（enabled /
        auto_download 取并集，quality 优先用新主版本的），旧订阅行删除，
        避免同一部剧出现两份订阅、自动下载走错版本。下载记录与分集行
        不迁移（它们按 drama_id + 集号挂接，集号在不同版本间未必一一对应，
        强行迁移会张冠李戴——见汇报）。
        """
        old_sub = self.get_subscription(int(old_id))
        if not old_sub:
            return
        new_sub = self.get_subscription(int(new_id))
        if new_sub is None:
            self.execute(
                "UPDATE subscriptions SET drama_id=?,updated_at=? WHERE drama_id=?",
                (int(new_id), now_str(), int(old_id)),
            )
            logger.info(
                "A05：订阅从隐藏版本 #%s 迁移到主版本 #%s", old_id, new_id,
            )
            return
        self.execute(
            "UPDATE subscriptions SET enabled=?,auto_download=?,"
            "quality=CASE WHEN quality<>'' THEN quality ELSE ? END,updated_at=? "
            "WHERE drama_id=?",
            (
                1 if (int(new_sub["enabled"] or 0) or int(old_sub["enabled"] or 0)) else 0,
                1 if (int(new_sub["auto_download"] or 0) or int(old_sub["auto_download"] or 0)) else 0,
                str(old_sub["quality"] or ""),
                now_str(),
                int(new_id),
            ),
        )
        self.execute("DELETE FROM subscriptions WHERE drama_id=?", (int(old_id),))
        logger.info(
            "A05：订阅从隐藏版本 #%s 合并到已有订阅的主版本 #%s", old_id, new_id,
        )

    def get_preferred_drama(self, drama_id: int) -> sqlite3.Row | None:
        """A05：取某剧所在去重组的主版本行（本身是主版本时返回自身）。

        供 scan / downloader 在“订阅在隐藏版本、自动下载跳过主版本”时
        改道：先对 ``drama_id`` 取主版本，再在主版本上查订阅、入队。
        无去重组时返回自身。
        """
        row = self.get_drama(drama_id)
        if not row:
            return None
        if int(row["is_duplicate"] or 0) and int(row["duplicate_of"] or 0):
            preferred = self.get_drama(int(row["duplicate_of"]))
            return preferred or row
        return row

    def resolve_all_duplicates(self) -> None:
        scope_sql, scope_params = dedup_scope_sql("d")
        rows = self.query(
            f"SELECT title_key FROM dramas d WHERE d.title_key<>'' AND {scope_sql} "
            "GROUP BY title_key, year HAVING COUNT(*)>1",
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
               WHERE d.title_key<>'' AND {outer_sql}
                 AND (d.title_key, COALESCE(d.year, -1)) IN (
                 SELECT x.title_key, COALESCE(x.year, -1) FROM dramas x
                 WHERE x.title_key<>'' AND {inner_sql}
                 GROUP BY x.title_key, COALESCE(x.year, -1) HAVING COUNT(*)>1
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
        sql += " ORDER BY d.title_key, d.year, d.is_duplicate, d.manual_preferred DESC, d.total_ep DESC, d.id"
        rows = self.query(sql, params)
        groups: dict[tuple, dict] = {}
        for row in rows:
            item = self._drama_dict(row)
            item["manual_preferred"] = bool(row["manual_preferred"])
            key = str(row["title_key"])
            # A05：同一标题不同年份是两个去重组，字典键用 (title_key, year)。
            group_key = (key, dedup_partition_key(row))
            group = groups.setdefault(
                group_key,
                {"key": key, "year": dedup_partition_key(row),
                 "title": item["title"], "items": []},
            )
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
        # A05：分组键是 (title_key, 年份)；SQLite GROUP BY 把 NULL 年份视作一组。
        key_rows = self.query(
            f"""SELECT d.title_key AS title_key, d.year AS year, COUNT(*) AS n,
                       MAX(d.manual_preferred) AS manual
                FROM dramas d WHERE {where_sql}
                GROUP BY d.title_key, d.year HAVING COUNT(*)>1
                ORDER BY manual DESC, n DESC, d.title_key, d.year""",
            params,
        )
        total = len(key_rows)
        pages = (total + per_page - 1) // per_page if total else 0
        page = min(page, max(1, pages))
        selected = key_rows[(page - 1) * per_page: page * per_page]
        # 选中的 (title_key, year) 对；year=None 的组用 COALESCE(-1) 匹配。
        selected_pairs = [
            (str(r["title_key"]), dedup_partition_key(r)) for r in selected
        ]
        keys = [pair[0] for pair in selected_pairs]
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
               ORDER BY d.title_key, d.year, d.is_duplicate, d.manual_preferred DESC, d.total_ep DESC, d.id""",
            [*keys, *params],
        )
        groups: dict[tuple, dict] = {}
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
            group_key = (key, dedup_partition_key(row))
            if group_key not in selected_pairs:
                continue
            group = groups.setdefault(
                group_key,
                {"key": key, "year": group_key[1], "title": item["title"], "items": []},
            )
            group["items"].append(item)
        out = []
        for pair in selected_pairs:
            group = groups.get(pair)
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
        # A05：手动指定主版本只作用于同一 (title_key, 年份) 分区，不同年份
        # 的同名剧互不影响。
        year = dedup_partition_key(row)
        group = [dict(r) for r in self.query(
            f"SELECT id,title FROM dramas d WHERE d.title_key=? "
            f"AND COALESCE(d.year,-1)=COALESCE(?,-1) AND {scope_sql}",
            (key, year, *scope_params),
        )]
        if len(group) < 2:
            raise ValueError("该剧没有其他同名版本")
        self.execute(
            "UPDATE dramas SET manual_preferred=CASE WHEN id=? THEN 1 ELSE 0 END "
            "WHERE title_key=? AND COALESCE(year,-1)=COALESCE(?,-1)",
            (drama_id, key, year),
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
        # A05：只清同一 (title_key, 年份) 分区的手动指定。
        self.execute(
            "UPDATE dramas SET manual_preferred=0 WHERE title_key=? "
            "AND COALESCE(year,-1)=COALESCE(?,-1)",
            (key, dedup_partition_key(row)),
        )
        self.resolve_title_group(key)
        return key

    def mark_detail_error(self, site_id: str, source: str | None = None) -> None:
        # A01：传了 source 时只标记该来源的同 ID 剧集，不误伤另一来源。
        if source:
            self.execute(
                "UPDATE dramas SET detail_scraped_at=? WHERE site_id=? AND source=?",
                (now_str(), site_id, str(source)),
            )
        else:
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

    def need_detail(self, site_id: str, source: str | None = None) -> bool:
        # B07：只看 detail_scraped_at——站点本身就没有简介的条目，抓过一次
        # 详情后不再每轮重抓；详情失败不打时间戳，下轮仍重试。
        row = self.get_drama_by_site_id(site_id, source=source)
        if not row:
            return True
        return not row["detail_scraped_at"]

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

    # ------------------------------------------- I04 文件对账：库中已下载 vs 磁盘
    def episode_file_exists(self, drama_id: int, ep: int) -> bool | None:
        """I04：单集文件是否还在磁盘上。

        返回 True（存在）/ False（file_path 非空但文件不存在）/
        None（该集不存在，或 file_path 为空、无法核对——不做判断）。
        """
        row = self.get_episode(drama_id, ep)
        if not row:
            return None
        path = str(row["file_path"] or "").strip()
        if not path:
            return None
        try:
            return os.path.isfile(path) and os.path.getsize(path) > 0
        except OSError:
            return False

    def is_episode_downloaded(
        self, drama_id: int, ep: int, check_file: bool = False
    ) -> bool:
        """I04：某集是否算已下载。

        默认只看库状态（快，不碰文件系统，供列表 / 入队热路径用）；
        ``check_file=True`` 时按需核对 file_path，文件不存在即不算已下载。
        downloader 的“已下载跳过”判断应在入队前用 ``check_file=True``
        或先调 ``reconcile_episode_files``，否则删掉的文件永远跳过。
        """
        row = self.get_episode(drama_id, ep)
        if not row or str(row["state"] or "") != "done":
            return False
        if not check_file:
            return True
        exists = self.episode_file_exists(drama_id, ep)
        return True if exists is None else bool(exists)

    @_write_gated
    def reconcile_episode_files(
        self, drama_id: int | None = None, limit: int = 500
    ) -> dict:
        """I04：文件对账——把“库里已下载、磁盘上已没有”的分集打回待下载。

        只核对 ``state='done'`` 且 ``file_path`` 非空的分集；file_path 为空
        的行无法核对，原样保留（很多历史行就是空路径，误判会把已下载
        全部打回）。打回的分集：``state='done'`` → ``'pending'``，
        ``downloaded_at`` 清空，file_path 保留作诊断；其上已完成的下载
        任务改为 ``failed``（错误写明“本地文件不存在”），
        ``enqueue_new`` 会放行这类任务行（见 downloader.B04+I04），
        可以重新入队下载。
        ``drama_id`` 为空时按 id 顺序抽查前 ``limit`` 部剧（维护任务用，
        不要在每次列表时全库 stat）；传了 drama_id 时只核对该剧。
        返回 ``{"checked": n, "missing": [..], "reset": n}``，
        missing 元素为 ``{"drama_id":.., "ep":.., "file_path":..}``。
        """
        if drama_id is not None:
            drama_ids = [int(drama_id)]
        else:
            rows = self.query(
                "SELECT DISTINCT drama_id FROM episodes WHERE state='done' "
                "AND file_path<>'' ORDER BY drama_id LIMIT ?",
                (max(1, int(limit)),),
            )
            drama_ids = [int(r["drama_id"]) for r in rows]
        checked = 0
        missing: list[dict] = []
        with self.lock:
            for did in drama_ids:
                rows = list(self.conn.execute(
                    "SELECT id,ep,file_path FROM episodes "
                    "WHERE drama_id=? AND state='done' AND file_path<>''",
                    (did,),
                ).fetchall())
                for ep_row in rows:
                    checked += 1
                    path = str(ep_row["file_path"] or "")
                    try:
                        exists = os.path.isfile(path) and os.path.getsize(path) > 0
                    except OSError:
                        exists = False
                    if exists:
                        continue
                    ep_no = int(ep_row["ep"])
                    self.conn.execute(
                        "UPDATE episodes SET state='pending',downloaded_at=NULL "
                        "WHERE id=?",
                        (int(ep_row["id"]),),
                    )
                    self.conn.execute(
                        "UPDATE tasks SET state='failed',"
                        "error='本地文件不存在（文件对账发现），可重新下载',"
                        "updated_at=? WHERE drama_id=? AND ep=? AND state='done'",
                        (now_str(), did, ep_no),
                    )
                    missing.append(
                        {"drama_id": did, "ep": ep_no, "file_path": path}
                    )
                    logger.warning(
                        "I04：文件对账发现剧集 #%s 第 %s 集文件已不存在（%s），"
                        "已打回待下载", did, ep_no, path,
                    )
            if missing:
                self._commit()
                self.invalidate_stats()
        return {"checked": checked, "missing": missing, "reset": len(missing)}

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
        # 只标记「数据变了」，不清统计缓存：读请求先拿旧值、后台按最小间隔重算，
        # 避免每次写入都把下一次轮询变成同步全量重算（NAS 上会顶满一个核）。
        with self._stats_lock:
            self._stats_epoch += 1
            self._stats_cache.pop("__overview__", None)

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

    @_write_gated
    def _recompute_excluded_all(self, commit: bool = True) -> None:
        """全量重算 dramas.excluded。排除标签增删、自建标签删除时调用（低频操作）。"""
        with self.lock:
            self.conn.execute(
                f"UPDATE dramas AS d SET excluded=CASE WHEN {self._EXCLUDED_SQL} THEN 1 ELSE 0 END"
            )
            if commit:
                self._commit()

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

    @_write_gated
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
                           max_pages: int = 0, enabled: bool = True,
                           video_sources: str = "tagged") -> int:
        ts = now_str()
        cur = self.execute(
            """INSERT INTO creator_subs(source,creator_key,name,page_url,avatar_url,avatar_path,
               enabled,auto_download,quality,max_pages,video_sources,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(source,creator_key) DO UPDATE SET
                 name=excluded.name,page_url=excluded.page_url,
                 avatar_url=excluded.avatar_url,video_sources=excluded.video_sources,
                 updated_at=excluded.updated_at""",
            (
                str(source), str(creator_key), str(name or ""), str(page_url),
                str(avatar_url or ""), str(avatar_path or ""),
                1 if enabled else 0, 1 if auto_download else 0,
                str(quality or ""), int(max_pages or 0), str(video_sources or "tagged"), ts, ts,
            ),
        )
        return int(cur.lastrowid)

    def update_creator_sub(self, creator_id: int, **fields: Any) -> None:
        allowed = {
            "name", "page_url", "avatar_url", "avatar_path", "creator_key",
            "enabled", "auto_download", "quality", "max_pages", "video_sources",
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

    def creator_active_task_ids(self, source: str, creator_key: str) -> list[int]:
        """该博主名下还在队列里的任务 id（排队 / 下载中 / 暂停）。"""
        if not creator_key:
            return []
        rows = self.query(
            "SELECT t.id FROM tasks t JOIN dramas d ON d.id=t.drama_id "
            "WHERE d.source=? AND d.creator_key=? "
            "AND t.state IN ('queued','downloading','paused') ORDER BY t.id",
            (str(source or "ph"), str(creator_key)),
        )
        return [int(r["id"]) for r in rows]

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

    def creator_video_stats_map(self, source: str = "") -> dict[str, dict]:
        """一次聚合所有博主的影片/已下载/下载中数量，避免逐博主 N+1。

        source 为空时汇总全部来源（ph + xh）；单来源传具体 source。
        """
        where = "WHERE COALESCE(d.creator_key,'')<>''"
        params: list[Any] = []
        if source:
            where += " AND d.source=?"
            params.append(str(source))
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
               """ + where + """
               GROUP BY d.creator_key""",
            params,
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
    @_write_gated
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
                self._commit()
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
            self._commit()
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

    def _task_filter(self, states: list[str] | None, group: str, q: str,
                     include_hidden: bool = True):
        """任务过滤条件。I03：默认不再走 visible_dramas 视图。

        以前任务列表 / 计数 / 统计都 JOIN visible_dramas，重复条目与
        标签排除条目的任务被过滤掉，但任务本身还在跑，用户找不到正在
        占带宽的任务，也无法取消。现在默认 ``include_hidden=True``：
        只按分区模块（drama_modules）过滤，不按可见性过滤；
        ``include_hidden=False`` 时恢复旧行为（仅可见条目），供明确
        只要媒体库可见任务的调用方用。返回 (clause, params)，调用方
        只需 JOIN dramas，不再 JOIN 作用域视图。
        """
        where: list[str] = []
        params: list[Any] = []
        if not include_hidden:
            where.append("d.is_duplicate=0 AND d.excluded=0")
        if group:
            modules = modules_in_group(group)
            if not modules:
                where.append("0=1")
            else:
                marks = ",".join("?" for _ in modules)
                where.append(
                    f"d.id IN (SELECT drama_id FROM drama_modules WHERE module IN ({marks}))"
                )
                params.extend(modules)
        if states:
            where.append(f"t.state IN ({','.join('?' for _ in states)})")
            params.extend(states)
        q = (q or "").strip()
        if q:
            where.append("(d.title LIKE ? OR d.site_id LIKE ?)")
            like = f"%{q}%"
            params.extend([like, like])
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        return clause, params

    def list_tasks(self, states: list[str] | None = None, limit: int = 300,
                   group: str = "", offset: int = 0, q: str = "",
                   sort: str = "auto", include_hidden: bool = True) -> list[dict]:
        clause, params = self._task_filter(states, group, q, include_hidden)
        order = self.TASK_ORDERS.get(str(sort or "auto"), self.TASK_ORDER_AUTO)
        sql = f"""SELECT t.*, d.title AS drama_title, d.site_id, d.module,
                         d.is_duplicate, d.excluded
                 FROM tasks t JOIN dramas d ON d.id=t.drama_id
                 {clause} ORDER BY {order} LIMIT ? OFFSET ?"""
        params = params + [max(1, int(limit)), max(0, int(offset))]
        return [dict(r) for r in self.query(sql, params)]

    def count_tasks(self, states: list[str] | None = None, group: str = "",
                    q: str = "", include_hidden: bool = True) -> int:
        clause, params = self._task_filter(states, group, q, include_hidden)
        row = self.query_one(
            f"""SELECT COUNT(*) AS n FROM tasks t JOIN dramas d ON d.id=t.drama_id
                {clause}""",
            params,
        )
        return int(row["n"] or 0) if row else 0

    def task_state_counts(self, group: str = "", include_hidden: bool = True) -> dict[str, int]:
        clause, params = self._task_filter(None, group, "", include_hidden)
        rows = self.query(
            f"""SELECT t.state AS state, COUNT(*) AS n FROM tasks t
                JOIN dramas d ON d.id=t.drama_id {clause}
                GROUP BY t.state""",
            params,
        )
        counts = {str(r["state"] or ""): int(r["n"] or 0) for r in rows}
        counts["all"] = sum(counts.values())
        return counts

    def failure_summary(self, group: str = "", top: int = 3,
                        include_hidden: bool = True) -> dict:
        """失败任务按错误末行聚合，避免同一站点错误铺满整个列表。"""
        clause, params = self._task_filter(["failed"], group, "", include_hidden)
        rows = self.query(
            f"""SELECT t.error AS error FROM tasks t
                JOIN dramas d ON d.id=t.drama_id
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
        """当前活跃任务。详情页只传 drama_id，避免每次拉全库 500 条。

        I03：活跃任务永远不受 visible 过滤——正在跑的任务必须能看到、
        能取消，哪怕它属于重复 / 被排除的条目。分区仍按模块过滤。
        """
        where = "t.state IN ('queued','downloading')"
        params: list[Any] = []
        if group:
            modules = modules_in_group(group)
            if not modules:
                return []
            marks = ",".join("?" for _ in modules)
            where += (
                " AND d.id IN (SELECT drama_id FROM drama_modules "
                f"WHERE module IN ({marks}))"
            )
            params.extend(modules)
        if drama_id:
            where += " AND t.drama_id=?"
            params.append(int(drama_id))
        rows = self.query(
            f"""SELECT t.*, d.title AS drama_title, d.site_id, d.module,
                       d.is_duplicate, d.excluded
                FROM tasks t JOIN dramas d ON d.id=t.drama_id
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

    def get_drama_detail(self, drama_id: int, reconcile_files: bool = False) -> dict | None:
        """详情页。``reconcile_files=True`` 时先对本剧做文件对账（I04）。

        默认 False：只 stat 本剧的已下载分集本已很便宜，但对账会改写
        分集状态，而本地改名同步（nfo.sync_local）的流程里 DB 路径在
        两次同步之间本就是滞后的——改名后、调用方回写路径前，旧路径
        必然不存在，此时把 done 打回 pending 会让第二次同步直接返回
        空（test_second_sync_is_idempotent）。所以详情页默认只读库
        状态、不改写；需要对账的调用方（下载完成检查、自动下载跳过
        判断、维护任务）显式传 ``reconcile_files=True`` 或先调
        ``reconcile_episode_files``。每集另附 ``file_missing`` 标记
        （只看文件在不在，不改状态），详情页可直接展示
        “文件已删除，可重新下载”。
        """
        if reconcile_files:
            self.reconcile_episode_files(int(drama_id))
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
        missing_count = 0
        for e in eps:
            e["file_name"] = e["file_path"].replace("\\", "/").rsplit("/", 1)[-1] if e["file_path"] else ""
            if e.get("cover_path"):
                e["thumb"] = f"/covers/episodes/{data.get('site_id')}_{e['ep']}.jpg"
            else:
                e["thumb"] = ""
            # file_missing 只看文件在不在，不改状态：即使 state 仍是 done，
            # 文件不存在也要标出来，前端不要再显示“已下载”。
            path = str(e.get("file_path") or "")
            e["file_missing"] = bool(path and not os.path.isfile(path))
            if e["file_missing"]:
                missing_count += 1
        data["missing_files"] = missing_count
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
        # D1：建临时视图是写（DDL），也要过写者门闸，避免并进别的线程的事务。
        with self._write_turn():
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
                self._commit()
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
        except OSError as exc:
            # B13：概览快照写不进去以前完全静默，重启后会「莫名慢一拍」却查不到
            # 原因，这里至少留一条 warning。
            logger.warning("写入首页概览快照失败 path=%s: %s", self._overview_file, exc)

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

    def _store_stats_snapshot(self, cache_key: str, data: dict) -> None:
        """C2：统计快照落盘（默认分区的全量统计）。

        启动后第一次算统计要扫 dramas / episodes / tasks 几十万行，NAS 上首页
        会转很久；落一份快照，下次启动能先把上次的结果直接回显，再后台重算。
        只存默认分区 ``*``：分区分组统计随筛选变化，存了也用不上。
        """
        if cache_key != "*" or not self._stats_file:
            return
        try:
            self._stats_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._stats_file.with_suffix(".tmp")
            tmp.write_text(
                json.dumps({"saved_at": time.time(), "cache_key": cache_key, "data": data},
                           ensure_ascii=False),
                encoding="utf-8",
            )
            tmp.replace(self._stats_file)
        except (OSError, ValueError, TypeError) as exc:
            logger.warning("写入统计快照失败 path=%s: %s", self._stats_file, exc)

    def _load_stats_snapshot(self) -> None:
        """C2：启动时把统计快照塞回缓存，首屏直接可用。

        快照只当作「上一次的可用结果」：``built_epoch`` 故意设成 -1，与当前
        epoch 不等，因此下次 ``stats()`` 一定会安排一次后台重算（不阻塞首屏），
        不会让过期快照一直冒充当前数据。
        """
        if not self._stats_file or not self._stats_file.is_file():
            return
        try:
            raw = json.loads(self._stats_file.read_text(encoding="utf-8"))
            data = raw.get("data")
            saved_at = float(raw.get("saved_at") or 0)
            key = str(raw.get("cache_key") or "*")
            if not isinstance(data, dict) or key != "*":
                return
            age = max(0.0, time.time() - saved_at)
            now_mono = time.monotonic()
            with self._stats_lock:
                self._stats_cache[key] = (now_mono - age, data)
                self._stats_built_epoch[key] = -1
                # 允许立刻起后台刷新（否则要白等 STATS_REFRESH_MIN_SECONDS）。
                self._stats_last_refresh[key] = now_mono - STATS_REFRESH_MIN_SECONDS
        except (OSError, ValueError, TypeError):
            pass

    def stats(self, ttl: float = 2.0, group: str = "", include_groups: bool = True,
              reconcile_files: bool = False) -> dict:
        """统计。``reconcile_files=True`` 时先抽查对账已下载文件（I04，
        默认 False：统计是热路径，不在每次调用时全库 stat；维护任务 /
        详情页显式调用时再对账）。
        """
        if reconcile_files:
            # 抽查前 500 部有已下载文件的剧；对账会失效统计缓存，下面按 ttl=0 重算。
            self.reconcile_episode_files(limit=500)
            ttl = 0
        # 写真分区只有 photo_* 表，漫画分区只有 comic_* 表；不要为了零行去扫
        # 6 万条 dramas。
        if group in ("photo", "comic"):
            return {
                "total": 0, "group": group, "by_module": {}, "by_group": {},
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
        if ttl > 0:
            with self._stats_lock:
                cached = self._stats_cache.get(cache_key)
                epoch = self._stats_epoch
                built = self._stats_built_epoch.get(cache_key, -1)
                last_refresh = self._stats_last_refresh.get(cache_key, 0.0)
            if cached is not None:
                age = now_mono - cached[0]
                # 仅在「数据变更过」或「确有下载中任务且缓存过期」时才重算；
                # 空闲期两者都不成立 → 永不重算。
                need = (built != epoch) or (age >= ttl and self._has_active_tasks())
                if need and now_mono - last_refresh >= STATS_REFRESH_MIN_SECONDS:
                    with self._stats_lock:
                        self._stats_last_refresh[cache_key] = now_mono
                    self._refresh_stats_async(cache_key, group, include_groups)
                return copy.deepcopy(cached[1])
            compute_epoch = epoch
        else:
            with self._stats_lock:
                compute_epoch = self._stats_epoch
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
        # I03：活跃任务数不走 visible_dramas——重复 / 被排除条目的任务
        # 也在跑，必须计入；分区过滤只按模块（drama_modules），不按可见性。
        if group:
            _mods = modules_in_group(group)
            if _mods:
                _marks = ",".join("?" for _ in _mods)
                active = int(self.query_one(
                    "SELECT COUNT(*) n FROM tasks t WHERE t.state IN ('queued','downloading') "
                    f"AND t.drama_id IN (SELECT drama_id FROM drama_modules WHERE module IN ({_marks}))",
                    _mods,
                )["n"])
            else:
                active = 0
        else:
            active = int(self.query_one(
                "SELECT COUNT(*) n FROM tasks t WHERE t.state IN ('queued','downloading')"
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
            self._stats_built_epoch[cache_key] = compute_epoch
        # C2：落一份快照，供下次启动首屏直接回显（写盘失败只记 warning）。
        self._store_stats_snapshot(cache_key, result)
        return result

    def _has_active_tasks(self) -> bool:
        """是否有排队/下载中的任务（用于决定统计是否需要随时间刷新）。"""
        try:
            row = self.query_one(
                "SELECT 1 AS x FROM tasks WHERE state IN ('queued','downloading') LIMIT 1"
            )
            return row is not None
        except Exception:
            return True

    def _refresh_stats_async(self, cache_key: str, group: str, include_groups: bool) -> None:
        with self._stats_lock:
            if cache_key in self._stats_refreshing:
                return
            self._stats_refreshing.add(cache_key)

        def refresh() -> None:
            try:
                self.stats(ttl=0, group=group, include_groups=include_groups)
            except sqlite3.ProgrammingError:
                # 库已经关了（进程退出 / 测试 tearDown）才会走到这里：这不是错误，
                # 只是没必要再把异常抛到线程栈上刷屏。
                pass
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
        """批量入队：分小批提交，几千条也不会长时间占着写者门闸。

        单条 enqueue_subtitle_job 每条都要 commit 一次，几千条在 NAS 上会跑到超时；
        而整段一个事务又会让写锁被占十几秒（期间所有写操作排队，页面卡住）。
        C4：折中为每 50 条提交一次——条目之间互不依赖，重复入队由 SQL 的
        ``WHERE state NOT IN ('queued','running')`` 保证幂等，所以中途失败只
        损失当前未提交的那一批，重跑即可。
        """
        if not items:
            return 0
        ts = now_str()
        queued = 0
        with self.transaction(batch_size=50):
            for drama_id, ep, video_path in items:
                # 走 self.execute：事务内它是重入的，但会拿 self.lock 与读操作串行，
                # 避免两个线程同时驱动同一个 sqlite3.Connection。
                cur = self.execute(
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

    @_write_gated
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
            self._commit()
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
            "partial": data.get("partial", 0),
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

