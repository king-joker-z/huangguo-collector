"""绅士漫画（wnacg.com）Cosplay 写真相册 → 写真模块适配器。

只读顶部导航「同人誌」下的 Cosplay 入口：

* 分类：``/albums-index-cate-3.html``，列表一页 20 本，分页
  ``/albums-index-page-N-cate-3.html``。
* 列表卡片已含标题、封面、日期、页数，不打开详情。
* 采集时才打开详情拿标签，再走「開始閱讀」的 ``photos-item-aid-*.html``
  解析 ``mReader.initData`` 的 page_url；**不使用详情页的下载按钮**。

这个适配器只注册到 ``PhotoManager``，数据表、任务队列、下载目录都走写真
模块；漫画模块的 WnacgScraper 仍只看三个汉化入口，两边互不串数据。
"""
from __future__ import annotations

import logging
import threading

from ..ratelimit import penalty as rate_penalty
from .wnacg import BASE, WnacgScraper

logger = logging.getLogger(__name__)

SOURCE = "wnacg_cos"
COSPLAY_CATE_ID = 3
COSPLAY_URL = f"{BASE}/albums-index-cate-3.html"
DETAIL_CACHE_MAX = 512
COSPLAY_CATEGORY = {
    "key": "wnacg-cosplay",
    "parent_key": "",
    "label": "Cosplay",
    "url": COSPLAY_URL,
    "cate_id": COSPLAY_CATE_ID,
    "kind": "channel",
    "sort": 10,
}


class WnacgCosplayPhotoScraper(WnacgScraper):
    """把 Wnacg 的 Cosplay 相册包装成写真模块的套图源。"""

    source = SOURCE
    site_base = BASE
    check_url = BASE + "/"

    def __init__(self, settings=None) -> None:
        super().__init__(settings)
        self.scan_interval = self._delay()
        # 扫描详情已经打开过详情页，采集紧接着再打开同一页会重复一次请求。
        # 这里缓存最近 512 本详情页解析结果；阅读器页仍然每次采集时取。
        self._detail_cache: dict[str, dict] = {}
        self._detail_lock = threading.Lock()

    def _cache_key(self, url_or_id: str) -> str:
        return str(url_or_id or "").strip()

    def _cache_get(self, url_or_id: str) -> dict | None:
        with self._detail_lock:
            return self._detail_cache.get(self._cache_key(url_or_id))

    def _cache_put(self, url_or_id: str, base: dict) -> None:
        key = self._cache_key(url_or_id)
        if not key or not base:
            return
        with self._detail_lock:
            self._detail_cache[key] = dict(base)
            while len(self._detail_cache) > DETAIL_CACHE_MAX:
                self._detail_cache.pop(next(iter(self._detail_cache)))

    # ---------------------------------------------------------------- 限速
    def _delay(self) -> float:
        if not self.settings:
            return 1.5
        try:
            return max(0.5, float(self.settings.get_float(
                "photo_wnacg_scan_interval", 1.5, group="photo") or 1.5))
        except (TypeError, ValueError):
            return 1.5

    def _cooldown(self) -> float:
        if not self.settings:
            return 60.0
        try:
            return max(0.0, float(self.settings.get_float(
                "photo_wnacg_block_cooldown", 60.0, group="photo") or 60.0))
        except (TypeError, ValueError):
            return 60.0

    def _slow_down_after_block(self, host: str, url: str, reason) -> None:
        """Wnacg 的 403/429 与写真自己的冷却设置挂钩，不串用漫画设置。"""
        cooldown = self._cooldown()
        rate_penalty(host, cooldown)
        try:
            current = float(self.scan_interval)
        except (TypeError, ValueError):
            current = self._delay()
        self.scan_interval = min(3.0, max(1.5, current) + 0.4)
        logger.warning(
            "wnacg Cosplay 请求被限流：%s %s；全站冷却 %.0f 秒，列表/详情间隔提高到 %.2f 秒",
            reason, url, cooldown, self.scan_interval,
        )

    # ---------------------------------------------------------------- 导航
    def fetch_nav(self) -> list[dict]:
        """只暴露用户指定的 Cosplay 分类，不抓全站导航。"""
        return [dict(COSPLAY_CATEGORY)]

    # ---------------------------------------------------------------- 列表
    def fetch_listing(self, category_url: str, page: int = 1) -> tuple[list[dict], int, int]:
        cards, total_pages = super().fetch_listing(category_url, page)
        for card in cards:
            card["source"] = SOURCE
        # 站点分类页只给总页数，不给总本数；写真分类计数以实际入库套图为准。
        return cards, max(1, int(total_pages or 1)), 0

    # ---------------------------------------------------------------- 详情
    @staticmethod
    def _to_summary(base: dict) -> dict:
        page_count = int(base.get("page_count") or 0)
        return {
            "source": SOURCE,
            "site_id": str(base.get("site_id") or ""),
            "title": str(base.get("title") or ""),
            "url": str(base.get("url") or ""),
            "cover_url": str(base.get("cover_url") or ""),
            "published_at": str(base.get("published_at") or ""),
            "tags": list(base.get("tags") or []),
            "description": str(base.get("description") or ""),
            "author": str(base.get("author") or ""),
            "category_text": str(base.get("category_text") or ""),
            "page_count": page_count,
            "total_images": page_count,
            # 详情同步（扫描时勾选「同步详情」）只拿元数据，不打开阅读器；
            # 真正采集时 fetch_detail 才补 images。
            "images": [],
        }

    def fetch_summary(self, url_or_id: str) -> dict:
        """只读详情页，给写真扫描的详情同步/标签同步用。"""
        base = super().fetch_detail(url_or_id, min_delay=self.scan_interval)
        self._cache_put(url_or_id, base)
        return self._to_summary(base)

    def fetch_detail(self, url_or_id: str) -> dict:
        """采集时读详情 + 阅读器，返回写真模块需要的 images 列表。

        如果同一本刚被扫描详情打开过，复用缓存的详情解析结果，只再读阅读器。
        """
        base = self._cache_get(url_or_id)
        if base is None:
            base = super().fetch_detail(url_or_id, min_delay=self.scan_interval)
            self._cache_put(url_or_id, base)
        summary = self._to_summary(base)
        album = super().fetch_album_pages(
            base, max_workers=1, min_delay=self.scan_interval,
        )
        pages = list(album.get("pages") or [])
        summary["images"] = [
            {"idx": index + 1, "url": str(page)}
            for index, page in enumerate(pages)
        ]
        summary["total_images"] = len(pages)
        summary["page_count"] = len(pages) or summary["page_count"]
        summary["chapters"] = album.get("chapters") or []
        return summary
