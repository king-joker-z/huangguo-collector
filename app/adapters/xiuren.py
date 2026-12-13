"""秀人网（xiurenai.com）写真套图适配器。

只抓 HTML 与图片，不依赖浏览器。站点结构：
- 顶部导航：header 下第一个 ul 的 li[2..8]；前三个 li 带二级分类。
- 列表：.main 里的 .post.grid；分页 .epages（尾页 index_N.html）。
- 详情：article.single-content；标签 .article-tags；图片 .article-content img。
"""
from __future__ import annotations

import io
import re
import threading
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from PIL import Image
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from ..config import USER_AGENT
from ..ratelimit import host_of, wait as rate_wait

BASE = "https://www.xiurenai.com"
SOURCE = "xiuren"
IMAGE_HOST_HINTS = ("p.xiurenai.com", "xiurenai.com/uploads", "uploads/")
IMAGE_EXT = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".avif")


class XiurenError(RuntimeError):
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


class XiurenPhotoScraper:
    source = SOURCE
    site_base = BASE

    def __init__(self, settings=None) -> None:
        self.settings = settings
        self.local = threading.local()
        self.session = self._new_session()
        self._apply_network_settings()

    def _new_session(self) -> requests.Session:
        session = requests.Session()
        session.headers.update({
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.7",
            "Referer": BASE + "/",
        })
        retry = Retry(total=2, connect=2, read=2, backoff_factor=0.4,
                      status_forcelist=(429, 500, 502, 503, 504), allowed_methods=("GET",))
        adapter = HTTPAdapter(max_retries=retry, pool_connections=8, pool_maxsize=8)
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        return session

    def _thread_session(self) -> requests.Session:
        session = getattr(self.local, "session", None)
        if session is None:
            session = self._new_session()
            self._apply_network_settings(session)
            self.local.session = session
        return session

    def _apply_network_settings(self, session: requests.Session | None = None) -> None:
        if not self.settings:
            return
        session = session or self.session
        proxy = str(self.settings.get("proxy", "") or "").strip()
        if proxy:
            session.proxies.update({"http": proxy, "https": proxy})
        cookie = str(self.settings.get("cookie", "") or "").strip()
        if cookie:
            session.headers["Cookie"] = cookie

    # ------------------------------------------------------------------ HTTP
    def get_text(self, url: str, timeout: int = 30) -> str:
        # P2：写真源以前完全没有 request_delay，6 个扫描线程会把列表页打得很急。
        # 现在和视频源共用按 host 的全局最小间隔；图片 CDN 不走这里。
        delay = self.settings.get_float("request_delay", 0.15) if self.settings else 0.0
        rate_wait(host_of(_abs(url)), delay)
        try:
            # 用线程局部 session：写真扫描/详情同步现在是多线程并发抓取，
            # 共用一个 requests.Session 在并发下连接池/状态不安全。
            response = self._thread_session().get(_abs(url), timeout=(10, timeout))
        except requests.RequestException as exc:
            raise XiurenError(f"请求失败：{exc}") from exc
        if response.status_code >= 400:
            raise XiurenError(f"HTTP {response.status_code}: {url}")
        # 站点返回的 Content-Type 不带 charset，requests 会按 RFC 兜底成
        # ISO-8859-1；以前这里再交给 apparent_encoding（chardet）猜，中文占比
        # 不高的页面会被猜成 mac_cyrillic，标题直接变成一坨西里尔乱码。
        # 现在只认声明里的编码，声明缺失或不可信时按 UTF-8 / GB18030 顺序试。
        raw = response.content
        declared = (response.encoding or "").strip().lower()
        if declared and declared not in ("iso-8859-1", "ascii"):
            try:
                return raw.decode(declared)
            except (LookupError, UnicodeDecodeError):
                pass
        for fallback in ("utf-8-sig", "gb18030"):
            try:
                return raw.decode(fallback)
            except UnicodeDecodeError:
                continue
        return raw.decode("utf-8", errors="replace")

    def get_bytes(self, url: str, timeout: int = 30) -> tuple[bytes, str]:
        try:
            with self._thread_session().get(_abs(url), timeout=(8, timeout), stream=True) as response:
                if response.status_code >= 400:
                    raise XiurenError(f"图片 HTTP {response.status_code}: {url}")
                chunks = []
                total = 0
                for chunk in response.iter_content(64 * 1024):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > 40 * 1024 * 1024:
                        raise XiurenError("图片超过 40MB，已中止")
                    chunks.append(chunk)
                return b"".join(chunks), response.headers.get("Content-Type", "")
        except requests.RequestException as exc:
            raise XiurenError(f"图片请求失败：{exc}") from exc

    def download_image(self, url: str, target: Path) -> tuple[int, str]:
        last_error: Exception | None = None
        for attempt in range(3):
            try:
                content, content_type = self.get_bytes(url)
                if not content:
                    raise XiurenError("图片为空")
                # 只解析文件头确认是有效图片（Image.open 会拒掉 HTML/404 页面），
                # 不做整图解码：原图字节原样落盘，画质零影响；整图解码纯浪费 CPU
                # （6000×4000 大图约 0.2~0.4s/张），真正解码留到需要压缩/转码时再做。
                with Image.open(io.BytesIO(content)) as image:
                    width, height = image.size
                if width <= 0 or height <= 0:
                    raise XiurenError("图片尺寸为 0")
                target.parent.mkdir(parents=True, exist_ok=True)
                temp = target.with_suffix(target.suffix + ".part")
                temp.write_bytes(content)
                temp.replace(target)
                return len(content), content_type
            except XiurenError as exc:
                last_error = exc
            except Exception as exc:
                last_error = XiurenError(f"图片解码失败：{type(exc).__name__}: {exc}")
            if attempt < 2:
                time.sleep(0.8 * (attempt + 1))
        raise XiurenError(str(last_error or "图片下载失败"))

    # -------------------------------------------------------------------- nav
    def fetch_nav(self) -> list[dict]:
        html = self.get_text("/")
        soup = BeautifulSoup(html, "lxml")
        header = soup.select_one("body > header") or soup.select_one("header")
        ul = header.select_one("div > ul") if header else None
        if not ul:
            raise XiurenError("首页没有找到导航栏")
        items: list[dict] = []
        lis = ul.find_all("li", recursive=False)
        # 用户指定 li[2]..li[8]（1-based）：跳过首页 li[1] 和标签 li[9]。
        for pos, li in enumerate(lis[1:8], start=1):
            top_a = li.find("a")
            if not top_a:
                continue
            label = _clean_text(top_a.get_text(" ", strip=True))
            url = _abs(top_a.get("href") or "")
            if not label or not url:
                continue
            top_key = self._category_key(url)
            host = urlparse(url).netloc.lower()
            if host and "xiurenai.com" not in host:
                continue
            children = []
            for sub_a in li.select("ul li a"):
                sub_url = _abs(sub_a.get("href") or "")
                sub_label = _clean_text(sub_a.get_text(" ", strip=True))
                if not sub_url or not sub_label:
                    continue
                if sub_url.rstrip("/") == url.rstrip("/") and sub_label == label:
                    continue
                children.append({
                    "key": self._category_key(sub_url),
                    "parent_key": top_key,
                    "label": sub_label,
                    "url": sub_url,
                    "kind": "channel",
                    "sort": pos * 100 + len(children) + 1,
                })
            is_group = bool(children)
            items.append({
                "key": top_key,
                "parent_key": "",
                "label": label,
                "url": url,
                "kind": "group" if is_group else "channel",
                "sort": pos,
            })
            items.extend(children)
        if not items:
            raise XiurenError("导航栏没有解析出分类")
        return items

    @staticmethod
    def _category_key(url: str) -> str:
        parsed = urlparse(url)
        path = parsed.path.strip("/")
        host = parsed.netloc.lower()
        if host and "xiurenai.com" not in host:
            slug = re.sub(r"[^a-z0-9]+", "-", host).strip("-")
            return f"external-{slug}" if slug else "external"
        if not path:
            return "home"
        return re.sub(r"[^a-z0-9]+", "-", path.lower()).strip("-") or "category"

    # ---------------------------------------------------------------- listing
    def page_url(self, category_url: str, page: int) -> str:
        base = _abs(category_url).rstrip("/")
        if page <= 1:
            return base + ("/" if not base.endswith(".html") else "")
        return f"{base}/index_{int(page)}.html"

    def fetch_listing(self, category_url: str, page: int = 1) -> tuple[list[dict], int, int]:
        html = self.get_text(self.page_url(category_url, page))
        soup = BeautifulSoup(html, "lxml")
        main = soup.select_one(".main") or soup
        blocks = main.select(".post.grid")
        cards = []
        for block in blocks:
            card = self._parse_card(block)
            if card:
                cards.append(card)
        pagination = soup.select_one(".epages")
        total_pages = 1
        total_sets = 0
        if pagination:
            nums = []
            for a in pagination.select("a[href]"):
                href = a.get("href") or ""
                match = re.search(r"index_(\d+)\.html", href)
                if match:
                    nums.append(int(match.group(1)))
                text = _clean_text(a.get_text(" ", strip=True))
                if text.isdigit():
                    nums.append(int(text))
            if nums:
                total_pages = max(nums)
            raw_total = _clean_text(pagination.get_text(" ", strip=True))
            match = re.search(r"(\d+)", raw_total)
            if match:
                total_sets = int(match.group(1))
        return cards, max(1, total_pages), total_sets

    def _parse_card(self, block) -> dict | None:
        link = block.select_one("h3 a[href]") or block.select_one(".img a[href]") or block.select_one("a[href]")
        if not link:
            return None
        href = _abs(link.get("href") or "")
        if not href:
            return None
        img = block.select_one("img")
        title = _clean_text(link.get("title") or link.get_text(" ", strip=True))
        if not title and img:
            title = _clean_text(img.get("alt") or "")
        if not title:
            title = href.rstrip("/").rsplit("/", 1)[-1].replace(".html", "")
        cover = ""
        if img:
            # 懒加载页常见 src 是 data: 占位图、真实地址在 data-src；优先真实地址，
            # 并跳过 data: 内联占位（否则封面会被写成无法下载的 data URI）。
            for attr in ("data-src", "data-original", "data-lazy-src", "src"):
                value = _abs(img.get(attr) or "")
                if value and not value.startswith("data:"):
                    cover = value
                    break
        meta = block.select_one(".grid-meta") or block
        time_el = meta.select_one(".time") or meta
        published = _date(time_el.get_text(" ", strip=True))
        return {
            "source": SOURCE,
            "site_id": self.site_id_from_url(href),
            "title": title,
            "url": href,
            "cover_url": cover,
            "published_at": published,
        }

    @staticmethod
    def site_id_from_url(url: str) -> str:
        path = urlparse(url).path.strip("/")
        if path.endswith(".html"):
            path = path[:-5]
        return path or url

    # ----------------------------------------------------------------- detail
    def fetch_detail(self, url_or_id: str) -> dict:
        url = _abs(url_or_id) if str(url_or_id).startswith(("http://", "https://", "//")) else _abs(str(url_or_id))
        html = self.get_text(url)
        soup = BeautifulSoup(html, "lxml")
        article = soup.select_one("article.single-content") or soup.select_one("article")
        if not article:
            raise XiurenError(f"详情页没有 article：{url}")
        h1 = article.select_one("h1.article-title") or article.select_one("h1")
        title = _clean_text(h1.get_text(" ", strip=True) if h1 else "")
        if not title:
            meta = soup.select_one("meta[name='description']")
            title = _clean_text(meta.get("content") if meta else "") or url
        tags = []
        for a in article.select(".article-tags a"):
            value = _clean_text(a.get_text(" ", strip=True))
            if value and value not in tags:
                tags.append(value)
        date_el = article.select_one(".article-meta .icon-time")
        published = _date(date_el.parent.get_text(" ", strip=True) if date_el and date_el.parent else "")
        images = self._article_images(article)
        # 少数套图详情也分页；把分页里的图片按顺序追加。
        for page_url in self._detail_page_urls(soup, url):
            try:
                page_soup = BeautifulSoup(self.get_text(page_url), "lxml")
                page_article = page_soup.select_one("article.single-content") or page_soup.select_one("article")
                if page_article:
                    for image in self._article_images(page_article):
                        if image not in images:
                            images.append(image)
            except XiurenError:
                continue
        cover = images[0] if images else ""
        og = soup.select_one("meta[property='og:image']")
        if not cover and og:
            cover = _abs(og.get("content") or "")
        return {
            "source": SOURCE,
            "site_id": self.site_id_from_url(url),
            "title": title,
            "url": url,
            "cover_url": cover,
            "published_at": published,
            "tags": tags,
            "images": [{"idx": i + 1, "url": image} for i, image in enumerate(images)],
            "total_images": len(images),
        }

    @staticmethod
    def _article_images(article) -> list[str]:
        images: list[str] = []
        for img in article.select(".article-content img, img"):
            url = ""
            for attr in ("data-src", "data-original", "data-lazy-src", "src"):
                url = _abs(img.get(attr) or "")
                if url:
                    break
            if not url or url.startswith("data:"):
                continue
            low = url.lower()
            if not (low.endswith(IMAGE_EXT) or any(hint in low for hint in IMAGE_HOST_HINTS)):
                continue
            if url not in images:
                images.append(url)
        return images

    @staticmethod
    def _detail_page_urls(soup, current_url: str) -> list[str]:
        pag = soup.select_one(".epages")
        if not pag:
            return []
        urls = []
        for a in pag.select("a[href]"):
            text = _clean_text(a.get_text(" ", strip=True))
            if not (text.isdigit() or text in ("下一页", "尾页")):
                continue
            url = _abs(a.get("href") or "")
            if url and url.rstrip("/") != current_url.rstrip("/") and url not in urls:
                urls.append(url)
        return urls[:60]
