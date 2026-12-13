"""站内 HLS 观看代理：把加密签名的 m3u8/分片改写到本地，避免 CORS 与防盗链。"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
import secrets
import threading
import time
from pathlib import Path
from urllib.parse import quote, urljoin, urlparse

import requests
from fastapi.responses import RedirectResponse, Response, StreamingResponse
from requests.adapters import HTTPAdapter

from .config import SITE_BASE, USER_AGENT, module_group
from .db import Database
from .scraper import Scraper, ScrapeError
from .settings import Settings

logger = logging.getLogger(__name__)

# 签名密钥落到数据目录（与数据库同目录），重启后复用，避免旧播放地址全部 403。
HLS_KEY_NAME = "hls.key"
HLS_KEY_BYTES = 24

ALLOWED_SUFFIXES = (
    ".qnlycc.cn",
    ".tjyyjk.cn",
    ".huangguoai.com",
    ".micgqv.cn",
    ".ucjosl.cn",
    ".mkimfs.cn",
    ".yeguodj.com",
)
URI_RE = re.compile(r'URI="([^"]+)"')
# Range 请求只对小体积内容本地切片；大文件上游不支持 Range 时直接透传 200。
# B12：64MB → 16MB。这个阈值决定「多大的文件会走本地切片缓冲」——上限越大，
# 一次拖动进度条就可能把整个大文件读进内存/反复 seek。16MB 对 ts 分片够用，
# 再大的直接透传，省掉一次完整读盘的 CPU 与内存峰值。
_RANGE_SLICE_MAX_BYTES = 16 * 1024 * 1024
_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_MAX_REDIRECTS = 5


class RedirectBlocked(RuntimeError):
    """上游重定向目标不在白名单内。"""


class HlsProxy:
    def __init__(self, db: Database, settings: Settings, scrapers) -> None:
        self.db = db
        self.settings = settings
        if isinstance(scrapers, dict):
            self.scrapers = scrapers
        else:
            self.scrapers = {"huangguo": scrapers} if scrapers is not None else {}
        self.scraper = self.scrapers.get("huangguo")
        self.secret = self._load_secret()
        self.cache: dict[tuple[str, int, str], tuple[float, str, str, dict]] = {}
        # 每个分片 token 对应自己的 CDN 鉴权头，避免并发播放时串用其他集的 auth。
        self.stream_headers: dict[str, tuple[float, dict[str, str]]] = {}
        self.lock = threading.RLock()
        self._extra_hosts: set[str] | None = None
        self._extra_hosts_at = 0.0
        # 分片代理线程内复用连接：原来每个分片都重新握手 TCP+TLS，每片多等 100-300ms。
        self._local = threading.local()

    def _secret_file(self) -> Path | None:
        """密钥文件位置：与数据库同目录（容器里即 /data/hls.key）。"""
        db_path = getattr(self.db, "path", None)
        if db_path is None or str(db_path) == ":memory:":
            return None
        try:
            return Path(str(db_path)).parent / HLS_KEY_NAME
        except (TypeError, ValueError):
            return None

    def _load_secret(self) -> bytes:
        """读取持久化密钥，没有就生成并落盘。

        之前每次启动都是随机密钥，重启后此前下发的播放地址签名全部失效（403）。
        读取失败时退回进程内随机密钥，保证代理仍可工作，不影响可用性。
        """
        path = self._secret_file()
        if path is None:
            return secrets.token_bytes(HLS_KEY_BYTES)
        try:
            if path.exists():
                key = bytes.fromhex(path.read_text(encoding="ascii").strip())
                if len(key) == HLS_KEY_BYTES:
                    return key
                logger.warning("HLS 密钥文件长度异常，重新生成：%s", path)
            key = secrets.token_bytes(HLS_KEY_BYTES)
            # 先写临时文件再原子替换，避免并发/断电留下半个密钥文件。
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(key.hex(), encoding="ascii")
            os.replace(tmp, path)
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
            return key
        except (OSError, ValueError):
            logger.exception("HLS 密钥持久化失败，本次使用临时密钥（重启后旧地址会失效）")
            return secrets.token_bytes(HLS_KEY_BYTES)

    def _upstream_session(self) -> requests.Session:
        session = getattr(self._local, "session", None)
        if session is None:
            session = requests.Session()
            adapter = HTTPAdapter(pool_connections=8, pool_maxsize=8)
            session.mount("https://", adapter)
            session.mount("http://", adapter)
            self._local.session = session
        return session

    def _collect_extra_hosts(self) -> set[str]:
        """从各适配器收集站点域名与 cdn_hosts，扩展播放代理白名单。"""
        hosts: set[str] = set()
        for site_scraper in self.scrapers.values():
            base = getattr(site_scraper, "site_base", "") or ""
            host = (urlparse(base).hostname or "").lower()
            if host:
                hosts.add(host)
            for item in getattr(site_scraper, "cdn_hosts", ()) or ():
                text = str(item).strip().lower().lstrip(".")
                if text:
                    hosts.add(text)
            # 动态域名（欧美影视：get_playback 见过的媒体 CDN）
            allowed_hosts = getattr(site_scraper, "allowed_hosts", None)
            if callable(allowed_hosts):
                try:
                    hosts.update(h.lower() for h in allowed_hosts() if h)
                except Exception:
                    pass
        return hosts

    def _extra_hosts_set(self) -> set[str]:
        with self.lock:
            now = time.time()
            # 周期性重建，让运行期发现的 CDN 域名进入白名单。
            if self._extra_hosts is None or now - self._extra_hosts_at > 60:
                self._extra_hosts = self._collect_extra_hosts()
                self._extra_hosts_at = now
            return self._extra_hosts

    # ------------------------------------------------------------------ signing
    def sign(self, url: str) -> str:
        expires = int(time.time()) + 7200
        digest = hmac.new(self.secret, f"{url}|{expires}".encode(), hashlib.sha256).hexdigest()[:24]
        return f"{expires}.{digest}"

    def verify(self, url: str, token: str) -> bool:
        try:
            expires_text, digest = token.split(".", 1)
            expires = int(expires_text)
        except (ValueError, AttributeError):
            return False
        if expires < int(time.time()):
            return False
        expected = hmac.new(self.secret, f"{url}|{expires}".encode(), hashlib.sha256).hexdigest()[:24]
        return hmac.compare_digest(expected, digest)

    def proxy_url(self, absolute: str, headers: dict[str, str] | None = None) -> str:
        token = self.sign(absolute)
        if headers:
            with self.lock:
                now = time.time()
                self.stream_headers[token] = (now + 7200, dict(headers))
                if len(self.stream_headers) > 4096:
                    self.stream_headers = {
                        key: value for key, value in self.stream_headers.items() if value[0] > now
                    }
        return f"/api/stream?u={quote(absolute, safe='')}&t={token}"

    # -------------------------------------------------------------------- build
    @staticmethod
    def _select_stream(payload: dict, quality: str, scraper) -> str:
        """按画质选流：适配器自己的 stream_url 优先，再按画质键 / main / mp4 / 变体取。

        以前只取 streams.main，适配器自定义画质（如 ph 的 variants）与
        MP4 直链的条目在站内根本放不出来。
        """
        streams = payload.get("streams") or {}
        variants = payload.get("variants") or {}
        if quality:
            picker = getattr(scraper, "stream_url", None)
            if callable(picker):
                try:
                    url = picker(payload, quality)
                except Exception:
                    url = ""
                if url:
                    return str(url)
            for table in (streams, variants):
                value = table.get(quality)
                if isinstance(value, str) and value:
                    return value
        for key in ("main", "mp4"):
            value = streams.get(key)
            if isinstance(value, str) and value:
                return value
        if variants:
            keys = sorted(variants, key=lambda k: int(k) if str(k).isdigit() else 0, reverse=True)
            for key in keys:
                value = variants.get(key)
                if isinstance(value, str) and value:
                    return value
        for value in streams.values():
            if isinstance(value, str) and value.startswith(("http://", "https://")):
                return value
        return ""

    @staticmethod
    def _is_mp4_url(url: str) -> bool:
        path = urlparse(url).path.lower()
        return path.endswith(".mp4")

    def _rewrite_playlist(self, text: str, base: str, headers: dict[str, str]) -> str:
        """改写一份 m3u8：分片/变体/密钥/MAP 的相对地址全部改成站内代理地址。

        主播放列表与变体播放列表共用这一份改写逻辑：变体经 /api/stream
        回来时也会再走一次改写，所以嵌套层级再深也不会漏。
        """
        out_lines: list[str] = []
        for raw in text.splitlines():
            line = raw.strip()
            if not line:
                out_lines.append("")
                continue
            if line.startswith("#"):
                if "URI=" in line:
                    def replace(match: re.Match) -> str:
                        absolute = urljoin(base, match.group(1))
                        return f'URI="{self.proxy_url(absolute, headers)}"'

                    line = URI_RE.sub(replace, line)
                out_lines.append(line)
                continue
            absolute = urljoin(base, line)
            out_lines.append(self.proxy_url(absolute, headers))
        return "\n".join(out_lines) + "\n"

    def playback(self, drama_id: int, ep: int, quality: str = "") -> dict:
        """解析一次播放地址。返回 {"kind": "m3u8", "text": ...} 或
        {"kind": "mp4", "url": 站内代理地址}。"""
        drama = self.db.get_drama(drama_id)
        if not drama:
            raise ScrapeError("剧集不存在")
        site_id = str(drama["site_id"])
        source = str(drama["source"] or "huangguo") if "source" in drama.keys() else "huangguo"
        scraper = self.scrapers.get(source) or self.scraper
        if scraper is None:
            raise ScrapeError(f"未配置站点采集器: {source}")
        if not quality:
            group = module_group(str(drama["module"] or "")) if "module" in drama.keys() else ""
            try:
                quality = str(self.settings.get("quality", group=group) or "") if self.settings else ""
            except Exception:
                quality = ""
        key = (site_id, int(ep), str(quality or ""))
        with self.lock:
            cached = self.cache.get(key)
            if cached and cached[0] > time.time():
                _, kind, payload, headers = cached
                return {"kind": kind, "text": payload, "url": payload, "headers": headers}

        payload = scraper.get_playback(site_id, int(ep))
        url = self._select_stream(payload, str(quality or ""), scraper)
        if not url:
            raise ScrapeError("没有视频流")
        headers = scraper.cdn_headers(payload) if hasattr(scraper, "cdn_headers") else Scraper.cdn_headers(payload)
        if self._is_mp4_url(url):
            # MP4 直链不是 m3u8：站内播放走代理直出，播放器用原生 <video> 播。
            proxy = self.proxy_url(url, headers)
            with self.lock:
                self.cache[key] = (time.time() + 45, "mp4", proxy, headers)
            return {"kind": "mp4", "url": proxy, "text": "", "headers": headers}
        text = scraper.http.get_text(url, headers=headers)
        manifest = self._rewrite_playlist(text, url, headers)
        with self.lock:
            self.cache[key] = (time.time() + 45, "m3u8", manifest, headers)
        return {"kind": "m3u8", "text": manifest, "url": url, "headers": headers}

    def manifest(self, drama_id: int, ep: int, quality: str = "") -> str:
        result = self.playback(drama_id, ep, quality=quality)
        if result["kind"] != "m3u8":
            raise ScrapeError("该源为 MP4 直链，请用 manifest_response 直接播放")
        return str(result["text"])

    def manifest_response(self, drama_id: int, ep: int, quality: str = "") -> Response:
        result = self.playback(drama_id, ep, quality=quality)
        if result["kind"] == "mp4":
            return RedirectResponse(
                url=str(result["url"]), status_code=302,
                headers={"Cache-Control": "no-store"},
            )
        return Response(
            content=str(result["text"]),
            media_type="application/vnd.apple.mpegurl",
            headers={"Cache-Control": "no-store", "Access-Control-Allow-Origin": "*"},
        )

    # ------------------------------------------------------------------- stream
    def _headers_for(self, url: str) -> dict[str, str]:
        return {"User-Agent": USER_AGENT, "Referer": SITE_BASE + "/", "Accept": "*/*"}

    def _allowed(self, url: str) -> bool:
        host = (urlparse(url).hostname or "").lower()
        if host == "huangguoai.com" or host.endswith(ALLOWED_SUFFIXES):
            return True
        for allowed in self._extra_hosts_set():
            if host == allowed or host.endswith("." + allowed):
                return True
        return False

    def _fetch_upstream(self, url: str, headers: dict[str, str], range_header: str = ""):
        """手动跟随重定向：每一步的目标域名都要过白名单，白名单外的跳转让 403。

        requests 默认自动跟随重定向且不校验目标，CDN 返回一个站外地址
        就能把代理变成任意站点的跳板。
        """
        current = url
        current_headers = dict(headers)
        if range_header:
            current_headers["Range"] = range_header
        for _ in range(_MAX_REDIRECTS + 1):
            response = self._upstream_session().get(
                current, headers=current_headers, stream=True, timeout=60,
                allow_redirects=False,
            )
            if response.status_code not in _REDIRECT_STATUSES:
                return response, current
            location = (response.headers or {}).get("Location") or ""
            response.close()
            if not location:
                raise RedirectBlocked("上游重定向缺少 Location")
            target = urljoin(current, location)
            if not self._allowed(target):
                raise RedirectBlocked(f"重定向目标不在白名单内: {target}")
            if (urlparse(target).hostname or "").lower() != (urlparse(current).hostname or "").lower():
                # 跨域名不带上游 CDN 鉴权头，避免把签名泄给第三方。
                current_headers = self._headers_for(target)
                if range_header:
                    current_headers["Range"] = range_header
            current = target
        raise RedirectBlocked("上游重定向次数过多")

    @staticmethod
    def _parse_range(range_header: str, total: int) -> tuple[int, int] | None:
        """解析 bytes=start-end / bytes=start- / bytes=-suffix，返回闭区间。"""
        match = re.fullmatch(r"bytes=(\d*)-(\d*)", (range_header or "").strip())
        if not match or total <= 0:
            return None
        start_text, end_text = match.groups()
        if start_text and end_text:
            start, end = int(start_text), int(end_text)
        elif start_text:
            start, end = int(start_text), total - 1
        elif end_text:
            suffix = int(end_text)
            if suffix <= 0:
                return None
            start, end = max(0, total - suffix), total - 1
        else:
            return None
        if start >= total or end < start:
            return None
        return start, min(end, total - 1)

    @staticmethod
    def _looks_like_playlist(url: str, response) -> bool:
        path = urlparse(url).path.lower()
        if path.endswith(".m3u8"):
            return True
        content_type = str((response.headers or {}).get("Content-Type") or "").lower()
        return "mpegurl" in content_type or "application/x-mpegurl" in content_type

    def stream(self, url: str, token: str, range_header: str = "") -> Response:
        if not self.verify(url, token) or not self._allowed(url):
            return Response(status_code=403, content="forbidden")
        with self.lock:
            entry = self.stream_headers.get(token)
        headers = dict(entry[1]) if entry and entry[0] > time.time() else self._headers_for(url)
        try:
            response, final_url = self._fetch_upstream(url, headers, range_header)
        except RedirectBlocked as exc:
            return Response(status_code=403, content=str(exc))
        except requests.RequestException as exc:
            return Response(status_code=502, content=str(exc))
        if response.status_code >= 400:
            response.close()
            return Response(status_code=response.status_code, content="upstream error")

        # 变体/嵌套播放列表：整份取回、相对地址改写后再返回，播放器才不会
        # 按错误地址请求分片。分片本身继续流式透传，不进内存。
        # 注意用 final_url（重定向后的最终地址）作为相对地址基准——否则上游
        # 302 到别的目录/主机时，分片会被拼到错误位置。
        if self._looks_like_playlist(final_url, response) or response.status_code == 200 and self._is_playlist_body(response):
            try:
                raw = response.content
            finally:
                response.close()
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                text = raw.decode("utf-8", "replace")
            if text.lstrip().startswith("#EXTM3U"):
                rewritten = self._rewrite_playlist(text, final_url, headers)
                return Response(
                    content=rewritten, media_type="application/vnd.apple.mpegurl",
                    headers={"Cache-Control": "no-store", "Access-Control-Allow-Origin": "*"},
                )
            # 不是播放列表：按普通内容走下面的流式/Range 逻辑。
            return self._stream_body(url, response, range_header, raw)
        return self._stream_body(url, response, range_header)

    @staticmethod
    def _is_playlist_body(response) -> bool:
        content_type = str((response.headers or {}).get("Content-Type") or "").lower()
        return "mpegurl" in content_type

    def _stream_body(self, url: str, response, range_header: str = "",
                     buffered: bytes | None = None) -> Response:
        """流式回传分片/媒体；Range 请求正确回 206 + Content-Range。"""
        content_type = response.headers.get("Content-Type", "application/octet-stream")

        def generate():
            try:
                if buffered is not None:
                    yield buffered
                    return
                for chunk in response.iter_content(chunk_size=64 * 1024):
                    if chunk:
                        yield chunk
            finally:
                response.close()

        # 上游已按 Range 回 206：原样转发状态与 Content-Range，拖动才可靠。
        if range_header and response.status_code == 206:
            response_headers = {
                "Cache-Control": "no-store",
                "Access-Control-Allow-Origin": "*",
                "Accept-Ranges": "bytes",
            }
            content_range = response.headers.get("Content-Range")
            if content_range:
                response_headers["Content-Range"] = content_range
            content_length = response.headers.get("Content-Length")
            if content_length:
                response_headers["Content-Length"] = content_length
            return StreamingResponse(
                generate(), status_code=206, media_type=content_type,
                headers=response_headers,
            )

        if range_header and response.status_code == 200:
            total_text = response.headers.get("Content-Length")
            try:
                total = int(total_text) if total_text else 0
            except (TypeError, ValueError):
                total = 0
            wanted = self._parse_range(range_header, total) if total else None
            if wanted is not None and total <= _RANGE_SLICE_MAX_BYTES:
                # 上游不支持 Range：小文件整份取回再按请求的区间切片回 206。
                start, end = wanted
                try:
                    body = buffered if buffered is not None else response.content
                finally:
                    response.close()
                sliced = body[start:end + 1]
                return Response(
                    content=sliced, status_code=206, media_type=content_type,
                    headers={
                        "Cache-Control": "no-store",
                        "Access-Control-Allow-Origin": "*",
                        "Accept-Ranges": "bytes",
                        "Content-Range": f"bytes {start}-{end}/{total}",
                        "Content-Length": str(len(sliced)),
                    },
                )
            if wanted is None and total:
                response.close()
                return Response(
                    status_code=416, content="Requested Range Not Satisfiable",
                    headers={"Content-Range": f"bytes */{total}"},
                )
            # 大文件且上游不支持 Range：透传 200 全量，播放器会改用不带 Range 的请求。

        response_headers = {
            "Cache-Control": "no-store",
            "Access-Control-Allow-Origin": "*",
            "Accept-Ranges": "bytes",
        }
        content_length = response.headers.get("Content-Length")
        if content_length:
            response_headers["Content-Length"] = content_length
        return StreamingResponse(
            generate(),
            status_code=response.status_code,
            media_type=content_type,
            headers=response_headers,
        )
