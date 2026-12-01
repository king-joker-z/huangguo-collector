"""把演员头像推进 Emby（走 Emby REST API）。

为什么不用 NFO：Emby 不读取 NFO 里 ``<actor><thumb>`` 的图片路径
（官方在社区明确答复过），也不支持媒体目录下的 ``.actors`` 文件夹
（那是 Kodi/tinyMediaManager 的约定）。Emby 的演员照片只认服务器端
people 元数据，唯一的可靠写入方式是 API：

1. ``GET /emby/Items`` 用 ``SearchTerm`` 找影片，返回里带 ``People``，
   每个演员有 ``Id``；
2. ``GET /emby/Items/{id}/Images/Primary`` 探测该人是否已有头像；
3. ``POST /emby/Items/{id}/Images/Primary`` 上传本地头像（Primary 是人物级，
   同一个人在其他影片里也会一起生效）。

设置项：``emby_url``（如 http://192.168.88.10:8096）、``emby_key``（后台 API Key）。
"""
from __future__ import annotations

import base64
import logging
import re
import threading
import time
from pathlib import Path
from typing import Any

import requests

from . import nfo
from .actors import download_avatar
from .db import Database, now_str
from .settings import Settings

logger = logging.getLogger("app.emby")

CONTENT_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}


def norm_title(text: str) -> str:
    """标题归一化：去掉标点/空格/年份，只留字母数字与汉字。"""
    raw = str(text or "").casefold()
    raw = re.sub(r"[\(（\[【]\s*\d{4}\s*[\)）\]】]", "", raw)
    return re.sub(r"[^0-9a-z\u3400-\u4dbf\u4e00-\u9fff]+", "", raw)


def norm_person(text: str) -> str:
    return re.sub(r"[^0-9a-z\u3400-\u4dbf\u4e00-\u9fff]+", "", str(text or "").casefold())


class EmbyError(RuntimeError):
    pass


class EmbyClient:
    def __init__(self, base_url: str, api_key: str, timeout: int = 20) -> None:
        self.base = str(base_url or "").strip().rstrip("/")
        self.key = str(api_key or "").strip()
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update({
            "X-Emby-Token": self.key,
            "Accept": "application/json",
        })

    @property
    def ready(self) -> bool:
        return bool(self.base and self.key)

    def _url(self, path: str) -> str:
        return f"{self.base}/emby{path}"

    def ping(self) -> dict:
        if not self.ready:
            raise EmbyError("Emby 地址或 API Key 未配置")
        try:
            resp = self.session.get(self._url("/System/Info"), timeout=self.timeout)
        except requests.RequestException as exc:
            raise EmbyError(f"Emby 连接失败: {exc}") from exc
        if resp.status_code == 401:
            raise EmbyError("Emby 拒绝访问：API Key 无效")
        if resp.status_code != 200:
            raise EmbyError(f"Emby 返回 HTTP {resp.status_code}")
        try:
            return resp.json()
        except ValueError as exc:
            raise EmbyError("Emby 返回非 JSON") from exc

    def search_items(self, term: str, limit: int = 8) -> list[dict]:
        """按标题搜影片条目（带 People / Path / ProductionYear）。"""
        params = {
            "SearchTerm": term,
            "Recursive": "true",
            "IncludeItemTypes": "Movie,Video,Series,Episode",
            "Fields": "Path,People,ProductionYear,ProviderIds,OriginalTitle",
            "Limit": str(limit),
        }
        resp = self.session.get(self._url("/Items"), params=params, timeout=self.timeout)
        if resp.status_code != 200:
            raise EmbyError(f"Emby 搜索失败 HTTP {resp.status_code}")
        data = resp.json() or {}
        return list(data.get("Items") or [])

    def find_item(self, title: str, folder_name: str = "", year: str = "") -> dict | None:
        """标题优先，实在匹配不上再用本地目录名／年份兜底。"""
        items = self.search_items(title)
        target = norm_title(title)
        for item in items:
            names = [item.get("Name"), item.get("OriginalTitle")]
            if any(norm_title(name) == target for name in names if name):
                return item
        for item in items:
            name = norm_title(item.get("Name") or "")
            if target and (target in name or name in target):
                if not year or str(item.get("ProductionYear") or "") == str(year):
                    return item
        if folder_name:
            for item in items:
                path = str(item.get("Path") or "").replace("\\", "/").rstrip("/")
                if path and path.split("/")[-1] == folder_name:
                    return item
        return None

    def has_primary_image(self, item_id: str) -> bool:
        try:
            resp = self.session.get(
                self._url(f"/Items/{item_id}/Images/Primary"),
                params={"maxWidth": "16"},
                timeout=self.timeout,
            )
        except requests.RequestException:
            return False
        return resp.status_code == 200 and bool(resp.content)

    def upload_person_image(self, person_id: str, content: bytes, mime: str) -> bool:
        """上传人物头像：先按原始字节，失败再按 base64（Emby 两种都见过）。"""
        if not content:
            return False
        url = self._url(f"/Items/{person_id}/Images/Primary")
        attempts = (
            (content, mime),
            (base64.b64encode(content), mime),
            (base64.b64encode(content).decode("ascii"), "application/octet-stream"),
        )
        last_error = ""
        for body, ctype in attempts:
            try:
                resp = self.session.post(
                    url, data=body, headers={"Content-Type": ctype}, timeout=self.timeout,
                )
            except requests.RequestException as exc:
                last_error = str(exc)
                continue
            if resp.status_code < 400:
                return True
            last_error = f"HTTP {resp.status_code}"
        logger.warning("上传 Emby 人物头像失败 person=%s：%s", person_id, last_error)
        return False

    def people_of(self, item: dict) -> list[dict]:
        people = item.get("People") if isinstance(item, dict) else None
        if people is None and item.get("Id"):
            resp = self.session.get(
                self._url(f"/Items/{item['Id']}"),
                params={"Fields": "People"},
                timeout=self.timeout,
            )
            if resp.status_code == 200:
                people = (resp.json() or {}).get("People")
        return [p for p in (people or []) if isinstance(p, dict) and p.get("Name")]


def _avatar_bytes(path: str) -> tuple[bytes, str] | None:
    source = Path(str(path or "").strip())
    if not source.is_file():
        return None
    try:
        content = source.read_bytes()
    except OSError:
        return None
    if not content:
        return None
    mime = CONTENT_TYPES.get(source.suffix.lower(), "image/jpeg")
    return content, mime


class EmbyAvatarManager:
    """批量把本地演员头像推到 Emby（后台线程 + 轮询状态）。"""

    def __init__(self, db: Database, settings: Settings, scrapers: dict | None = None) -> None:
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
            "uploaded": 0,
            "skipped": 0,
            "failed": 0,
            "message": "",
            "errors": [],
            "started_at": "",
            "finished_at": "",
        }

    def status(self) -> dict:
        with self.lock:
            return dict(self.job)

    # ------------------------------------------------------------------ client
    def client(self) -> EmbyClient:
        return EmbyClient(
            self.settings.get("emby_url", ""),
            self.settings.get("emby_key", ""),
        )

    def _refill(self, drama: dict) -> dict | None:
        """已下载但没有演员数据（或没头像）时，重抓一次详情页补上。"""
        scraper = self.scrapers.get(str(drama.get("source") or ""))
        site_id = str(drama.get("site_id") or "").strip()
        if scraper is None or not site_id or not hasattr(scraper, "fetch_detail"):
            return None
        try:
            try:
                detail = scraper.fetch_detail(site_id, str(drama.get("url") or ""))
            except TypeError:
                detail = scraper.fetch_detail(site_id)
        except Exception as exc:
            logger.info("Emby 头像补采详情失败 id=%s：%s", drama.get("id"), exc)
            return None
        if not isinstance(detail, dict):
            return None
        try:
            self.db.apply_detail(site_id, detail)
        except Exception as exc:
            logger.warning("Emby 头像补采写库失败 id=%s：%s", drama.get("id"), exc)
            return None
        return self.db.get_drama_detail(int(drama["id"]))

    # ------------------------------------------------------------------ collect
    def collect(self, group: str = "", ids: list[int] | None = None,
                rescan: bool = False) -> list[dict]:
        """有本地头像、且已下载完成的影片。``rescan`` 时先给缺演员数据的条目补采详情。"""
        if ids:
            rows = [self.db.get_drama(int(i)) for i in ids]
            dramas = [dict(r) for r in rows if r]
        else:
            data = self.db.list_dramas(
                module="all", status="done", sort="added",
                page=1, per_page=200, group=group,
            )
            dramas = []
            page = 1
            while True:
                for item in data.get("items", []):
                    detail = self.db.get_drama_detail(int(item["id"]))
                    if detail:
                        dramas.append(detail)
                if page >= int(data.get("pages") or 1):
                    break
                page += 1
                data = self.db.list_dramas(
                    module="all", status="done", sort="added",
                    page=page, per_page=200, group=group,
                )
        pending: list[dict] = []
        rescanned = 0
        for drama in dramas:
            actors: list[dict] = []
            changed = False
            scraper = self.scrapers.get(str(drama.get("source") or "")) if self.scrapers else None
            if rescan and not (drama.get("actors") or []):
                # 早年入库的影片没存演员，Emby 里自然没有人物；补采一次
                fresh = self._refill(drama)
                if fresh:
                    drama = fresh
                    rescanned += 1
            if rescan and not (drama.get("actors") or []):
                continue
            for actor in drama.get("actors") or []:
                if not isinstance(actor, dict):
                    continue
                name = str(actor.get("name") or "").strip()
                if not name:
                    continue
                thumb = str(actor.get("thumb") or "").strip()
                if not (thumb and Path(thumb).is_file()) and scraper is not None:
                    # 采集时头像没下成功：这里再补一次（原始地址在 actors_json 里）
                    url = str(actor.get("thumb_url") or "").strip()
                    if url:
                        fresh = download_avatar(scraper, name, url)
                        if fresh:
                            actor["thumb"] = fresh
                            thumb = fresh
                            changed = True
                if not (thumb and Path(thumb).is_file()):
                    continue
                actors.append({"name": name, "thumb": thumb})
            if changed:
                try:
                    self.db.set_actors(int(drama["id"]), drama.get("actors") or [])
                except Exception as exc:
                    logger.warning("头像补齐写回失败 id=%s：%s", drama.get("id"), exc)
            if actors:
                try:
                    folder = str(nfo.show_folder(self.settings, drama))
                except Exception:
                    folder = ""
                pending.append({
                    "id": int(drama["id"]),
                    "title": str(drama.get("title") or ""),
                    "year": str(drama.get("year") or ""),
                    "folder": folder,
                    "actors": actors,
                })
        self.rescanned = rescanned
        return pending

    # ------------------------------------------------------------------- run
    def start(self, group: str = "", ids: list[int] | None = None,
              force: bool = False) -> tuple[bool, str]:
        with self.lock:
            if self.job.get("state") == "running":
                return False, "演员头像同步正在进行中"
            client = self.client()
            if not client.ready:
                return False, "先在设置里填 Emby 地址和 API Key"
            try:
                client.ping()
            except EmbyError as exc:
                return False, str(exc)
            rows = self.collect(group=group, ids=ids, rescan=True)
            if not rows:
                return False, "没有需要同步的演员头像（先下载影片、补齐演员头像）"
            self.job = self._idle()
            self.job.update({
                "state": "running",
                "total": len(rows),
                "message": (
                    f"准备同步 {len(rows)} 部影片的演员头像"
                    + (f"（补采了 {self.rescanned} 条详情）" if getattr(self, "rescanned", 0) else "")
                ),
                "started_at": now_str(),
            })
            self.thread = threading.Thread(
                target=self._run, args=(rows, force), name="emby-avatars", daemon=True,
            )
            self.thread.start()
        return True, f"开始同步 {len(rows)} 部影片的演员头像"

    def _run(self, rows: list[dict], force: bool) -> None:
        uploaded = skipped = failed = 0
        errors: list[str] = []
        client = self.client()
        try:
            for index, row in enumerate(rows, start=1):
                try:
                    item = client.find_item(
                        row["title"], Path(row["folder"]).name if row["folder"] else "",
                        row.get("year") or "",
                    )
                except EmbyError as exc:
                    item = None
                    errors.append(f"{row['title']}：{exc}")
                if not item:
                    skipped += 1
                    message = f"Emby 里没找到这部影片：{row['title']}"
                    logger.info("Emby 演员头像跳过 id=%s：%s", row["id"], message)
                    errors.append(f"{row['title']}：未找到条目")
                else:
                    people = client.people_of(item)
                    by_name = {norm_person(p.get("Name")): p for p in people}
                    for actor in row["actors"]:
                        payload = _avatar_bytes(actor["thumb"])
                        if not payload:
                            skipped += 1
                            continue
                        person = by_name.get(norm_person(actor["name"]))
                        if not person:
                            skipped += 1
                            errors.append(f"{row['title']}：Emby 条目里没有演员「{actor['name']}」")
                            continue
                        person_id = str(person.get("Id") or "")
                        if not person_id:
                            skipped += 1
                            continue
                        if not force and client.has_primary_image(person_id):
                            skipped += 1
                            continue
                        content, mime = payload
                        if client.upload_person_image(person_id, content, mime):
                            uploaded += 1
                            logger.info("Emby 演员头像已更新：%s（id=%s）",
                                        actor["name"], person_id)
                        else:
                            failed += 1
                            errors.append(f"{actor['name']}：上传失败")
                with self.lock:
                    self.job.update(
                        done=index,
                        uploaded=uploaded,
                        skipped=skipped,
                        failed=failed,
                        errors=errors[-8:],
                        message=(
                            f"同步演员头像 {index}/{len(rows)}"
                            f"（上传 {uploaded} · 跳过 {skipped} · 失败 {failed}）"
                        ),
                    )
                time.sleep(0.2)
            message = f"完成：上传 {uploaded} 张，跳过 {skipped}，失败 {failed}"
            with self.lock:
                self.job.update(
                    state="done", message=message, finished_at=now_str(),
                )
            logger.info("Emby 演员头像同步结束：%s", message)
        except Exception as exc:
            logger.exception("Emby 演员头像同步异常")
            with self.lock:
                self.job.update(
                    state="error", message=f"同步异常：{exc}", finished_at=now_str(),
                )
