"""xHamster 博主订阅适配器。

站点结构（2026-12 实测）：

- 创作者主页：``https://xhamster.com/creators/<name>``
  - 名称：``[class*="userTitle"]``（兜底 h1「<Name> Porn Videos」）
  - 头像：``[class*="landing-info__logo-image"]`` 的 style background-image
- 视频列表：``https://xhamster.com/creators/<name>/newest``
  - 主列表：``section[data-role="thumb-list-block"][data-block="newest"]``
    里的 ``div.video-thumb[data-video-id]``（同页其它 block 是推荐位，必须排除）
  - 分页是**路径式**：``.../newest/2``；页数在 ``window.initials`` 的
    ``paginationComponent.lastPageNumber``（无分页时为 null → 1）
- 视频详情：``https://xhamster.com/videos/<slug>-<idHash>``（短链 ``/videos/<idHash>`` 会 302）
  - 标题：h1（用户给的 XPath：hgroup/h1）
  - 标签：``videoTagsComponent.tags``（也兼容 nav 内 /categories/、/tags/ 链接）
  - 视频区：``#player-container``
  - 播放：页面 ``<link rel="preload" href="..._TPL_.h264.mp4.m3u8" as="fetch">``
    是 HLS master（144/240/480/720/1080），各变体为相对地址。
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from html import unescape
from pathlib import Path
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from ..scraper import ScrapeError
from .ph import PhScraper, _clean_url, duration_to_seconds

SITE_PREFIX = "xh_"
SOURCE_KEY = "xh"
GROUP_KEY = "film"

# 博主订阅支持：/creators/<slug>、/channels/<slug>、/pornstars/<slug>、
# 普通用户 /users/<name>/videos（也接受 /users/<name> 自动补 /videos）
CREATOR_PATH_RE = re.compile(r"^/(creators|channels|pornstars)/([A-Za-z0-9_.\-]+)(?:/.*)?$", re.I)
USER_PATH_RE = re.compile(r"^/users/([A-Za-z0-9_.\-]+)(?:/videos(?:/\d+)?)?/?$", re.I)
VIDEO_PATH_RE = re.compile(r"^/videos/([A-Za-z0-9_.\-]+)/?$", re.I)
NEWEST_SECTION = 'section[data-role="thumb-list-block"][data-block="newest"]'
MAX_PAGE_NUMBER_RE = re.compile(r'"lastPageNumber"\s*:\s*(\d+)')
MAX_VIDEO_PAGES_RE = re.compile(r'"maxVideoPages"\s*:\s*(\d+)')
HLS_MASTER_RE = re.compile(r'<link[^>]+href="([^"]+\.m3u8[^"]*)"[^>]*as="fetch"', re.I)
HLS_MASTER_FALLBACK_RE = re.compile(r'https?[^"\'\s<>]+\.m3u8[^"\'\s<>]*', re.I)


class XhamsterScraper(PhScraper):
    """xHamster 创作者订阅：列表 → 详情 → HLS 分段下载。"""

    cdn_hosts = ("xhcdn.com",)

    @property
    def site_base(self) -> str:
        base = self.settings.get("xh_base", "", group=GROUP_KEY).strip()
        return (base or "https://xhamster.com").rstrip("/")

    def _page_headers(self) -> dict[str, str]:
        return {
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }

    # ------------------------------------------------------------------ ids/url
    @staticmethod
    def _sid(viewkey: str) -> str:
        return viewkey if str(viewkey).startswith(SITE_PREFIX) else SITE_PREFIX + str(viewkey)

    @staticmethod
    def raw_id(site_id: str) -> str:
        text = str(site_id or "")
        return text[len(SITE_PREFIX):] if text.startswith(SITE_PREFIX) else text

    def video_url(self, site_id: str) -> str:
        row = self.db.get_drama_by_site_id(str(site_id))
        stored = str(row["url"]) if row else ""
        if stored.startswith(("http://", "https://")):
            return stored
        return f"{self.site_base}/videos/{self.raw_id(site_id)}"

    def parse_video_url(self, url: str) -> dict:
        """单个 xHamster 视频链接 → ``{site_id, url, html}``。

        列表卡片用的是数字视频 ID（``xh_32113140``），而页面 URL 是
        ``/videos/<slug>-<idHash>``；这里抓一次页面从 ``videoModel.id``
        取数字 ID，保证单部添加与订阅采集落到同一条记录、不会重复。
        """
        text = str(url or "").strip()
        if not text:
            raise ScrapeError("影片地址不能为空")
        if not text.startswith(("http://", "https://")):
            text = urljoin(self.site_base + "/", text.lstrip("/"))
        parsed = urlparse(text)
        if not parsed.netloc:
            raise ScrapeError(f"无法解析影片地址: {url}")
        self.assert_user_url(text)
        path = (parsed.path or "").rstrip("/")
        if not re.match(r"^/videos/[^/]+$", path):
            raise ScrapeError(
                "无法识别 xHamster 影片地址：应为 https://xhamster.com/videos/<slug>-<id>"
            )
        video_url = f"{parsed.scheme}://{parsed.netloc}{path}"
        html = self._get_text(video_url)
        if self._blocked(html):
            raise ScrapeError("视频页可能被 Cloudflare 拦截，请稍后再试")
        data = self._read_initials(html)
        vm = data.get("videoModel") if isinstance(data.get("videoModel"), dict) else {}
        raw_id = str(vm.get("id") or "").strip()
        if not raw_id:
            xs = data.get("xplayerSettings") if isinstance(data.get("xplayerSettings"), dict) else {}
            raw_id = str(xs.get("videoId") or "").strip()
        if not raw_id.isdigit():
            raise ScrapeError("无法从 xHamster 页面解析视频 ID")
        return {"site_id": self._sid(raw_id), "url": video_url, "html": html}

    def creator_from_url(self, url: str) -> dict:
        text = str(url or "").strip()
        if not text:
            raise ScrapeError("博主主页地址不能为空")
        if not text.startswith(("http://", "https://")):
            text = urljoin(self._require_base() + "/", text.lstrip("/"))
        parsed = urlparse(text)
        if not parsed.netloc:
            raise ScrapeError(f"无法解析博主地址: {url}")
        self.assert_user_url(text)
        path = parsed.path or ""
        match = CREATOR_PATH_RE.match(path)
        if match:
            return XhamsterScraper._creator_identity(
                parsed.scheme, parsed.netloc, match.group(1), match.group(2)
            )
        user_match = USER_PATH_RE.match(path)
        if user_match:
            return XhamsterScraper._creator_identity(
                parsed.scheme, parsed.netloc, "users", user_match.group(1)
            )
        raise ScrapeError(
            "无法识别 xHamster 博主地址：应为 https://xhamster.com/creators/<名字>、"
            "/channels/<名字>、/pornstars/<名字> 或 /users/<名字>/videos"
        )

    @staticmethod
    def _creator_identity(scheme: str, netloc: str, kind: str, slug: str) -> dict:
        """主页路径 → {key, page_url}。不同种类的列表入口不同。"""
        kind = str(kind or "creators").lower()
        slug = str(slug or "").lower()
        key = f"{kind}/{slug}"
        if kind == "creators":
            page_url = f"{scheme}://{netloc}/creators/{slug}/newest"
        elif kind == "users":
            page_url = f"{scheme}://{netloc}/users/{slug}/videos"
        else:
            # channels / pornstars 的主页面本身就是视频列表（data-block=best）
            # 分页是 /channels/<slug>/<n>、/pornstars/<slug>/<n>
            page_url = f"{scheme}://{netloc}/{kind}/{slug}"
        return {"key": key, "page_url": page_url,
                "origin": f"{scheme}://{netloc}",
                "video_source": "tagged"}

    @staticmethod
    def canonical_creator_url(page_url: str) -> str:
        raw = str(page_url or "").strip()
        if not raw:
            return ""
        parsed = urlparse(raw)
        match = CREATOR_PATH_RE.match(parsed.path or "")
        if match:
            return XhamsterScraper._creator_identity(
                parsed.scheme, parsed.netloc, match.group(1), match.group(2)
            )["page_url"]
        user_match = USER_PATH_RE.match(parsed.path or "")
        if user_match:
            return XhamsterScraper._creator_identity(
                parsed.scheme, parsed.netloc, "users", user_match.group(1)
            )["page_url"]
        return raw

    # ------------------------------------------------------------- creator info
    def parse_creator_info(self, html: str) -> dict:
        soup = BeautifulSoup(html, "lxml")
        name = ""
        # 普通用户主页（/users/<name>/videos）：没有 userTitle，名称在 .user-name
        node = soup.select_one(".user-name a.value") or soup.select_one(".user-name")
        if node is not None:
            name = node.get_text(" ", strip=True)
        node = soup.select_one('[class*="userTitle"]')
        if not name and node is not None:
            name = node.get_text(" ", strip=True)
        if not name:
            h1 = soup.select_one("h1")
            if h1 is not None:
                text = h1.get_text(" ", strip=True)
                # creators/pornstars：「Kairix Porn Videos」；频道：「Nu Cosplay Porn Videos: nucosplay.com」
                name = re.sub(r"\s+Porn Videos\b.*$", "", text, flags=re.I).strip()
                if not name:
                    name = re.sub(r"\s*(?:Videos)\s*$", "", text, flags=re.I).strip()
        if not name and soup.title is not None:
            title = soup.title.get_text(" ", strip=True)
            name = re.split(r"\s*(?:Porn Videos|:|\|)", title, 1)[0].strip()

        avatar = ""
        node = soup.select_one('[class*="landing-info__logo-image"]')
        if node is not None:
            avatar = self._image_url_of(node)
        if not avatar:
            for node in soup.select('[style*="avatar"], [class*="avatar"]'):
                avatar = self._image_url_of(node)
                if avatar:
                    break
        return {"name": name.strip(), "avatar_url": avatar}

    # ------------------------------------------------------------------ tabs
    def list_tabs(self, module: str) -> list[tuple[str, str]]:
        subs = self.db.list_creator_subs(source=SOURCE_KEY, enabled_only=True)
        tabs: list[tuple[str, str]] = []
        for sub in subs:
            label = sub.get("name") or sub.get("creator_key") or "博主"
            tabs.append((f"sub:{int(sub['id'])}", str(label)))
        return tabs

    def list_url(self, tab: str, page: int = 1) -> str:
        sub = self.creator_for_tab(tab)
        if not sub:
            raise ScrapeError(f"演员订阅不存在或已删除: {tab}")
        base_url = self.canonical_creator_url(str(sub.get("page_url") or ""))
        if not base_url:
            raise ScrapeError(f"演员订阅缺少主页地址: {tab}")
        if int(page) <= 1:
            return base_url
        return f"{base_url.rstrip('/')}/{int(page)}"

    @staticmethod
    def parse_pages(html: str) -> int:
        match = MAX_PAGE_NUMBER_RE.search(html or "")
        if match:
            return max(1, int(match.group(1)))
        match = MAX_VIDEO_PAGES_RE.search(html or "")
        if match:
            return max(1, int(match.group(1)))
        pages = [int(m.group(1)) for m in re.finditer(r"/newest/(\d+)", html or "")]
        return max(pages) if pages else 1

    # --------------------------------------------------------------- listing
    def _listing_from_user_initials(self, html: str, module: str,
                                    page_url: str = "") -> list[dict]:
        """用户页（/users/<name>/videos）的完整列表在 window.initials。

        该页 DOM 只渲染前 10 张完整卡片，其余 20 个 .video-thumb 只有
        data-video-id 空壳（懒加载）；videoListComponent.videoThumbProps
        有整页 30 条 title / pageURL / imageURL / duration / views，优先用它。
        """
        data = self._read_initials(html)
        comp = data.get("videoListComponent")
        props = comp.get("videoThumbProps") if isinstance(comp, dict) else None
        if not isinstance(props, list):
            return []
        base = page_url or self.site_base
        out: list[dict] = []
        seen: set[str] = set()
        for item in props:
            if not isinstance(item, dict):
                continue
            vid = str(item.get("id") or "").strip()
            url = str(item.get("pageURL") or "").strip()
            if not vid or not url or vid in seen:
                continue
            seen.add(vid)
            try:
                duration = int(item.get("duration") or 0)
            except (TypeError, ValueError):
                duration = 0
            if duration >= 3600:
                duration_text = f"{duration // 3600}:{duration % 3600 // 60:02d}:{duration % 60:02d}"
            elif duration > 0:
                duration_text = f"{duration // 60:02d}:{duration % 60:02d}"
            else:
                duration_text = ""
            title = str(item.get("title") or "").strip() or f"xhamster {vid}"
            cover = _clean_url(
                str(item.get("imageURL") or item.get("thumbURL") or ""), base
            )
            out.append({
                "site_id": self._sid(vid),
                "module": module,
                "title": title,
                "url": _clean_url(url, base),
                "cover_url": cover,
                "score": None,
                "total_ep": 1,
                "tags": [],
                "views": str(item.get("views") or ""),
                "badges": [],
                "duration_text": duration_text,
                "duration": duration,
                "source": SOURCE_KEY,
            })
        return out

    def parse_listing(self, html: str, module: str, page_url: str = "") -> list[dict]:
        if "/users/" in (page_url or ""):
            from_initials = self._listing_from_user_initials(html, module, page_url)
            if from_initials:
                return from_initials
        soup = BeautifulSoup(html, "lxml")
        scope = soup.select_one(NEWEST_SECTION)
        if scope is None:
            # /channels/<slug>、/pornstars/<slug> 的主列表 block 名是 best
            scope = soup.select_one('section[data-role="thumb-list-block"][data-block="best"]')
        if scope is None:
            scope = soup.select_one('section[data-role="thumb-list-block"]') or soup
        cards: list[dict] = []
        seen: set[str] = set()
        for card in scope.select(".video-thumb[data-video-id]"):
            vid = str(card.get("data-video-id") or "").strip()
            if not vid or vid in seen:
                continue
            link = card.select_one("a.video-thumb__image-container[href]")
            if link is None:
                link = card.select_one('a[href*="/videos/"]')
            if link is None:
                continue
            href = str(link.get("href") or "")
            if not href:
                continue
            title_node = card.select_one("a.video-thumb-info__name") or card.select_one(
                '[class*="video-thumb-info__name"]'
            )
            title = ""
            if title_node is not None:
                title = str(title_node.get("title") or title_node.get_text(" ", strip=True)).strip()
            if not title:
                img = card.find("img")
                title = str((img.get("alt") if img is not None else "") or "").strip()
            if not title:
                title = f"xhamster {vid}"
            img = card.find("img")
            cover = self._image_url_of(img) if img is not None else ""
            cover = _clean_url(cover, page_url or self.site_base)
            duration_text = ""
            dur_node = card.select_one('[data-role="video-duration"]')
            if dur_node is not None:
                duration_text = dur_node.get_text(" ", strip=True)
            views = ""
            view_node = card.select_one(".video-thumb-views")
            if view_node is not None:
                views = view_node.get_text(" ", strip=True)
            seen.add(vid)
            cards.append({
                "site_id": self._sid(vid),
                "module": module,
                "title": title,
                "url": _clean_url(href, page_url or self.site_base),
                "cover_url": cover,
                "score": None,
                "total_ep": 1,
                "tags": [],
                "views": views,
                "badges": [],
                "duration_text": duration_text,
                "duration": duration_to_seconds(duration_text),
                "source": SOURCE_KEY,
            })
        return cards

    # ------------------------------------------------------------------ detail
    @staticmethod
    def _read_initials(html: str) -> dict:
        """读页面里的 ``window.initials={...}`` JSON（拿 duration/views/tags 等）。"""
        match = re.search(r"window\.initials\s*=\s*", html or "")
        if not match:
            return {}
        blob = PhScraper._balanced_json(html, match.end())
        if not blob:
            return {}
        try:
            data = json.loads(blob)
        except (ValueError, TypeError):
            return {}
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _detail_title(soup: BeautifulSoup) -> str:
        node = soup.select_one("h1")
        if node is not None:
            text = node.get_text(" ", strip=True)
            if text:
                return text
        og = soup.select_one("meta[property='og:title']")
        if og is not None and og.get("content"):
            return str(og["content"]).split("|")[0].strip()
        return soup.title.get_text(" ", strip=True) if soup.title is not None else ""

    @staticmethod
    def _detail_tags_from_initials(data: dict) -> list[str]:
        tags: list[str] = []
        comp = data.get("videoTagsComponent") or {}
        for item in comp.get("tags") or []:
            if not isinstance(item, dict):
                continue
            if (item.get("isCreator") or item.get("isPornstar") or item.get("isCeleb")
                    or item.get("isUser")):
                continue
            name = str(item.get("name") or "").strip()
            if name and name not in tags:
                tags.append(name)
        return tags

    @staticmethod
    def _detail_tags_from_dom(soup: BeautifulSoup) -> list[str]:
        tags: list[str] = []
        for a in soup.select("nav a[href*='/categories/'], nav a[href*='/tags/'], "
                             "a[href*='/categories/'], a[href*='/tags/']"):
            text = a.get_text(" ", strip=True)
            if text and 1 < len(text) <= 40 and text not in tags:
                tags.append(text)
        return tags[:30]

    def parse_detail(self, html: str, site_id: str) -> dict:
        soup = BeautifulSoup(html, "lxml")
        data = self._read_initials(html)
        vm = data.get("videoModel") if isinstance(data.get("videoModel"), dict) else {}
        xs = data.get("xplayerSettings") if isinstance(data.get("xplayerSettings"), dict) else {}

        title = self._detail_title(soup) or str(vm.get("title") or "")
        cover = _clean_url(str(vm.get("thumbURL") or ""), self.site_base)
        if not cover:
            og = soup.select_one("meta[property='og:image']")
            cover = _clean_url(str(og.get("content") or "") if og else "", self.site_base)

        try:
            duration = int(vm.get("duration") or xs.get("duration") or 0)
        except (TypeError, ValueError):
            duration = 0
        duration_text = f"{duration // 60}:{duration % 60:02d}" if duration > 0 else ""

        views = str(vm.get("views") or data.get("videoTitle", {}).get("views") or "")
        rating = vm.get("rating")
        if isinstance(rating, dict):
            rating = rating.get("value")
        try:
            score = round(min(10.0, float(rating) / 10.0), 1) if rating is not None else None
        except (TypeError, ValueError):
            score = None

        premiered, year = "", None
        created = vm.get("created")
        if created:
            try:
                dt = datetime.fromtimestamp(int(created))
                premiered, year = dt.strftime("%Y-%m-%d"), dt.year
            except (TypeError, ValueError, OSError):
                pass

        tags = self._detail_tags_from_initials(data)
        if not tags:
            tags = self._detail_tags_from_dom(soup)

        landing = vm.get("landing") if isinstance(vm.get("landing"), dict) else {}
        creator_link = str(landing.get("link") or "")
        cm = re.search(r"/(creators|channels|pornstars|users)/([^/?#]+)", creator_link)
        creator_key = f"{cm.group(1).lower()}/{cm.group(2).lower()}" if cm else ""
        creator_name = str(landing.get("name") or "")
        avatar_url = str(landing.get("logo") or "")

        # 列表阶段写入的 creator_key 才是权威归属（与 ph 同口径）
        row = self.db.get_drama_by_site_id(str(site_id)) if site_id else None
        row_key = str(row["creator_key"] or "").strip() if row is not None else ""
        if row_key:
            creator_key = row_key
            creator_name = ""
            avatar_url = ""
        avatar_local = ""
        if creator_key:
            sub = self.db.get_creator_sub_by_key(SOURCE_KEY, creator_key)
            if sub:
                if not creator_name:
                    creator_name = str(sub.get("name") or "")
                if not avatar_url:
                    local = str(sub.get("avatar_path") or "")
                    remote = str(sub.get("avatar_url") or "")
                    if local and Path(local).is_file():
                        avatar_local = local
                    elif remote:
                        avatar_url = remote

        actors = []
        if creator_name:
            entry = {"name": creator_name, "role": "演员"}
            if avatar_local:
                entry["thumb"] = avatar_local
            else:
                entry["thumb_url"] = avatar_url or ""
            actors.append(entry)

        return {
            "site_id": str(site_id),
            "title": title,
            "description": str(vm.get("description") or ""),
            "cover_url": cover,
            "score": score,
            "total_ep": 1,
            "author": creator_name,
            "status_text": "已完成",
            "views": views,
            "premiered": premiered,
            "duration": duration,
            "duration_text": duration_text,
            "category_text": ",".join(tags[:8]),
            "tags": tags,
            "year": year,
            "creator_key": creator_key,
            "episodes": [{
                "ep": 1,
                "site_video_id": self.raw_id(site_id),
                "title": "正片",
                "synopsis": "",
                "duration": duration,
                "cover_url": cover,
            }],
            "actors": actors,
        }

    # ----------------------------------------------------------------- playback
    @staticmethod
    def _hls_master_url(html: str) -> str:
        match = HLS_MASTER_RE.search(html or "")
        if match:
            return unescape(match.group(1))
        match = HLS_MASTER_FALLBACK_RE.search(html or "")
        return unescape(match.group(0)) if match else ""

    def _hls_variants(self, master_url: str) -> dict[str, str]:
        """解析 HLS master → {画质高度: 变体 m3u8 绝对地址}。"""
        try:
            text = self._get_text(master_url)
        except ScrapeError:
            return {}
        variants: dict[str, str] = {}
        pending = ""
        for line in (text or "").splitlines():
            line = line.strip()
            if line.startswith("#EXT-X-STREAM-INF"):
                res = re.search(r"RESOLUTION=\d+x(\d+)", line)
                pending = res.group(1) if res else ""
            elif line and not line.startswith("#") and pending:
                variants[pending] = urljoin(master_url, line)
                pending = ""
        return variants

    @staticmethod
    def _mp4_variants_from_initials(data: dict) -> dict[str, str]:
        """`downloadDropdownComponent.sources.mp4` 里的 h264 mp4 直链 {高度: url}。"""
        comp = data.get("downloadDropdownComponent") or {}
        src = comp.get("sources") if isinstance(comp, dict) else None
        out: dict[str, str] = {}
        if isinstance(src, dict):
            # sources = {"mp4": {"144p": url, ...}, "download": ...}
            nested = src.get("mp4")
            mapping = nested if isinstance(nested, dict) else src
            for key, value in mapping.items():
                q = str(key).strip().lower().rstrip("p")
                url = str(value or "").strip()
                if q.isdigit() and url.startswith(("http://", "https://")):
                    out[q] = unescape(url)
        return out

    @staticmethod
    def _mp4_variants_from_html(html: str) -> dict[str, str]:
        """兜底：直接扫页面里的 .../<数字>p.h264.mp4 直链。"""
        out: dict[str, str] = {}
        for match in re.finditer(r"https?[^\"'\s<>]+?/(\d{3,4})p\.h264\.mp4[^\"'\s<>]*", html or ""):
            out.setdefault(match.group(1), unescape(match.group(0)))
        return out

    def get_playback(self, site_id: str, ep: int) -> dict:
        url = self.video_url(site_id)
        html = self._get_text(url)
        if self._blocked(html):
            raise ScrapeError(f"视频页可能被 Cloudflare 拦截: {site_id}")
        data = self._read_initials(html)
        mp4 = self._mp4_variants_from_initials(data) or self._mp4_variants_from_html(html)
        master = self._hls_master_url(html)
        hls_variants = self._hls_variants(master) if master else {}
        # 同画质优先 h264 mp4 直链（下载器 ffmpeg 直连，最稳）；HLS 用来补更高画质：
        # downloadDropdownComponent.sources.mp4 最高只有 720p，而 HLS master 有 1080p
        # （xHamster 常是 AV1 的 _TPL_.av1.mp4.m3u8）。
        variants = dict(hls_variants)
        variants.update(mp4)
        if not variants:
            raise ScrapeError(f"没有找到可用的视频流: {site_id}")
        keys = sorted(variants, key=lambda k: int(k) if str(k).isdigit() else 0, reverse=True)
        main = variants[keys[0]]
        best_mp4 = ""
        if mp4:
            mp4_keys = sorted(mp4, key=lambda k: int(k) if str(k).isdigit() else 0, reverse=True)
            best_mp4 = mp4[mp4_keys[0]]
        self._remember_hosts(list(variants.values()) + ([master] if master else []))
        streams = {"main": main, "hevc": ""}
        if best_mp4:
            streams["mp4"] = best_mp4
        return {
            "id": str(site_id),
            "streams": streams,
            "variants": variants,
            "hls": master or main,
            "cdn": {"Referer": self.site_base.rstrip("/") + "/"},
        }

    # ------------------------------------------------------------------- cover
    # save_cover / download_stream / _load_segments / stream_url / cdn_headers
    # 全部继承 PhScraper（同一套 HLS 分片下载 / 断点续传框架）。
