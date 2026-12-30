"""全量/增量扫描：遍历模块分页，写入列表并同步详情与分集。"""
from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

from .actors import ensure_avatars
from .config import MODULES, module_group
from .creators import skip_short_video
from .db import Database, now_str
from .groupctx import reset_group, set_group
from .scraper import Scraper, ScrapeError
from .settings import Settings

# B03：订阅自动下载的待处理记录（settings 表里的 JSON 列表，无 schema 变动）。
_PENDING_AUTO_KEY = "scan_pending_auto_download"
# B01：失败页记录（settings 表里的 JSON：{module: [{tab, page, error}]}）。
_FAILED_PAGES_KEY = "scan_failed_pages"
_MAX_PENDING_AUTO = 500


def _chunks(items: list, size: int):
    for index in range(0, len(items), size):
        yield items[index:index + size]


def _row_value(row, key: str, default=None):
    """sqlite3.Row 没有 .get，用 keys() 安全取值。"""
    if row is None:
        return default
    try:
        keys = row.keys()
    except Exception:
        return default
    return row[key] if key in keys else default


TAB_VARIANTS = {
    "original": [("latest", "最近更新")],
    "duanju": [("latest", "最近更新"), ("hot", "当前热播"), ("random", "精选推荐")],
    "manju": [("latest", "最近更新"), ("hot", "当前热播"), ("random", "精选推荐")],
    "yeguo": [("latest", "全部剧集")],
    "yz_drama": [("latest", "全部短剧")],
    "yz_swap": [("latest", "全部换脸")],
    "yz_adult": [("latest", "全部视频")],
}


class ScanManager:
    def __init__(self, db: Database, settings: Settings, scrapers, downloads=None,
                 translator=None, mark_interrupted: bool = True) -> None:
        self.db = db
        self.settings = settings
        if isinstance(scrapers, dict):
            self.scrapers = scrapers
        else:
            self.scrapers = {"huangguo": scrapers}
        self.scraper = self.scrapers.get("huangguo")
        self.downloads = downloads
        self.translator = translator
        self.lock = threading.RLock()
        self.cancel_event = threading.Event()
        self.thread: threading.Thread | None = None
        self.job = self._idle()
        # B03：上次扫描发现新集但未成功触发自动下载的剧集（持久化在 settings 表）。
        self._pending_auto: set[int] = self._load_pending_auto()
        # 模块隔离：import 阶段不写库，运行期由 lifespan 调 mark_interrupted()。
        if mark_interrupted:
            self.db.mark_interrupted_scan_runs()

    def mark_interrupted(self) -> None:
        """把上次进程没跑完的扫描标中断；由 lifespan 在启动时调用。"""
        self.db.mark_interrupted_scan_runs()

    @staticmethod
    def _idle() -> dict:
        return {
            "state": "idle",
            "modules": [],
            "module": "",
            "module_label": "",
            "pages": 0,
            "done_pages": 0,
            "found": 0,
            "new_count": 0,
            "updated_count": 0,
            "detail_total": 0,
            "detail_done": 0,
            "message": "",
            "started_at": "",
            "finished_at": "",
            "errors": [],
            "run_id": 0,
            "mode": "",
            # B01/B02：失败明细（新增字段，旧调用方只读原有字段不受影响）。
            "failed_pages": [],
            "failed_modules": [],
            "page_failed": 0,
            "detail_failed": 0,
            "auto_queued": 0,
        }

    def status(self) -> dict:
        with self.lock:
            data = dict(self.job)
            data["errors"] = list(self.job.get("errors") or [])
            data["failed_pages"] = list(self.job.get("failed_pages") or [])
            data["failed_modules"] = list(self.job.get("failed_modules") or [])
            return data

    def start(self, modules: list[str], details: bool = True, max_pages: int | None = None,
              refresh: bool = False, resumed_from: int = 0, tab: str = "",
              incremental: bool = False) -> tuple[bool, str]:
        modules = [m for m in modules if m in MODULES]
        if not modules:
            return False, "没有有效的模块"
        with self.lock:
            if self.job.get("state") == "running":
                return False, "已有扫描任务在进行中"
            self.cancel_event.clear()
            run_id = self.db.create_scan_run(modules, details, max_pages, refresh, resumed_from,
                                             tab, incremental=incremental)
            self.job = self._idle()
            self.job.update(
                {
                    "state": "running",
                    "modules": modules,
                    "module": modules[0],
                    "module_label": MODULES[modules[0]]["label"],
                    "message": "继续上次扫描（已完成详情会跳过）" if resumed_from else "准备开始",
                    "started_at": now_str(),
                    "run_id": run_id,
                    "mode": "incremental" if incremental else "full",
                }
            )
            self.thread = threading.Thread(
                target=self._run,
                args=(modules, details, max_pages, refresh, tab, incremental),
                name="scan", daemon=True,
            )
            self.thread.start()
        return True, "扫描已开始"

    def resume(self, run_id: int) -> tuple[bool, str]:
        run = self.db.get_scan_run(run_id)
        if not run:
            return False, "扫描记录不存在"
        options = run.get("options") or {}
        modules = options.get("modules") or ["original", "duanju", "manju"]
        return self.start(
            modules,
            details=bool(options.get("details", True)),
            max_pages=options.get("max_pages"),
            refresh=False,
            resumed_from=int(run_id),
            tab=str(options.get("tab") or ""),
            incremental=bool(options.get("incremental")),
        )

    def cancel(self) -> None:
        self.cancel_event.set()
        with self.lock:
            if self.job.get("state") == "running":
                self.job["message"] = "正在停止…"

    def _update(self, **fields) -> None:
        with self.lock:
            self.job.update(fields)

    def _error(self, message: str) -> None:
        with self.lock:
            errors = list(self.job.get("errors") or [])
            errors.append(f"{datetime.now().strftime('%H:%M:%S')} {message}")
            self.job["errors"] = errors[-30:]

    def _finish(self, state: str, message: str) -> None:
        with self.lock:
            self.job.update(state=state, message=message, finished_at=now_str())
            run_id = int(self.job.get("run_id") or 0)
            found = int(self.job.get("found") or 0)
            new_count = int(self.job.get("new_count") or 0)
            updated = int(self.job.get("updated_count") or 0)
        if run_id:
            self.db.finish_scan_run(run_id, state, found, new_count, updated, message)
        # 扫描会新增剧集/分集：显式失效统计，让侧栏总数在下一次轮询刷新
        # （统计已改为「按变更失效」，不再定时重算）。
        try:
            self.db.invalidate_stats()
        except Exception:
            pass

    # ------------------------------------------------------------ settings 持久化
    def _load_json_setting(self, key: str, default):
        try:
            raw = self.db.get_settings().get(key) or ""
            if not raw:
                return default
            value = json.loads(raw)
            return value if isinstance(value, type(default)) else default
        except Exception:
            return default

    def _save_json_setting(self, key: str, value) -> None:
        try:
            self.db.set_setting(key, json.dumps(value, ensure_ascii=False))
        except Exception:
            pass

    def _load_pending_auto(self) -> set[int]:
        raw = self._load_json_setting(_PENDING_AUTO_KEY, [])
        out: set[int] = set()
        for item in raw if isinstance(raw, list) else []:
            try:
                out.add(int(item))
            except (TypeError, ValueError):
                continue
        return out

    def _save_pending_auto(self, pending) -> None:
        self._save_json_setting(_PENDING_AUTO_KEY, sorted(int(i) for i in pending)[:_MAX_PENDING_AUTO])

    def _load_failed_pages(self) -> dict:
        raw = self._load_json_setting(_FAILED_PAGES_KEY, {})
        return raw if isinstance(raw, dict) else {}

    def _save_failed_pages(self, data: dict) -> None:
        self._save_json_setting(_FAILED_PAGES_KEY, data)

    # ------------------------------------------------------------ 失败计数（B01/B02）
    def _record_failed_page(self, module: str, tab: str, page: int, error: str) -> dict:
        """B01：记下失败页（page=0 表示连分页总数都拿不到），供下次补扫。"""
        entry = {"module": module, "tab": str(tab), "page": int(page), "error": str(error)[:200]}
        with self.lock:
            pages = list(self.job.get("failed_pages") or [])
            pages.append(entry)
            self.job["failed_pages"] = pages[-50:]
            self.job["page_failed"] = int(self.job.get("page_failed") or 0) + 1
        return entry

    def _record_failed_module(self, module: str, error: str) -> None:
        with self.lock:
            modules = list(self.job.get("failed_modules") or [])
            if module not in modules:
                modules.append(module)
            self.job["failed_modules"] = modules
        self._error(f"{MODULES.get(module, {}).get('label') or module} 扫描异常: {error}")

    def _record_detail_failure(self, drama_id: int, exc: Exception) -> None:
        with self.lock:
            self.job["detail_failed"] = int(self.job.get("detail_failed") or 0) + 1
        self._error(f"详情失败 #{drama_id}: {exc}")

    # ------------------------------------------------------------ B07：详情去重
    def _needs_detail(self, site_id: str) -> bool:
        """B07：只看详情是否已尝试过（detail_scraped_at）。

        db.need_detail 已同步为只看该字段（见 db.py），此处与之一致。
        """
        row = self.db.get_drama_by_site_id(site_id)
        if not row:
            return True
        return not _row_value(row, "detail_scraped_at", "")

    # ------------------------------------------------------------ B03：待处理自动下载
    def drop_pending_auto(self, drama_ids) -> int:
        """把指定影片从「待自动下载」里摘掉（删演员订阅时用）。"""
        ids = set()
        for value in drama_ids or []:
            try:
                ids.add(int(value))
            except (TypeError, ValueError):
                continue
        if not ids:
            return 0
        with self.lock:
            before = len(self._pending_auto)
            self._pending_auto.difference_update(ids)
            removed = before - len(self._pending_auto)
        if removed:
            self._save_pending_auto(self._pending_auto)
        return removed

    def _note_new_episodes(self, drama_id: int) -> None:
        """列表或详情发现新集/新条目时记入待处理，不依赖详情是否成功。"""
        with self.lock:
            self._pending_auto.add(int(drama_id))

    def _should_keep_pending(self, drama_id: int) -> bool:
        """分集表还是空的（详情未同步成功），且订阅要求自动下载时才保留待处理，
        下次扫描即使集数不变也要再试一次；其它情况不再保留，避免无意义复查。"""
        row = self.db.get_drama(drama_id)
        if not row or not int(_row_value(row, "total_ep", 0) or 0):
            return False
        if self.db.get_episodes(drama_id):
            return False
        subscription = self.db.get_subscription(drama_id)
        if subscription and subscription["enabled"] and subscription["auto_download"]:
            return True
        creator = self._creator_sub_for(row)
        return bool(creator and creator.get("enabled") and creator.get("auto_download"))

    def _process_pending_auto_downloads(self) -> int:
        """B03：独立于详情同步的待处理检查。只要扫描发现过新集就尝试触发，
        无论详情是否刷新/失败、details 开关是否关闭。"""
        with self.lock:
            pending = sorted(self._pending_auto)
        queued_total = 0
        remaining: set[int] = set()
        for index, drama_id in enumerate(pending):
            if self.cancel_event.is_set():
                remaining.update(pending[index:])
                break
            try:
                result = self._auto_download(drama_id)
                queued_total += int(result.get("queued") or 0)
                if result.get("queued"):
                    continue
                if self._should_keep_pending(drama_id):
                    remaining.add(drama_id)
            except Exception as exc:
                self._error(f"订阅自动下载失败 #{drama_id}: {exc}")
                if self._should_keep_pending(drama_id):
                    remaining.add(drama_id)
        with self.lock:
            self._pending_auto = set(remaining)
            self.job["auto_queued"] = int(self.job.get("auto_queued") or 0) + queued_total
        self._save_pending_auto(remaining)
        return queued_total

    # ------------------------------------------------------------ 扫描主流程
    def _run(self, modules: list[str], details: bool, max_pages: int | None,
             refresh: bool, scan_tab: str = "", incremental: bool = False) -> None:
        seen_detail_ids: set[int] = set()
        any_success = False
        try:
            # B03：载入上次遗留的待处理（集数不变时也能补触发）。
            with self.lock:
                self._pending_auto |= self._load_pending_auto()
            for module in modules:
                if self.cancel_event.is_set():
                    break
                token = set_group(module_group(module))
                try:
                    module_ok = self._scan_module(
                        module, details, max_pages, refresh, scan_tab, incremental,
                        seen_detail_ids,
                    )
                except Exception as exc:
                    # B02：非 ScrapeError 的异常也不中断后续模块。
                    self._record_failed_module(module, str(exc))
                    module_ok = False
                finally:
                    reset_group(token)
                any_success = any_success or module_ok
                if not self.cancel_event.is_set():
                    self._process_pending_auto_downloads()
            if self.cancel_event.is_set():
                self._save_pending_auto(set(self._pending_auto))
                self._finish("canceled", "扫描已停止，可到扫描历史继续")
            else:
                # 待处理已在每模块结束时处理过，这里不再重复触发一次
                #（否则“保留重试”的待处理会在同一轮内被重复尝试）。
                self._save_pending_auto(set(self._pending_auto))
                self._finish(*self._final_outcome(any_success))
        except Exception as exc:
            self._error(f"扫描异常: {exc}")
            self._finish("error", f"扫描异常: {exc}")

    def _final_outcome(self, any_success: bool) -> tuple[str, str]:
        """B02：最终状态与子项结果挂钩——全成功才 done，部分成功为 partial，
        一个列表页都没成功为 error。"""
        with self.lock:
            found = int(self.job.get("found") or 0)
            new_count = int(self.job.get("new_count") or 0)
            updated = int(self.job.get("updated_count") or 0)
            page_failed = int(self.job.get("page_failed") or 0)
            detail_failed = int(self.job.get("detail_failed") or 0)
            failed_modules = list(self.job.get("failed_modules") or [])
            failed_pages = list(self.job.get("failed_pages") or [])
        failures = page_failed + detail_failed + len(failed_modules)
        summary = (
            f"发现 {found} 部，新增 {new_count} 部，更新 {updated} 部"
        )
        if failures == 0:
            return "done", f"完成：{summary}"
        failed_bits = []
        if page_failed:
            pages = "、".join(
                f"{e.get('module')}/{e.get('tab')}第{e.get('page')}页" for e in failed_pages[:5]
            )
            failed_bits.append(f"{page_failed} 页失败（{pages}），下次扫描补扫")
        if detail_failed:
            failed_bits.append(f"{detail_failed} 个详情失败")
        if failed_modules:
            failed_bits.append(f"{len(failed_modules)} 个模块失败")
        if not any_success:
            return "error", f"扫描失败：{summary}；" + "；".join(failed_bits)
        return "partial", f"部分完成：{summary}；" + "；".join(failed_bits)

    def _scan_module(self, module: str, details: bool, max_pages: int | None,
                     refresh: bool, scan_tab: str, incremental: bool,
                     seen_detail_ids: set[int]) -> bool:
        label = MODULES[module]["label"]
        source = MODULES[module].get("source", "huangguo")
        scraper = self.scrapers.get(source)
        if scraper is None:
            # 配置态（未配采集器）：只记录错误，不计入失败模块——
            # 与“没有可采集的列表”同理，属于“无事可扫”而非“扫失败了”。
            self._error(f"{label} 未配置采集器")
            return False
        # B01：上次有失败页未补扫完时，本轮改全量扫，失败页随全量重访。
        recorded_failed = self._load_failed_pages().get(module) or []
        incr = bool(incremental) and self.db.has_full_scan(module)
        if recorded_failed:
            incr = False
        pages_limit = int(max_pages or 0)
        if incr:
            try:
                pages_limit = max(1, min(10, int(
                    self.settings.get("incremental_pages") or 1
                )))
            except (TypeError, ValueError):
                pages_limit = 1
        mode = "incremental" if incr else "full"
        tabs = TAB_VARIANTS.get(module, [("latest", "最近更新")])
        # 适配器可以动态提供列表（欧美影视 = 演员订阅）
        list_tabs = getattr(scraper, "list_tabs", None)
        if callable(list_tabs):
            tabs = list_tabs(module) or []
        if scan_tab:
            # 一个演员订阅可能展开成多个 tab（sub:1 标记 + sub:1:upload 上传），
            # 「立即采集这位博主」要把该订阅选中的列表全扫到。
            tabs = [(key, name) for key, name in tabs
                    if key == scan_tab or key.startswith(scan_tab + ":")]
        if not tabs:
            hint = "，先到「演员订阅」添加博主" if source in ("ph", "xh") else ""
            # 配置态（无订阅故无列表）：只记录错误，不计入失败模块，
            # 最终状态仍为 done（test_ph.py 现有用例要求该行为）。
            self._error(f"{label} 没有可采集的列表{hint}")
            return False
        self._update(module=module, module_label=label, message=f"读取「{label}」分页…")
        tab_pages: list[tuple[str, str, int]] = []
        for tab, tab_label in tabs:
            try:
                pages = scraper.page_count(module, tab)
            except Exception as exc:
                # B02：分页失败不丢弃整模块：只记失败并用第 1 页探测，
                # 其它列表照常扫；探测页失败也会记为失败页。
                self._error(f"{label} {tab_label} 分页失败: {exc}")
                self._record_failed_page(module, tab, 0, f"分页失败: {exc}")
                tab_pages.append((tab, tab_label, 1))
                continue
            if pages_limit:
                pages = min(pages, pages_limit)
            tab_pages.append((tab, tab_label, pages))
        total_pages = sum(p for _, _, p in tab_pages)
        self._update(
            pages=total_pages,
            done_pages=0,
            detail_total=0,
            detail_done=0,
            message=(
                f"采集「{label}」共 {total_pages} 页（{len(tab_pages)} 个列表）"
                + ("· 增量只扫最新页" if incr else "")
            ),
        )

        detail_ids: list[int] = []
        done_pages = 0
        module_failed_pages: list[dict] = []
        module_page_ok = False
        for tab, tab_label, pages in tab_pages:
            tab_new = 0
            # 站点翻页多为滑动窗口：首页只露出前若干页的链接（17 页
            # 的博主首页也只显示到第 10 页），总页数从首页拿不全。
            # 边采集边用当前页解析出的总页数扩展范围，走到真实末页。
            tab_seen: set[str] = set()
            page = 1
            while page <= pages:
                if self.cancel_event.is_set():
                    break
                self._update(
                    message=f"「{label} · {tab_label}」{page}/{pages} 页"
                )
                try:
                    cards, live_pages = scraper.fetch_listing_page(module, page, tab)
                except Exception as exc:
                    # B01/B02：单页失败只记失败页，继续下一页，不丢弃整模块。
                    self._error(f"{label} {tab_label} 第{page}页: {exc}")
                    entry = self._record_failed_page(module, tab, page, str(exc))
                    module_failed_pages.append(entry)
                    done_pages += 1
                    self._update(done_pages=done_pages)
                    page += 1
                    continue
                module_page_ok = True
                # 只有出现新卡片的页才扩展范围：越过末页后部分站点会把
                # 页码钳制回末页（卡片全是重复），据此终止翻页。
                fresh = any(
                    str(card.get("site_id") or "") not in tab_seen
                    for card in cards
                )
                tab_seen.update(
                    str(card["site_id"]) for card in cards if card.get("site_id")
                )
                if fresh and live_pages and int(live_pages) > pages:
                    target = int(live_pages)
                    if pages_limit:
                        target = min(target, pages_limit)
                    extra = target - pages
                    if extra > 0:
                        pages = target
                        with self.lock:
                            self.job["pages"] += extra
                # P1：改用页级原子写入口 upsert_cards_page()。以前逐条
                # upsert_card + except continue，外层事务照样提交半页；单条
                # 解析失败会让这一页处于「一半旧、一半新」的不可解释状态。
                # 现在先校验必填字段（坏卡跳过并记 error），其余卡片整页
                # 一个事务写入；数据库层失败则整页回滚并记失败页，下次补扫。
                valid_cards: list[dict] = []
                for card in cards:
                    missing = [key for key in ("site_id", "module", "title", "url")
                               if not str(card.get(key) or "").strip()]
                    if missing:
                        self._error(
                            f"写入卡片失败 {card.get('site_id') or '?'}: "
                            f"缺少必填字段 {','.join(missing)}"
                        )
                        continue
                    valid_cards.append(card)
                if cards and not valid_cards:
                    module_page_ok = False
                    entry = self._record_failed_page(
                        module, tab, page, "本页所有卡片都缺少必填字段"
                    )
                    module_failed_pages.append(entry)
                    done_pages += 1
                    self._update(done_pages=done_pages)
                    page += 1
                    continue
                try:
                    results = (
                        self.db.upsert_cards_page(valid_cards) if valid_cards else []
                    )
                except Exception as exc:
                    # 整页回滚：不能提交半页，记失败页供下次补扫。
                    module_page_ok = False
                    self._error(f"写入卡片失败 第{page}页: {exc}")
                    entry = self._record_failed_page(
                        module, tab, page, f"写入卡片失败: {exc}"
                    )
                    module_failed_pages.append(entry)
                    done_pages += 1
                    self._update(done_pages=done_pages)
                    page += 1
                    continue
                for card, (drama_id, is_new, has_update) in zip(valid_cards, results):
                    with self.lock:
                        self.job["found"] += 1
                        if is_new:
                            self.job["new_count"] += 1
                            tab_new += 1
                        if has_update:
                            self.job["updated_count"] += 1
                    if is_new or has_update:
                        # B03：列表发现新集即记入待处理，不等详情。
                        self._note_new_episodes(drama_id)
                    if details and (
                        is_new
                        or has_update
                        or refresh
                        or self._needs_detail(card["site_id"])
                    ) and (drama_id not in seen_detail_ids or has_update):
                        seen_detail_ids.add(drama_id)
                        detail_ids.append(drama_id)
                done_pages += 1
                self._update(done_pages=done_pages)
                page += 1
            if not self.cancel_event.is_set():
                self._mark_tab_scanned(scraper, module, tab, tab_new)
            if self.cancel_event.is_set():
                break

        if not self.cancel_event.is_set():
            # B01：有失败页就不标记全量；失败页持久化记录供下次补扫，
            # 本轮零失败则清掉该模块的历史失败页。
            failed_map = self._load_failed_pages()
            if module_failed_pages:
                merged = {
                    (str(e.get("tab")), int(e.get("page") or 0)): e
                    for e in (recorded_failed if isinstance(recorded_failed, list) else [])
                    if isinstance(e, dict)
                }
                for entry in module_failed_pages:
                    merged[(str(entry.get("tab")), int(entry.get("page") or 0))] = entry
                failed_map[module] = sorted(
                    merged.values(),
                    key=lambda e: (str(e.get("tab")), int(e.get("page") or 0)),
                )
            else:
                failed_map.pop(module, None)
            self._save_failed_pages(failed_map)
            scanned = sum(p for _, _, p in tab_pages)
            full_this_run = (not pages_limit and not scan_tab and not module_failed_pages)
            self.db.mark_scan(
                module, scanned, mode,
                full=full_this_run,
            )

        if details and detail_ids and not self.cancel_event.is_set():
            self._sync_details(label, detail_ids, refresh)
        return module_page_ok

    def _sync_details(self, label: str, detail_ids: list[int], refresh: bool) -> None:
        """详情同步：分批跑线程池；取消时尽快停，不再等整批跑完（B08）。"""
        detail_ids = list(dict.fromkeys(detail_ids))
        self._update(
            detail_total=len(detail_ids),
            detail_done=0,
            message=f"「{label}」同步详情 0/{len(detail_ids)}",
        )
        workers = max(1, min(12, self.settings.get_int(
            "scan_workers", 2, group=module_group(self.job.get("module") or "")
        )))
        # P0：整个详情同步只建一个线程池。以前每个 24 部的 chunk 都 new 一个，
        # 线程一波波生灭，每个线程都会懒建一条只读 SQLite 连接，十几万部剧
        # 能累积上千条连接（NAS 上先撞 fd 上限）。现在池内线程复用，任务
        # 结束时 worker 自己 close_thread_read_conn()，连接不会跟着线程死亡留下。
        executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="scan-detail")
        try:
            for chunk in _chunks(detail_ids, 24):
                if self.cancel_event.is_set():
                    break
                futures = {}
                for drama_id in chunk:
                    # B08：每提交一个详情前都检查取消标志。
                    if self.cancel_event.is_set():
                        break
                    futures[executor.submit(self._detail_one, drama_id, refresh)] = drama_id
                for future in as_completed(futures):
                    if self.cancel_event.is_set():
                        # B08：取消后不再等整批 24 个跑完。
                        executor.shutdown(wait=False, cancel_futures=True)
                        break
                    try:
                        future.result()
                    except Exception as exc:
                        self._record_detail_failure(futures[future], exc)
                    with self.lock:
                        self.job["detail_done"] += 1
                        self.job["message"] = (
                            f"「{label}」同步详情 "
                            f"{self.job['detail_done']}/{self.job['detail_total']}"
                        )
                if self.cancel_event.is_set():
                    break
        finally:
            # 取消时不等在跑的请求，直接放掉剩余任务；正常结束时等线程退出。
            executor.shutdown(wait=not self.cancel_event.is_set(), cancel_futures=True)

    def _detail_one(self, drama_id: int, refresh: bool) -> None:
        """详情同步 worker 入口：任务结束关掉本线程只读连接，避免连接随线程累积。"""
        try:
            self._detail_one_body(drama_id, refresh)
        finally:
            self.db.close_thread_read_conn()

    def _detail_one_body(self, drama_id: int, refresh: bool) -> None:
        if self.cancel_event.is_set():
            return
        row = self.db.get_drama(drama_id)
        if not row:
            return
        source = _row_value(row, "source", "huangguo") or "huangguo"
        scraper = self.scrapers.get(source) or self.scraper
        if scraper is None:
            raise RuntimeError(f"未配置站点采集器: {source}")
        token = set_group(module_group(str(_row_value(row, "module", "") or "")))
        try:
            detail = scraper.fetch_detail(str(row["site_id"]))
            if self.cancel_event.is_set():
                return
            try:
                ensure_avatars(scraper, detail)
            except Exception as exc:
                # 头像失败不判详情失败，只记录。
                self._error(f"头像同步失败 #{drama_id}: {exc}")
            _, has_update = self.db.apply_detail(str(row["site_id"]), detail, source=source)
            if has_update:
                with self.lock:
                    self.job["updated_count"] += 1
                # B03：详情发现新集也记入待处理，由统一检查触发自动下载。
                self._note_new_episodes(drama_id)
            if self.cancel_event.is_set():
                return
            if refresh or not _row_value(row, "cover_path", ""):
                try:
                    scraper.save_cover(str(row["site_id"]), detail.get("cover_url") or "")
                except Exception:
                    pass
            if self.cancel_event.is_set():
                return
            if self.translator is not None:
                try:
                    self.translator.maybe_translate_drama(drama_id)
                except Exception as exc:
                    # 翻译失败不判详情失败，只记录（B03：也不再阻塞自动下载）。
                    self._error(f"翻译失败 #{drama_id}: {exc}")
            # B03：自动下载不再挂在详情末尾，改为 _process_pending_auto_downloads
            # 在每模块结束 / 整轮结束时统一触发。
        finally:
            reset_group(token)

    def _mark_tab_scanned(self, scraper, module: str, tab: str, new_count: int) -> None:
        """演员订阅的列表扫完后回写统计（影片数 / 上次扫描）。"""
        creator_for_tab = getattr(scraper, "creator_for_tab", None)
        if not callable(creator_for_tab) or not str(tab).startswith("sub:"):
            return
        try:
            sub = creator_for_tab(tab)
            if not sub:
                return
            stats = self.db.creator_video_stats(
                str(sub.get("source") or "ph"), str(sub.get("creator_key") or "")
            )
            self.db.mark_creator_scanned(
                int(sub["id"]), int(new_count), int(stats.get("videos") or 0)
            )
        except Exception as exc:
            self._error(f"回写演员订阅统计失败 {tab}: {exc}")

    def _auto_download(self, drama_id: int) -> dict:
        """订阅自动下载（单部）。返回 {"queued": n, "attempted": bool}，
        供 B03 待处理检查判断是否保留重试。"""
        if self.downloads is None or self.cancel_event.is_set():
            return {"queued": 0, "attempted": False, "reason": "下载器未启用或已取消"}
        row = self.db.get_drama(drama_id)
        if not row:
            return {"queued": 0, "attempted": False, "reason": "剧集不存在"}
        if int(_row_value(row, "is_duplicate", 0) or 0) or self.db.is_tag_excluded(drama_id):
            return {"queued": 0, "attempted": False, "reason": "重复条目或标签排除"}
        drama_group = module_group(str(_row_value(row, "module", "") or ""))
        subscription = self.db.get_subscription(drama_id)
        if subscription and subscription["enabled"] and subscription["auto_download"]:
            quality = subscription["quality"] or self.settings.get("quality", group=drama_group)
            result = self.downloads.enqueue_new(drama_id, quality)
            if result.get("error"):
                return {"queued": 0, "attempted": True, "reason": str(result["error"])}
            if result.get("queued"):
                self.db.mark_subscription_auto(drama_id, result["queued"])
                self._update(message=f"订阅自动下载：新增 {result['queued']} 集")
            return {"queued": int(result.get("queued") or 0), "attempted": True}
        # 欧美影视：演员订阅（博主）驱动自动下载
        creator = self._creator_sub_for(row)
        if not creator or not creator.get("enabled") or not creator.get("auto_download"):
            return {"queued": 0, "attempted": False, "reason": "未订阅自动下载"}
        # 低于「自动下载最短时长」的影片跳过；手动下载不受影响
        if skip_short_video(self.settings, int(_row_value(row, "duration", 0) or 0)):
            return {"queued": 0, "attempted": False, "reason": "低于自动下载最短时长"}
        quality = str(creator.get("quality") or "") or self.settings.get("quality", group=drama_group)
        result = self.downloads.enqueue_new(drama_id, quality)
        if result.get("error"):
            return {"queued": 0, "attempted": True, "reason": str(result["error"])}
        if result.get("queued"):
            self.db.mark_creator_auto(int(creator["id"]), result["queued"])
            self._update(message=f"演员订阅自动下载：新增 {result['queued']} 部")
        return {"queued": int(result.get("queued") or 0), "attempted": True}

    def _creator_sub_for(self, row):
        source = str(_row_value(row, "source", "") or "")
        creator_key = str(_row_value(row, "creator_key", "") or "")
        if not source or not creator_key:
            return None
        return self.db.get_creator_sub_by_key(source, creator_key)

    def auto_download(self, drama_id: int) -> None:
        self._auto_download(drama_id)

    # ------------------------------------------------------------ B05：订阅下载
    def list_all_subscriptions(self, group: str = "", q: str = "") -> list[dict]:
        """B05：分页取全部订阅，不只取第一页 50 部。"""
        items: list[dict] = []
        seen: set[int] = set()
        page = 1
        while True:
            rows = self.db.list_subscriptions(group=group, page=page, per_page=100, q=q)
            if not rows:
                break
            for row in rows:
                drama_id = int(row.get("id") or 0)
                if drama_id and drama_id not in seen:
                    seen.add(drama_id)
                    items.append(row)
            if len(rows) < 100:
                break
            page += 1
        return items

    def download_subscriptions(self, group: str = "", ids: list[int] | None = None,
                               quality: str | None = None) -> dict:
        """B05：订阅批量下载（分页取全部）。返回汇总，失败计入 failed；
        供 api.py 的 /subscriptions/download 改为调用本方法（见汇报）。"""
        wanted = {int(i) for i in (ids or [])} if ids else None
        rows = self.list_all_subscriptions(group=group)
        if wanted is not None:
            rows = [row for row in rows if int(row.get("id") or 0) in wanted]
        queued = failed = skipped = 0
        errors: list[str] = []
        for row in rows:
            drama_id = int(row.get("id") or 0)
            if not row.get("sub_enabled") or not row.get("has_update"):
                skipped += 1
                continue
            if self.downloads is None:
                failed += 1
                errors.append(f"#{drama_id}: 下载器未启用")
                continue
            try:
                drama_group = module_group(str(row.get("module") or ""))
                q = quality or row.get("sub_quality") or self.settings.get("quality", group=drama_group)
                result = self.downloads.enqueue_new(drama_id, q)
                if result.get("error"):
                    failed += 1
                    errors.append(f"#{drama_id}: {result['error']}")
                    continue
                queued += int(result.get("queued") or 0)
            except Exception as exc:
                failed += 1
                errors.append(f"#{drama_id}: {exc}")
        return {
            "queued": queued, "failed": failed, "skipped": skipped,
            "total": len(rows), "errors": errors,
            "message": f"已加入队列 {queued} 集，跳过 {skipped} 部，失败 {failed} 部",
        }

    def ensure_episodes_for_download(self, drama_id: int) -> tuple[bool, str]:
        """B05：单部“立即下载”前先补分集。分集表完整且详情已同步过则直接返回；
        否则抓一次详情补分集；补完仍为空时返回明确原因，不静默入队 0 集。"""
        row = self.db.get_drama(drama_id)
        if not row:
            return False, "剧集不存在"
        episodes = self.db.get_episodes(drama_id)
        total = int(_row_value(row, "total_ep", 0) or 0)
        if episodes and len(episodes) >= total and _row_value(row, "detail_scraped_at", ""):
            return True, ""
        source = _row_value(row, "source", "huangguo") or "huangguo"
        scraper = self.scrapers.get(source) or self.scraper
        if scraper is None:
            return False, f"未配置站点采集器: {source}"
        token = set_group(module_group(str(_row_value(row, "module", "") or "")))
        try:
            detail = scraper.fetch_detail(str(row["site_id"]))
            try:
                ensure_avatars(scraper, detail)
            except Exception:
                pass
            self.db.apply_detail(str(row["site_id"]), detail, source=source)
            if not _row_value(row, "cover_path", ""):
                try:
                    scraper.save_cover(str(row["site_id"]), detail.get("cover_url") or "")
                except Exception:
                    pass
        except Exception as exc:
            return False, f"同步详情失败: {exc}"
        finally:
            reset_group(token)
        if not self.db.get_episodes(drama_id):
            return False, "该剧暂无分集（站点未返回分集），未加入下载队列"
        return True, ""

    def download_subscription_now(self, drama_id: int, quality: str | None = None) -> dict:
        """B05：单部订阅“立即下载”：先补分集再入队；分集为空时明确提示。"""
        row = self.db.get_drama(drama_id)
        if not row:
            return {"queued": 0, "ok": False, "message": "剧集不存在"}
        subscription = self.db.get_subscription(drama_id)
        if not subscription:
            return {"queued": 0, "ok": False, "message": "尚未订阅该剧"}
        ok, message = self.ensure_episodes_for_download(drama_id)
        if not ok:
            return {"queued": 0, "ok": False, "message": message}
        if self.downloads is None:
            return {"queued": 0, "ok": False, "message": "下载器未启用"}
        drama_group = module_group(str(_row_value(row, "module", "") or ""))
        q = quality or subscription["quality"] or self.settings.get("quality", group=drama_group)
        try:
            result = self.downloads.enqueue_new(drama_id, q)
        except Exception as exc:
            return {"queued": 0, "ok": False, "message": f"入队失败: {exc}"}
        if result.get("error"):
            return {"queued": 0, "ok": False, "message": str(result["error"])}
        queued = int(result.get("queued") or 0)
        if queued == 0:
            return {"queued": 0, "ok": False,
                    "message": "没有可下载的新集（分集均已下载或已在队列中）"}
        return {"queued": queued, "ok": True, "message": f"已加入队列 {queued} 集"}

    # ------------------------------------------------------------ B06：批量操作
    def download_batch(self, drama_ids: list[int], action: str = "download_new",
                       quality: str | None = None, force: bool = False) -> dict:
        """B06：批量下载——逐部捕获失败并计入 failed（含磁盘不足等入队错误），
        不再静默跳过；汇总数字与实际一致。供 api.py 批量下载入口调用。"""
        if action not in ("download", "download_new"):
            raise ValueError(f"未知的批量下载操作: {action}")
        queued = skipped = failed = 0
        errors: list[str] = []
        for drama_id in [int(i) for i in drama_ids]:
            ok, message = self.ensure_episodes_for_download(drama_id)
            if not ok:
                failed += 1
                errors.append(f"#{drama_id}: {message}")
                continue
            if self.downloads is None:
                failed += 1
                errors.append(f"#{drama_id}: 下载器未启用")
                continue
            row = self.db.get_drama(drama_id)
            drama_group = module_group(str(_row_value(row, "module", "") or "")) if row else ""
            q = quality or self.settings.get("quality", group=drama_group)
            try:
                if action == "download_new":
                    result = self.downloads.enqueue_new(drama_id, q, force=force)
                else:
                    result = self.downloads.enqueue_all(drama_id, q, force=force)
            except Exception as exc:
                failed += 1
                errors.append(f"#{drama_id}: {exc}")
                continue
            if result.get("error"):
                failed += 1
                errors.append(f"#{drama_id}: {result['error']}")
                continue
            queued += int(result.get("queued") or 0)
            skipped += int(result.get("skipped") or 0)
        return {
            "queued": queued, "skipped": skipped, "failed": failed,
            "errors": errors,
            "message": f"批量加入 {queued} 集，跳过 {skipped} 集，失败 {failed} 部",
        }

    def start_batch_detail(self, drama_ids: list[int]) -> tuple[bool, str]:
        """B06：批量同步详情——复用 ScanManager 的任务记录/进度/取消：
        建 scan_runs 记录、复用 job 状态与 cancel()，已有任务在跑时拒绝，
        重复点击不并发跑多份。"""
        ids = list(dict.fromkeys(int(i) for i in drama_ids))
        if not ids:
            return False, "没有选择剧集"
        with self.lock:
            if self.job.get("state") == "running":
                return False, "已有扫描任务在进行中"
            modules: list[str] = []
            for drama_id in ids:
                row = self.db.get_drama(drama_id)
                module = str(_row_value(row, "module", "") or "") if row else ""
                if module and module not in modules:
                    modules.append(module)
            run_id = self.db.create_scan_run(modules, True, None, False, 0, "", incremental=False)
            self.cancel_event.clear()
            self.job = self._idle()
            self.job.update(
                {
                    "state": "running",
                    "modules": modules,
                    "module": modules[0] if modules else "",
                    "module_label": "批量同步详情",
                    "message": f"批量同步详情 0/{len(ids)}",
                    "started_at": now_str(),
                    "run_id": run_id,
                    "mode": "batch-detail",
                    "detail_total": len(ids),
                }
            )
            self.thread = threading.Thread(
                target=self._run_batch_detail, args=(ids,), name="batch-scan", daemon=True,
            )
            self.thread.start()
        return True, f"已开始同步 {len(ids)} 部剧集"

    def batch_detail_status(self) -> dict:
        """B06：批量同步详情的可查询任务状态（与 status() 同源）。"""
        return self.status()

    def _run_batch_detail(self, ids: list[int]) -> None:
        failed = 0
        try:
            for drama_id in ids:
                if self.cancel_event.is_set():
                    break
                try:
                    self._detail_one(drama_id, refresh=False)
                except Exception as exc:
                    failed += 1
                    self._record_detail_failure(drama_id, exc)
                with self.lock:
                    self.job["detail_done"] += 1
                    self.job["message"] = (
                        f"批量同步详情 {self.job['detail_done']}/{self.job['detail_total']}"
                    )
            if self.cancel_event.is_set():
                self._save_pending_auto(set(self._pending_auto))
                self._finish("canceled", "批量同步已停止")
            else:
                self._process_pending_auto_downloads()
                done = int(self.job.get("detail_done") or 0)
                if failed:
                    self._finish("partial", f"批量同步详情：成功 {done - failed} 部，失败 {failed} 部")
                else:
                    self._finish("done", f"批量同步详情完成：{done} 部")
        except Exception as exc:
            self._error(f"批量同步异常: {exc}")
            self._finish("error", f"批量同步异常: {exc}")
