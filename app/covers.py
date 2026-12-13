"""已下载分集的封面补全（从视频抽帧，写 Jellyfin -thumb.jpg）；以及缺失图片的重新采集补全。"""
from __future__ import annotations

import io
import logging
import os
import platform
import threading
import time
from pathlib import Path

from PIL import Image

from . import nfo
from .config import COVERS_DIR, VERSION, module_group
from .db import Database, now_str
from .domain.progress import attach_progress
from .groupctx import reset_group, set_group
from .settings import Settings

logger = logging.getLogger(__name__)


class CoverBackfillManager:
    def __init__(self, db: Database, settings: Settings) -> None:
        self.db = db
        self.settings = settings
        self.lock = threading.RLock()
        self.thread: threading.Thread | None = None
        self._stop = threading.Event()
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
            return attach_progress(dict(self.job), unit="集")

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
            self._stop.clear()
            self.thread.start()
        return True, f"开始补全 {len(rows)} 集封面"

    def stop(self) -> bool:
        """停止封面补全：当前这一集收尾后退出，不丢已完成的进度。"""
        with self.lock:
            if self.job.get("state") != "running":
                return False
            self._stop.set()
            self.job["stopping"] = True
            self.job["message"] = "正在停止封面补全…"
            thread = self.thread
        if thread and thread.is_alive():
            thread.join(timeout=3.0)
        return True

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
        stopped = False
        try:
            for index, row in enumerate(rows, start=1):
                if self._stop.is_set():
                    stopped = True
                    break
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
                    # 进度隔离：done 只计成功数，失败单列；「已处理」写 sub_done，
                    # 否则失败会被 Progress 契约钳成 0（显示 100% 完成、0 失败）。
                    self.job.update(
                        done=filled,
                        failed=failed,
                        sub_done=index,
                        sub_total=len(rows),
                        filled=filled,
                        message=f"补全集封面 {index}/{len(rows)}",
                    )
            with self.lock:
                if stopped:
                    self.job.update(
                        state="canceled",
                        message=f"已停止：补全 {filled} 集，失败 {failed} 集",
                        finished_at=now_str(),
                    )
                else:
                    self.job.update(
                        state="partial" if failed else "done",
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
        finally:
            self.db.close_thread_read_conn()


def cover_names(folder: Path) -> set[str] | None:
    """一个目录里的文件名集合（一次 readdir），目录不可读返回 None。"""
    try:
        with os.scandir(str(folder)) as it:
            return {entry.name for entry in it}
    except OSError:
        return None


def cover_missing(drama, cached_names: set[str] | None = None) -> bool:
    """站点封面：DB 路径失效或文件不存在时，再看 data/covers 里按 site_id 命名的缓存。

    ``cached_names`` 是所属封面目录的文件名集合：整库扫描时传进来，几千部剧
    就只列举一次目录，而不是每部剧两次 stat（NAS 上这是分钟级的差距）。
    用集合时只看文件名、不再逐部剧看大小；0 字节封面会当作存在——卡片接口
    自己还会按大小回退远程图，补图任务也仍按真实大小重算，不会漏修。
    """
    text = str(drama.get("cover_path") or "").strip()
    if text:
        cover = Path(text)
        if cached_names is not None and not _outside(cover, COVERS_DIR):
            if cover.name in cached_names:
                return False
        else:
            try:
                if cover.is_file() and cover.stat().st_size > 0:
                    return False
            except OSError:
                pass
    site_cover = COVERS_DIR / f"{drama.get('site_id') or ''}.jpg"
    if cached_names is not None:
        return site_cover.name not in cached_names
    try:
        return not (site_cover.is_file() and site_cover.stat().st_size > 0)
    except OSError:
        return True


def _outside(path: Path, folder: Path) -> bool:
    """词法判断是否在目录之外（不用 resolve，避免每部剧一次 _getfinalpathname）。"""
    left = os.path.normcase(os.path.normpath(str(path)))
    right = os.path.normcase(os.path.normpath(str(folder)))
    try:
        rel = os.path.relpath(left, right)
    except ValueError:  # 跨盘符
        return True
    return rel.startswith("..") or rel == "."


def has_file(path) -> bool:
    """文件存在且非空。一次 os.stat，而不是 exists() + stat() 两次。"""
    try:
        return os.stat(str(path)).st_size > 0
    except OSError:
        return False


def missing_images(settings: Settings, drama, episodes,
                   cached_names: set[str] | None = None) -> list[str]:
    """检查一条已下载条目的图片缺口：poster / fanart / 缩略图 / 站点封面。"""
    folder = nfo.show_folder(settings, drama)
    gaps: list[str] = []
    if cover_missing(drama, cached_names):
        gaps.append("cover")
    poster = folder / "poster.jpg"
    if not has_file(poster):
        gaps.append("poster")
    group = module_group(str(drama.get("module") or ""))
    if settings.get("write_fanart", group=group) == "1":
        fanart = folder / "fanart.jpg"
        if not has_file(fanart):
            gaps.append("fanart")
    for episode in episodes:
        if episode.get("state") != "done":
            continue
        thumb = nfo.episode_thumb_path(settings, drama, int(episode.get("ep") or 0))
        if not has_file(thumb):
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
        self._stop = threading.Event()
        self.job = self._idle()

    @staticmethod
    def _idle() -> dict:
        return {
            "state": "idle",
            "total": 0,
            "done": 0,
            "fixed": 0,
            "failed": 0,
            "episodes": 0,
            "missing": 0,
            "message": "",
            "errors": [],
            "started_at": "",
            "finished_at": "",
        }

    def status(self) -> dict:
        with self.lock:
            return attach_progress(dict(self.job), unit="张")

    def collect(self, group: str = "", drama_ids: list[int] | None = None,
                episode_covers: bool = False) -> list[dict]:
        """只查必要字段，几千部短剧也能秒出结果；只有已下载的才去算 poster/thumb。

        这一路以前是「每部剧两次 stat 查封面 + 每部已下载剧再查一次详情」：
        整库 3,373 部时是六七千次文件系统调用加三千次查询，NAS 上预览按钮直接转圈。
        现在封面目录只列举一次，详情与分集各用一条查询批量取回。
        """
        table = self.db.scope_table(group)
        sql = (f"SELECT d.id,d.title,d.title_zh,d.actors_json,d.year,d.premiered,d.author,"
               f"d.keep_separate,d.cover_path,d.site_id,d.module,d.source,"
               f"(SELECT COUNT(*) FROM episodes e WHERE e.drama_id=d.id AND e.state='done') done_ep "
               f"FROM dramas d JOIN {table} s ON s.id=d.id")
        params: list = []
        if drama_ids:
            sql += f" WHERE d.id IN ({','.join('?' for _ in drama_ids)})"
            params.extend(int(i) for i in drama_ids)
        rows = [dict(r) for r in self.db.query(sql, params)]
        missing_eps: dict[int, int] = {}
        if episode_covers:
            for r in self.db.query(
                "SELECT drama_id, COUNT(*) n FROM episodes WHERE IFNULL(cover_path,'')='' GROUP BY drama_id"
            ):
                missing_eps[int(r["drama_id"])] = int(r["n"])
        # 已下载剧的分集号：一次查回，避免每部剧再 get_drama_detail()
        done_eps: dict[int, list[dict]] = {}
        wanted = {int(r["id"]) for r in rows if int(r.get("done_ep") or 0) > 0}
        if wanted:
            for r in self.db.query(
                "SELECT drama_id, ep FROM episodes WHERE state='done' ORDER BY drama_id, ep"
            ):
                drama_id = int(r["drama_id"])
                if drama_id in wanted:
                    done_eps.setdefault(drama_id, []).append(
                        {"ep": int(r["ep"] or 0), "state": "done"})
        names = cover_names(COVERS_DIR)
        hits: list[dict] = []
        for row in rows:
            gaps: list[str] = []
            if int(row.get("done_ep") or 0) > 0:
                gaps = missing_images(self.settings, row, done_eps.get(int(row["id"])) or [],
                                      cached_names=names)
            elif cover_missing(row, names):
                gaps.append("cover")
            if episode_covers and missing_eps.get(int(row["id"])):
                provider = self.scrapers.get(str(row.get("source") or "huangguo"))
                if provider is not None and hasattr(provider, "save_episode_covers"):
                    gaps.append("episode_covers")
            if gaps:
                hits.append({"id": int(row["id"]), "title": row.get("title") or "", "gaps": gaps})
        return hits

    def start(self, group: str = "", drama_ids: list[int] | None = None,
              episode_covers: bool = False) -> tuple[bool, str]:
        with self.lock:
            if self.job.get("state") == "running":
                return False, "补图任务正在进行中"
            hits = self.collect(group, drama_ids, episode_covers=episode_covers)
            self.job = self._idle()
            self.job.update({
                "state": "running",
                "total": len(hits),
                "missing": len(hits),
                "message": f"准备补全 {len(hits)} 部的缺失图片",
                "started_at": now_str(),
            })
            self.thread = threading.Thread(
                target=self._run, args=(hits, episode_covers), name="image-repair", daemon=True
            )
            self._stop.clear()
            self.thread.start()
        logger.info("补图任务启动：%d 部，集封面=%s", len(hits), episode_covers)
        return True, f"开始补全 {len(hits)} 部的缺失图片"

    def stop(self) -> bool:
        """停止补图：当前这一部收尾后退出，不丢已完成进度。"""
        with self.lock:
            if self.job.get("state") != "running":
                return False
            self._stop.set()
            self.job["stopping"] = True
            self.job["message"] = "正在停止补图…"
            thread = self.thread
        if thread and thread.is_alive():
            thread.join(timeout=3.0)
        return True

    def _rescue_cover(self, drama: dict, scrapers: dict) -> bool:
        """重新采集详情并保存站点封面，成功返回 True。"""
        source = str(drama.get("source") or "huangguo")
        scraper = scrapers.get(source)
        if scraper is None:
            logger.warning("补封面跳过 #%s：没有采集器 %s", drama.get("id"), source)
            return False
        try:
            detail = scraper.fetch_detail(str(drama["site_id"]))
        except Exception as exc:
            logger.warning("补封面详情失败 #%s site=%s：%s", drama.get("id"), drama.get("site_id"), exc)
            return False
        try:
            self.db.apply_detail(str(drama["site_id"]), detail)
        except Exception:
            logger.exception("补封面写回详情失败 #%s", drama.get("id"))
        cover_url = str(detail.get("cover_url") or "")
        if not cover_url:
            logger.warning("补封面失败 #%s：详情页没有 cover_url", drama.get("id"))
            return False
        try:
            saved = bool(scraper.save_cover(str(drama["site_id"]), cover_url))
        except Exception as exc:
            logger.warning("补封面下载异常 #%s url=%s：%s", drama.get("id"), cover_url, exc)
            return False
        if not saved:
            logger.warning("补封面下载为空 #%s url=%s", drama.get("id"), cover_url)
        return saved

    def _run(self, hits: list[dict], episode_covers: bool = False) -> None:
        fixed = failed = 0
        ep_saved = ep_failed = 0
        errors: list[str] = []
        stopped = False
        try:
            for index, hit in enumerate(hits, start=1):
                if self._stop.is_set():
                    stopped = True
                    break
                row = self.db.get_drama(int(hit["id"]))
                drama = dict(row) if row else None
                token = set_group(module_group(str(drama["module"] or ""))) if drama else None
                try:
                    if not drama:
                        failed += 1
                        continue
                    detail = self.db.get_drama_detail(int(hit["id"])) or dict(drama)
                    episodes = detail.get("episodes") or []
                    _cover_text = str(drama.get("cover_path") or "").strip()
                    if "cover" in (hit.get("gaps") or []) or not (
                        _cover_text and Path(_cover_text).exists()
                    ):
                        self._rescue_cover(dict(drama), self.scrapers)
                        fresh = self.db.get_drama(int(hit["id"]))
                        if fresh:
                            drama = fresh
                            detail = self.db.get_drama_detail(int(hit["id"])) or detail
                            episodes = detail.get("episodes") or episodes
                    if episode_covers and "episode_covers" in (hit.get("gaps") or []):
                        provider = self.scrapers.get(str(drama.get("source") or "huangguo"))
                        if provider is not None and hasattr(provider, "save_episode_covers"):
                            res = provider.save_episode_covers(str(drama["site_id"]))
                            ep_saved += int(res.get("saved") or 0)
                            ep_failed += int(res.get("failed") or 0)
                    done_eps = [e for e in episodes if e.get("state") == "done"]
                    if done_eps:
                        nfo.write_art(self.settings, detail, force=True)
                        nfo.refresh_fanart_thumb(self.settings, detail, episodes)
                        remaining = missing_images(self.settings, detail, episodes)
                    else:
                        remaining = ["cover"] if cover_missing(detail) else []
                    if remaining:
                        failed += 1
                        errors.append(f"#{hit['id']} {hit.get('title') or ''} 仍缺 {','.join(remaining)}")
                        logger.warning("补图仍缺 #%s %s：%s", hit.get("id"), hit.get("title"), ",".join(remaining))
                    else:
                        fixed += 1
                except Exception as exc:
                    failed += 1
                    errors.append(f"#{hit['id']}: {exc}")
                    logger.exception("补图失败 #%s %s：%s", hit.get("id"), hit.get("title"), exc)
                finally:
                    if token is not None:
                        reset_group(token)
                with self.lock:
                    # 进度隔离：done 只计成功（fixed），失败单列，「已处理」写 sub_done。
                    self.job.update(
                        done=fixed, failed=failed, episodes=ep_saved,
                        sub_done=index, sub_total=len(hits),
                        fixed=fixed,
                        message=f"补全缺失图片 {index}/{len(hits)}" + (f"，集封面 +{ep_saved}" if ep_saved else ""),
                    )
            with self.lock:
                self.job.update(
                    state="canceled" if stopped else ("partial" if failed else "done"),
                    fixed=fixed,
                    failed=failed,
                    message=(f"已停止：补齐 {fixed} 部" if stopped else f"完成：补齐 {fixed} 部")
                    + (f"，集封面 {ep_saved} 张" if ep_saved else "")
                    + (f"，仍缺 {failed} 部" if failed else ""),
                    errors=errors[-20:],
                    finished_at=now_str(),
                )
            logger.info("补图%s：补齐 %d 部，仍缺 %d 部，集封面 %d 张",
                        "已停止" if stopped else "完成", fixed, failed, ep_saved)
            if errors:
                logger.warning("补图未完成项：%s", "；".join(errors[-5:]))
        except Exception as exc:
            logger.exception("补图任务异常：%s", exc)
            with self.lock:
                self.job.update(state="error", message=f"补图异常：{exc}", finished_at=now_str())
        finally:
            self.db.close_thread_read_conn()


def recollect_drama(db: Database, settings: Settings, scrapers, drama_id: int,
                    force: bool = False, progress=None) -> dict:
    """单剧重采：详情 + 海报 + 分集封面（站点支持的）+ 已下载剧集的 NFO/art。

    ``progress(percent, message)`` 可选：任务中心据此把「5% / 30% / 100%」
    三步跳变成有阶段文案的进度（P0-5）。
    """
    def report(percent: int, message: str) -> None:
        if callable(progress):
            try:
                progress(int(percent), str(message))
            except Exception:  # 进度上报绝不能影响主流程
                logger.debug("重采进度上报失败", exc_info=True)

    row = db.get_drama(drama_id)
    if not row:
        return {"ok": False, "error": "剧集不存在"}
    drama = dict(row)
    source = str(drama.get("source") or "huangguo")
    provider = scrapers.get(source)
    if provider is None:
        return {"ok": False, "error": f"没有可用的采集器：{source}"}
    token = set_group(module_group(str(drama.get("module") or "")))
    try:
        had_cover = not cover_missing(drama)
        logger.info("重采开始 id=%s site=%s source=%s title=%s",
                    drama_id, drama.get("site_id"), source, drama.get("title"))
        report(20, "拉取详情…")
        detail = provider.fetch_detail(str(drama["site_id"]))
        db.apply_detail(str(drama["site_id"]), detail)
        report(45, "详情已更新")
        cover = ""
        if detail.get("cover_url"):
            cover = provider.save_cover(str(drama["site_id"]), str(detail["cover_url"])) or ""
            if cover:
                logger.info("重采封面成功 id=%s path=%s", drama_id, cover)
            else:
                logger.warning("重采封面失败 id=%s url=%s", drama_id, detail.get("cover_url"))
        else:
            logger.warning("重采未取到封面地址 id=%s site=%s", drama_id, drama.get("site_id"))
        report(60, "海报已更新" if cover else "海报未更新")
        eps_saved = eps_failed = 0
        if hasattr(provider, "save_episode_covers"):
            report(70, "补分集封面…")
            res = provider.save_episode_covers(str(drama["site_id"]), force=force)
            eps_saved = int(res.get("saved") or 0)
            eps_failed = int(res.get("failed") or 0)
            report(90, f"分集封面 +{eps_saved}，失败 {eps_failed}")
        fresh = db.get_drama_detail(drama_id)
        if fresh and int(fresh.get("done_ep") or 0) > 0:
            report(95, "写入 NFO / art…")
            try:
                nfo.write_art(settings, fresh, force=True)
                nfo.refresh_fanart_thumb(settings, fresh, fresh.get("episodes") or [])
            except Exception:
                pass
        report(100, "重采完成")
        title = (fresh or drama).get("title") or ""
        logger.info("重采完成 id=%s title=%s cover=%s eps_saved=%s eps_failed=%s",
                    drama_id, title, bool(cover), eps_saved, eps_failed)
        return {
            "ok": True,
            "title": title,
            "cover": bool(cover),
            "cover_missing": cover_missing(fresh or drama),
            "cover_kept": (not cover) and had_cover,
            "episodes_saved": eps_saved,
            "episodes_failed": eps_failed,
            "total_ep": int((fresh or {}).get("total_ep") or 0),
        }
    except Exception as exc:
        logger.exception("重采失败 id=%s site=%s：%s", drama_id, drama.get("site_id"), exc)
        return {"ok": False, "error": str(exc)[:200]}
    finally:
        reset_group(token)


def diagnose_cover(db: Database, settings: Settings, scrapers, drama_id: int) -> dict:
    """逐项检查单剧封面：详情接口、图片下载、解码、落盘目录。

    这是给 Docker/NAS 环境用的：不需要 SSH，页面上点一下就能看到卡在哪一步。
    """
    steps: list[dict] = []

    def add(name: str, ok: bool, detail: str = "", ms: float = 0) -> None:
        steps.append({"name": name, "ok": bool(ok), "detail": str(detail)[:500],
                      "ms": round(ms, 1) if ms else 0})

    row = db.get_drama(drama_id)
    if not row:
        return {"ok": False, "error": "剧集不存在", "steps": steps}
    drama = dict(row)
    source = str(drama.get("source") or "huangguo")
    provider = scrapers.get(source)
    add("运行环境", True, f"{platform.system()} {platform.release()} / Python {platform.python_version()}")
    add("版本", True, VERSION)
    add("封面目录", COVERS_DIR.is_dir(), f"{COVERS_DIR}（exists={COVERS_DIR.exists()}）")
    try:
        COVERS_DIR.mkdir(parents=True, exist_ok=True)
        probe = COVERS_DIR / ".diag_write"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        add("目录可写", True, str(COVERS_DIR))
    except OSError as exc:
        add("目录可写", False, f"{COVERS_DIR}：{exc}")
    add("采集器", provider is not None, source)
    if provider is None:
        return {"ok": False, "steps": steps, "drama": {"id": drama_id, "title": drama.get("title")}}
    detail = None
    start = time.time()
    try:
        detail = provider.fetch_detail(str(drama["site_id"]))
        add("拉取详情", True, f"cover_url={detail.get('cover_url') or '（空）'}", (time.time() - start) * 1000)
    except Exception as exc:
        add("拉取详情", False, f"{type(exc).__name__}: {exc}", (time.time() - start) * 1000)
    cover_url = str((detail or {}).get("cover_url") or drama.get("cover_url") or "")
    add("封面地址", bool(cover_url), cover_url or "详情与库中都没有 cover_url")
    content = b""
    if cover_url and hasattr(provider, "_fetch_image"):
        start = time.time()
        try:
            content = provider._fetch_image(cover_url) or b""
            add("下载图片", bool(content), f"{len(content)} bytes", (time.time() - start) * 1000)
        except Exception as exc:
            add("下载图片", False, f"{type(exc).__name__}: {exc}", (time.time() - start) * 1000)
    else:
        add("下载图片", False, "采集器不支持图片下载")
    if content:
        try:
            image = None
            decode = getattr(provider, "_decode_image", None)
            if callable(decode):
                image = decode(content)
            if image is None:
                image = Image.open(io.BytesIO(content))
                image.load()
            add("解码图片", True, f"{image.format or 'JPEG'} {image.size[0]}x{image.size[1]}")
        except Exception as exc:
            add("解码图片", False, f"{type(exc).__name__}: {exc}")
    target = COVERS_DIR / f"{drama.get('site_id')}.jpg"
    add("目标文件", target.exists(), f"{target}（size={target.stat().st_size if target.exists() else 0}）")
    existing = str(drama.get("cover_path") or "")
    add("库内路径", bool(existing) and Path(existing).exists() if existing else False,
        existing or "cover_path 为空")
    return {
        "ok": all(step["ok"] for step in steps if step["name"] in ("目录可写", "拉取详情", "封面地址", "下载图片", "解码图片")),
        "steps": steps,
        "drama": {"id": drama_id, "title": drama.get("title"), "site_id": drama.get("site_id"),
                  "source": source},
        "cover_url": cover_url,
        "target": str(target),
    }
