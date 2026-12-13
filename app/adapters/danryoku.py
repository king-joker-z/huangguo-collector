"""Danryoku（danryoku.com）写真套图适配器。

站点是 WordPress（GeneratePress + Rank Math），分类页 30 条一页，分页
``/page/N/``；详情页是一个大图集（``.entry-content`` 里的 ``img``），图片
放在 ``img.danryoku.com``，格式为 webp，懒加载写在 ``data-lazy-src``，
``<noscript>`` 里还有一份同样的 ``src``，必须按 URL 去重。

站点挂了 Cloudflare 的托管人机验证（managed challenge）：普通 requests /
urllib 会一直拿 403「Just a moment...」，这里用 ``curl_cffi`` 的 Chrome 指纹
会话通过。requirements.txt 已包含 ``curl_cffi>=0.7``。

接口与 ``XiurenPhotoScraper`` 保持一致，供 ``PhotoManager`` 统一调度：
``fetch_nav / fetch_listing / fetch_detail / page_url / site_id_from_url /
get_text / get_bytes / download_image``。
"""
from __future__ import annotations

import io
import logging
import re
import threading
import time
from pathlib import Path
from urllib.parse import unquote, urljoin, urlparse

from bs4 import BeautifulSoup
from PIL import Image

from ..config import USER_AGENT
from ..ratelimit import host_of, wait as rate_wait

try:  # 正常安装依赖时走浏览器指纹；缺失时退回 requests（可能被 Cloudflare 拦）
    from curl_cffi import requests as cffi_requests
except Exception:  # pragma: no cover - 仅在没有安装 curl_cffi 的环境
    cffi_requests = None

import requests  # 仅作为没有 curl_cffi 时的兜底

logger = logging.getLogger(__name__)

BASE = "https://danryoku.com"
SOURCE = "danryoku"
IMAGE_HOST_HINTS = ("img.danryoku.com", "danryoku.com/wp-content/uploads", "/wp-content/uploads/")
IMAGE_EXT = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".avif")
# 这些入口不是写真图集：导航里直接过滤掉，避免占分类树。
NON_GALLERY_PATHS = ("/video/", "/article/")
DETAIL_SELECTORS = ("#post-content", ".entry-content", "article")
PAGE_RE = re.compile(r"/page/(\d+)/")


class DanryokuError(RuntimeError):
    pass


def _clean_text(value: str) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _abs(url: str) -> str:
    url = str(url or "").strip()
    if not url:
        return ""
    if url.startswith("//"):
        return "https:" + url
    if url.startswith("http://") or url.startswith("https://"):
        return url
    return urljoin(BASE + "/", url)


def _date(text: str) -> str:
    match = re.search(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", str(text or ""))
    if match:
        return f"{match.group(1)}-{int(match.group(2)):02d}-{int(match.group(3)):02d}"
    return ""


def _looks_like_challenge(html: str) -> bool:
    head = (html or "")[:4000].lower()
    return "just a moment" in head or "cf_chl_opt" in head or "challenge-platform" in head


class DanryokuHttp:
    """带浏览器指纹的 HTTP 会话；每个线程一份，避免 curl 句柄跨线程。"""

    def __init__(self, settings=None) -> None:
        self.settings = settings
        self.local = threading.local()
        self.session = self._new_session()

    def _new_session(self):
        if cffi_requests is None:
            session = requests.Session()
            session.headers.update(self._headers())
            return session
        session = cffi_requests.Session(impersonate="chrome")
        session.headers.update(self._headers())
        return session

    @staticmethod
    def _headers() -> dict[str, str]:
        return {
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "Accept-Language": "ja,en-US;q=0.8,zh-CN;q=0.6",
            "Referer": BASE + "/",
        }

    def _thread_session(self):
        session = getattr(self.local, "session", None)
        if session is None:
            session = self._new_session()
            self.local.session = session
        return session

    def _proxies(self) -> dict[str, str] | None:
        if not self.settings:
            return None
        proxy = str(self.settings.get("proxy", "") or "").strip()
        return {"http": proxy, "https": proxy} if proxy else None

    def _cookie(self) -> str:
        if not self.settings:
            return ""
        return str(self.settings.get("cookie", "") or "").strip()

    def request(self, method: str, url: str, timeout: int = 30, **kwargs):
        delay = 0.0
        if self.settings:
            delay = self.settings.get_float("request_delay", 0.15)
        throttle = kwargs.pop("throttle", True)
        headers = dict(kwargs.pop("headers", {}) or {})
        cookie = self._cookie()
        if cookie:
            headers.setdefault("Cookie", cookie)
        session = self._thread_session()
        last_error: Exception | None = None
        for attempt in range(3):
            if attempt == 0 and throttle:
                # P2：按 host 全局限速；保留原来的 1 秒封顶，避免单站间隔过大。
                rate_wait(host_of(url), min(delay, 1.0))
            try:
                response = session.request(
                    method, _abs(url), headers=headers or None, timeout=(10, timeout),
                    proxies=self._proxies(), allow_redirects=True, **kwargs,
                )
            except Exception as exc:  # curl_cffi.CurlError / requests.RequestException
                last_error = exc
                if attempt < 2:
                    time.sleep(0.8 * (attempt + 1))
                    continue
                raise DanryokuError(f"请求失败：{type(exc).__name__}: {str(exc)[:120]}") from exc
            if response.status_code == 403:
                text = ""
                try:
                    text = (response.text or "")[:3000]
                except Exception:
                    text = ""
                if _looks_like_challenge(text) or attempt < 2:
                    last_error = DanryokuError(
                        "站点启用了 Cloudflare 人机验证（HTTP 403）。请确认服务器能访问 "
                        "danryoku.com，或在设置里填入浏览器 Cookie 后重试"
                    )
                    time.sleep(1.0 + attempt)
                    continue
            if response.status_code >= 500 or response.status_code == 429:
                if attempt < 2:
                    time.sleep(1.0 + attempt)
                    continue
            if response.status_code >= 400:
                raise DanryokuError(f"HTTP {response.status_code}: {url}")
            return response
        raise last_error or DanryokuError(f"请求失败：{url}")

    def get_text(self, url: str, timeout: int = 30) -> str:
        response = self.request("GET", url, timeout=timeout)
        raw = response.content
        for encoding in ("utf-8-sig", "utf-8"):
            try:
                text = raw.decode(encoding)
                break
            except UnicodeDecodeError:
                continue
        else:
            text = raw.decode("utf-8", errors="replace")
        if _looks_like_challenge(text) and len(text) < 20000:
            raise DanryokuError("站点返回 Cloudflare 人机验证页，请稍后重试或配置 Cookie")
        return text

    def get_bytes(self, url: str, timeout: int = 30) -> tuple[bytes, str]:
        response = self.request(
            "GET", url, timeout=timeout, stream=True, throttle=False,
            headers={"Accept": "image/avif,image/webp,image/*,*/*;q=0.8", "Referer": BASE + "/"},
        )
        try:
            content_type = response.headers.get("Content-Type", "")
            try:
                expected = int(response.headers.get("Content-Length") or 0)
            except (TypeError, ValueError):
                expected = 0
            if expected > 40 * 1024 * 1024:
                raise DanryokuError("图片超过 40MB，已中止")
            limit = 40 * 1024 * 1024
            # 流式读取，超过 40MB 立刻中止：以前先 response.content 整包读进内存
            # 再判断大小，限制形同虚设，异常大响应会直接吃爆内存。
            if hasattr(response, "iter_content"):
                chunks = []
                total = 0
                for chunk in response.iter_content(64 * 1024):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > limit:
                        raise DanryokuError("图片超过 40MB，已中止")
                    chunks.append(chunk)
                content = b"".join(chunks)
            else:
                content = response.content or b""
                if len(content) > limit:
                    raise DanryokuError("图片超过 40MB，已中止")
        finally:
            closer = getattr(response, "close", None)
            if callable(closer):
                try:
                    closer()
                except Exception:
                    pass
        if not content:
            raise DanryokuError(f"图片为空：{url}")
        return content, content_type


class DanryokuPhotoScraper:
    source = SOURCE
    site_base = BASE

    def __init__(self, settings=None) -> None:
        self.settings = settings
        self.http = DanryokuHttp(settings)

    # ------------------------------------------------------------------ HTTP
    def get_text(self, url: str, timeout: int = 30) -> str:
        return self.http.get_text(url, timeout=timeout)

    def get_bytes(self, url: str, timeout: int = 30) -> tuple[bytes, str]:
        return self.http.get_bytes(url, timeout=timeout)

    def download_image(self, url: str, target: Path) -> tuple[int, str]:
        last_error: Exception | None = None
        for attempt in range(3):
            try:
                content, content_type = self.get_bytes(url)
                if not content:
                    raise DanryokuError("图片为空")
                # 只解析文件头确认是有效图片，不做整图解码（原图字节原样落盘，
                # 画质零影响；整图解码留到需要压缩/转码时再做，省大量 CPU）。
                with Image.open(io.BytesIO(content)) as image:
                    width, height = image.size
                if width <= 0 or height <= 0:
                    raise DanryokuError("图片尺寸为 0")
                target.parent.mkdir(parents=True, exist_ok=True)
                temp = target.with_suffix(target.suffix + ".part")
                temp.write_bytes(content)
                temp.replace(target)
                return len(content), content_type
            except DanryokuError as exc:
                last_error = exc
            except Exception as exc:
                last_error = DanryokuError(f"图片解码失败：{type(exc).__name__}: {exc}")
            if attempt < 2:
                time.sleep(0.8 * (attempt + 1))
        raise DanryokuError(str(last_error or "图片下载失败"))

    # -------------------------------------------------------------------- nav
    def fetch_nav(self) -> list[dict]:
        html = self.get_text("/")
        soup = BeautifulSoup(html, "lxml")
        menu = (
            soup.select_one("ul#menu-menu-bottom")
            or soup.select_one("nav#site-navigation ul.menu")
            or soup.select_one("nav.main-navigation ul")
        )
        if not menu:
            raise DanryokuError("首页没有找到导航菜单")
        items: list[dict] = []
        country: dict | None = None
        sort = 0
        for li in menu.find_all("li", recursive=False):
            anchor = li.find("a")
            if not anchor:
                continue
            href = _abs(anchor.get("href") or "")
            label = _clean_text(anchor.get_text(" ", strip=True))
            if not href or not label:
                continue
            path = urlparse(href).path
            host = urlparse(href).netloc.lower()
            if host not in ("danryoku.com", "www.danryoku.com"):
                continue
            if path in NON_GALLERY_PATHS:
                continue
            if path.startswith("/category/country/"):
                if country is None:
                    sort += 10
                    country = {
                        "key": "dr-country",
                        "parent_key": "",
                        "label": "国家 / 地区",
                        "url": _abs("/category/country/"),
                        "kind": "group",
                        "sort": sort,
                    }
                    items.append(country)
                child_sort = country["sort"] + len(
                    [item for item in items if item.get("parent_key") == country["key"]]
                ) + 1
                items.append({
                    "key": self._category_key(href),
                    "parent_key": country["key"],
                    "label": label,
                    "url": href,
                    "kind": "channel",
                    "sort": child_sort,
                })
                continue
            sort += 10
            items.append({
                "key": self._category_key(href),
                "parent_key": "",
                "label": label,
                "url": href,
                "kind": "channel",
                "sort": sort,
            })
        if not items:
            raise DanryokuError("导航菜单没有解析出分类")
        return items

    @staticmethod
    def _category_key(url: str) -> str:
        parsed = urlparse(url)
        host = parsed.netloc.lower()
        path = unquote(parsed.path).strip("/")
        if host and host not in ("danryoku.com", "www.danryoku.com"):
            slug = re.sub(r"[^a-z0-9]+", "-", host).strip("-")
            return f"dr-external-{slug}" if slug else "dr-external"
        if not path:
            return "dr-home"
        if path.startswith("category/"):
            path = path[len("category/"):]
        elif path.startswith("page/"):
            path = "home"
        key = re.sub(r"[^a-z0-9]+", "-", path.lower()).strip("-")
        return f"dr-{key or 'home'}"

    # ---------------------------------------------------------------- listing
    def page_url(self, category_url: str, page: int) -> str:
        base = _abs(category_url).rstrip("/")
        if page <= 1:
            return base + "/"
        return f"{base}/page/{int(page)}/"

    def fetch_listing(self, category_url: str, page: int = 1) -> tuple[list[dict], int, int]:
        html = self.get_text(self.page_url(category_url, page))
        soup = BeautifulSoup(html, "lxml")
        cards: list[dict] = []
        for block in soup.select("article"):
            card = self._parse_card(block)
            if card:
                cards.append(card)
        total_pages = 1
        for anchor in soup.select("a.page-numbers"):
            href = anchor.get("href") or ""
            match = PAGE_RE.search(href)
            if match:
                total_pages = max(total_pages, int(match.group(1)))
            text = _clean_text(anchor.get_text(" ", strip=True)).replace(",", "")
            if text.isdigit():
                total_pages = max(total_pages, int(text))
        return cards, max(1, total_pages), 0

    def _parse_card(self, block) -> dict | None:
        link = block.select_one("h2 a[href]") or block.select_one("figure a[href]") or block.select_one("a[href]")
        if not link:
            return None
        href = _abs(link.get("href") or "")
        if not href:
            return None
        img = block.select_one("img")
        title = _clean_text(link.get_text(" ", strip=True))
        if not title and img:
            title = _clean_text(img.get("alt") or "")
        if not title:
            title = unquote(urlparse(href).path.rstrip("/").rsplit("/", 1)[-1])
        cover = ""
        if img:
            for attr in ("data-lazy-src", "data-src", "data-original", "src"):
                value = _abs(img.get(attr) or "")
                if value and not value.startswith("data:"):
                    cover = value
                    break
        return {
            "source": SOURCE,
            "site_id": self.site_id_from_url(href),
            "title": title,
            "url": href,
            "cover_url": cover,
            "published_at": "",
        }

    @staticmethod
    def site_id_from_url(url: str) -> str:
        path = unquote(urlparse(url).path).strip("/")
        return path or url

    # ----------------------------------------------------------------- detail
    def fetch_detail(self, url_or_id: str) -> dict:
        url = _abs(str(url_or_id))
        html = self.get_text(url)
        soup = BeautifulSoup(html, "lxml")
        entry = None
        for selector in DETAIL_SELECTORS:
            entry = soup.select_one(selector)
            if entry:
                break
        if not entry:
            raise DanryokuError(f"详情页没有正文容器：{url}")
        title = ""
        h1 = soup.select_one("h1")
        if h1:
            title = _clean_text(h1.get_text(" ", strip=True))
        if not title:
            og = soup.select_one("meta[property='og:title']")
            title = _clean_text(og.get("content") if og else "") or url
        published = ""
        time_el = soup.select_one("time[datetime]")
        if time_el:
            published = _date(time_el.get("datetime") or "")
        if not published:
            meta = soup.select_one("meta[property='article:published_time']")
            published = _date(meta.get("content") if meta else "")
        tags: list[str] = []
        for anchor in soup.select("a[href*='/tag/']"):
            value = _clean_text(anchor.get_text(" ", strip=True))
            if value and value not in tags:
                tags.append(value)
        images = self._entry_images(entry)
        cover = images[0] if images else ""
        if not cover:
            og = soup.select_one("meta[property='og:image']")
            cover = _abs(og.get("content") if og else "")
        return {
            "source": SOURCE,
            "site_id": self.site_id_from_url(url),
            "title": title,
            "url": url,
            "cover_url": cover,
            "published_at": published,
            "tags": tags,
            "images": [{"idx": index + 1, "url": image} for index, image in enumerate(images)],
            "total_images": len(images),
        }

    @classmethod
    def _entry_images(cls, entry) -> list[str]:
        images: list[str] = []
        for img in entry.select("img"):
            url = ""
            for attr in ("data-lazy-src", "data-src", "data-original", "src"):
                value = _abs(img.get(attr) or "")
                if value and not value.startswith("data:"):
                    url = value
                    break
            if not url:
                continue
            low = url.lower()
            if not (low.endswith(IMAGE_EXT) or any(hint in low for hint in IMAGE_HOST_HINTS)):
                continue
            if url not in images:
                images.append(url)
        return images
