"""黄果短剧站点采集器：列表、详情、播放地址、封面。"""
from __future__ import annotations

import io
import json
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import urljoin, urlparse, urlunparse

import requests
from bs4 import BeautifulSoup
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from PIL import Image
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .config import COVERS_DIR, MODULES, SITE_BASE, USER_AGENT
from .ratelimit import host_of, wait as rate_wait
from .settings import Settings

# 图床公开解码协议（AES-128-CBC）。运行时优先从站点脚本读取，失败时用此回退。
FALLBACK_IMAGE_KEY = b"f5d965df75336270"
FALLBACK_IMAGE_IV = b"97b60394abc2fbe1"

logger = logging.getLogger(__name__)


class ScrapeError(RuntimeError):
    pass


class HttpClient:
    """线程内复用 requests.Session，带重试、代理和 Cookie 支持。"""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.local = threading.local()

    def _session(self) -> requests.Session:
        if not hasattr(self.local, "session"):
            session = requests.Session()
            retry = Retry(
                total=3,
                connect=3,
                read=3,
                backoff_factor=0.7,
                status_forcelist=(429, 500, 502, 503, 504),
                allowed_methods=frozenset({"GET", "POST"}),
            )
            adapter = HTTPAdapter(max_retries=retry, pool_connections=24, pool_maxsize=24)
            session.mount("https://", adapter)
            session.mount("http://", adapter)
            session.headers.update(
                {
                    "User-Agent": USER_AGENT,
                    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6",
                    "Referer": SITE_BASE + "/",
                }
            )
            self.local.session = session
        session = self.local.session
        proxy = self.settings.get("proxy").strip()
        session.proxies = {"http": proxy, "https": proxy} if proxy else {}
        cookie = self.settings.get("cookie").strip()
        if cookie:
            session.headers["Cookie"] = cookie
        else:
            session.headers.pop("Cookie", None)
        return session

    def request(self, method: str, url: str, throttle: bool = True, **kwargs) -> requests.Response:
        delay = self.settings.get_float("request_delay", 0.15)
        if throttle:
            # P2：按 host 全局限速，不再各线程各睡各的（聚合 QPS 会翻好几倍）。
            rate_wait(host_of(url), delay)
        timeout = kwargs.pop("timeout", 30)
        try:
            response = self._session().request(method, url, timeout=timeout, **kwargs)
        except requests.RequestException as exc:
            raise ScrapeError(f"请求失败: {exc}") from exc
        if response.status_code >= 400:
            raise ScrapeError(f"HTTP {response.status_code}: {url}")
        return response

    def get_text(self, url: str, **kwargs) -> str:
        response = self.request("GET", url, **kwargs)
        if not response.encoding or response.encoding.lower() in ("iso-8859-1", "ascii"):
            response.encoding = "utf-8"
        return response.text

    def get_bytes(self, url: str, **kwargs) -> tuple[bytes, str]:
        # 图片/分片/CDN 走独立 CDN host，量大且天然慢，不参与页面级限速，
        # 否则 127 张图会被 0.15s 的全局间隔拖成纯等待。
        kwargs["throttle"] = False
        response = self.request("GET", url, **kwargs)
        return response.content, response.headers.get("Content-Type", "")


class Scraper:
    SEGMENT_WORKERS = 6
    SEGMENT_BACKOFF = 0.8

    def __init__(self, db, settings: Settings) -> None:
        self.db = db
        self.settings = settings
        self.http = HttpClient(settings)
        self.site_base = SITE_BASE
        self.check_url = SITE_BASE + "/"
        self._image_crypto: tuple[bytes, bytes] | None = None
        self._image_crypto_lock = threading.Lock()

    # ------------------------------------------------------------- listing
    def module_url(self, module: str, page: int = 1, tab: str = "latest") -> str:
        base = MODULES[module]["base"].rstrip("/")
        if tab and tab != "latest":
            base += f"/{tab}"
        if page <= 1:
            return urljoin(SITE_BASE, base + "/")
        return urljoin(SITE_BASE, f"{base}/{page}/")

    def page_count(self, module: str, tab: str = "latest") -> int:
        html = self.http.get_text(self.module_url(module, 1, tab))
        _, pages = self.parse_listing(html, module, tab)
        return pages

    def fetch_listing_page(self, module: str, page: int, tab: str = "latest") -> tuple[list[dict], int]:
        html = self.http.get_text(self.module_url(module, page, tab))
        return self.parse_listing(html, module, tab)

    def parse_listing(self, html: str, module: str, panel: str | None = None) -> tuple[list[dict], int]:
        soup = BeautifulSoup(html, "lxml")
        cards = soup.select(".hg-card-grid.is-active .hg-drama-card")
        if not cards:
            cards = soup.select("section.hg-list-page .hg-drama-card")
        items: list[dict] = []
        for card in cards:
            parsed = self._parse_card(card, module)
            if parsed:
                items.append(parsed)
        pages = 1
        pager = None
        if panel:
            pager = soup.select_one(f'.hg-channel-pager[data-channel-panel="{panel}"]')
        if pager is None:
            pager = soup.select_one('.hg-channel-pager[data-channel-panel="latest"]')
        if pager is None:
            pager = soup.select_one(".hg-channel-pager")
        jumps = pager.select(".hg-pager__jump[data-pages]") if pager else []
        for jump in jumps:
            try:
                pages = max(pages, int(jump.get("data-pages") or 1))
            except (TypeError, ValueError):
                pass
        if pages == 1 and pager:
            for link in pager.select(".hg-pager a[href]"):
                match = re.search(r"/(\d+)/?$", link.get("href", ""))
                if match:
                    pages = max(pages, int(match.group(1)))
        return items, pages

    def _parse_card(self, card, module: str) -> dict | None:
        link = card.select_one("a.hg-drama-card__cover-link") or card.select_one("a[href*='/video/']")
        if not link:
            return None
        href = link.get("href", "")
        match = re.search(r"/video/(\d+)", href)
        if not match:
            return None
        site_id = match.group(1)
        title_el = card.select_one(".hg-drama-card__title")
        img = card.select_one("img")
        title = (title_el.get_text(" ", strip=True) if title_el else "") or (img.get("alt") if img else "")
        cover = ""
        if img:
            cover = img.get("data-src") or img.get("src") or ""
            if "/static/web/" in cover or cover.startswith("data:"):
                cover = img.get("data-src") or ""
        if cover.startswith("//"):
            cover = "https:" + cover
        score = None
        score_el = card.select_one(".hg-drama-card__score")
        if score_el:
            sm = re.search(r"([\d.]+)", score_el.get_text(" ", strip=True))
            if sm:
                score = float(sm.group(1))
        total_ep = 0
        ep_el = card.select_one(".hg-drama-card__episode")
        if ep_el:
            em = re.search(r"(\d+)", ep_el.get_text(" ", strip=True))
            if em:
                total_ep = int(em.group(1))
        tags = [a.get_text(" ", strip=True) for a in card.select(".hg-drama-card__tags .hg-tag")]
        views_el = card.select_one(".hg-drama-card__views")
        views = views_el.get_text(" ", strip=True) if views_el else ""
        views = re.sub(r"\s+", "", views)
        badges = [b.get_text(" ", strip=True) for b in card.select(".hg-drama-card__badge")]
        return {
            "site_id": site_id,
            "module": module,
            "title": title.strip(),
            "url": urljoin(SITE_BASE, f"/video/{site_id}/"),
            "cover_url": cover.strip(),
            "score": score,
            "total_ep": total_ep,
            "tags": tags,
            "views": views,
            "badges": badges,
        }

    # -------------------------------------------------------------- detail
    def fetch_detail(self, site_id: str) -> dict:
        url = f"{SITE_BASE}/video/{site_id}/"
        html = self.http.get_text(url, headers={"Referer": SITE_BASE + "/"})
        soup = BeautifulSoup(html, "lxml")
        data_el = soup.find("script", id="videoInitialData")
        if not data_el:
            raise ScrapeError(f"详情页缺少 videoInitialData: {site_id}")
        try:
            payload = json.loads(data_el.string or data_el.get_text() or "{}")
        except json.JSONDecodeError as exc:
            raise ScrapeError(f"详情 JSON 解析失败: {site_id}") from exc

        h1 = soup.select_one("h1")
        title = (h1.get_text(" ", strip=True) if h1 else "") or payload.get("title") or ""

        ep_links = soup.select("aside.hg-web-play__side a.hg-web-play__ep")
        max_range = 0
        for button in soup.select("button[data-hg-ep-range]"):
            try:
                max_range = max(max_range, int(button.get("data-end") or 0))
            except (TypeError, ValueError):
                pass
        tracking = payload.get("trackingEpisodes") or {}
        if not isinstance(tracking, dict):
            tracking = {}
        total_ep = max(
            len(ep_links),
            max_range,
            len(tracking),
            int(payload.get("ep") or 0),
        )

        synopses = payload.get("episodeSynopses") or {}
        if not isinstance(synopses, dict):
            synopses = {}
        episodes: list[dict] = []
        for ep in range(1, total_ep + 1):
            info = tracking.get(str(ep)) or {}
            episodes.append(
                {
                    "ep": ep,
                    "site_video_id": str(info.get("video_id") or ""),
                    "title": f"第{ep}集",
                    "synopsis": (synopses.get(str(ep)) or "").strip(),
                    "duration": int(info.get("drama_duration") or 0),
                }
            )

        intro = soup.select_one(".hg-web-play__introcard")
        intro_text = intro.get_text("\n", strip=True) if intro else ""
        premiered = ""
        match = re.search(r"上线日期\s*(\d{4}-\d{2}-\d{2})", intro_text)
        if match:
            premiered = match.group(1)
        elif payload.get("time"):
            premiered = str(payload["time"])[:10]

        views = ""
        match = re.search(r"播放次数\s*([\d.]+\s*[wW万]?)", intro_text)
        if match:
            views = re.sub(r"\s+", "", match.group(1))
        elif payload.get("views"):
            views = str(payload["views"])

        duration_text = ""
        match = re.search(r"单集片长\s*(\d+:\d+)", intro_text)
        if match:
            duration_text = match.group(1)

        category_text = ""
        match = re.search(r"题材类型\s*(.+?)(?:\n推荐专题|\n|$)", intro_text, re.S)
        if match:
            category_text = re.sub(r"\s+", " ", match.group(1)).strip()[:120]

        score = None
        scorebox = soup.select_one(".hg-web-play__scorebox")
        if scorebox:
            match = re.search(r"([\d.]+)\s*分", scorebox.get_text(" ", strip=True))
            if match:
                score = float(match.group(1))
        if score is None:
            meta = soup.select_one("meta[name='description']")
            if meta:
                match = re.search(r"评分\s*([\d.]+)", meta.get("content", ""))
                if match:
                    score = float(match.group(1))

        description = (payload.get("description") or "").strip()
        if not description:
            syn = soup.select_one(".hg-web-play__synopsis")
            if syn:
                description = syn.get_text("\n", strip=True)
                description = re.sub(r"^剧情简介\s*(展开)?\s*", "", description).strip()

        tags = [str(t).strip() for t in (payload.get("tags") or []) if str(t).strip()]
        if not tags:
            tags = [a.get_text(" ", strip=True) for a in soup.select(".hg-web-play__introcard a[href*='/tag/']")]

        cover = (payload.get("coverSrc") or payload.get("posterSrc") or "").strip()
        if not cover:
            og = soup.select_one("meta[property='og:image']")
            if og:
                cover = og.get("content", "")
        if cover.startswith("//"):
            cover = "https:" + cover

        status_text = ""
        match = re.search(r"更新状态\s*([^\n]+)", intro_text)
        if match:
            status_text = match.group(1).strip()
        if not status_text and total_ep:
            status_text = f"更新至{total_ep}集"

        year = None
        if premiered:
            try:
                year = int(premiered[:4])
            except ValueError:
                year = None

        return {
            "site_id": site_id,
            "title": title.strip(),
            "description": description,
            "cover_url": cover,
            "score": score,
            "total_ep": total_ep,
            "author": str(payload.get("author") or "").strip(),
            "status_text": status_text,
            "views": views,
            "premiered": premiered,
            "duration_text": duration_text,
            "category_text": category_text,
            "tags": tags,
            "year": year,
            "episodes": episodes,
        }

    # --------------------------------------------------------------- cover
    def _get_image_crypto(self) -> tuple[bytes, bytes]:
        with self._image_crypto_lock:
            if self._image_crypto:
                return self._image_crypto
            key, iv = FALLBACK_IMAGE_KEY, FALLBACK_IMAGE_IV
            try:
                text = self.http.get_text(
                    f"{self.site_base}/static/web/js/plugins/crypto-image-protocol.js"
                )
                match = re.search(r"CryptoImageProtocol\s*=\s*Object\.freeze\((\{.*?\})\)", text, re.S)
                if match:
                    data = json.loads(match.group(1))
                    candidate_key = str(data.get("decryptKey") or "").encode()
                    candidate_iv = str(data.get("decryptIV") or "").encode()
                    if len(candidate_key) in (16, 24, 32) and len(candidate_iv) == 16:
                        key, iv = candidate_key, candidate_iv
            except Exception:
                pass
            self._image_crypto = (key, iv)
            return self._image_crypto

    def _decode_image(self, content: bytes):
        try:
            image = Image.open(io.BytesIO(content))
            image.load()
            return image
        except Exception as exc:  # noqa: BLE001 - 先按明文解，失败才走解密链路
            # B13：图片解码是最常见的静默失败点，出图空白时完全没线索。
            logger.debug("封面明文解码失败，尝试解密链路 bytes=%d: %s: %s",
                         len(content), type(exc).__name__, exc)
        if not content or len(content) % 16:
            return None
        try:
            key, iv = self._get_image_crypto()
            decrypted = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor().update(content)
            padding = decrypted[-1] if decrypted else 0
            if 0 < padding <= 16 and decrypted.endswith(bytes([padding]) * padding):
                decrypted = decrypted[:-padding]
            image = Image.open(io.BytesIO(decrypted))
            image.load()
            return image
        except Exception as exc:  # noqa: BLE001
            # B13：明文+解密都解不开才返回 None，调用方据此跳过该候选。
            logger.warning("封面解密解码失败 bytes=%d: %s: %s",
                           len(content), type(exc).__name__, exc)
            return None

    @staticmethod
    def _cover_url_candidates(cover_url: str) -> list[str]:
        """同一张图的可尝试地址。

        CDN 会对空响应做长时间负缓存：原路径 Age 已 33 万秒、Content-Length=0，
        但把目录后的斜杠写成 ``//`` 会命中另一个缓存键并回源，能拿到完整图片。
        这里把无签名地址和 ``//`` 变体都作为候选，避免一次空响应就判死。
        """
        urls: list[str] = []

        def add(value: str) -> None:
            value = (value or "").strip()
            if value and value not in urls:
                urls.append(value)

        add(cover_url)
        if "?" in cover_url:
            add(cover_url.split("?", 1)[0])
        parsed = urlparse(cover_url)
        if parsed.scheme in ("http", "https") and parsed.path.count("/") >= 2:
            parent, _, name = parsed.path.rpartition("/")
            if parent and name:
                add(urlunparse(parsed._replace(path=f"{parent}//{name}")))
        return urls

    def _fetch_image(self, cover_url: str) -> bytes:
        """下载并验证封面；返回已确认能解码的原始字节。"""
        candidates = self._cover_url_candidates(cover_url)
        for attempt in range(2):
            for candidate in candidates:
                try:
                    content, content_type = self.http.get_bytes(
                        candidate,
                        headers={"Referer": self.site_base + "/", "Accept": "image/*,*/*"},
                    )
                except ScrapeError as exc:
                    logger.warning("封面候选下载失败 url=%s：%s", candidate, exc)
                    continue
                except Exception as exc:  # noqa: BLE001 - 网络异常不能让整部剧失败
                    logger.warning("封面候选请求异常 url=%s：%s: %s",
                                   candidate, type(exc).__name__, exc)
                    continue
                if not content:
                    logger.warning("封面候选为空 url=%s type=%s bytes=0（可能命中 CDN 负缓存）",
                                   candidate, content_type or "-")
                    continue
                image = self._decode_image(content)
                if image is None:
                    logger.warning("封面候选解码失败 url=%s type=%s bytes=%d head=%r",
                                   candidate, content_type or "-", len(content), content[:24])
                    continue
                if candidate != cover_url:
                    logger.info("封面缓存回退成功 url=%s type=%s bytes=%d size=%sx%s",
                                candidate, content_type or "-", len(content),
                                image.size[0], image.size[1])
                else:
                    logger.debug("封面候选可用 url=%s type=%s bytes=%d size=%sx%s",
                                 candidate, content_type or "-", len(content),
                                 image.size[0], image.size[1])
                return content
            if attempt == 0:
                time.sleep(0.4)
        logger.warning("封面全部候选不可用 url=%s candidates=%d", cover_url, len(candidates))
        return b""

    def save_cover(self, site_id: str, cover_url: str) -> str:
        if not cover_url:
            return ""
        target = COVERS_DIR / f"{site_id}.jpg"
        # B8：封面已落盘且该剧记录的 cover_url 没变，说明远端图没换（本地文件
        # mtime 也就不会变），直接跳过下载与重编码。刮削是批量跑的，省掉这几
        # 万次 JPEG 重编码比省几毫秒 IO 有价值得多。
        if target.exists() and target.stat().st_size > 0:
            try:
                row = self.db.query_one(
                    "SELECT cover_url FROM dramas WHERE site_id=?", (str(site_id),)
                )
            except Exception as exc:  # noqa: BLE001 - 只做优化，查不到就当没缓存
                logger.debug("save_cover 查询封面缓存失败 site=%s: %s", site_id, exc)
                row = None
            if row and (row["cover_url"] or "") == cover_url:
                return str(target)
        content = self._fetch_image(cover_url)
        # B8：这里不复用 _decode_image——它内部已经 load() 过，之后再 draft() 是
        # 空操作。先自己 open+draft+load，才能让 JPEG 解码器直接按 1/2、1/4 抽样
        # 输出；解不开（站点有加密图）再回退到带解密的 _decode_image。
        image = None
        if content:
            try:
                image = Image.open(io.BytesIO(content))
                draft = getattr(image, "draft", None)
                if draft is not None:
                    image.draft("RGB", (600, 900))
                image.load()
            except Exception as exc:  # noqa: BLE001 - 加密/损坏图走解密回退
                logger.debug("封面直解失败，回退解码链路 site=%s: %s", site_id, exc)
                image = self._decode_image(content)
        if image is None:
            return ""
        try:
            if image.mode != "RGB":
                image = image.convert("RGB")
            # B8：BICUBIC 与 LANCZOS 缩到 600x900 视觉差异可以忽略，CPU 少一截。
            image.thumbnail((600, 900), Image.BICUBIC)
            image.save(target, "JPEG", quality=82, optimize=True)
        except Exception as exc:  # noqa: BLE001
            logger.warning("封面写入失败 site=%s target=%s：%s", site_id, target, exc)
            return ""
        self.set_cover_by_site_id(site_id, str(target))
        return str(target)

    def set_cover_by_site_id(self, site_id: str, path: str) -> None:
        self.db.execute("UPDATE dramas SET cover_path=? WHERE site_id=?", (path, str(site_id)))

    # ------------------------------------------------------------ playback
    def get_playback(self, site_id: str, ep: int) -> dict:
        url = f"{SITE_BASE}/api/videos/{site_id}/episodes/{ep}/playback"
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/plain, */*",
            "Referer": f"{SITE_BASE}/video/{site_id}/",
            "Origin": SITE_BASE,
        }
        response = self.http.request("POST", url, data="{}", headers=headers)
        try:
            body = response.json()
        except ValueError as exc:
            raise ScrapeError(f"播放接口返回非 JSON: {site_id} ep{ep}") from exc
        if body.get("status") != 1 or not isinstance(body.get("data"), dict):
            raise ScrapeError(f"播放接口失败: {body.get('msg') or body.get('status')}")
        data = body["data"]
        streams = data.get("streams") or {}
        if not streams.get("main"):
            raise ScrapeError(f"播放地址为空: {site_id} ep{ep}")
        if str(data.get("id") or "") != str(site_id):
            raise ScrapeError(f"播放身份不匹配: {site_id} ep{ep}")
        return data

    @staticmethod
    def stream_url(payload: dict, quality: str) -> str:
        streams = payload.get("streams") or {}
        if quality == "hevc" and streams.get("hevc"):
            return streams["hevc"]
        return streams.get("main") or ""

    @staticmethod
    def cdn_headers(payload: dict) -> dict[str, str]:
        cdn = payload.get("cdn") or {}
        headers = {"Referer": SITE_BASE + "/", "User-Agent": USER_AGENT}
        if cdn.get("authKey") and cdn.get("authValue"):
            headers[cdn["authKey"]] = cdn["authValue"]
        if cdn.get("app"):
            headers["x-cdn-app"] = str(cdn["app"])
        return headers

    # ------------------------------------------------------------- HLS 分片
    # 黄果的短剧/漫剧是 HLS，ffmpeg 直连时只能一片一片拉；漫剧单集 50+
    # 个 6 秒分片，串行下载非常慢。这里把分片并发下到本地缓存，再让 ffmpeg
    # 本地合并。AES-128 的流保留加密分片并把 key 下到本地，ffmpeg 仍能解。
    @staticmethod
    def _hls_attr(line: str, name: str) -> str:
        match = re.search(rf'{name}\s*=\s*"([^"]*)"', line, re.IGNORECASE)
        if match:
            return match.group(1)
        match = re.search(rf'{name}\s*=\s*([^,]+)', line, re.IGNORECASE)
        return match.group(1).strip() if match else ""

    def _hls_pick_variant(self, master_url: str, text: str, quality: str) -> str:
        variants: list[tuple[int, str]] = []
        height = 0
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("#EXT-X-STREAM-INF"):
                match = re.search(r"RESOLUTION=(\d+)x(\d+)", line)
                height = int(match.group(2)) if match else 0
            elif line and not line.startswith("#"):
                variants.append((height, urljoin(master_url, line)))
                height = 0
        if not variants:
            return master_url
        if quality == "720p":
            return min(variants, key=lambda item: abs(item[0] - 720))[1]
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
            media_url = self._hls_pick_variant(url, text, quality)
            try:
                text = self.http.get_text(media_url)
            except ScrapeError:
                return None
            if "#EXTM3U" not in (text or ""):
                return None
        segments: list[dict] = []
        duration = 0.0
        map_url = ""
        key_lines: list[str] = []
        byterange = False
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("#EXT-X-MAP"):
                uri = self._hls_attr(line, "URI")
                if uri:
                    map_url = urljoin(media_url, uri)
            elif line.startswith("#EXT-X-KEY"):
                method = self._hls_attr(line, "METHOD").upper()
                if method and method != "NONE":
                    key_lines.append(line)
            elif line.startswith("#EXT-X-BYTERANGE"):
                byterange = True
            elif line.startswith("#EXTINF:"):
                try:
                    duration = float(line.split(":", 1)[1].split(",")[0])
                except ValueError:
                    duration = 0.0
            elif line and not line.startswith("#"):
                segments.append({"url": urljoin(media_url, line), "duration": duration})
                duration = 0.0
        if not segments:
            return None
        return {
            "segments": segments,
            "map": map_url,
            "key_lines": key_lines,
            "byterange": byterange,
            "media_url": media_url,
        }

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

    def _fetch_segment(self, url: str, target: Path, headers: dict[str, str],
                       encrypted: bool = False) -> tuple[bool, str]:
        part = target.parent / (target.name + ".part")
        reason = "下载失败"
        for attempt in range(3):
            try:
                response = self.http._session().get(url, headers=headers, stream=True, timeout=(8, 25))
                code = int(response.status_code)
                if code != 200:
                    reason = f"HTTP {code}"
                    try:
                        detail = (response.text or "").strip().replace("\n", " ")[:60]
                        if detail:
                            reason += " " + detail
                    except Exception:
                        pass
                    response.close()
                    if attempt < 2:
                        time.sleep(0.4 * (attempt + 1))
                    continue
                expected = int(response.headers.get("Content-Length") or 0)
                # 不管是加密还是明文分片，CDN 报错时都可能返回 HTTP 200 的
                # HTML/JSON 错误页。加密分片没法用文件头判断（密文任意字节），
                # 但 Content-Type 能识别，必须挡掉，否则会被当成「有效分片」
                # 写入并被断点缓存永久复用。
                ctype = str(response.headers.get("Content-Type") or "").lower()
                if "text/html" in ctype or "application/json" in ctype or "text/plain" in ctype:
                    reason = "返回网页/JSON 而非视频分片"
                    response.close()
                    part.unlink(missing_ok=True)
                    time.sleep(0.3)
                    continue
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
                if not encrypted:
                    with open(part, "rb") as handle:
                        head = handle.read(64).lstrip()
                    if not head or head.startswith(b"<"):
                        reason = "返回网页而非视频"
                        part.unlink(missing_ok=True)
                        time.sleep(0.3)
                        continue
                part.replace(target)
                return True, ""
            except (requests.RequestException, OSError) as exc:
                reason = f"{type(exc).__name__}: {exc}"[:90]
                try:
                    part.unlink(missing_ok=True)
                except OSError:
                    pass
                if attempt < 2:
                    time.sleep(0.4 * (attempt + 1))
        return False, reason

    def download_stream(self, payload: dict, site_id: str, ep: int, quality: str,
                        workdir: Path, progress=None, should_cancel=None,
                        max_speed_kbps: int = 0) -> dict:
        """HLS 并发分片下载；拿不到未加密/单 key 的清单时返回空，回退 ffmpeg。"""
        workdir = Path(workdir)
        workdir.mkdir(parents=True, exist_ok=True)
        url = self.stream_url(payload, quality)
        info = self._load_segments(url, quality)
        if not info:
            raise ScrapeError("播放列表读取失败")
        if info.get("byterange"):
            return {}
        key_lines = info.get("key_lines") or []
        # 多段不同 key、SAMPLE-AES 这类复杂清单直接回退 ffmpeg，避免拼错 key。
        if len(set(key_lines)) > 1:
            return {}
        key_line = ""
        key_url = ""
        if key_lines:
            raw = key_lines[0]
            method = self._hls_attr(raw, "METHOD").upper()
            if method != "AES-128":
                return {}
            uri = self._hls_attr(raw, "URI")
            if not uri:
                return {}
            key_url = urljoin(info["media_url"], uri)
            iv_match = re.search(r"IV=([^,\s]+)", raw, re.IGNORECASE)
            key_line = f'#EXT-X-KEY:METHOD=AES-128,URI="key.ts"'
            if iv_match:
                key_line += f",IV={iv_match.group(1)}"

        headers = dict(self.cdn_headers(payload))
        try:
            cookie = "; ".join(f"{k}={v}" for k, v in self.http._session().cookies.get_dict().items())
        except Exception:
            cookie = ""
        if cookie:
            headers["Cookie"] = cookie
        headers.setdefault("Accept", "*/*")

        segs = info["segments"]
        map_url = info["map"]
        seg_ext = ".m4s" if map_url else ".ts"
        total = len(segs)
        key_path = workdir / "key.ts"
        meta_path = workdir / "meta.json"
        meta = {
            "box": url.split("?", 1)[0],
            "key": key_url.split("?", 1)[0],
            "ext": seg_ext,
            "total": total,
            "quality": str(quality),
        }
        try:
            old = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else None
        except (OSError, ValueError):
            old = None
        if old and any(str(old.get(k) or "") != str(meta[k]) for k in ("box", "key", "ext", "total", "quality")):
            for stale in workdir.glob("seg_*"):
                stale.unlink(missing_ok=True)
            for stale in workdir.glob("*.part"):
                stale.unlink(missing_ok=True)
            (workdir / "init.mp4").unlink(missing_ok=True)
            key_path.unlink(missing_ok=True)
        meta_path.write_text(json.dumps(meta), encoding="utf-8")

        if key_url:
            if not key_path.exists() or key_path.stat().st_size != 16:
                key_path.unlink(missing_ok=True)
                ok, reason = self._fetch_segment(key_url, key_path, headers, encrypted=True)
                if not ok or not key_path.exists() or key_path.stat().st_size != 16:
                    key_path.unlink(missing_ok=True)
                    return {}

        init_target = workdir / "init.mp4"
        if map_url:
            if init_target.exists() and not self._looks_like_init(init_target):
                init_target.unlink(missing_ok=True)
            if not init_target.exists():
                ok, reason = self._fetch_segment(map_url, init_target, headers)
                if not ok or not self._looks_like_init(init_target):
                    init_target.unlink(missing_ok=True)
                    raise ScrapeError(f"init 段下载失败: {reason}")

        def seg_file(index: int) -> Path:
            return workdir / f"seg_{index:05d}{seg_ext}"

        cached: list[int] = []
        for index in range(total):
            target = seg_file(index)
            if not target.exists():
                continue
            if key_line:
                if target.stat().st_size > 0:
                    cached.append(index)
                else:
                    target.unlink(missing_ok=True)
            elif self._looks_like_segment(target, seg_ext):
                cached.append(index)
            else:
                target.unlink(missing_ok=True)
        state = {
            "done": len(cached),
            "bytes": sum(seg_file(i).stat().st_size for i in cached),
            "base": sum(seg_file(i).stat().st_size for i in cached),
            "started": time.time(),
        }
        if callable(progress) and state["done"]:
            progress(state["done"], total, state["bytes"])

        def report(index: int) -> None:
            state["done"] += 1
            state["bytes"] += seg_file(index).stat().st_size
            if max_speed_kbps > 0:
                rate = max(1.0, max_speed_kbps * 1024 / 8)
                expected = (state["bytes"] - state["base"]) / rate
                elapsed = time.time() - state["started"]
                if expected > elapsed:
                    time.sleep(min(2.0, expected - elapsed))
            if callable(progress):
                progress(state["done"], total, state["bytes"])

        pending = [i for i in range(total) if i not in set(cached)]
        reasons: dict[int, str] = {}
        workers = max(1, min(16, int(getattr(self, "SEGMENT_WORKERS", 6) or 6)))
        for wave in range(4):
            if not pending:
                break
            if callable(should_cancel) and should_cancel():
                err = ScrapeError("任务已取消")
                err.canceled = True
                raise err
            failed: list[int] = []
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = {
                    pool.submit(self._fetch_segment, segs[i]["url"], seg_file(i), headers, bool(key_line)): i
                    for i in pending
                }
                for future in as_completed(futures):
                    index = futures[future]
                    try:
                        ok, reason = future.result()
                    except Exception as exc:
                        ok, reason = False, f"异常 {exc}"[:70]
                    if ok and not key_line and not self._looks_like_segment(seg_file(index), seg_ext):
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
                if len(failed) > max(2, len(pending) * 0.5):
                    time.sleep(float(getattr(self, "SEGMENT_BACKOFF", 0.8) or 0) * (wave + 1))

        if pending:
            tally: dict[str, int] = {}
            for index in pending:
                text = str(reasons.get(index) or "未知")
                match = re.match(r"HTTP \d{3}|[^\s：]{1,24}", text)
                key = match.group(0).strip() if match else text[:24]
                tally[key] = tally.get(key, 0) + 1
            detail = "、".join(f"{k}×{v}" for k, v in sorted(tally.items(), key=lambda kv: -kv[1])[:3])
            raise ScrapeError(
                f"有 {len(pending)} 个分片下载失败（首个 #{pending[0] + 1}"
                + (f"；{detail}" if detail else "") + "）"
            )

        playlist = workdir / "local.m3u8"
        lines = [
            "#EXTM3U",
            f"#EXT-X-VERSION:{7 if map_url else 3}",
            f"#EXT-X-TARGETDURATION:{max(1, int(max(float(s.get('duration') or 1) for s in segs) + 0.999))}",
            "#EXT-X-PLAYLIST-TYPE:VOD",
        ]
        if key_line:
            lines.append(key_line)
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

