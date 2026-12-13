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
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from PIL import Image
from urllib3.util import Timeout

from ..config import COVERS_DIR, EPISODE_COVERS_DIR, USER_AGENT
from ..ratelimit import host_of, wait as rate_wait
from ..scraper import ScrapeError, Scraper

logger = logging.getLogger(__name__)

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
    """所有线程共用同一个 CookieJar。

    站点在播放时会下发 / 轮换 ``eden_play_<视频ID>`` 凭证。早先每个线程各存
    一份 jar，某个线程拿到新凭证后其它线程还在用旧的，整集就会变成「前 27 片
    成功、后面几十片全 403」的半失败状态——重试时只要旧 jar 还在，就会一直错。
    现在只有一份 jar：谁请求谁写入，所有线程下一次请求立刻用上。
    """

    def __init__(self, settings) -> None:
        self.settings = settings
        self.local = threading.local()
        self.jar = requests.cookies.RequestsCookieJar()
        self._jar_lock = threading.RLock()
        self._boot_at = 0.0
        self._force_at = 0.0
        self._lock = threading.RLock()
        self._seed_extra()

    def _seed_extra(self) -> None:
        """把界面上配置的 Cookie 塞进共享 jar（hostless，所有请求都带）。"""
        extra = self.settings.get("cookie").strip()
        if not extra:
            return
        for chunk in extra.split(";"):
            if "=" not in chunk:
                continue
            name, value = chunk.split("=", 1)
            self.jar.set(name.strip(), value.strip())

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
        session.cookies = self.jar
        proxy = self.settings.get("proxy").strip()
        session.proxies = {"http": proxy, "https": proxy} if proxy else {}
        return session

    def cookie_string(self) -> str:
        with self._jar_lock:
            try:
                items = dict(self.jar.get_dict())
            except Exception:
                items = {}
        return "; ".join(f"{k}={v}" for k, v in items.items())

    def headers(self) -> dict[str, str]:
        headers = {"User-Agent": USER_AGENT, "Referer": BASE + "/", "Accept": "*/*"}
        value = self.cookie_string()
        if value:
            headers["Cookie"] = value
        return headers

    def bootstrap(self, force: bool = False) -> str:
        with self._lock:
            now = time.time()
            # P3：游客账号是全局共享的。401 并发时每个线程都 force bootstrap
            # 会把别的集正在用的会话一起作废；这里 8 秒内只允许真正重引导一次，
            # 后来者直接复用刚换好的 Cookie（仍在同一把 _lock 里串行）。
            if force and now - self._force_at < 8.0 and self.cookie_string():
                return self.cookie_string()
            if not force and now - self._boot_at < 1800 and self.cookie_string():
                return self.cookie_string()
            delay = self.settings.get_float("request_delay", 0.15)
            rate_wait(host_of(BASE), delay)
            session = self._session()
            try:
                response = session.post(
                    BASE + "/api/account/bootstrap",
                    headers={"Content-Type": "application/json", "Origin": BASE,
                             "Referer": BASE + "/", "Accept": "application/json"},
                    data="{}",
                    timeout=Timeout(total=20, connect=8),
                )
            except requests.RequestException as exc:
                raise ScrapeError(f"柚子游客身份初始化失败: {exc}") from exc
            if response.status_code >= 400:
                raise ScrapeError(f"柚子游客身份初始化失败: HTTP {response.status_code}")
            # 响应里的 Cookie 已经自动进共享 jar（session.cookies 就是这个 jar），
            # 这里只补一次容错：某些调用被 mock 掉时 jar 可能是空的。
            if not self.jar.get("eden_account"):
                for key, value in session.cookies.get_dict().items():
                    self.jar.set(key, value)
            self._boot_at = time.time()
            if force:
                self._force_at = self._boot_at
            return self.cookie_string()

    def request(self, method: str, url: str, **kwargs) -> requests.Response:
        delay = self.settings.get_float("request_delay", 0.15)
        if kwargs.pop("throttle", True):
            rate_wait(host_of(url), delay)
        timeout = kwargs.pop("timeout", 25)
        if not isinstance(timeout, Timeout):
            secs = float(timeout)
            timeout = Timeout(total=secs, connect=min(8.0, secs), read=max(5.0, secs - 5))
        session = self._session()
        for attempt in range(3):
            try:
                response = session.request(method, url, timeout=timeout, **kwargs)
            except requests.RequestException as exc:
                if attempt < 2:
                    logger.warning("请求重试 %d/3 %s：%s", attempt + 1, url, exc)
                    time.sleep(1.0 + attempt)
                    continue
                raise ScrapeError(f"请求失败: {exc}") from exc
            if response.status_code in (401, 403) and attempt < 2 and "api/account" not in url:
                response.close()
                self.bootstrap(force=True)
                session = self._session()
                continue
            if response.status_code >= 500 or response.status_code == 429:
                if attempt < 2:
                    wait = float(response.headers.get("Retry-After") or 0) or (1.5 + attempt * 1.5)
                    logger.warning("站点临时不可用 HTTP %s，%.1fs 后重试 %d/3：%s",
                                   response.status_code, wait, attempt + 1, url)
                    response.close()
                    time.sleep(min(wait, 8.0))
                    continue
                raise ScrapeError(f"HTTP {response.status_code}: {url}")
            if response.status_code >= 400:
                raise ScrapeError(f"HTTP {response.status_code}: {url}")
            return response
        raise ScrapeError(f"请求失败: {url}")

    def get_text(self, url: str, **kwargs) -> str:
        response = self.request("GET", url, **kwargs)
        if not response.encoding or response.encoding.lower() in ("iso-8859-1", "ascii"):
            response.encoding = "utf-8"
        return response.text

    def get_bytes(self, url: str, **kwargs) -> tuple[bytes, str]:
        kwargs["throttle"] = False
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
        self._tls = threading.local()          # 每线程最近一次分片失败原因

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
            "SELECT e.id AS ep_id, e.drama_id, e.site_video_id, e.cover_url, e.cover_path, e.duration "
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
        """下一片，失败就地重试（3 次），带状态码和原因，方便事后定位。

        每一片都独立重试很重要：NAS 上偶发 TLS 重置/读超时很常见，交给整集
        重试会把前面已下好的分片白白再扫一遍；凭证过期（401/403）则顺手续期。
        """
        part = target.parent / (target.name + ".part")
        reason = "下载失败"
        for attempt in range(3):
            try:
                session = self.http._session()
                response = session.get(url, stream=True, timeout=(8, 25))
                code = int(response.status_code)
                if code != 200:
                    detail = ""
                    try:
                        detail = (response.text or "").strip().replace("\n", " ")[:70]
                    except Exception:
                        detail = ""
                    response.close()
                    reason = f"HTTP {code}" + (f" {detail}" if detail else "")
                    if code in (401, 403):
                        hook = getattr(self._tls, "reauth", None)
                        if hook:
                            hook(code)
                    if attempt < 2:
                        time.sleep(0.4 * (attempt + 1))
                    continue
                expected = int(response.headers.get("Content-Length") or 0)
                written = 0
                with open(part, "wb") as handle:
                    for chunk in response.iter_content(chunk_size=64 * 1024):
                        if chunk:
                            handle.write(chunk)
                            written += len(chunk)
                response.close()
                if written <= 0:
                    reason = "空响应"
                    part.unlink(missing_ok=True)
                    time.sleep(0.3)
                    continue
                if expected and written != expected:
                    reason = f"分片不完整 {written}/{expected}"
                    part.unlink(missing_ok=True)
                    time.sleep(0.3)
                    continue
                with open(part, "rb") as handle:
                    head = handle.read(64).lstrip()
                if not head or head.startswith(b"<"):
                    reason = "返回网页而非视频"
                    part.unlink(missing_ok=True)
                    time.sleep(0.3)
                    continue
                part.replace(target)
                self._tls.error = ""
                return True
            except (requests.RequestException, OSError) as exc:
                reason = f"{type(exc).__name__}: {exc}"[:90]
                try:
                    part.unlink(missing_ok=True)
                except OSError:
                    pass
                if attempt < 2:
                    time.sleep(0.4 * (attempt + 1))
        self._tls.error = reason
        return False

    def _grab_segment(self, url: str, target: Path, hook=None) -> tuple[bool, str]:
        """包一层：把失败原因和「续期回调」带进线程（实例级共享会串集）。"""
        self._tls.reauth = hook
        self._tls.error = ""
        ok = self._fetch_segment(url, target)
        if ok:
            return True, ""
        return False, str(getattr(self._tls, "error", "") or "下载失败")

    def download_stream(self, payload: dict, site_id: str, ep: int, quality: str,
                        workdir: Path, progress=None, should_cancel=None,
                        max_speed_kbps: int = 0) -> dict:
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

        # 分片 403 时只续期「这一集」的播放凭证，不重新引导游客账号：
        # 游客账号是全局共享的，force bootstrap 会把另一集正在用的会话一起作废。
        reauth_state = {"at": 0.0, "busy": False}
        reauth_lock = threading.Lock()

        def reauth(code: int = 0) -> None:
            nonlocal segs, map_url
            now = time.time()
            if code == 429 or now - reauth_state["at"] < 6:
                return
            with reauth_lock:
                if reauth_state["busy"] or time.time() - reauth_state["at"] < 6:
                    return
                reauth_state["busy"] = True
            try:
                if code == 401:
                    self.http.bootstrap(force=True)
                fresh = self._load_segments(
                    self.stream_url(self.get_playback(site_id, ep), quality), quality)
                if fresh and not fresh.get("encrypted") and len(fresh["segments"]) == total:
                    segs = fresh["segments"]
                    map_url = fresh["map"]
                reauth_state["at"] = time.time()
            except ScrapeError:
                pass
            except Exception:
                pass
            finally:
                reauth_state["busy"] = False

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
        state = {"done": done, "bytes": bytes_done,
                 "base": bytes_done, "started": time.time()}
        if callable(progress) and done:
            progress(done, total, bytes_done)

        def report(index: int) -> None:
            state["done"] += 1
            state["bytes"] += seg_file(index).stat().st_size
            if max_speed_kbps > 0:
                # 按累计平均速度节流：分片仍并行抓取，但整体不长期超过设定带宽。
                rate = max(1.0, max_speed_kbps * 1024 / 8)
                expected = (state["bytes"] - state["base"]) / rate
                elapsed = time.time() - state["started"]
                if expected > elapsed:
                    time.sleep(min(2.0, expected - elapsed))
            if callable(progress):
                progress(state["done"], total, state["bytes"])

        pending = [i for i in range(total) if i not in set(cached)]
        reasons: dict[int, str] = {}
        workers = int(getattr(self, "SEGMENT_WORKERS", 4) or 4)
        # 4 波：单片 3 次重试后仍失败才会进下一波；波与波之间换凭证/换地址，
        # 失败比例高就自动降并发（4→2→1），慢一点也要把片子下完。
        for wave in range(4):
            if not pending:
                break
            if callable(should_cancel) and should_cancel():
                err = ScrapeError("任务已取消")
                err.canceled = True
                raise err
            failed: list[int] = []
            with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
                futures = {pool.submit(self._grab_segment, segs[i]["url"], seg_file(i), reauth): i
                           for i in pending}
                for future in as_completed(futures):
                    index = futures[future]
                    try:
                        ok, reason = future.result()
                    except Exception as exc:
                        ok, reason = False, f"异常 {exc}"[:70]
                    if ok and not self._looks_like_segment(seg_file(index), seg_ext):
                        seg_file(index).unlink(missing_ok=True)
                        ok, reason = False, "分片内容异常"
                    if ok:
                        report(index)
                        reasons.pop(index, None)
                    else:
                        failed.append(index)
                        reasons[index] = reason
            if not failed:
                pending = []
                break
            if len(failed) > max(2, len(pending) * 0.2):
                workers = max(1, workers // 2)
            pending = sorted(failed)
            if wave < 3:
                # 大面积失败多半是被限速/风控，先歇一下再换凭证重来
                if len(failed) > max(2, len(pending) * 0.5):
                    time.sleep(float(getattr(self, "SEGMENT_BACKOFF", 2.0) or 0) * (wave + 1))
                reauth(403)
                if map_url and not init_target.exists():
                    self._fetch_segment(map_url, init_target)

        if pending:
            tally: dict[str, int] = {}
            for index in pending:
                text = str(reasons.get(index) or "未知")
                match = re.match(r"HTTP \d{3}|[^\s：]{1,24}", text)
                key = match.group(0).strip() if match else text[:24]
                tally[key] = tally.get(key, 0) + 1
            detail = "、".join(f"{k}×{v}" for k, v in sorted(tally.items(), key=lambda kv: -kv[1])[:3])
            raise ScrapeError(
                f"柚子有 {len(pending)} 个分片下载失败（首个 #{pending[0] + 1}"
                + (f"；{detail}" if detail else "") + "）"
            )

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
    def _fetch_image(self, url: str) -> bytes:
        url = self._abs(url)
        if not url:
            return b""
        cands = [url]
        if "?" in url:
            cands.append(url.split("?", 1)[0])
        # CDN 偶尔会抖动/拦一次，单次失败就报“站点原图不可用”会误导；
        # 同一地址最多试两轮，仍失败才返回空。
        for attempt in range(2):
            for candidate in cands:
                try:
                    content, _ = self.http.get_bytes(
                        candidate, headers={"Referer": BASE + "/", "Accept": "image/*,*/*"}
                    )
                except ScrapeError as exc:
                    logger.warning("封面下载失败（第 %d 轮）%s：%s", attempt + 1, candidate, exc)
                    continue
                if content:
                    return content
                logger.warning("封面下载为空（第 %d 轮）%s", attempt + 1, candidate)
            if attempt == 0:
                time.sleep(0.4)
        return b""

    @staticmethod
    def _write_image(content: bytes, target: Path, box: tuple[int, int]) -> bool:
        if not content:
            return False
        try:
            image = Image.open(io.BytesIO(content))
            image.load()
            image = image.convert("RGB")
            image.thumbnail(box, Image.LANCZOS)
            target.parent.mkdir(parents=True, exist_ok=True)
            image.save(target, "JPEG", quality=84, optimize=True)
        except Exception as exc:
            logger.warning("封面解码/写入失败 %s：%s", target.name, exc)
            return False
        return target.is_file() and target.stat().st_size > 0

    def save_cover(self, site_id: str, cover_url: str) -> str:
        content = self._fetch_image(cover_url) if cover_url else b""
        target = COVERS_DIR / f"{site_id}.jpg"
        if not self._write_image(content, target, (600, 900)):
            logger.warning("封面未更新 site=%s url=%s（bytes=%d）", site_id, cover_url, len(content))
            return ""
        self.db.execute("UPDATE dramas SET cover_path=? WHERE site_id=?", (str(target), str(site_id)))
        return str(target)

    def episode_cover_url(self, site_id: str, ep: int) -> str:
        """分集详情页的 og:image，就是站点给这一集配的封面。"""
        with self._cache_lock:
            pages = dict(self._ep_pages.get(site_id) or {})
        if int(ep) not in pages:
            try:
                self.fetch_detail(site_id)
            except ScrapeError:
                return ""
            with self._cache_lock:
                pages = dict(self._ep_pages.get(site_id) or {})
        page = pages.get(int(ep)) or {}
        url = str(page.get("url") or "")
        if not url:
            return ""
        try:
            soup = self._soup(url)
        except ScrapeError:
            return ""
        og = soup.select_one("meta[property='og:image']")
        return self._abs(og.get("content") or "") if og else ""

    def save_episode_cover(self, site_id: str, ep: int, cover_url: str = "") -> str:
        rows = self._episode_row(site_id, ep)
        if not rows:
            return ""
        if not cover_url:
            with self._cache_lock:
                row = rows[0]
            cover_url = str(row["cover_url"] or "") or self.episode_cover_url(site_id, ep)
        content = self._fetch_image(cover_url) if cover_url else b""
        target = EPISODE_COVERS_DIR / f"{site_id}_{int(ep)}.jpg"
        if not self._write_image(content, target, (720, 720)):
            return ""
        try:
            self.db.set_episode_cover(int(rows[0]["drama_id"]), int(ep), str(target), cover_url)
        except Exception:
            return ""
        return str(target)

    def save_episode_covers(self, site_id: str, eps: list[int] | None = None,
                            force: bool = False) -> dict:
        """逐集抓站点封面，落到 data/covers/episodes/<site_id>_<ep>.jpg。"""
        if not self._ep_pages.get(site_id):
            try:
                self.fetch_detail(site_id)
            except ScrapeError as exc:
                return {"saved": 0, "failed": 0, "error": str(exc)[:160]}
        with self._cache_lock:
            numbers = sorted((self._ep_pages.get(site_id) or {}).keys())
        if eps:
            wanted = {int(e) for e in eps}
            numbers = [n for n in numbers if n in wanted]
        saved = failed = 0
        for ep in numbers:
            target = EPISODE_COVERS_DIR / f"{site_id}_{int(ep)}.jpg"
            if not force and target.is_file() and target.stat().st_size > 0:
                rows = self._episode_row(site_id, ep)
                if rows and not str(rows[0]["cover_path"] or ""):
                    try:
                        self.db.set_episode_cover(
                            int(rows[0]["drama_id"]), int(ep), str(target),
                            str(rows[0]["cover_url"] or ""),
                        )
                    except Exception:
                        pass
                continue
            if self.save_episode_cover(site_id, int(ep)):
                saved += 1
            else:
                failed += 1
        return {"saved": saved, "failed": failed}
