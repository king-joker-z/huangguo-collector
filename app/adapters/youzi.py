"""柚子短剧（youzidj.com）采集器。

三个模块共用一套详情/播放逻辑：

- ``yz_drama``  AI短剧（/dramas/），详情页按季列出选集，多季时逐季抓取后
  合并成连续集号（应用只有 Season 01，集号连续才不会覆盖）；
- ``yz_swap``   AI换脸（/ai-face-swap/），单集；
- ``yz_adult``  AI成人视频（/ai-adult/），单集。

播放接口 ``POST /api/playback/<video_id>`` 需要先 ``POST /api/account/bootstrap``
拿游客 Cookie（eden_account），不带 Cookie 会 401，直接请求 m3u8 会 403
「播放凭证已过期」。Cookie 只放内存，进程重启重新引导。
"""
from __future__ import annotations

import io
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from PIL import Image

from ..config import COVERS_DIR, USER_AGENT
from ..scraper import ScrapeError, Scraper

BASE = "https://youzidj.com"
SOURCE = "youzi"

MODULE_PATHS = {
    "yz_drama": "/dramas/",
    "yz_swap": "/ai-face-swap/",
    "yz_adult": "/ai-adult/",
}
SITE_PREFIX = {
    "yz_drama": "yz_drama_",
    "yz_swap": "yz_swap_",
    "yz_adult": "yz_adult_",
}
PAGE_RE = re.compile(r"/page/(\d+)/?")
SEASON_RE = re.compile(r"/season-(\d+)/?$")


def split_site_id(site_id: str) -> tuple[str, str]:
    text = str(site_id or "")
    for module, prefix in SITE_PREFIX.items():
        if text.startswith(prefix):
            return module, text[len(prefix):]
    return "", text


class YouziHttp:
    """线程内复用 requests.Session；游客 Cookie 共享，失效自动重新引导。"""

    def __init__(self, settings) -> None:
        self.settings = settings
        self.local = threading.local()
        self._cookie = ""          # 完整 Cookie 串（含 eden_play_* 播放凭证）
        self._boot_at = 0.0
        self._lock = threading.RLock()

    def _session(self) -> requests.Session:
        if not hasattr(self.local, "session"):
            session = requests.Session()
            session.headers.update(
                {
                    "User-Agent": USER_AGENT,
                    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6",
                    "Referer": BASE + "/",
                }
            )
            self.local.session = session
        session = self.local.session
        # 本站会在播放时下发 eden_play_<视频ID> 这类凭证 Cookie（媒体请求校验它，
        # 只有 eden_account 会被 403）。有 jar 的线程直接用 jar；其它线程用共享
        # 的完整 Cookie 串。
        jar = session.cookies.get_dict()
        extra = self.settings.get("cookie").strip()
        if jar:
            parts = [extra] if extra else []
            session.headers["Cookie"] = "; ".join(
                parts + [f"{k}={v}" for k, v in jar.items()]
            )
        elif self._cookie:
            session.headers["Cookie"] = "; ".join(
                [x for x in (extra, self._cookie) if x]
            )
        else:
            if extra:
                session.headers["Cookie"] = extra
            else:
                session.headers.pop("Cookie", None)
        proxy = self.settings.get("proxy").strip()
        session.proxies = {"http": proxy, "https": proxy} if proxy else {}
        return session

    def headers(self) -> dict[str, str]:
        headers = {"User-Agent": USER_AGENT, "Referer": BASE + "/", "Accept": "*/*"}
        extra = self.settings.get("cookie").strip()
        value = "; ".join(x for x in (extra, self._cookie) if x)
        if value:
            headers["Cookie"] = value
        return headers

    def bootstrap(self, force: bool = False) -> str:
        with self._lock:
            if self._cookie and not force and time.time() - self._boot_at < 1800:
                return self._cookie
            delay = self.settings.get_float("request_delay", 0.15)
            if delay > 0:
                time.sleep(delay)
            session = self._session()
            try:
                response = session.post(
                    BASE + "/api/account/bootstrap",
                    headers={"Content-Type": "application/json", "Origin": BASE,
                             "Referer": BASE + "/", "Accept": "application/json"},
                    data="{}",
                    timeout=20,
                )
            except requests.RequestException as exc:
                raise ScrapeError(f"柚子游客身份初始化失败: {exc}") from exc
            if response.status_code >= 400:
                raise ScrapeError(f"柚子游客身份初始化失败: HTTP {response.status_code}")
            cookie = "; ".join(f"{k}={v}" for k, v in session.cookies.get_dict().items())
            # Cookie 留在 jar 里（播放时服务端会下发 eden_play_* 凭证），
            # 同时把完整串共享给其它线程
            self._cookie = cookie
            self._boot_at = time.time()
            return cookie

    def _sync_cookie(self, session: requests.Session) -> None:
        """把 jar 里的完整 Cookie 串同步给其它线程（含播放凭证）。"""
        jar = session.cookies.get_dict()
        if not jar:
            return
        value = "; ".join(f"{k}={v}" for k, v in jar.items())
        if value != self._cookie:
            self._cookie = value

    def request(self, method: str, url: str, **kwargs) -> requests.Response:
        delay = self.settings.get_float("request_delay", 0.15)
        if delay > 0:
            time.sleep(delay)
        timeout = kwargs.pop("timeout", 30)
        session = self._session()
        for attempt in range(2):
            try:
                response = session.request(method, url, timeout=timeout, **kwargs)
            except requests.RequestException as exc:
                if attempt == 0:
                    time.sleep(0.6)
                    continue
                raise ScrapeError(f"请求失败: {exc}") from exc
            if response.status_code in (401, 403) and attempt == 0 and "api/account" not in url:
                response.close()
                self.bootstrap(force=True)
                session = self._session()
                continue
            if response.status_code >= 400:
                raise ScrapeError(f"HTTP {response.status_code}: {url}")
            self._sync_cookie(session)
            return response
        raise ScrapeError(f"请求失败: {url}")

    def get_text(self, url: str, **kwargs) -> str:
        response = self.request("GET", url, **kwargs)
        if not response.encoding or response.encoding.lower() in ("iso-8859-1", "ascii"):
            response.encoding = "utf-8"
        return response.text

    def get_bytes(self, url: str, **kwargs) -> tuple[bytes, str]:
        response = self.request("GET", url, **kwargs)
        return response.content, response.headers.get("Content-Type", "")


class YouziScraper(Scraper):
    SEGMENT_WORKERS = 4

    def __init__(self, db, settings) -> None:
        super().__init__(db, settings)
        self.http = YouziHttp(settings)
        self.site_base = BASE
        self.check_url = BASE + "/"
        self._cache_lock = threading.RLock()
        self._detail_cache: dict[str, dict] = {}
        self._ep_pages: dict[str, dict[int, dict]] = {}

    # ------------------------------------------------------------------ 列表
    def module_url(self, module: str, page: int = 1, tab: str = "latest") -> str:
        base = MODULE_PATHS.get(module, "/dramas/")
        if page <= 1:
            return urljoin(BASE, base)
        return urljoin(BASE, base.rstrip("/") + f"/page/{int(page)}/")

    @staticmethod
    def parse_pages(html: str) -> int:
        soup = BeautifulSoup(html, "lxml")
        pages = 1
        for anchor in soup.select("a[href*='/page/']"):
            found = PAGE_RE.search(anchor.get("href", ""))
            if found:
                pages = max(pages, int(found.group(1)))
        return pages

    def page_count(self, module: str, tab: str = "latest") -> int:
        return self.parse_pages(self.http.get_text(self.module_url(module, 1, tab)))

    def fetch_listing_page(self, module: str, page: int, tab: str = "latest"):
        html = self.http.get_text(self.module_url(module, page, tab))
        return self.parse_listing(html, module), self.parse_pages(html)

    def parse_listing(self, html: str, module: str) -> list[dict]:
        soup = BeautifulSoup(html, "lxml")
        prefix = SITE_PREFIX.get(module) or "yz_"
        module_path = MODULE_PATHS.get(module, "/dramas/").strip("/")
        items: list[dict] = []
        for card in soup.select("main article.drama-card, main article"):
            link = card.select_one("a.home-drama-card-link") or card.select_one("a[href]")
            if not link:
                continue
            href = link.get("href", "")
            path = urlparse(href).path
            marker = f"/{module_path}/"
            if marker not in path:
                continue
            key = path.split(marker, 1)[1].strip("/").split("/")[0]
            if not key:
                continue
            title_el = card.select_one(".drama-card-title")
            img = card.select_one("img.drama-poster-image") or card.select_one("img")
            title = ""
            if title_el:
                title = title_el.get("title") or title_el.get_text(" ", strip=True)
            if not title and img:
                title = (img.get("alt") or "").replace("海报", "")
            cover = ""
            if img:
                cover = img.get("data-src") or img.get("src") or ""
                if cover.startswith("//"):
                    cover = "https:" + cover
                elif cover.startswith("/"):
                    cover = BASE + cover
            tags = []
            for tag in card.select(".drama-card-tags a, .drama-card-tags span"):
                name = tag.get_text(" ", strip=True)
                if name and name not in tags:
                    tags.append(name)
            total_ep = 0
            ep_el = card.select_one(".home-card-episodes-long") or card.select_one(".home-card-episodes")
            if ep_el:
                found = re.search(r"(\d+)", ep_el.get_text(" ", strip=True))
                if found:
                    total_ep = int(found.group(1))
            badges = [b.get_text(" ", strip=True) for b in card.select(".home-card-badge") if b.get_text(strip=True)]
            items.append(
                {
                    "site_id": f"{prefix}{key}",
                    "source": SOURCE,
                    "module": module,
                    "title": title.strip(),
                    "url": urljoin(BASE, href),
                    "cover_url": cover.strip(),
                    "score": None,
                    "total_ep": max(1, total_ep),
                    "tags": tags,
                    "views": "",
                    "badges": badges,
                }
            )
        return items

    # ------------------------------------------------------------------ 详情
    def _soup(self, url: str) -> BeautifulSoup:
        return BeautifulSoup(self.http.get_text(url), "lxml")

    @staticmethod
    def _abs(value: str) -> str:
        text = str(value or "").strip()
        if text.startswith("//"):
            return "https:" + text
        if text.startswith("/"):
            return BASE + text
        return text

    @staticmethod
    def _text(node) -> str:
        return node.get_text(" ", strip=True) if node else ""

    def _facts(self, soup: BeautifulSoup) -> dict[str, str]:
        out: dict[str, str] = {}
        aside = soup.select_one("aside.drama-season-facts")
        if not aside:
            return out
        texts = [t.strip() for t in aside.get_text("\n", strip=True).splitlines() if t.strip()]
        keys = ("发布年份", "分辨率", "语言", "制作形式", "平均时长", "题材")
        for index, text in enumerate(texts):
            if text in keys and index + 1 < len(texts):
                out[text] = texts[index + 1]
        return out

    @staticmethod
    def _minutes(text: str) -> int:
        found = re.search(r"(\d+)\s*分钟", str(text or ""))
        return int(found.group(1)) * 60 if found else 0

    def _series_episodes(self, url: str, soup: BeautifulSoup) -> tuple[list[dict], int, BeautifulSoup]:
        """把各季选集合并成连续集号；返回 (episodes, 季数, 带资料栏的页面)。"""
        season_links = set()
        for anchor in soup.select("a[href*='/season-']"):
            href = anchor.get("href", "")
            if "/zh-hant/" in href:
                continue
            match = SEASON_RE.search(urlparse(href).path)
            if match:
                season_links.add((int(match.group(1)), urljoin(BASE, href)))
        pages: list[tuple[int, str, BeautifulSoup]] = []
        if soup.select("section.series-episodes a.series-episode-link"):
            pages.append((1, url, soup))
        else:
            for season, page_url in sorted(season_links):
                pages.append((season, page_url, self._soup(page_url)))
        if not pages:
            raise ScrapeError("详情页没有选集")
        raw: list[tuple[int, int, dict]] = []
        for season, page_url, page_soup in pages:
            for anchor in page_soup.select("section.series-episodes a.series-episode-link"):
                try:
                    number = int(anchor.get("data-episode-number") or 0)
                except (TypeError, ValueError):
                    number = 0
                if number <= 0:
                    match = re.search(r"/episode-(\d+)/", anchor.get("href", ""))
                    number = int(match.group(1)) if match else 0
                if number <= 0:
                    continue
                name = self._text(anchor.select_one(".series-episode-name"))
                raw.append(
                    (
                        season,
                        number,
                        {
                            "season": season,
                            "number": number,
                            "name": name,
                            "url": urljoin(page_url, anchor.get("href", "")),
                            "video_id": anchor.get("data-analytics-video")
                            or anchor.get("data-detail-episode")
                            or "",
                        },
                    )
                )
        raw.sort(key=lambda item: (item[0], item[1]))
        episodes: list[dict] = []
        for index, (season, number, info) in enumerate(raw, start=1):
            prefix = f"第{season}季 " if len(pages) > 1 else ""
            title = info["name"] or f"第{number}集"
            episodes.append(
                {
                    "ep": index,
                    "site_video_id": str(info["video_id"]),
                    "title": f"{prefix}{title}".strip(),
                    "synopsis": "",
                    "duration": 0,
                    "cover_url": "",
                    "_page": info["url"],
                    "_number": number,
                }
            )
        return episodes, len(pages), pages[0][2]

    def fetch_detail(self, site_id: str) -> dict:
        module, key = split_site_id(site_id)
        if not module or not key:
            raise ScrapeError(f"无法识别的柚子条目: {site_id}")
        url = urljoin(BASE, MODULE_PATHS[module].strip("/") + f"/{key}/")
        soup = self._soup(url)
        if module == "yz_drama":
            detail = self._series_detail(site_id, url, soup)
        else:
            detail = self._video_detail(site_id, url, soup)
        with self._cache_lock:
            if len(self._detail_cache) > 256:
                self._detail_cache.clear()
            self._detail_cache[site_id] = detail
        return detail

    def _series_detail(self, site_id: str, url: str, soup: BeautifulSoup) -> dict:
        title = self._text(soup.select_one("h1")) or self._text(soup.select_one("title"))
        poster = soup.select_one(".series-poster img") or soup.select_one("main header img")
        cover = self._abs(poster.get("src") or "") if poster else ""
        if not cover:
            og = soup.select_one("meta[property='og:image']")
            cover = self._abs(og.get("content") or "") if og else ""
        description = self._text(soup.select_one("#drama-synopsis-text"))
        description = re.sub(r"^剧情简介\s*", "", description).strip()
        tags: list[str] = []
        for anchor in soup.select(".series-context a[href*='/tags/'] span, .series-context a[href*='/tags/']"):
            name = anchor.get_text(" ", strip=True)
            if name and name not in tags:
                tags.append(name)
        facts = self._facts(soup)
        episodes, seasons, facts_soup = self._series_episodes(url, soup)
        if not facts:
            facts = self._facts(facts_soup)
        premiered = ""
        time_el = soup.select_one(".series-status time") or facts_soup.select_one(".series-status time")
        if time_el:
            premiered = str(time_el.get("datetime") or "")[:10]
        status = ""
        status_el = soup.select_one(".series-status span") or facts_soup.select_one(".series-status span")
        if status_el:
            status = status_el.get_text(" ", strip=True)
        avg = self._minutes(facts.get("平均时长", ""))
        for episode in episodes:
            episode["duration"] = avg
        if not status and episodes:
            status = f"更新至{episodes[-1]['_number']}集" if seasons == 1 else f"共{len(episodes)}集"
        year = None
        if facts.get("发布年份", "")[:4].isdigit():
            year = int(facts["发布年份"][:4])
        elif premiered[:4].isdigit():
            year = int(premiered[:4])
        pages = {int(episode["ep"]): {"url": episode["_page"], "number": episode["_number"],
                                      "video_id": episode["site_video_id"]} for episode in episodes}
        with self._cache_lock:
            self._ep_pages[site_id] = pages
        for episode in episodes:
            episode.pop("_page", None)
            episode.pop("_number", None)
        detail = {
            "site_id": site_id,
            "title": title.strip(),
            "description": description,
            "cover_url": cover,
            "score": None,
            "total_ep": len(episodes),
            "author": "",
            "status_text": status,
            "views": "",
            "premiered": premiered,
            "duration_text": facts.get("平均时长", ""),
            "category_text": facts.get("制作形式", ""),
            "tags": tags,
            "year": year,
            "episodes": episodes,
        }
        return detail

    def _video_detail(self, site_id: str, url: str, soup: BeautifulSoup) -> dict:
        title = self._text(soup.select_one("h1")) or self._text(soup.select_one("title"))
        video_id = ""
        player = soup.select_one("[data-video]")
        if player:
            video_id = str(player.get("data-video") or "")
        duration = 0
        premiered = ""
        description = ""
        for node in soup.select("script[type='application/ld+json']"):
            try:
                data = json.loads(node.string or "{}")
            except (TypeError, ValueError):
                continue
            if isinstance(data, dict) and data.get("@type") == "VideoObject":
                description = str(data.get("description") or description)
                upload = str(data.get("uploadDate") or "")
                premiered = upload[:10] or premiered
                found = re.search(r"PT(\d+)S", str(data.get("duration") or ""))
                if found:
                    duration = int(found.group(1))
                if not video_id:
                    match = re.search(r"/media/([a-zA-Z0-9-]{8,64})/", str(data.get("contentUrl") or ""))
                    video_id = match.group(1) if match else ""
        if not description:
            og = soup.select_one("meta[name='description']")
            description = og.get("content", "") if og else ""
        description = re.sub(r"^剧情介绍[:：]\s*", "", description).strip()
        cover = ""
        og_image = soup.select_one("meta[property='og:image']")
        if og_image:
            cover = self._abs(og_image.get("content") or "")
        tags: list[str] = []
        for anchor in soup.select("a[href*='/tags/']"):
            name = anchor.get_text(" ", strip=True)
            if name and name not in tags:
                tags.append(name)
        episode = {
            "ep": 1,
            "site_video_id": str(video_id),
            "title": "正片",
            "synopsis": description,
            "duration": duration,
            "cover_url": cover,
        }
        with self._cache_lock:
            self._ep_pages[site_id] = {1: {"url": url, "number": 1, "video_id": video_id}}
        return {
            "site_id": site_id,
            "title": title.strip(),
            "description": description,
            "cover_url": cover,
            "score": None,
            "total_ep": 1,
            "author": "",
            "status_text": "",
            "views": "",
            "premiered": premiered,
            "duration_text": "",
            "category_text": "",
            "tags": tags,
            "year": int(premiered[:4]) if premiered[:4].isdigit() else None,
            "episodes": [episode],
        }

    # ------------------------------------------------------------------ 播放
    def _episode_row(self, site_id: str, ep: int):
        return self.db.query(
            "SELECT e.id AS ep_id, e.drama_id, e.site_video_id, e.cover_url, e.duration "
            "FROM episodes e JOIN dramas d ON d.id=e.drama_id "
            "WHERE d.site_id=? AND e.ep=? LIMIT 1",
            (site_id, int(ep)),
        )

    def _playback_url(self, video_id: str) -> str:
        if not video_id:
            raise ScrapeError("缺少视频 ID")
        response = self.http.request(
            "POST",
            f"{BASE}/api/playback/{video_id}?mode=native",
            headers={"Content-Type": "application/json", "Origin": BASE,
                     "Referer": BASE + "/", "Accept": "application/json"},
            data="{}",
            timeout=30,
        )
        try:
            data = response.json()
        except ValueError as exc:
            raise ScrapeError("播放接口返回非 JSON") from exc
        url = str(data.get("url") or "")
        if not url:
            raise ScrapeError(f"播放接口没有返回地址: {data.get('error') or data}")
        return self._abs(url)

    def _episode_cover(self, site_id: str, ep: int) -> str:
        with self._cache_lock:
            pages = self._ep_pages.get(site_id)
        if not pages or int(ep) not in pages:
            try:
                self.fetch_detail(site_id)
            except ScrapeError:
                return ""
            with self._cache_lock:
                pages = self._ep_pages.get(site_id) or {}
        page = pages.get(int(ep)) or {}
        url = str(page.get("url") or "")
        if not url:
            return ""
        try:
            soup = self._soup(url)
        except ScrapeError:
            return ""
        og = soup.select_one("meta[property='og:image']")
        cover = self._abs(og.get("content") or "") if og else ""
        if cover:
            rows = self._episode_row(site_id, ep)
            if rows:
                try:
                    self.db.set_episode_cover(int(rows[0]["drama_id"]), int(ep), "", cover)
                except Exception:
                    pass
        return cover

    def get_playback(self, site_id: str, ep: int) -> dict:
        rows = self._episode_row(site_id, ep)
        if not rows or not str(rows[0]["site_video_id"] or ""):
            try:
                detail = self.fetch_detail(site_id)
                self.db.apply_detail(site_id, detail)
            except ScrapeError as exc:
                raise ScrapeError(f"柚子详情补采失败: {exc}") from exc
            rows = self._episode_row(site_id, ep)
        if not rows:
            raise ScrapeError(f"柚子第 {ep} 集不存在")
        row = rows[0]
        video_id = str(row["site_video_id"] or "")
        url = self._playback_url(video_id)
        cover = str(row["cover_url"] or "")
        if not cover:
            cover = self._episode_cover(site_id, ep)
        return {
            "id": video_id,
            "streams": {"main": url},
            "cdn": {"cookie": self.http.headers().get("Cookie", "")},
            "episode_cover": cover,
        }

    @staticmethod
    def stream_url(payload: dict, quality: str) -> str:
        return str((payload.get("streams") or {}).get("main") or "")

    @staticmethod
    def cdn_headers(payload: dict) -> dict[str, str]:
        headers = {"User-Agent": USER_AGENT, "Referer": BASE + "/", "Accept": "*/*"}
        cookie = str((payload.get("cdn") or {}).get("cookie") or "")
        if cookie:
            headers["Cookie"] = cookie
        return headers

    # ------------------------------------------------------------- 分片下载
    @staticmethod
    def _attr(line: str, name: str) -> str:
        match = re.search(rf'{name}\s*=\s*"([^"]*)"', line, re.IGNORECASE)
        return match.group(1) if match else ""

    def _pick_variant(self, master_url: str, text: str, quality: str) -> str:
        variants: list[tuple[int, str]] = []
        pending_height = 0
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("#EXT-X-STREAM-INF"):
                match = re.search(r"RESOLUTION=(\d+)x(\d+)", line)
                pending_height = int(match.group(2)) if match else 0
            elif line and not line.startswith("#"):
                variants.append((pending_height, urljoin(master_url, line)))
                pending_height = 0
        if not variants:
            return master_url
        if quality == "720p":
            target = min(variants, key=lambda item: abs(item[0] - 720))
            return target[1]
        return max(variants, key=lambda item: item[0])[1]

    def _load_segments(self, url: str, quality: str = "") -> dict | None:
        try:
            text = self.http.get_text(url)
        except ScrapeError:
            return None
        if "#EXTM3U" not in (text or ""):
            return None
        media_url = url
        if "#EXT-X-STREAM-INF" in text:
            media_url = self._pick_variant(url, text, quality)
            try:
                text = self.http.get_text(media_url)
            except ScrapeError:
                return None
            if "#EXTM3U" not in (text or ""):
                return None
        segments: list[dict] = []
        current = 0.0
        map_url = ""
        encrypted = False
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("#EXT-X-MAP"):
                uri = self._attr(line, "URI")
                if uri:
                    map_url = urljoin(media_url, uri)
            elif line.startswith("#EXT-X-KEY"):
                method = self._attr(line, "METHOD").upper()
                if method and method != "NONE":
                    encrypted = True
            elif line.startswith("#EXTINF:"):
                try:
                    current = float(line.split(":", 1)[1].split(",")[0])
                except ValueError:
                    current = 0.0
            elif line and not line.startswith("#"):
                segments.append({"url": urljoin(media_url, line), "duration": current})
                current = 0.0
        if not segments:
            return None
        return {"segments": segments, "map": map_url, "encrypted": encrypted}

    @staticmethod
    def _looks_like_init(path: Path) -> bool:
        try:
            with open(path, "rb") as handle:
                head = handle.read(1 << 20)
        except OSError:
            return False
        return b"ftyp" in head[:64] and b"moov" in head

    @staticmethod
    def _looks_like_segment(path: Path, ext: str) -> bool:
        try:
            with open(path, "rb") as handle:
                head = handle.read(32)
            size = path.stat().st_size
        except OSError:
            return False
        if size <= 0 or not head:
            return False
        if head.lstrip()[:1] == b"<":
            return False
        if ext == ".ts":
            return head[:1] == b"\x47"
        return any(box in head for box in (b"styp", b"moof", b"sidx", b"mdat", b"ftyp"))

    def _fetch_segment(self, url: str, target: Path) -> bool:
        part = target.parent / (target.name + ".part")
        try:
            # 用 session 自带的 Cookie 处理（jar 优先，其次共享值）；
            # 手动塞 Cookie 头会盖掉服务端轮换过的值，导致 403。
            session = self.http._session()
            response = session.get(url, stream=True, timeout=(10, 60))
            if response.status_code != 200:
                response.close()
                return False
            with open(part, "wb") as handle:
                for chunk in response.iter_content(chunk_size=64 * 1024):
                    if chunk:
                        handle.write(chunk)
            if part.stat().st_size <= 0:
                part.unlink(missing_ok=True)
                return False
            with open(part, "rb") as handle:
                head = handle.read(64).lstrip()
            if not head or head.startswith(b"<"):
                part.unlink(missing_ok=True)
                return False
            part.replace(target)
            return True
        except (requests.RequestException, OSError):
            try:
                part.unlink(missing_ok=True)
            except OSError:
                pass
            return False

    def download_stream(self, payload: dict, site_id: str, ep: int, quality: str,
                        workdir: Path, progress=None, should_cancel=None) -> dict:
        """HLS 分片并行下载 + 断点续传；Cookie 失效自动重新引导后重试。"""
        workdir = Path(workdir)
        workdir.mkdir(parents=True, exist_ok=True)
        url = self.stream_url(payload, quality)
        info = self._load_segments(url, quality)
        if not info:
            self.http.bootstrap(force=True)
            info = self._load_segments(url, quality)
        if not info:
            raise ScrapeError("柚子播放列表读取失败")
        if info.get("encrypted"):
            raise ScrapeError("柚子该集是加密流，暂不支持下载")
        segs = info["segments"]
        map_url = info["map"]
        seg_ext = ".m4s" if map_url else ".ts"
        total = len(segs)
        init_target = workdir / "init.mp4"

        meta_path = workdir / "meta.json"
        meta = {"box": url.split("?", 1)[0], "ext": seg_ext, "total": total, "quality": str(quality)}
        try:
            old = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else None
        except (OSError, ValueError):
            old = None
        if old and (
            str(old.get("box") or "") != meta["box"]
            or str(old.get("ext") or "") != meta["ext"]
            or int(old.get("total") or 0) != total
            or str(old.get("quality") or "") != meta["quality"]
        ):
            for stale in workdir.glob("seg_*"):
                stale.unlink(missing_ok=True)
            for stale in workdir.glob("*.part"):
                stale.unlink(missing_ok=True)
            init_target.unlink(missing_ok=True)
        meta_path.write_text(json.dumps(meta), encoding="utf-8")

        if map_url:
            if init_target.exists() and not self._looks_like_init(init_target):
                init_target.unlink(missing_ok=True)
            if not init_target.exists() and not self._fetch_segment(map_url, init_target):
                raise ScrapeError("柚子 init 段下载失败")
            if not self._looks_like_init(init_target):
                init_target.unlink(missing_ok=True)
                raise ScrapeError("柚子 init 段内容异常（可能是报错页）")

        def seg_file(index: int) -> Path:
            return workdir / f"seg_{index:05d}{seg_ext}"

        cached = []
        for index in range(total):
            target = seg_file(index)
            if not target.exists():
                continue
            if self._looks_like_segment(target, seg_ext):
                cached.append(index)
            else:
                target.unlink(missing_ok=True)
        done = len(cached)
        bytes_done = sum(seg_file(i).stat().st_size for i in cached)
        state = {"done": done, "bytes": bytes_done}
        if callable(progress) and done:
            progress(done, total, bytes_done)

        def report(index: int) -> None:
            state["done"] += 1
            state["bytes"] += seg_file(index).stat().st_size
            if callable(progress):
                progress(state["done"], total, state["bytes"])

        pending = [i for i in range(total) if i not in set(cached)]
        for wave in range(3):
            if not pending:
                break
            if callable(should_cancel) and should_cancel():
                err = ScrapeError("任务已取消")
                err.canceled = True
                raise err
            failed: list[int] = []
            with ThreadPoolExecutor(max_workers=self.SEGMENT_WORKERS) as pool:
                futures = {pool.submit(self._fetch_segment, segs[i]["url"], seg_file(i)): i for i in pending}
                for future in as_completed(futures):
                    index = futures[future]
                    try:
                        ok = future.result()
                    except Exception:
                        ok = False
                    if ok and not self._looks_like_segment(seg_file(index), seg_ext):
                        seg_file(index).unlink(missing_ok=True)
                        ok = False
                    if ok:
                        report(index)
                    else:
                        failed.append(index)
            if not failed:
                pending = []
                break
            pending = sorted(failed)
            if wave < 2:
                self.http.bootstrap(force=True)
                refreshed = self._load_segments(self.stream_url(
                    self.get_playback(site_id, ep), quality), quality)
                if refreshed and not refreshed.get("encrypted"):
                    info = refreshed
                    segs = info["segments"]
                    map_url = info["map"]
                    if map_url and not init_target.exists():
                        self._fetch_segment(map_url, init_target)
        if pending:
            raise ScrapeError(f"柚子有 {len(pending)} 个分片下载失败（首个 #{pending[0] + 1}）")

        playlist = workdir / "local.m3u8"
        lines = [
            "#EXTM3U",
            f"#EXT-X-VERSION:{7 if map_url else 3}",
            f"#EXT-X-TARGETDURATION:{max(1, int(max(float(s.get('duration') or 1) for s in segs) + 0.999))}",
            "#EXT-X-PLAYLIST-TYPE:VOD",
        ]
        if map_url:
            lines.append('#EXT-X-MAP:URI="init.mp4"')
        total_duration = 0.0
        for index, seg in enumerate(segs):
            duration = float(seg.get("duration") or 0)
            total_duration += duration
            lines.append(f"#EXTINF:{duration:.3f},")
            lines.append(seg_file(index).name)
        lines.append("#EXT-X-ENDLIST")
        playlist.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return {
            "playlist": str(playlist),
            "segments": total,
            "duration": total_duration,
            "bytes": state["bytes"],
        }

    # ------------------------------------------------------------------ 封面
    def save_cover(self, site_id: str, cover_url: str) -> str:
        if not cover_url:
            return ""
        url = self._abs(cover_url)
        content = b""
        for candidate in (url, url.split("?", 1)[0]):
            try:
                content, _ = self.http.get_bytes(
                    candidate, headers={"Referer": BASE + "/", "Accept": "image/*,*/*"}
                )
                if content:
                    break
            except ScrapeError:
                continue
        if not content:
            return ""
        try:
            image = Image.open(io.BytesIO(content))
            image.load()
        except Exception:
            return ""
        target = COVERS_DIR / f"{site_id}.jpg"
        try:
            image = image.convert("RGB")
            image.thumbnail((600, 900), Image.LANCZOS)
            image.save(target, "JPEG", quality=84, optimize=True)
        except Exception:
            return ""
        self.db.execute("UPDATE dramas SET cover_path=? WHERE site_id=?", (str(target), str(site_id)))
        return str(target)
