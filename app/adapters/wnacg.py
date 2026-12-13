"""绅士漫画（wnacg.com）汉化漫画适配器。

只按用户指定的顶部导航三个入口采集：

* 同人誌／漢化   /albums-index-cate-1.html
* 單行本／漢化   /albums-index-cate-9.html
* 雜誌&短篇／漢化 /albums-index-cate-10.html

漫画列表卡片只需要一次列表请求就能拿到标题、封面、更新时间、页数/话数；
详情页只在真正采集某本漫画时才打开，用来取标签、章节和简介。阅读器的
图片清单在 ``/photos-item-aid-<aid>.html`` 的 ``mReader.initData`` 里，
这里直接解析 page_url，**不使用详情页的下载按钮**。

站点的 mReader 数据带尾逗号（不是严格 JSON），所以这里做一次受控清洗，
不把整个 HTML 交给 eval。
"""
from __future__ import annotations

import io
import json
import logging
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
from ..ratelimit import host_of, penalty as rate_penalty, wait as rate_wait

BASE = "https://www.wnacg.com"
SOURCE = "wnacg"
logger = logging.getLogger(__name__)

# 导航解析失败时的固定兜底；顺序与站点顶部三个 li 一致。
DEFAULT_CATEGORIES = [
    {
        "key": "wnacg_cate_1",
        "cate_id": 1,
        "label": "同人誌・漢化",
        "url": BASE + "/albums-index-cate-1.html",
        "sort": 1,
    },
    {
        "key": "wnacg_cate_9",
        "cate_id": 9,
        "label": "單行本・漢化",
        "url": BASE + "/albums-index-cate-9.html",
        "sort": 2,
    },
    {
        "key": "wnacg_cate_10",
        "cate_id": 10,
        "label": "雜誌&短篇・漢化",
        "url": BASE + "/albums-index-cate-10.html",
        "sort": 3,
    },
]

_IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".avif")


class WnacgError(RuntimeError):
    pass


def _clean_text(value: str) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _abs(url: str) -> str:
    url = str(url or "").strip()
    if not url:
        return ""
    # 站点的封面/缩略图偶尔会写成 ////t4...、https:t4... 这类缺斜杠的
    # 脏地址；统一压成标准协议前缀，避免 urljoin 把主机名拼成路径。
    if url.startswith("//"):
        return "https://" + url.lstrip("/")
    match = re.match(r"^(https?):(/{0,2})(.*)$", url, re.I)
    if match and not url.lower().startswith(("http://", "https://")):
        rest = match.group(3).lstrip("/")
        return f"{match.group(1).lower()}://{rest}"
    if url.startswith("http://") or url.startswith("https://"):
        return url
    return urljoin(BASE + "/", url)


def _https_image(url: str) -> str:
    """图片地址统一尽量走 https；站点部分 CDN 也支持 https。"""
    value = _abs(url)
    if value.startswith("http://"):
        return "https://" + value[len("http://"):]
    return value


def _date(text: str) -> str:
    match = re.search(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", str(text or ""))
    if match:
        return f"{match.group(1)}-{int(match.group(2)):02d}-{int(match.group(3)):02d}"
    return ""


def _int_match(pattern: str, text: str) -> int:
    match = re.search(pattern, str(text or ""))
    if not match:
        return 0
    try:
        return int(match.group(1))
    except (TypeError, ValueError):
        return 0


class WnacgScraper:
    source = SOURCE
    site_base = BASE
    check_url = BASE + "/"
    # 列表页被限流/风控时，页级重试交给 ComicManager；403/429 会按更长的
    # 退避等待，避免一次请求失败就让整个分类停在第 116 页左右。
    page_retries = 2
    page_retry_delay = 2.0

    def __init__(self, settings=None) -> None:
        self.settings = settings
        self.local = threading.local()
        self.session = self._new_session()
        # 列表页的最小发送间隔；ComicManager 每次扫描开始会按设置覆盖。
        # 实测 0.65 秒在第 56 页触发 429，1.05 在第 143 页再次触发；
        # 1.45 秒连续 450+ 页无 429，因此默认取 1.5 秒。
        self.scan_interval = 1.5
        self._apply_network_settings()

    # ---------------------------------------------------------------- HTTP
    def _new_session(self) -> requests.Session:
        session = requests.Session()
        session.headers.update({
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,zh-TW;q=0.8,en;q=0.7",
            "Referer": BASE + "/",
        })
        retry = Retry(
            # 列表页的页级重试由 ComicManager 负责；网络层只保留一次连接/5xx
            # 重试，读超时不再叠 3 次。否则一次卡住的读超时能静默拖 2 分钟，
            # UI 看起来像「上游较慢然后没了」。
            total=1, connect=1, read=0, backoff_factor=0.4,
            # 429/403 不在这里盲重试：先交给 get_text 做全局冷却，避免多线程
            # 在Cloudflare已经限流时继续补刀。
            status_forcelist=(500, 502, 503, 504), allowed_methods=("GET",),
        )
        adapter = HTTPAdapter(max_retries=retry, pool_connections=16, pool_maxsize=16)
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

    def _slow_down_after_block(self, host: str, url: str, reason) -> None:
        """403/429/挑战页：同一 host 全局冷却，并拉大本次扫描的列表间隔。"""
        cooldown = 60.0
        if self.settings:
            cooldown = self.settings.get_float("comic_block_cooldown", 60.0, group="comic")
        rate_penalty(host, max(0.0, cooldown))
        try:
            current = float(getattr(self, "scan_interval", 1.5) or 1.5)
        except (TypeError, ValueError):
            current = 1.5
        self.scan_interval = min(3.0, max(1.5, current) + 0.4)
        logger.warning(
            "wnacg 请求被限流：%s %s；全站冷却 %.0f 秒，列表间隔提高到 %.2f 秒/页",
            reason, url, max(0.0, cooldown), self.scan_interval,
        )

    @staticmethod
    def _looks_like_challenge(text: str) -> bool:
        head = (text or "")[:5000].lower()
        return any(marker in head for marker in (
            "cf-chl", "just a moment", "checking your browser",
            "enable javascript and cookies to continue",
        ))

    def get_text(self, url: str, timeout: int = 30, min_delay: float = 0.0) -> str:
        delay = self.settings.get_float("request_delay", 0.15) if self.settings else 0.0
        try:
            delay = max(delay, float(min_delay or 0.0))
        except (TypeError, ValueError):
            pass
        host = host_of(_abs(url))
        rate_wait(host, delay)
        try:
            response = self._thread_session().get(
                _abs(url), timeout=(10, int(timeout)), allow_redirects=True,
            )
        except requests.RequestException as exc:
            raise WnacgError(f"请求失败：{exc}") from exc
        if response.status_code in (403, 429):
            # 所有扫描线程共享同一 host 的冷却窗，避免一个线程被拦后其余线程
            # 继续并发撞墙。冷却期间 rate_wait 会把队列整体推到冷却结束。
            self._slow_down_after_block(host, url, f"HTTP {response.status_code}")
        if response.status_code >= 400:
            raise WnacgError(f"HTTP {response.status_code}: {url}")
        raw = response.content
        # 站点是 UTF-8；旧页面/代理偶尔会返回 Big5，按顺序兜底。
        text = ""
        for encoding in ("utf-8-sig", "big5", "gb18030"):
            try:
                text = raw.decode(encoding)
                break
            except UnicodeDecodeError:
                continue
        if not text:
            text = raw.decode("utf-8", errors="replace")
        # Cloudflare 有时以 200 返回挑战页而不是 403；如果直接交给解析器，
        # 会得到 0 张卡片并被误判成「分类只有 1 页/全量完成」。
        headers = getattr(response, "headers", {}) or {}
        if str(headers.get("cf-mitigated", "")).lower() == "challenge" \
                or self._looks_like_challenge(text):
            self._slow_down_after_block(host, url, "Cloudflare challenge")
            raise WnacgError(f"Cloudflare 挑战页：{url}")
        return text

    def get_bytes(self, url: str, timeout: int = 30, bust_cache: bool = False) -> tuple[bytes, str]:
        request_url = _https_image(url)
        # 个别 CDN 节点会对空响应做短时负缓存；只在没有鉴权 query 的地址上
        # 追加缓存穿透参数，避免改坏带 verify/token 的签名地址。
        if bust_cache and "?" not in request_url:
            request_url += f"?_={int(time.time() * 1000)}"
        try:
            with self._thread_session().get(
                request_url, timeout=(8, int(timeout)), stream=True,
                headers={
                    "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
                    "Referer": BASE + "/",
                    "Cache-Control": "no-cache",
                },
            ) as response:
                if response.status_code >= 400:
                    raise WnacgError(f"图片 HTTP {response.status_code}: {url}")
                chunks = []
                total = 0
                for chunk in response.iter_content(64 * 1024):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > 40 * 1024 * 1024:
                        raise WnacgError("图片超过 40MB，已中止")
                    chunks.append(chunk)
                return b"".join(chunks), response.headers.get("Content-Type", "")
        except requests.RequestException as exc:
            raise WnacgError(f"图片请求失败：{exc}") from exc

    def download_image(self, url: str, target: Path) -> tuple[int, str]:
        last_error: Exception | None = None
        for attempt in range(4):
            try:
                content, content_type = self.get_bytes(url, bust_cache=attempt > 0)
                if not content:
                    raise WnacgError("图片为空")
                head = content[:128].lstrip().lower()
                if head.startswith(b"<") or b"<html" in head or b"<!doctype" in head:
                    raise WnacgError(
                        f"图片返回 HTML/挑战页（{content_type or 'unknown'}）"
                    )
                # 只读文件头，避免整图解码；原图字节直接落盘。
                with Image.open(io.BytesIO(content)) as image:
                    width, height = image.size
                if width <= 0 or height <= 0:
                    raise WnacgError("图片尺寸为 0")
                target.parent.mkdir(parents=True, exist_ok=True)
                temp = target.with_suffix(target.suffix + ".part")
                temp.write_bytes(content)
                temp.replace(target)
                return len(content), content_type
            except WnacgError as exc:
                last_error = exc
            except Exception as exc:
                last_error = WnacgError(f"图片解码失败：{type(exc).__name__}: {exc}")
            if attempt < 3:
                time.sleep(0.8 * (attempt + 1))
        raise WnacgError(str(last_error or "图片下载失败"))

    # ---------------------------------------------------------------- 导航
    def fetch_categories(self) -> list[dict]:
        """解析顶部导航三个 li 下的第一个「漢化」入口。

        用户只指定同人誌/單行本/雜誌&短篇三个汉化块；其它语言或 CG/3D/Cosplay
        入口不进入采集范围。
        """
        html = self.get_text(BASE + "/")
        soup = BeautifulSoup(html, "lxml")
        header = soup.select_one("body > div.header") or soup.select_one("div.header")
        ul = header.select_one("div > ul") if header else None
        if not ul:
            return list(DEFAULT_CATEGORIES)
        items: list[dict] = []
        # 用户 XPath 对应 ul/li[3]、li[4]、li[5]，即 1-based 的 3..5。
        for index, li in enumerate(ul.find_all("li", recursive=False), start=1):
            if index not in (3, 4, 5):
                continue
            title = _clean_text(li.get_text(" ", strip=True).split("漢化")[0])
            menu = li.select_one("div.drop_dwon") or li
            links = menu.select("a[href]")
            chosen = None
            for link in links:
                label = _clean_text(link.get_text(" ", strip=True))
                href = _abs(link.get("href") or "")
                if "漢化" in label or "汉化" in label:
                    chosen = (label, href)
                    break
            if not chosen and links:
                label = _clean_text(links[0].get_text(" ", strip=True))
                chosen = (label, _abs(links[0].get("href") or ""))
            if not chosen:
                continue
            label, url = chosen
            match = re.search(r"cate-(\d+)", url)
            if not match:
                continue
            cate_id = int(match.group(1))
            items.append({
                "key": f"wnacg_cate_{cate_id}",
                "cate_id": cate_id,
                "label": f"{title or label}・{label}" if title and title != label else label,
                "url": url,
                "sort": len(items) + 1,
            })
        return items or list(DEFAULT_CATEGORIES)

    # ---------------------------------------------------------------- 列表
    @staticmethod
    def page_url(category_url: str, page: int = 1) -> str:
        base = _abs(category_url)
        match = re.search(r"cate-(\d+)", base)
        if not match:
            return base
        cate_id = match.group(1)
        page = max(1, int(page or 1))
        if page == 1:
            return f"{BASE}/albums-index-cate-{cate_id}.html"
        return f"{BASE}/albums-index-page-{page}-cate-{cate_id}.html"

    def fetch_listing(self, category_url: str, page: int = 1) -> tuple[list[dict], int]:
        """一次请求返回当前页卡片和分类总页数；不额外请求详情页。"""
        try:
            delay = max(0.0, float(getattr(self, "scan_interval", 0.0) or 0.0))
        except (TypeError, ValueError):
            delay = 0.0
        html = self.get_text(self.page_url(category_url, page), timeout=20, min_delay=delay)
        soup = BeautifulSoup(html, "lxml")
        blocks = soup.select(".grid ul li.gallary_item") or soup.select("li.gallary_item")
        cards: list[dict] = []
        for block in blocks:
            card = self._parse_card(block)
            if card:
                cards.append(card)
        total_pages = self._parse_total_pages(soup)
        return cards, max(1, total_pages)

    @staticmethod
    def _parse_total_pages(soup) -> int:
        nums = []
        for a in soup.select(".paginator a[href], .bot_toolbar a[href]"):
            href = a.get("href") or ""
            match = re.search(r"album(?:s)?-index-page-(\d+)-cate-", href)
            if match:
                nums.append(int(match.group(1)))
                continue
            text = _clean_text(a.get_text(" ", strip=True))
            if text.isdigit():
                nums.append(int(text))
        # 尾页链接有时只出现在 next 的 href 里。
        for a in soup.select(".paginator .next a[href]"):
            match = re.search(r"page-(\d+)-cate-", a.get("href") or "")
            if match:
                nums.append(int(match.group(1)))
        return max(nums) if nums else 1

    def _parse_card(self, block) -> dict | None:
        link = block.select_one(".title a[href]") or block.select_one(".pic_box a[href]")
        if not link:
            return None
        href = _abs(link.get("href") or "")
        match = re.search(r"aid-(\d+)", href)
        if not match:
            return None
        title = _clean_text(link.get("title") or link.get_text(" ", strip=True))
        img = block.select_one(".pic_box img") or block.select_one("img")
        if not title and img:
            title = _clean_text(img.get("alt") or "")
        if not title:
            title = f"wnacg-{match.group(1)}"
        cover = ""
        if img:
            for attr in ("data-src", "data-original", "data-lazy-src", "src"):
                value = _https_image(img.get(attr) or "")
                if value and not value.startswith("data:"):
                    cover = value
                    break
        info = _clean_text(block.select_one(".info_col").get_text(" ", strip=True)) if block.select_one(".info_col") else ""
        page_count = _int_match(r"(\d+)\s*[張张]\s*[圖图片片]", info)
        chapter_count = _int_match(r"(\d+)\s*[話话]", info)
        badge = ""
        badge_el = block.select_one(".sr_ctag")
        if badge_el:
            badge = _clean_text(badge_el.get_text(" ", strip=True))
        return {
            "source": SOURCE,
            "site_id": f"wnacg_{match.group(1)}",
            "aid": int(match.group(1)),
            "title": title,
            "url": href,
            "cover_url": cover,
            "published_at": _date(info),
            "page_count": page_count,
            "chapter_count": chapter_count or (1 if page_count else 0),
            "badge": badge,
        }

    # ---------------------------------------------------------------- 详情
    def fetch_detail(self, url_or_id: str, min_delay: float = 0.0) -> dict:
        url = _abs(url_or_id)
        if not re.search(r"photos-index-aid-(\d+)", url):
            match = re.search(r"(\d+)", str(url_or_id))
            if not match:
                raise WnacgError(f"无法识别漫画地址：{url_or_id}")
            url = f"{BASE}/photos-index-aid-{match.group(1)}.html"
        html = self.get_text(url, min_delay=min_delay)
        soup = BeautifulSoup(html, "lxml")
        box = soup.select_one("body > div.bodywrap > div.asTB") or soup.select_one("div.asTB")
        if not box:
            raise WnacgError(f"详情页没有找到漫画信息：{url}")
        match = re.search(r"aid-(\d+)", url)
        aid = int(match.group(1)) if match else 0
        img = box.select_one(".uwthumb img") or box.select_one("img")
        title = _clean_text(img.get("alt") if img else "")
        if not title:
            title = _clean_text((soup.title.get_text(" ", strip=True) if soup.title else "").split(" - ")[0])
        cover = ""
        if img:
            cover = _https_image(img.get("src") or img.get("data-src") or "")
        conn = box.select_one(".uwconn") or box
        labels = [_clean_text(item.get_text(" ", strip=True)) for item in conn.select("label")]
        text_all = _clean_text(conn.get_text(" ", strip=True))
        category_text = ""
        page_count = _int_match(r"頁數[：:]\s*(\d+)", text_all)
        chapter_count = _int_match(r"章節[：:]\s*(\d+)", text_all)
        for label in labels:
            if label.startswith("分類："):
                category_text = label.split("：", 1)[1].strip()
                break
        tags = []
        for a in conn.select("a.tagshow"):
            value = _clean_text(a.get_text(" ", strip=True))
            if value and value not in tags:
                tags.append(value)
        # 简介：详情页常见「簡介：」后面的文字；没有就留空，NFO/列表用标题兜底。
        description = ""
        desc_node = conn.select_one("p")
        if desc_node:
            raw = _clean_text(desc_node.get_text(" ", strip=True))
            if raw.startswith("簡介："):
                description = raw.split("：", 1)[1].strip()
            elif raw.startswith("简介："):
                description = raw.split("：", 1)[1].strip()
        if not description:
            for p in conn.select("p"):
                raw = _clean_text(p.get_text(" ", strip=True))
                if "簡介：" in raw:
                    description = raw.split("簡介：", 1)[1].strip()
                    break
        author = ""
        author_box = box.select_one(".uwuinfo")
        if author_box:
            author_p = author_box.select_one("p")
            if author_p:
                author = _clean_text(author_p.get_text(" ", strip=True))
        chapters: list[dict] = []
        seen_keys = set()
        for a in soup.select("a[href]"):
            href = _abs(a.get("href") or "")
            if "photos-slide-aid-" not in href:
                continue
            label = _clean_text(a.get_text(" ", strip=True))
            chapter_match = re.search(r"photos-slide-aid-(\d+)(?:-sid-(\d+))?", href)
            if not chapter_match:
                continue
            chapter_aid = int(chapter_match.group(1))
            sid = int(chapter_match.group(2) or 0)
            # 只收「第N話」的章节链接；详情页的「開始閱讀」单独兜底。
            if not re.match(r"第\s*\d+\s*[話话]", label):
                continue
            # 同一 aid 可能在不同 sid 下重复出现（合集里很常见）；按
            # (aid, sid) 去重，只按 aid 会吞掉后续章节。
            chapter_key = (chapter_aid, sid)
            if chapter_key in seen_keys:
                continue
            seen_keys.add(chapter_key)
            chapters.append({
                "idx": len(chapters) + 1,
                "aid": chapter_aid,
                "sid": sid or aid,
                "title": label,
                "url": href,
                "page_count": 0,
            })
        if not chapters:
            reader = soup.select_one("#reader-btn[href]")
            reader_href = _abs(reader.get("href") or "") if reader else ""
            chapter_match = re.search(r"photos-slide-aid-(\d+)(?:-sid-(\d+))?", reader_href)
            if chapter_match:
                chapter_aid = int(chapter_match.group(1))
                sid = int(chapter_match.group(2) or 0)
                chapters.append({
                    "idx": 1,
                    "aid": chapter_aid,
                    "sid": sid or aid,
                    "title": "第1話" if chapter_count else title,
                    "url": reader_href,
                    "page_count": page_count,
                })
        if not chapters:
            raise WnacgError(f"详情页没有阅读器入口：{url}")
        # 单行本详情页的「頁數」是真实页数；合集详情页只给话数，页数等阅读器解析后补。
        if len(chapters) == 1 and page_count:
            chapters[0]["page_count"] = page_count
        info_col = soup.select_one(".info_col")
        published_at = _date(_clean_text(info_col.get_text(" ", strip=True)) if info_col else "")
        return {
            "source": SOURCE,
            "site_id": f"wnacg_{aid}",
            "aid": aid,
            "title": title or f"wnacg-{aid}",
            "url": url,
            "cover_url": cover,
            "category_text": category_text,
            "author": author,
            "description": description,
            "tags": tags,
            "published_at": published_at,
            "chapter_count": len(chapters),
            "page_count": page_count,
            "chapters": chapters,
        }

    # ---------------------------------------------------------------- 阅读器
    @staticmethod
    def parse_reader_data(text: str) -> dict:
        """解析 photos-item 页面里的 mReader.initData。

        站点返回的是 JS 对象字面量，数组末尾有尾逗号；先定位第一个 ``{``，
        用 JSONDecoder 的 raw_decode 会失败，所以先做一次「逗号后直接跟
        ]/}」的清洗，再交给标准 json。清洗只针对 JSON 结构字符，不 eval。
        """
        marker = "mReader.initData("
        start = text.find(marker)
        if start < 0:
            raise WnacgError("阅读器页面没有 mReader.initData")
        start = text.find("{", start + len(marker))
        if start < 0:
            raise WnacgError("阅读器页面没有 initData 对象")
        # 找到与之匹配的右括号；字符串里的括号不计入。
        depth = 0
        in_string = False
        escape = False
        end = -1
        for index in range(start, len(text)):
            ch = text[index]
            if in_string:
                if escape:
                    escape = False
                elif ch == "\\":
                    escape = True
                elif ch == '"':
                    in_string = False
                continue
            if ch == '"':
                in_string = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end = index + 1
                    break
        if end < 0:
            raise WnacgError("阅读器 initData 对象不完整")
        raw = text[start:end]
        raw = re.sub(r",\s*([}\]])", r"\1", raw)
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise WnacgError(f"阅读器数据不是合法 JSON：{exc}") from exc
        if not isinstance(data, dict):
            raise WnacgError("阅读器 initData 不是对象")
        urls = []
        for item in data.get("page_url") or []:
            value = _https_image(str(item or ""))
            if value and value not in urls:
                urls.append(value)
        if not urls:
            raise WnacgError("阅读器没有返回任何图片地址")
        return {**data, "page_url": urls}

    def fetch_chapter_pages(self, chapter: dict, min_delay: float = 0.0) -> dict:
        aid = int(chapter.get("aid") or 0)
        if not aid:
            raise WnacgError("章节缺少 aid")
        url = _abs(chapter.get("item_url") or "") or f"{BASE}/photos-item-aid-{aid}.html"
        html = self.get_text(url, min_delay=min_delay)
        data = self.parse_reader_data(html)
        pages = data["page_url"]
        return {
            "aid": aid,
            "sid": int(chapter.get("sid") or 0),
            "title": chapter.get("title") or "",
            "page_count": len(pages),
            "pages": pages,
            "updatetime": data.get("updatetime") or 0,
        }

    def fetch_album_pages(self, detail: dict, max_workers: int = 1,
                          min_delay: float = 0.0) -> dict:
        """按章节顺序取全部图片；章节之间可以并发，但顺序必须稳定。"""
        chapters = detail.get("chapters") or []
        if not chapters:
            raise WnacgError("漫画没有可下载章节")
        results: list[dict] = []
        errors: list[str] = []
        if max_workers > 1 and len(chapters) > 1:
            from concurrent.futures import ThreadPoolExecutor

            def one(chapter: dict) -> dict:
                return self.fetch_chapter_pages(chapter, min_delay=min_delay)

            with ThreadPoolExecutor(max_workers=min(4, max_workers, len(chapters)),
                                    thread_name_prefix="wnacg-chapter") as pool:
                futures = [pool.submit(one, chapter) for chapter in chapters]
                for chapter, future in zip(chapters, futures):
                    try:
                        item = future.result()
                    except Exception as exc:
                        item = {"aid": chapter.get("aid"), "sid": chapter.get("sid"),
                                "title": chapter.get("title") or "", "page_count": 0,
                                "pages": []}
                        errors.append(f"{chapter.get('title') or chapter.get('aid')}: {exc}")
                    results.append(item)
        else:
            for chapter in chapters:
                try:
                    results.append(self.fetch_chapter_pages(chapter, min_delay=min_delay))
                except Exception as exc:
                    errors.append(f"{chapter.get('title') or chapter.get('aid')}: {exc}")
                    results.append({"aid": chapter.get("aid"), "sid": chapter.get("sid"),
                                    "title": chapter.get("title") or "", "page_count": 0,
                                    "pages": []})
        if errors:
            raise WnacgError("章节图片清单抓取失败：" + "；".join(errors[:3]))
        pages = []
        total = 0
        for item in results:
            item_pages = item.get("pages") or []
            item["start_index"] = total + 1
            total += len(item_pages)
            pages.extend(item_pages)
        if not pages:
            raise WnacgError("漫画所有章节都没有解析到图片")
        return {
            "chapters": results,
            "pages": pages,
            "total_pages": len(pages),
        }

    # ---------------------------------------------------------------- 封面
    def save_cover(self, site_id: str, cover_url: str, target: Path) -> str:
        if not cover_url:
            return ""
        content, _ = self.get_bytes(cover_url)
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = target.with_suffix(target.suffix + ".part")
        try:
            with Image.open(io.BytesIO(content)) as image:
                image.load()
                if image.mode not in ("RGB", "L"):
                    image = image.convert("RGB")
                image.save(temp, "JPEG", quality=88, optimize=False)
            temp.replace(target)
        except Exception as exc:
            temp.unlink(missing_ok=True)
            raise WnacgError(f"封面保存失败：{exc}") from exc
        return str(target)


def category_id(url: str) -> int:
    match = re.search(r"cate-(\d+)", str(url or ""))
    return int(match.group(1)) if match else 0


def image_ext(url: str) -> str:
    path = urlparse(str(url or "")).path
    ext = Path(path).suffix.lower()
    if ext in _IMAGE_EXTS:
        return ext
    return ".jpg"
