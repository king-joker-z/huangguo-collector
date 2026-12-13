"""漫画分区独立数据层。

漫画不塞进 `dramas` / `photo_sets`：它有自己的列表、章节、标签、CBZ 状态和
扫描断点。这样漫画采集与写真/短剧的队列、统计、清理互不影响；以后再加
第二个漫画站时只需新增 comic_sources 和新表前缀。

表结构刻意保持轻量：
* `comic_categories` 只存三个汉化入口和扫描断点；
* `comic_books` 一本书一行，列表字段全部在扫描列表页时落库；
* 章节清单存 `chapters_json`，不为每页建表——一本 200 页的漫画如果按页
  建行，十万本就会变成千万行，读列表反而被拖慢。
"""
from __future__ import annotations

import json
import threading
import time
from typing import Any

from .db import Database, now_str

COMIC_SCHEMA = """
CREATE TABLE IF NOT EXISTS comic_categories (
    key TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    url TEXT NOT NULL,
    cate_id INTEGER NOT NULL DEFAULT 0,
    sort INTEGER NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1,
    total_pages INTEGER NOT NULL DEFAULT 0,
    total_books INTEGER NOT NULL DEFAULT 0,
    next_page INTEGER NOT NULL DEFAULT 1,
    complete INTEGER NOT NULL DEFAULT 0,
    full_at TEXT DEFAULT '',
    last_scan_at TEXT DEFAULT '',
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_comic_categories_enabled ON comic_categories(enabled, sort);

CREATE TABLE IF NOT EXISTS comic_books (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL DEFAULT 'wnacg',
    site_id TEXT NOT NULL,
    category_key TEXT NOT NULL DEFAULT '',
    category_label TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL,
    url TEXT NOT NULL,
    cover_url TEXT NOT NULL DEFAULT '',
    cover_path TEXT NOT NULL DEFAULT '',
    author TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    tags_json TEXT NOT NULL DEFAULT '[]',
    chapters_json TEXT NOT NULL DEFAULT '[]',
    published_at TEXT NOT NULL DEFAULT '',
    page_count INTEGER NOT NULL DEFAULT 0,
    chapter_count INTEGER NOT NULL DEFAULT 0,
    state TEXT NOT NULL DEFAULT 'new',
    cbz_path TEXT NOT NULL DEFAULT '',
    cbz_size INTEGER NOT NULL DEFAULT 0,
    downloaded_pages INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    favorite INTEGER NOT NULL DEFAULT 0,
    detail_scraped_at TEXT DEFAULT '',
    collected_at TEXT DEFAULT '',
    last_seen_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(source, site_id)
);
CREATE INDEX IF NOT EXISTS idx_comic_books_category ON comic_books(category_key, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_comic_books_state ON comic_books(state);
CREATE INDEX IF NOT EXISTS idx_comic_books_updated ON comic_books(updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_comic_books_published ON comic_books(published_at DESC);
"""


def _tags(value: Any) -> list[str]:
    if isinstance(value, str):
        try:
            value = json.loads(value or "[]")
        except Exception:
            value = []
    out = []
    for item in value or []:
        text = str(item).strip()
        if text and text not in out:
            out.append(text)
    return out


def _chapters(value: Any) -> list[dict]:
    if isinstance(value, str):
        try:
            value = json.loads(value or "[]")
        except Exception:
            value = []
    return [dict(item) for item in (value or []) if isinstance(item, dict)]


class ComicStore:
    def __init__(self, db: Database) -> None:
        self.db = db
        self._tags_lock = threading.Lock()
        self._tags_cache: tuple[float, list[dict]] = (0.0, [])
        self._stats_lock = threading.Lock()
        self._stats_cache: tuple[float, dict] = (0.0, {})
        self._cats_lock = threading.Lock()
        self._cats_cache: tuple[float, list[dict]] = (0.0, [])
        with db.lock:
            db.conn.executescript(COMIC_SCHEMA)
            db.conn.commit()

    # ---------------------------------------------------------------- 分类
    def replace_categories(self, items: list[dict]) -> int:
        ts = now_str()
        keys = []
        for index, item in enumerate(items):
            key = str(item.get("key") or "").strip()
            if not key:
                continue
            keys.append(key)
            self.db.execute(
                """INSERT INTO comic_categories(
                       key,label,url,cate_id,sort,enabled,total_pages,total_books,
                       next_page,complete,full_at,last_scan_at,updated_at
                   ) VALUES(?,?,?,?,?,?,0,0,1,0,'','',?)
                   ON CONFLICT(key) DO UPDATE SET
                       label=excluded.label,url=excluded.url,cate_id=excluded.cate_id,
                       sort=excluded.sort,enabled=1,updated_at=excluded.updated_at,
                       -- 刷新导航不能覆盖扫描断点；total_pages/next_page/complete
                       -- 只由扫描/手动重置维护。
                       total_pages=comic_categories.total_pages,
                       total_books=comic_categories.total_books,
                       next_page=comic_categories.next_page,
                       complete=comic_categories.complete,
                       full_at=comic_categories.full_at,
                       last_scan_at=comic_categories.last_scan_at""",
                (
                    key, str(item.get("label") or key), str(item.get("url") or ""),
                    int(item.get("cate_id") or 0), int(item.get("sort") or index), 1, ts,
                ),
            )
        if keys:
            marks = ",".join("?" for _ in keys)
            self.db.execute(
                f"UPDATE comic_categories SET enabled=0 WHERE key NOT IN ({marks})", keys
            )
        else:
            self.db.execute("UPDATE comic_categories SET enabled=0")
        self.invalidate_caches()
        return len(keys)

    def categories(self) -> list[dict]:
        now = time.monotonic()
        with self._cats_lock:
            at, cached = self._cats_cache
            if at and now - at < 5.0:
                return [dict(item) for item in cached]
        rows = self.db.query(
            """SELECT c.*, COALESCE(s.n, 0) AS books_count
               FROM comic_categories c
               LEFT JOIN (
                   SELECT category_key, COUNT(*) AS n FROM comic_books GROUP BY category_key
               ) s ON s.category_key=c.key
               WHERE c.enabled=1
               ORDER BY c.sort, c.label"""
        )
        items = [dict(row) for row in rows]
        with self._cats_lock:
            self._cats_cache = (now, items)
        return [dict(item) for item in items]

    def category(self, key: str) -> dict | None:
        row = self.db.query_one("SELECT * FROM comic_categories WHERE key=?", (key,))
        return dict(row) if row else None

    def set_scan_progress(self, key: str, total_pages: int | None = None,
                          next_page: int | None = None, complete: bool | None = None,
                          last_scan_at: str | None = None) -> None:
        fields = []
        params: list[Any] = []
        if total_pages is not None:
            fields.append("total_pages=?")
            params.append(max(0, int(total_pages)))
        if next_page is not None:
            fields.append("next_page=?")
            params.append(max(1, int(next_page)))
        if complete is not None:
            fields.append("complete=?")
            params.append(1 if complete else 0)
            if complete:
                fields.append("full_at=?")
                params.append(now_str())
        if last_scan_at is not None:
            fields.append("last_scan_at=?")
            params.append(str(last_scan_at))
        fields.append("updated_at=?")
        params.append(now_str())
        params.append(key)
        self.db.execute(
            f"UPDATE comic_categories SET {','.join(fields)} WHERE key=?", params
        )

    def reset_full_scan(self, keys: list[str] | None = None) -> int:
        """手动重扫：把断点退回第 1 页，complete=0。"""
        all_items = self.categories()
        targets = [c["key"] for c in all_items if not keys or c["key"] in set(keys)]
        for key in targets:
            self.db.execute(
                """UPDATE comic_categories SET next_page=1,complete=0,full_at='',
                   updated_at=? WHERE key=?""",
                (now_str(), key),
            )
        return len(targets)

    # ---------------------------------------------------------------- 列表
    def upsert_listing(self, cards: list[dict], category_key: str, category_label: str,
                       return_ids: bool = False):
        """整页写入；返回 (新增数, 更新数)；return_ids=True 时附带新增 id 列表。

        列表页已经有标题/封面/时间/页数/话数，不需要为了列表再打开详情页。
        """
        new_count = 0
        updated_count = 0
        new_ids: list[int] = []
        ts = now_str()
        with self.db.transaction():
            for card in cards:
                site_id = str(card.get("site_id") or "").strip()
                if not site_id:
                    continue
                exists = self.db.query_one(
                    "SELECT id FROM comic_books WHERE source=? AND site_id=?",
                    (str(card.get("source") or "wnacg"), site_id),
                )
                values = (
                    str(card.get("source") or "wnacg"), site_id, category_key, category_label,
                    str(card.get("title") or site_id), str(card.get("url") or ""),
                    str(card.get("cover_url") or ""), str(card.get("published_at") or ""),
                    int(card.get("page_count") or 0), int(card.get("chapter_count") or 0),
                    ts, ts, ts,
                )
                if exists:
                    self.db.execute(
                        """UPDATE comic_books SET
                               category_key=?,category_label=?,title=?,url=?,cover_url=?,
                               published_at=?,
                               page_count=CASE WHEN ?>0 THEN ? ELSE page_count END,
                               chapter_count=CASE WHEN ?>0 THEN ? ELSE chapter_count END,
                               last_seen_at=?,updated_at=?
                           WHERE source=? AND site_id=?""",
                        (
                            category_key, category_label, values[4], values[5], values[6],
                            values[7], values[8], values[8], values[9], values[9],
                            ts, ts, values[0], site_id,
                        ),
                    )
                    updated_count += 1
                else:
                    cur = self.db.execute(
                        """INSERT INTO comic_books(
                               source,site_id,category_key,category_label,title,url,
                               cover_url,published_at,page_count,chapter_count,
                               last_seen_at,created_at,updated_at
                           ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        values,
                    )
                    if return_ids:
                        new_ids.append(int(cur.lastrowid))
                    new_count += 1
        self.invalidate_caches()
        if return_ids:
            return new_count, updated_count, new_ids
        return new_count, updated_count

    def update_category_count(self, key: str) -> None:
        row = self.db.query_one(
            "SELECT COUNT(*) AS n FROM comic_books WHERE category_key=?", (key,)
        )
        count = int(row["n"]) if row else 0
        self.db.execute(
            "UPDATE comic_categories SET total_books=?,updated_at=? WHERE key=?",
            (count, now_str(), key),
        )
        # 分类缓存 5 秒；扫描每类结束时都要让页面看到最新计数，不能等
        # 下一次自然过期。
        self.invalidate_caches()

    def list_books(self, category: str = "", q: str = "", state: str = "all",
                   favorite: int = 0, sort: str = "updated", page: int = 1,
                   per_page: int = 30) -> tuple[list[dict], int, int]:
        conditions = []
        params: list[Any] = []
        if category:
            conditions.append("category_key=?")
            params.append(category)
        if q:
            conditions.append("(title LIKE ? OR author LIKE ? OR tags_json LIKE ?)")
            like = f"%{q}%"
            params.extend([like, like, like])
        if state == "done":
            conditions.append("state='done'")
        elif state == "undone":
            conditions.append("state<>'done'")
        elif state == "new":
            conditions.append("state='new'")
        elif state in ("queued", "downloading", "merging", "failed", "partial"):
            conditions.append("state=?")
            params.append(state)
        elif state == "favorite":
            conditions.append("favorite=1")
        if favorite:
            conditions.append("favorite=1")
        where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
        total = int((self.db.query_one(f"SELECT COUNT(*) AS n FROM comic_books {where}", params) or {})["n"])
        per_page = max(1, min(100, int(per_page or 30)))
        pages = max(1, (total + per_page - 1) // per_page)
        page = max(1, min(pages, int(page or 1)))
        order = {
            "published": "published_at DESC, id DESC",
            "title": "title ASC",
            "pages": "page_count DESC",
            "created": "id DESC",
        }.get(str(sort or "updated"), "updated_at DESC, id DESC")
        rows = self.db.query(
            f"SELECT * FROM comic_books {where} ORDER BY {order} LIMIT ? OFFSET ?",
            [*params, per_page, (page - 1) * per_page],
        )
        items = []
        for row in rows:
            item = dict(row)
            item["tags"] = _tags(item.get("tags_json"))
            item["chapters"] = _chapters(item.get("chapters_json"))
            items.append(item)
        return items, total, pages

    def get_book(self, book_id: int) -> dict | None:
        row = self.db.query_one("SELECT * FROM comic_books WHERE id=?", (int(book_id),))
        if not row:
            return None
        item = dict(row)
        item["tags"] = _tags(item.get("tags_json"))
        item["chapters"] = _chapters(item.get("chapters_json"))
        return item

    def set_favorite(self, book_id: int, value: int | None = None) -> int:
        row = self.db.query_one("SELECT favorite FROM comic_books WHERE id=?", (int(book_id),))
        if not row:
            return 0
        current = int(row["favorite"] or 0)
        target = (1 - current) if value is None else (1 if value else 0)
        self.db.execute(
            "UPDATE comic_books SET favorite=?,updated_at=? WHERE id=?",
            (target, now_str(), int(book_id)),
        )
        return target

    def collect_ids(
        self, ids: list[int] | None = None, filters: dict | None = None, limit: int = 0
    ) -> list[int]:
        """把「当前分类/筛选」解析成待入队 id，翻页取完而不是只取第一页。"""
        if ids:
            clean: list[int] = []
            for value in ids:
                try:
                    book_id = int(value)
                except (TypeError, ValueError):
                    continue
                if book_id > 0 and book_id not in clean:
                    clean.append(book_id)
            return clean[: int(limit)] if limit else clean
        filters = filters or {}
        category = str(filters.get("category") or "")
        q = str(filters.get("q") or "")
        state = str(filters.get("state") or "undone")
        favorite = 1 if filters.get("favorite") else 0
        sort = str(filters.get("sort") or "updated")
        out: list[int] = []
        seen: set[int] = set()
        page = 1
        while True:
            data, total, pages = self.list_books(
                category=category, q=q, state=state, favorite=favorite,
                sort=sort, page=page, per_page=100,
            )
            if not data:
                break
            for item in data:
                book_id = int(item["id"])
                if book_id not in seen:
                    seen.add(book_id)
                    out.append(book_id)
                    if limit and len(out) >= int(limit):
                        return out[: int(limit)]
            if len(out) >= total or page >= pages:
                break
            page += 1
        return out[: int(limit)] if limit else out

    def states_for_ids(self, ids: list[int]) -> dict[int, str]:
        """一次查回多本的状态，供批量入队时跳过正在下载/合并的书。"""
        clean: list[int] = []
        for value in ids:
            try:
                book_id = int(value)
            except (TypeError, ValueError):
                continue
            if book_id > 0:
                clean.append(book_id)
        result: dict[int, str] = {}
        with self.db.transaction():
            for start in range(0, len(clean), 500):
                chunk = clean[start:start + 500]
                if not chunk:
                    continue
                marks = ",".join("?" for _ in chunk)
                rows = self.db.query(
                    f"SELECT id,state FROM comic_books WHERE id IN ({marks})", chunk,
                )
                for row in rows:
                    result[int(row["id"])] = str(row["state"] or "")
        return result

    # ---------------------------------------------------------------- 采集状态
    def set_states(self, ids: list[int], state: str, error: str = "") -> int:
        ids = [int(i) for i in ids if int(i or 0) > 0]
        if not ids:
            return 0
        count = 0
        with self.db.transaction():
            for start in range(0, len(ids), 200):
                chunk = ids[start:start + 200]
                marks = ",".join("?" for _ in chunk)
                self.db.execute(
                    f"UPDATE comic_books SET state=?,error=?,updated_at=? WHERE id IN ({marks})",
                    [str(state), str(error)[:500], now_str(), *chunk],
                )
                count += len(chunk)
        self.invalidate_caches()
        return count

    def set_state(self, book_id: int, state: str, error: str = "") -> None:
        self.db.execute(
            "UPDATE comic_books SET state=?,error=?,updated_at=? WHERE id=?",
            (str(state), str(error)[:500], now_str(), int(book_id)),
        )
        self.invalidate_caches()

    def update_detail(self, book_id: int, detail: dict) -> None:
        self.db.execute(
            """UPDATE comic_books SET title=COALESCE(NULLIF(?,''),title), cover_url=?,
                   author=?,description=?,tags_json=?,chapters_json=?,page_count=?,
                   chapter_count=?,detail_scraped_at=?,updated_at=?
               WHERE id=?""",
            (
                str(detail.get("title") or ""), str(detail.get("cover_url") or ""),
                str(detail.get("author") or ""), str(detail.get("description") or ""),
                json.dumps(_tags(detail.get("tags")), ensure_ascii=False),
                json.dumps(_chapters(detail.get("chapters")), ensure_ascii=False),
                int(detail.get("page_count") or 0), int(detail.get("chapter_count") or 0),
                now_str(), now_str(), int(book_id),
            ),
        )
        self.invalidate_caches()

    def update_pages(self, book_id: int, chapters: list[dict], page_count: int) -> None:
        self.db.execute(
            """UPDATE comic_books SET chapters_json=?,page_count=?,chapter_count=?,
                   updated_at=? WHERE id=?""",
            (
                json.dumps(_chapters(chapters), ensure_ascii=False), int(page_count or 0),
                len(chapters or []), now_str(), int(book_id),
            ),
        )

    def update_cover(self, book_id: int, cover_path: str) -> None:
        self.db.execute(
            "UPDATE comic_books SET cover_path=?,updated_at=? WHERE id=?",
            (str(cover_path), now_str(), int(book_id)),
        )

    def update_progress(self, book_id: int, downloaded_pages: int, state: str = "") -> None:
        fields = ["downloaded_pages=?", "updated_at=?"]
        params: list[Any] = [int(downloaded_pages), now_str()]
        if state:
            fields.insert(0, "state=?")
            params.insert(0, str(state))
        params.append(int(book_id))
        self.db.execute(f"UPDATE comic_books SET {','.join(fields)} WHERE id=?", params)

    def mark_done(self, book_id: int, cbz_path: str, cbz_size: int, pages: int,
                  error: str = "", state: str = "done") -> None:
        self.db.execute(
            """UPDATE comic_books SET state=?,cbz_path=?,cbz_size=?,page_count=?,
                   downloaded_pages=?,error=?,collected_at=?,updated_at=? WHERE id=?""",
            (str(state or "done"), str(cbz_path), int(cbz_size), int(pages),
             int(pages), str(error)[:500], now_str(), now_str(), int(book_id)),
        )
        self.invalidate_caches()

    def list_ids_by_state(self, states: list[str]) -> list[int]:
        if not states:
            return []
        marks = ",".join("?" for _ in states)
        rows = self.db.query(
            f"SELECT id FROM comic_books WHERE state IN ({marks}) ORDER BY id ASC", states
        )
        return [int(row["id"]) for row in rows]

    def recover_pending(self) -> int:
        """上次进程留下的 downloading/merging 退回 queued，避免永远卡住。"""
        rows = self.db.query(
            "SELECT id FROM comic_books WHERE state IN ('downloading','merging')"
        )
        ids = [int(row["id"]) for row in rows]
        if ids:
            self.set_states(ids, "queued", "程序重启，重新排队")
        return len(ids)

    # ---------------------------------------------------------------- 统计
    def stats(self, ttl: float = 3.0) -> dict:
        now = time.monotonic()
        with self._stats_lock:
            at, cached = self._stats_cache
            if at and now - at < ttl:
                return dict(cached)
        # 直接聚合，不维护复杂缓存：表只有一本书一行，SQLite 索引聚合比
        # 每次收尾都手动改计数更不容易错；status 轮询由 3 秒缓存兜底。
        total = int((self.db.query_one("SELECT COUNT(*) AS n FROM comic_books") or {})["n"])
        done = int((self.db.query_one("SELECT COUNT(*) AS n FROM comic_books WHERE state='done'") or {})["n"])
        partial = int((self.db.query_one("SELECT COUNT(*) AS n FROM comic_books WHERE state='partial'") or {})["n"])
        failed = int((self.db.query_one("SELECT COUNT(*) AS n FROM comic_books WHERE state='failed'") or {})["n"])
        queued = int((self.db.query_one("SELECT COUNT(*) AS n FROM comic_books WHERE state='queued'") or {})["n"])
        downloading = int((self.db.query_one("SELECT COUNT(*) AS n FROM comic_books WHERE state='downloading'") or {})["n"])
        merging = int((self.db.query_one("SELECT COUNT(*) AS n FROM comic_books WHERE state='merging'") or {})["n"])
        size = int((self.db.query_one(
            "SELECT COALESCE(SUM(cbz_size),0) AS n FROM comic_books WHERE state IN ('done','partial')"
        ) or {})["n"])
        categories = int((self.db.query_one("SELECT COUNT(*) AS n FROM comic_categories WHERE enabled=1") or {})["n"])
        done_cats = int((self.db.query_one("SELECT COUNT(*) AS n FROM comic_categories WHERE complete=1") or {})["n"])
        result = {
            "total": total, "done": done, "partial": partial,
            "undone": max(0, total - done - partial),
            "failed": failed, "queued": queued, "downloading": downloading,
            "merging": merging, "cbz_bytes": size, "categories": categories,
            "categories_complete": done_cats,
        }
        with self._stats_lock:
            self._stats_cache = (now, result)
        return dict(result)

    def invalidate_caches(self) -> None:
        with self._stats_lock:
            self._stats_cache = (0.0, {})
        with self._cats_lock:
            self._cats_cache = (0.0, [])
        with self._tags_lock:
            self._tags_cache = (0.0, [])

    def tags(self, ttl: float = 60.0) -> list[dict]:
        now = time.monotonic()
        with self._tags_lock:
            at, cached = self._tags_cache
            if at and now - at < ttl:
                return list(cached)
        rows = self.db.query(
            "SELECT tags_json FROM comic_books WHERE tags_json IS NOT NULL AND tags_json<>'[]'"
        )
        counts: dict[str, int] = {}
        for row in rows:
            for tag in _tags(row["tags_json"]):
                counts[tag] = counts.get(tag, 0) + 1
        items = [{"tag": tag, "count": count} for tag, count in counts.items()]
        items.sort(key=lambda item: (-item["count"], item["tag"]))
        with self._tags_lock:
            self._tags_cache = (now, items)
        return list(items)
