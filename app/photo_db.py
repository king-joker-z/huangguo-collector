"""写真套图的独立数据层。

写真不走进剧集表：剧集表围绕「分集 / 下载任务 / NFO」设计，塞进图片会污染
短剧和欧美影视的统计。这里用两张表单独管理分类与套图，PDF 只记录路径和大小。
"""
from __future__ import annotations

import json
import threading
import time
from typing import Any, Iterable

from .db import Database, json_dumps, now_str

PHOTO_SCHEMA = """
CREATE TABLE IF NOT EXISTS photo_categories (
    key TEXT PRIMARY KEY,
    source TEXT NOT NULL DEFAULT 'xiuren',
    parent_key TEXT DEFAULT '',
    label TEXT NOT NULL,
    url TEXT NOT NULL,
    kind TEXT DEFAULT 'channel',
    sort INTEGER DEFAULT 0,
    enabled INTEGER DEFAULT 1,
    total_pages INTEGER DEFAULT 0,
    total_sets INTEGER DEFAULT 0,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_photo_categories_parent ON photo_categories(parent_key);
CREATE INDEX IF NOT EXISTS idx_photo_categories_enabled ON photo_categories(enabled, sort);

CREATE TABLE IF NOT EXISTS photo_sets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL DEFAULT 'xiuren',
    site_id TEXT NOT NULL,
    category_key TEXT DEFAULT '',
    category_label TEXT DEFAULT '',
    title TEXT NOT NULL,
    url TEXT NOT NULL,
    cover_url TEXT DEFAULT '',
    cover_path TEXT DEFAULT '',
    published_at TEXT DEFAULT '',
    tags_json TEXT DEFAULT '[]',
    total_images INTEGER DEFAULT 0,
    downloaded_images INTEGER DEFAULT 0,
    state TEXT DEFAULT 'new',
    pdf_path TEXT DEFAULT '',
    pdf_size INTEGER DEFAULT 0,
    page_count INTEGER DEFAULT 0,
    error TEXT DEFAULT '',
    favorite INTEGER DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_scraped_at TEXT,
    collected_at TEXT,
    UNIQUE(source, site_id)
);
CREATE INDEX IF NOT EXISTS idx_photo_sets_category ON photo_sets(category_key, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_photo_sets_state ON photo_sets(state);
CREATE INDEX IF NOT EXISTS idx_photo_sets_updated ON photo_sets(updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_photo_sets_published ON photo_sets(published_at DESC);

CREATE TABLE IF NOT EXISTS photo_images (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    set_id INTEGER NOT NULL REFERENCES photo_sets(id) ON DELETE CASCADE,
    idx INTEGER NOT NULL,
    url TEXT NOT NULL,
    path TEXT DEFAULT '',
    bytes INTEGER DEFAULT 0,
    content_type TEXT DEFAULT '',
    UNIQUE(set_id, idx)
);
CREATE INDEX IF NOT EXISTS idx_photo_images_set ON photo_images(set_id, idx);
"""


def _tags(value: Any) -> list[str]:
    if isinstance(value, str):
        try:
            value = json.loads(value or "[]")
        except Exception:
            value = []
    out: list[str] = []
    for tag in value or []:
        text = str(tag).strip()
        if text and text not in out:
            out.append(text)
    return out


class PhotoStore:
    def __init__(self, db: Database) -> None:
        self.db = db
        self._stats_lock = threading.Lock()
        self._stats_build_lock = threading.Lock()
        self._stats_cache: tuple[float, dict, tuple[str, tuple[str, ...]]] = (0.0, {}, ("", ()))
        self._tags_lock = threading.Lock()
        self._tags_cache: tuple[float, list[dict], tuple[str, tuple[str, ...]]] = (0.0, [], ("", ()))
        with db.lock:
            db.conn.executescript(PHOTO_SCHEMA)
            db.conn.commit()

    # ---------------------------------------------------------------- categories
    def replace_categories(self, items: list[dict], source: str = "xiuren") -> int:
        ts = now_str()
        keys = []
        for index, item in enumerate(items):
            key = str(item.get("key") or "").strip()
            if not key:
                continue
            keys.append(key)
            self.db.execute(
                """INSERT INTO photo_categories(
                       key,source,parent_key,label,url,kind,sort,enabled,total_pages,total_sets,updated_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(key) DO UPDATE SET
                       source=excluded.source,parent_key=excluded.parent_key,label=excluded.label,
                       url=excluded.url,kind=excluded.kind,sort=excluded.sort,enabled=1,
                       -- 导航接口不带 total_pages/total_sets（只有扫描才知道），
                       -- 刷新分类时不能用 0 覆盖掉之前扫描记录的真实值。
                       total_pages=CASE WHEN excluded.total_pages>0
                                        THEN excluded.total_pages ELSE photo_categories.total_pages END,
                       total_sets=CASE WHEN excluded.total_sets>0
                                       THEN excluded.total_sets ELSE photo_categories.total_sets END,
                       updated_at=excluded.updated_at""",
                (
                    key, source, str(item.get("parent_key") or ""), str(item.get("label") or key),
                    str(item.get("url") or ""), str(item.get("kind") or "channel"),
                    int(item.get("sort") if item.get("sort") is not None else index),
                    1, int(item.get("total_pages") or 0), int(item.get("total_sets") or 0), ts,
                ),
            )
        if keys:
            marks = ",".join("?" for _ in keys)
            self.db.execute(
                f"UPDATE photo_categories SET enabled=0 WHERE source=? AND key NOT IN ({marks})",
                [source, *keys],
            )
        else:
            self.db.execute("UPDATE photo_categories SET enabled=0 WHERE source=?", (source,))
        return len(keys)

    def categories(self, include_disabled: bool = False, source: str = "") -> list[dict]:
        conditions = []
        params: list[Any] = []
        if not include_disabled:
            conditions.append("c.enabled=1")
        if source:
            conditions.append("c.source=?")
            params.append(str(source))
        where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
        rows = self.db.query(
            f"""SELECT c.*, COALESCE(s.n, 0) AS sets_count
                FROM photo_categories c
                LEFT JOIN (
                    SELECT category_key, COUNT(*) AS n
                    FROM photo_sets GROUP BY category_key
                ) s ON s.category_key=c.key
                {where}
                ORDER BY c.sort, c.label""",
            params,
        )
        out = [dict(row) for row in rows]
        # 一级分组把子分类计数加起来，侧栏/顶部 tab 上显示的量才准确。
        children: dict[str, int] = {}
        for item in out:
            parent = str(item.get("parent_key") or "")
            if parent:
                children[parent] = children.get(parent, 0) + int(item.get("sets_count") or 0)
        for item in out:
            if not item.get("parent_key"):
                item["sets_count"] = max(int(item.get("sets_count") or 0), children.get(str(item["key"]), 0))
        return out

    def category_relations(self) -> list[dict]:
        """只取分类层级，不带套图计数；用于隐藏分组展开等高频路径。"""
        rows = self.db.query(
            "SELECT key,parent_key,kind FROM photo_categories WHERE enabled=1 ORDER BY sort,label"
        )
        return [dict(row) for row in rows]

    def category(self, key: str) -> dict | None:
        row = self.db.query_one("SELECT * FROM photo_categories WHERE key=?", (key,))
        return dict(row) if row else None

    def set_category_stats(self, key: str, total_pages: int = 0, total_sets: int = 0) -> None:
        self.db.execute(
            "UPDATE photo_categories SET total_pages=?,total_sets=?,updated_at=? WHERE key=?",
            (int(total_pages or 0), int(total_sets or 0), now_str(), key),
        )

    def leaf_categories(self, keys: list[str] | None = None) -> list[dict]:
        all_items = self.categories()
        by_key = {str(item["key"]): item for item in all_items}
        selected = []
        if keys:
            for key in keys:
                item = by_key.get(str(key))
                if not item:
                    continue
                if item.get("kind") == "group":
                    selected.extend(
                        child for child in all_items
                        if str(child.get("parent_key") or "") == str(key) and child.get("kind") != "group"
                    )
                elif item.get("kind") != "external":
                    selected.append(item)
        else:
            selected = [item for item in all_items if item.get("kind") != "group" and item.get("kind") != "external"]
        # 去重并保持排序
        seen = set()
        out = []
        for item in selected:
            key = str(item["key"])
            if key not in seen:
                seen.add(key)
                out.append(item)
        return out

    # --------------------------------------------------------------------- sets
    def upsert_set(self, card: dict, category_key: str = "", category_label: str = "") -> tuple[int, bool]:
        source = str(card.get("source") or "xiuren")
        site_id = str(card.get("site_id") or "").strip()
        if not site_id:
            raise ValueError("写真套图缺少 site_id")
        existing = self.db.query_one(
            "SELECT id,state,pdf_path FROM photo_sets WHERE source=? AND site_id=?",
            (source, site_id),
        )
        ts = now_str()
        tags = _tags(card.get("tags"))
        if existing:
            self.db.execute(
                """UPDATE photo_sets SET
                       category_key=CASE WHEN ?<>'' THEN ? ELSE category_key END,
                       category_label=CASE WHEN ?<>'' THEN ? ELSE category_label END,
                       title=?,url=?,cover_url=CASE WHEN ?<>'' THEN ? ELSE cover_url END,
                       published_at=CASE WHEN ?<>'' THEN ? ELSE published_at END,
                       tags_json=CASE WHEN ?<>'[]' THEN ? ELSE tags_json END,
                       total_images=CASE WHEN ?>0 THEN ? ELSE total_images END,
                       updated_at=?,last_scraped_at=?
                   WHERE id=?""",
                (
                    category_key, category_key, category_label, category_label,
                    str(card.get("title") or site_id), str(card.get("url") or ""),
                    str(card.get("cover_url") or ""), str(card.get("cover_url") or ""),
                    str(card.get("published_at") or ""), str(card.get("published_at") or ""),
                    json_dumps(tags), json_dumps(tags),
                    int(card.get("total_images") or 0), int(card.get("total_images") or 0),
                    ts, ts, int(existing["id"]),
                ),
            )
            return int(existing["id"]), False
        cur = self.db.execute(
            """INSERT INTO photo_sets(
                   source,site_id,category_key,category_label,title,url,cover_url,published_at,
                   tags_json,total_images,downloaded_images,state,created_at,updated_at,last_scraped_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                source, site_id, category_key, category_label, str(card.get("title") or site_id),
                str(card.get("url") or ""), str(card.get("cover_url") or ""),
                str(card.get("published_at") or ""), json_dumps(tags),
                int(card.get("total_images") or 0), 0, "new", ts, ts, ts,
            ),
        )
        return int(cur.lastrowid), True

    def get_set(self, set_id: int) -> dict | None:
        row = self.db.query_one("SELECT * FROM photo_sets WHERE id=?", (set_id,))
        if not row:
            return None
        item = dict(row)
        item["tags"] = _tags(item.pop("tags_json", "[]"))
        item["images"] = [dict(img) for img in self.db.query(
            "SELECT * FROM photo_images WHERE set_id=? ORDER BY idx", (set_id,)
        )]
        return item

    def get_by_site_id(self, source: str, site_id: str) -> dict | None:
        row = self.db.query_one(
            "SELECT id FROM photo_sets WHERE source=? AND site_id=?", (source, site_id)
        )
        return self.get_set(int(row["id"])) if row else None

    def list_sets(
        self,
        category: str = "",
        tag: str = "",
        q: str = "",
        state: str = "all",
        sort: str = "updated",
        page: int = 1,
        per_page: int = 36,
        favorite: bool = False,
        exclude_categories: list[str] | None = None,
        source: str = "",
    ) -> dict:
        where = ["1=1"]
        params: list[Any] = []
        if source:
            where.append("s.source=?")
            params.append(str(source))
        if category:
            # 选中一级分组时包含其下所有子分类
            where.append("(s.category_key=? OR s.category_key IN (SELECT key FROM photo_categories WHERE parent_key=?))")
            params.extend([category, category])
        exclude = [str(item).strip() for item in (exclude_categories or []) if str(item).strip()]
        if isinstance(exclude_categories, str):
            exclude = [item.strip() for item in exclude_categories.split(",") if item.strip()]
        if exclude:
            where.append(f"s.category_key NOT IN ({','.join('?' * len(exclude))})")
            params.extend(exclude)
        if tag:
            where.append("EXISTS (SELECT 1 FROM json_each(CASE WHEN s.tags_json='' THEN '[]' ELSE s.tags_json END) jt WHERE jt.value=?)")
            params.append(tag)
        if q:
            like = f"%{q.strip()}%"
            where.append("(s.title LIKE ? OR s.site_id LIKE ? OR s.tags_json LIKE ?)")
            params.extend([like, like, like])
        if state and state != "all":
            if state == "pending":
                where.append("s.state IN ('new','queued','partial','failed')")
            elif state == "undone":
                where.append("s.state != 'done'")
            elif state == "downloading":
                where.append("s.state IN ('downloading','merging')")
            else:
                where.append("s.state=?")
                params.append(state)
        if favorite:
            where.append("s.favorite=1")
        order = {
            "updated": "s.updated_at DESC, s.id DESC",
            "published": "s.published_at DESC, s.id DESC",
            "title": "s.title COLLATE NOCASE ASC",
            "images": "s.total_images DESC, s.id DESC",
        }.get(sort, "s.updated_at DESC, s.id DESC")
        clause = " AND ".join(where)
        total = int(self.db.query_one(f"SELECT COUNT(*) AS n FROM photo_sets s WHERE {clause}", params)["n"])
        per_page = max(1, min(int(per_page or 36), 200))
        page = max(1, int(page or 1))
        rows = self.db.query(
            f"""SELECT s.*,
                       (SELECT COUNT(*) FROM photo_images i WHERE i.set_id=s.id AND i.path<>'') AS local_images
                FROM photo_sets s WHERE {clause}
                ORDER BY {order} LIMIT ? OFFSET ?""",
            [*params, per_page, (page - 1) * per_page],
        )
        items = []
        for row in rows:
            item = dict(row)
            item["tags"] = _tags(item.pop("tags_json", "[]"))
            items.append(item)
        return {
            "items": items,
            "total": total,
            "page": page,
            "per_page": per_page,
            "pages": max(1, (total + per_page - 1) // per_page),
        }

    def collect_ids(
        self, ids: list[int] | None = None, filters: dict | None = None, limit: int = 0
    ) -> list[int]:
        if ids:
            clean = []
            for value in ids:
                try:
                    clean.append(int(value))
                except (TypeError, ValueError):
                    continue
            return clean[: int(limit)] if limit else clean
        filters = filters or {}
        exclude_categories = filters.get("exclude_categories") or []
        source = str(filters.get("source") or "")
        data = self.list_sets(
            category=str(filters.get("category") or ""),
            tag=str(filters.get("tag") or ""),
            q=str(filters.get("q") or ""),
            state=str(filters.get("state") or "pending"),
            sort=str(filters.get("sort") or "updated"),
            page=1,
            per_page=200,
            favorite=bool(filters.get("favorite")),
            exclude_categories=exclude_categories,
            source=source,
        )
        out = [int(item["id"]) for item in data["items"]]
        # 超过 200 条时继续翻页，保证“当前筛选全部采集”不是只采第一页。
        page = 2
        while len(out) < data["total"] and (not limit or len(out) < limit):
            more = self.list_sets(
                category=str(filters.get("category") or ""), tag=str(filters.get("tag") or ""),
                q=str(filters.get("q") or ""), state=str(filters.get("state") or "pending"),
                sort=str(filters.get("sort") or "updated"), page=page, per_page=200,
                favorite=bool(filters.get("favorite")),
                exclude_categories=exclude_categories,
                source=source,
            )
            if not more["items"]:
                break
            out.extend(int(item["id"]) for item in more["items"])
            page += 1
        return out[: int(limit)] if limit else out

    def replace_images(self, set_id: int, images: list[dict]) -> None:
        # F06：详情解析出空图片列表时不替换已有图片记录（调用方同样会守住，
        # 这里再兜底一次：空列表 == 没有新数据，不是“这套图没有图”）。
        if not images:
            return
        # P1：DELETE + 逐条 INSERT 必须在一个事务里。以前每条 execute 自动提交，
        # 进程在中间崩溃/磁盘满会留下「空图列表」或半套；外面虽然大多数调用
        # 已经包了 transaction，这个公共方法自身也应该原子。
        with self.db.transaction():
            self.db.execute("DELETE FROM photo_images WHERE set_id=?", (set_id,))
            for index, image in enumerate(images, 1):
                url = str(image.get("url") or "").strip()
                if not url:
                    continue
                self.db.execute(
                    "INSERT INTO photo_images(set_id,idx,url,path,bytes,content_type) VALUES(?,?,?,?,?,?)",
                    (set_id, int(image.get("idx") or index), url, "", 0, ""),
                )

    def set_image_done(self, set_id: int, idx: int, path: str, size: int, content_type: str = "") -> None:
        self.db.execute(
            "UPDATE photo_images SET path=?,bytes=?,content_type=? WHERE set_id=? AND idx=?",
            (path, int(size or 0), content_type or "", set_id, idx),
        )

    def set_images_done_bulk(self, set_id: int, rows: list[tuple]) -> None:
        """批量写回已下载图片的路径/大小（一个事务，避免每张图一次提交）。"""
        clean = [(int(idx), str(path), int(size or 0), str(ctype or ""))
                 for idx, path, size, ctype in rows]
        if not clean:
            return
        with self.db.transaction():
            for idx, path, size, ctype in clean:
                self.db.execute(
                    "UPDATE photo_images SET path=?,bytes=?,content_type=? "
                    "WHERE set_id=? AND idx=?",
                    (path, size, ctype, int(set_id), idx),
                )

    def tag_sync_fresh_ids(self, ids: list[int], cutoff_stamp: str) -> set[int]:
        """标签同步可跳过的套图：最近已同步、已有标签且已知图片数。

        ``cutoff_stamp`` 是「YYYY-MM-DD HH:MM:SS」格式字符串，``last_scraped_at``
        同格式，可直接按字符串比较。
        """
        out: set[int] = set()
        clean = [int(item) for item in ids]
        for start in range(0, len(clean), 500):
            chunk = clean[start:start + 500]
            marks = ",".join("?" for _ in chunk)
            for row in self.db.query(
                f"SELECT id,last_scraped_at,tags_json,total_images "
                f"FROM photo_sets WHERE id IN ({marks})", chunk
            ):
                tags = str(row["tags_json"] or "").strip()
                if (str(row["last_scraped_at"] or "") >= cutoff_stamp
                        and int(row["total_images"] or 0) > 0
                        and tags not in ("", "[]")):
                    out.add(int(row["id"]))
        return out

    def clear_image_paths(self, set_id: int) -> None:
        self.db.execute("UPDATE photo_images SET path='' WHERE set_id=?", (set_id,))

    def recover_interrupted(self, message: str = "上次采集被中断，请重试") -> int:
        """进程重启后把卡在 downloading 的套图落成 failed，避免状态永久悬空。"""
        cur = self.db.execute(
            "UPDATE photo_sets SET state='failed',error=?,updated_at=? WHERE state IN ('downloading','merging')",
            (message, now_str()),
        )
        return int(cur.rowcount or 0)

    def recover_pending(self) -> int:
        """进程重启后把中断的下载放回排队；合并中的保留给合并队列恢复。"""
        cur = self.db.execute(
            "UPDATE photo_sets SET state='queued',error='',updated_at=? WHERE state='downloading'",
            (now_str(),),
        )
        return int(cur.rowcount or 0)

    def list_ids_by_state(self, state: str, limit: int = 0) -> list[int]:
        sql = "SELECT id FROM photo_sets WHERE state=? ORDER BY updated_at,id"
        params: list[Any] = [state]
        if limit:
            sql += " LIMIT ?"
            params.append(int(limit))
        return [int(row["id"]) for row in self.db.query(sql, params)]

    def states_for_ids(self, ids: list[int]) -> dict[int, str]:
        """批量取 id→state，避免对每个 id 单独 get_set（那会连带查图片表）。"""
        clean = [int(item) for item in ids]
        out: dict[int, str] = {}
        for start in range(0, len(clean), 500):
            chunk = clean[start:start + 500]
            marks = ",".join("?" for _ in chunk)
            for row in self.db.query(
                f"SELECT id,state FROM photo_sets WHERE id IN ({marks})", chunk
            ):
                out[int(row["id"])] = str(row["state"] or "")
        return out

    def mark_queued(self, ids: list[int]) -> None:
        """把一批套图标成 queued（一条 UPDATE / 500 本，避免逐本提交）。"""
        clean = [int(item) for item in ids]
        ts = now_str()
        for start in range(0, len(clean), 500):
            chunk = clean[start:start + 500]
            marks = ",".join("?" for _ in chunk)
            self.db.execute(
                f"UPDATE photo_sets SET state='queued', error='', updated_at=? "
                f"WHERE id IN ({marks})",
                [ts, *chunk],
            )

    def relink_cbz_paths(self) -> int:
        """PDF 转成 CBZ 后，把还指着 .pdf 的记录改到同名 .cbz 上。"""
        from pathlib import Path

        rows = self.db.query(
            "SELECT id,pdf_path FROM photo_sets WHERE pdf_path LIKE '%.pdf'"
        )
        changed = 0
        for row in rows:
            old = str(row["pdf_path"] or "")
            if not old:
                continue
            cbz = Path(old).with_suffix(".cbz")
            if not cbz.is_file():
                continue
            self.update_set(int(row["id"]), pdf_path=str(cbz), pdf_size=int(cbz.stat().st_size))
            changed += 1
        return changed

    def update_set(self, set_id: int, **fields: Any) -> None:
        allowed = {
            "category_key", "category_label", "title", "url", "cover_url", "cover_path",
            "published_at", "total_images", "downloaded_images", "state", "pdf_path",
            "pdf_size", "page_count", "error", "favorite", "last_scraped_at", "collected_at",
        }
        parts: list[str] = []
        params: list[Any] = []
        for key, value in fields.items():
            if key == "tags":
                parts.append("tags_json=?")
                params.append(json_dumps(_tags(value)))
            elif key in allowed:
                parts.append(f"{key}=?")
                params.append(value)
        if not parts:
            return
        parts.append("updated_at=?")
        params.append(now_str())
        params.append(int(set_id))
        self.db.execute(f"UPDATE photo_sets SET {', '.join(parts)} WHERE id=?", params)
        if "tags" in fields:
            self.invalidate_tags()

    def tags(self, source: str = "", limit: int = 300, ttl: float = 0.0,
             exclude_categories: list[str] | set[str] | None = None) -> list[dict]:
        source = str(source or "")
        exclude = tuple(sorted({str(item) for item in (exclude_categories or []) if str(item)}))
        cache_key = (source, exclude)
        if ttl > 0:
            with self._tags_lock:
                cached_at, cached, cached_key = self._tags_cache
                if cached_at and cached_key == cache_key and time.monotonic() - cached_at < ttl:
                    return [dict(item) for item in cached]
        where = ["jt.value<>''"]
        params: list[Any] = []
        if source:
            where.insert(0, "s.source=?")
            params.append(source)
        if exclude:
            where.append(f"s.category_key NOT IN ({','.join('?' for _ in exclude)})")
            params.extend(exclude)
        params.append(int(limit))
        rows = self.db.query(
            f"""SELECT jt.value AS name, COUNT(*) AS count
               FROM photo_sets s, json_each(CASE WHEN s.tags_json='' THEN '[]' ELSE s.tags_json END) jt
               WHERE {' AND '.join(where)}
               GROUP BY jt.value ORDER BY count DESC, name LIMIT ?""",
            params,
        )
        data = [{"name": str(row["name"]), "count": int(row["count"])} for row in rows]
        with self._tags_lock:
            self._tags_cache = (time.monotonic(), [dict(item) for item in data], cache_key)
        return data

    def invalidate_tags(self) -> None:
        with self._tags_lock:
            self._tags_cache = (0.0, [], ("", ()))

    def stats(self, source: str = "", ttl: float = 0.0,
              exclude_categories: list[str] | set[str] | None = None) -> dict:
        source = str(source or "")
        exclude = tuple(sorted({str(item) for item in (exclude_categories or []) if str(item)}))
        cache_key = (source, exclude)
        if ttl > 0:
            with self._stats_lock:
                cached_at, cached, cached_key = self._stats_cache
                if cached_at and cached_key == cache_key and time.monotonic() - cached_at < ttl:
                    return dict(cached)
        with self._stats_build_lock:
            now = time.monotonic()
            if ttl > 0:
                with self._stats_lock:
                    cached_at, cached, cached_key = self._stats_cache
                    if cached_at and cached_key == cache_key and now - cached_at < ttl:
                        return dict(cached)
            data = self._stats_uncached(source, exclude)
            with self._stats_lock:
                self._stats_cache = (now, dict(data), cache_key)
            return data

    def _stats_uncached(self, source: str, exclude: tuple[str, ...] = ()) -> dict:
        where: list[str] = []
        params: list[Any] = []
        if source:
            where.append("source=?")
            params.append(source)
        if exclude:
            where.append(f"category_key NOT IN ({','.join('?' for _ in exclude)})")
            params.extend(exclude)
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        row = self.db.query_one(
            f"""SELECT COUNT(*) AS total,
                      SUM(CASE WHEN state='done' THEN 1 ELSE 0 END) AS done,
                      SUM(CASE WHEN state IN ('new','queued','partial','failed') THEN 1 ELSE 0 END) AS pending,
                      SUM(CASE WHEN state='failed' THEN 1 ELSE 0 END) AS failed,
                      SUM(CASE WHEN state='queued' THEN 1 ELSE 0 END) AS queued,
                      SUM(CASE WHEN state='downloading' THEN 1 ELSE 0 END) AS downloading,
                      SUM(CASE WHEN state='merging' THEN 1 ELSE 0 END) AS merging,
                      COALESCE(SUM(total_images),0) AS images,
                      COALESCE(SUM(pdf_size),0) AS pdf_bytes
               FROM photo_sets {clause}""",
            params,
        )
        data = {key: int(row[key] or 0) for key in ("total", "done", "pending", "failed", "queued", "downloading", "merging", "images", "pdf_bytes")}
        data["downloading"] += data.get("merging", 0)
        data["undone"] = max(0, data["total"] - data["done"])
        cat_where: list[str] = ["enabled=1"]
        cat_params: list[Any] = []
        if source:
            cat_where.append("source=?")
            cat_params.append(source)
        if exclude:
            cat_where.append(f"key NOT IN ({','.join('?' for _ in exclude)})")
            cat_params.extend(exclude)
        data["categories"] = int(self.db.query_one(
            f"SELECT COUNT(*) AS n FROM photo_categories WHERE {' AND '.join(cat_where)}", cat_params
        )["n"])
        return data
