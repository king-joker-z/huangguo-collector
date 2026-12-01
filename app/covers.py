"""已下载分集的封面补全（从视频抽帧，写 Jellyfin -thumb.jpg）；以及缺失图片的重新采集补全。"""
from __future__ import annotations

import threading
from pathlib import Path

from . import nfo
from .config import COVERS_DIR, module_group
from .db import Database, now_str
from .groupctx import reset_group, set_group
from .settings import Settings


class CoverBackfillManager:
    def __init__(self, db: Database, settings: Settings) -> None:
        self.db = db
        self.settings = settings
        self.lock = threading.RLock()
        self.thread: threading.Thread | None = None
        self.job = self._idle()

    @staticmethod
    def _idle() -> dict:
        return {
            "state": "idle",
            "total": 0,
            "done": 0,
            "filled": 0,
            "failed": 0,
            "message": "",
            "started_at": "",
            "finished_at": "",
        }

    def status(self) -> dict:
        with self.lock:
            return dict(self.job)

    def start(self, drama_ids: list[int] | None = None, force: bool = False,
              group: str = "") -> tuple[bool, str]:
        with self.lock:
            if self.job.get("state") == "running":
                return False, "封面补全任务正在进行中"
            rows = self._collect(drama_ids, group)
            self.job = self._idle()
            self.job.update(
                {
                    "state": "running",
                    "total": len(rows),
                    "message": f"准备补全 {len(rows)} 集封面",
                    "started_at": now_str(),
                }
            )
            self.thread = threading.Thread(
                target=self._run, args=(rows, force), name="cover-backfill", daemon=True
            )
            self.thread.start()
        return True, f"开始补全 {len(rows)} 集封面"

    def _collect(self, drama_ids: list[int] | None, group: str = "") -> list[dict]:
        params: list = []
        table = self.db.scope_table(group)
        sql = f"""SELECT e.drama_id,e.ep,e.file_path,e.duration,e.cover_path
                 FROM episodes e JOIN {table} d ON d.id=e.drama_id WHERE e.state='done'"""
        if drama_ids:
            sql += f" AND e.drama_id IN ({','.join('?' for _ in drama_ids)})"
            params.extend(drama_ids)
        sql += " ORDER BY e.drama_id, e.ep"
        return [dict(row) for row in self.db.query(sql, params)]

    def _run(self, rows: list[dict], force: bool) -> None:
        filled = failed = 0
        try:
            for index, row in enumerate(rows, start=1):
                drama = self.db.get_drama(int(row["drama_id"]))
                token = set_group(module_group(str(drama["module"] or ""))) if drama else None
                try:
                    episode = self.db.get_episode(int(row["drama_id"]), int(row["ep"]))
                    if not drama or not episode:
                        failed += 1
                    else:
                        try:
                            target = nfo.generate_episode_thumb(
                                self.settings, dict(drama), dict(episode), row.get("file_path")
                            )
                            if target:
                                self.db.set_episode_cover(int(row["drama_id"]), int(row["ep"]), target)
                                nfo.write_episode_nfo(self.settings, dict(drama), dict(episode))
                                filled += 1
                            else:
                                failed += 1
                        except Exception:
                            failed += 1
                finally:
                    if token is not None:
                        reset_group(token)
                with self.lock:
                    self.job.update(
                        done=index,
                        filled=filled,
                        failed=failed,
                        message=f"补全集封面 {index}/{len(rows)}",
                    )
            with self.lock:
                self.job.update(
                    state="done",
                    message=f"完成：补全 {filled} 集，失败 {failed} 集",
                    finished_at=now_str(),
                )
        except Exception as exc:
            with self.lock:
                self.job.update(
                    state="error",
                    message=f"补全异常：{exc}",
                    finished_at=now_str(),
                )


def missing_images(settings: Settings, drama, episodes) -> list[str]:
    """检查一条已下载条目的图片缺口：poster / fanart / 缩略图 / 站点封面。"""
    folder = nfo.show_folder(settings, drama)
    gaps: list[str] = []
    cover_text = str(drama.get("cover_path") or "").strip()
    cover = Path(cover_text) if cover_text else Path("/nonexistent-cover")
    site_cover = COVERS_DIR / f"{drama.get('site_id') or ''}.jpg"
    if not (cover_text and cover.is_file() and cover.stat().st_size > 0) and not (
        site_cover.is_file() and site_cover.stat().st_size > 0
    ):
        gaps.append("cover")
    poster = folder / "poster.jpg"
    if not (poster.exists() and poster.stat().st_size > 0):
        gaps.append("poster")
    group = module_group(str(drama.get("module") or ""))
    if settings.get("write_fanart", group=group) == "1":
        fanart = folder / "fanart.jpg"
        if not (fanart.exists() and fanart.stat().st_size > 0):
            gaps.append("fanart")
    for episode in episodes:
        if episode.get("state") != "done":
            continue
        thumb = nfo.episode_thumb_path(settings, drama, int(episode.get("ep") or 0))
        if not (thumb.exists() and thumb.stat().st_size > 0):
            gaps.append("thumb")
            break
    return gaps


class ImageRepairManager:
    """扫描已下载条目里缺图的项目：先重新采集详情与封面，再重建 poster/fanart/缩略图。"""

    def __init__(self, db: Database, settings: Settings, scrapers) -> None:
        self.db = db
        self.settings = settings
        self.scrapers = scrapers or {}
        self.lock = threading.RLock()
        self.thread: threading.Thread | None = None
        self.job = self._idle()

    @staticmethod
    def _idle() -> dict:
        return {
            "state": "idle",
            "total": 0,
            "done": 0,
            "fixed": 0,
            "failed": 0,
            "missing": 0,
            "message": "",
            "errors": [],
            "started_at": "",
            "finished_at": "",
        }

    def status(self) -> dict:
        with self.lock:
            return dict(self.job)

    def collect(self, group: str = "", drama_ids: list[int] | None = None) -> list[dict]:
        table = self.db.scope_table(group)
        sql = (f"SELECT d.id FROM dramas d JOIN {table} s ON s.id=d.id "
               "WHERE EXISTS (SELECT 1 FROM episodes e WHERE e.drama_id=d.id AND e.state='done')")
        params: list = []
        if drama_ids:
            sql += f" AND d.id IN ({','.join('?' for _ in drama_ids)})"
            params.extend(int(i) for i in drama_ids)
        hits: list[dict] = []
        for row in self.db.query(sql, params):
            detail = self.db.get_drama_detail(int(row["id"]))
            if not detail:
                continue
            episodes = detail.get("episodes") or []
            gaps = missing_images(self.settings, detail, episodes)
            if gaps:
                hits.append({"id": int(row["id"]), "title": detail.get("title_zh") or detail.get("title") or "",
                             "gaps": gaps})
        return hits

    def start(self, group: str = "", drama_ids: list[int] | None = None) -> tuple[bool, str]:
        with self.lock:
            if self.job.get("state") == "running":
                return False, "补图任务正在进行中"
            hits = self.collect(group, drama_ids)
            self.job = self._idle()
            self.job.update({
                "state": "running",
                "total": len(hits),
                "missing": len(hits),
                "message": f"准备补全 {len(hits)} 部的缺失图片",
                "started_at": now_str(),
            })
            self.thread = threading.Thread(
                target=self._run, args=(hits,), name="image-repair", daemon=True
            )
            self.thread.start()
        return True, f"开始补全 {len(hits)} 部的缺失图片"

    def _rescue_cover(self, drama: dict, scrapers: dict) -> bool:
        """重新采集详情并保存站点封面，成功返回 True。"""
        source = str(drama.get("source") or "huangguo")
        scraper = scrapers.get(source)
        if scraper is None:
            return False
        try:
            detail = scraper.fetch_detail(str(drama["site_id"]))
        except Exception:
            return False
        try:
            self.db.apply_detail(str(drama["site_id"]), detail)
        except Exception:
            pass
        cover_url = str(detail.get("cover_url") or "")
        if not cover_url:
            return False
        try:
            return bool(scraper.save_cover(str(drama["site_id"]), cover_url))
        except Exception:
            return False

    def _run(self, hits: list[dict]) -> None:
        fixed = failed = 0
        errors: list[str] = []
        try:
            for index, hit in enumerate(hits, start=1):
                drama = self.db.get_drama(int(hit["id"]))
                token = set_group(module_group(str(drama["module"] or ""))) if drama else None
                try:
                    if not drama:
                        failed += 1
                        continue
                    detail = self.db.get_drama_detail(int(hit["id"])) or dict(drama)
                    episodes = detail.get("episodes") or []
                    if "cover" in (hit.get("gaps") or []) or not Path(
                        str(drama.get("cover_path") or "")
                    ).exists():
                        self._rescue_cover(dict(drama), self.scrapers)
                        fresh = self.db.get_drama(int(hit["id"]))
                        if fresh:
                            drama = fresh
                            detail = self.db.get_drama_detail(int(hit["id"])) or detail
                            episodes = detail.get("episodes") or episodes
                    nfo.write_art(self.settings, detail, force=True)
                    nfo.refresh_fanart_thumb(self.settings, detail, episodes)
                    remaining = missing_images(self.settings, detail, episodes)
                    if remaining:
                        failed += 1
                        errors.append(f"#{hit['id']} {hit.get('title') or ''} 仍缺 {','.join(remaining)}")
                    else:
                        fixed += 1
                except Exception as exc:
                    failed += 1
                    errors.append(f"#{hit['id']}: {exc}")
                finally:
                    if token is not None:
                        reset_group(token)
                with self.lock:
                    self.job.update(
                        done=index, fixed=fixed, failed=failed,
                        message=f"补全缺失图片 {index}/{len(hits)}",
                    )
            with self.lock:
                self.job.update(
                    state="done",
                    fixed=fixed,
                    failed=failed,
                    message=f"完成：补齐 {fixed} 部" + (f"，仍缺 {failed} 部" if failed else ""),
                    errors=errors[-20:],
                    finished_at=now_str(),
                )
        except Exception as exc:
            with self.lock:
                self.job.update(state="error", message=f"补图异常：{exc}", finished_at=now_str())
