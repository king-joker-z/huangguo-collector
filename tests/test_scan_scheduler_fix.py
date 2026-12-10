"""扫描与定时任务修复回归测试（B01-B08 / C01-C06，见审计文档 B、C 两节）。"""
import tempfile
import threading
import time
import unittest
from pathlib import Path

from app.db import Database
from app.scan import ScanManager
from app.scraper import ScrapeError
from app.scheduler import Scheduler
from app.settings import Settings


# --------------------------------------------------------------------- 假对象
class FakeScraper:
    """可配置失败点的列表/详情采集器。"""

    def __init__(self, pages=3, cards=None, fail_pages=None, fail_page_count=False,
                 detail=None, detail_fail_ids=None, detail_sleep=0.0,
                 fail_modules=None):
        self.total_pages = pages
        self.cards = cards  # {page: [card, ...]}，默认每页 1 张
        self.fail_pages = fail_pages or {}  # {page: 异常}
        self.fail_page_count = fail_page_count
        self.detail = detail  # dict 或 callable(site_id) -> dict
        self.detail_fail_ids = set(detail_fail_ids or [])
        self.detail_sleep = detail_sleep
        self.fail_modules = set(fail_modules or [])
        self.fetched: list[int] = []
        self.detail_calls: list[str] = []

    def page_count(self, module, tab):
        if self.fail_page_count:
            raise RuntimeError("page_count boom")
        return self.total_pages

    def fetch_listing_page(self, module, page, tab):
        self.fetched.append(page)
        if module in self.fail_modules:
            raise ValueError(f"列表失败 {module}")
        if page in self.fail_pages:
            raise self.fail_pages[page]
        if self.cards is not None:
            return list(self.cards.get(page, [])), 0
        return [{
            "site_id": f"s{page}", "module": module,
            "title": f"剧{page}", "url": f"https://example.test/s{page}",
            "total_ep": 1,
        }], 0

    def fetch_detail(self, site_id):
        self.detail_calls.append(site_id)
        if self.detail_sleep:
            time.sleep(self.detail_sleep)
        if site_id in self.detail_fail_ids:
            raise ScrapeError(f"详情失败 {site_id}")
        if callable(self.detail):
            return self.detail(site_id)
        base = dict(self.detail or {})
        base.setdefault("site_id", site_id)
        base.setdefault("title", f"剧{site_id}")
        base.setdefault("description", "")
        base.setdefault("total_ep", 1)
        base.setdefault("episodes", [])
        base.setdefault("actors", [])
        return base

    def save_cover(self, site_id, url):
        return ""


class FakeDownloads:
    def __init__(self, queued=1, fail_ids=None):
        self.queued = queued
        self.fail_ids = set(fail_ids or [])
        self.calls: list[int] = []
        self.all_calls: list[int] = []

    def enqueue_new(self, drama_id, quality=None, force=False):
        self.calls.append(int(drama_id))
        if int(drama_id) in self.fail_ids:
            raise OSError("磁盘空间不足，无法入队")
        return {"queued": self.queued, "skipped": 0}

    def enqueue_all(self, drama_id, quality=None, force=False):
        self.all_calls.append(int(drama_id))
        if int(drama_id) in self.fail_ids:
            raise OSError("磁盘空间不足，无法入队")
        return {"queued": self.queued, "skipped": 0}


class FakeScan:
    """调度器测试用：start() 可在真实 DB 里建运行记录并按需结束它。"""

    def __init__(self, db=None):
        self.db = db
        self.results: list[tuple[bool, str]] = []
        self.starts: list[list[str]] = []
        self.state = {"state": "idle", "run_id": 0}
        self.last_run_id = 0

    def status(self):
        return dict(self.state)

    def start(self, modules, details=True, refresh=False, incremental=True):
        self.starts.append(list(modules))
        ok, message = self.results.pop(0) if self.results else (True, "started")
        if ok and self.db is not None:
            run_id = self.db.create_scan_run(
                list(modules), details, None, refresh, 0, "", incremental=incremental)
            self.last_run_id = run_id
            self.state = {"state": "running", "run_id": run_id}
        return ok, message

    def finish_last(self, state="done", message="完成"):
        if self.db is not None and self.last_run_id:
            self.db.finish_scan_run(self.last_run_id, state, 1, 1, 0, message)


def _photo_job(state="idle", **overrides):
    job = {"state": state, "message": "", "total": 0, "done": 0, "failed": 0,
           "found": 0, "new": 0, "errors": [], "started_at": ""}
    job.update(overrides)
    return job


class FakePhotos:
    def __init__(self, busy=False):
        self._busy = busy
        self.starts: list[dict] = []
        self.jobs = {
            "scan": _photo_job(), "collect": _photo_job(),
            "tag": _photo_job(), "merge": _photo_job(),
        }

    def busy(self):
        return self._busy

    def status(self):
        return {key: dict(job) for key, job in self.jobs.items()}

    def schedule_message(self):
        return ""

    def start_scan(self, **kwargs):
        self.starts.append(dict(kwargs))
        self.jobs["scan"] = _photo_job(
            "running", started_at="2026-12-10 10:00:00", message="写真扫描中")
        return True, "started"


# --------------------------------------------------------------------- 基类
class ScanFixBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = Database(self.root / "test.db")
        self.settings = Settings(self.db)
        self.settings.update({"download_root": str(self.root / "lib"), "write_nfo": "0"})
        self.settings.reload()

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def _card(self, site_id, total_ep=1, module="original"):
        return {"site_id": site_id, "module": module, "title": f"剧{site_id}",
                "url": f"https://example.test/{site_id}", "total_ep": total_ep}

    def _detail(self, site_id, total_ep=1, description="", episodes=None):
        return {"site_id": site_id, "title": f"剧{site_id}", "description": description,
                "total_ep": total_ep, "episodes": episodes or [], "actors": []}

    def _run_scan(self, scraper, downloads=None, modules=None, **kwargs):
        scan = ScanManager(self.db, self.settings, {"huangguo": scraper},
                           downloads=downloads)
        kwargs.setdefault("details", True)
        started, message = scan.start(modules or ["original"], **kwargs)
        self.assertTrue(started, message)
        scan.thread.join(timeout=60)
        self.assertFalse(scan.thread.is_alive(), "扫描线程未在 60s 内结束")
        return scan

    def _make_drama(self, site_id, total_ep=1, episodes=None):
        drama_id, _, _ = self.db.upsert_card(self._card(site_id, total_ep))
        if episodes is not None:
            self.db.apply_detail(site_id, self._detail(site_id, total_ep, episodes=episodes))
        return drama_id


# --------------------------------------------------------------------- B01/B02
class ScanFailureStateTests(ScanFixBase):
    def test_b01_failed_page_not_marked_full_and_retried_next_run(self):
        scraper = FakeScraper(
            pages=3, fail_pages={2: ScrapeError("第2页 502")})
        scan = self._run_scan(scraper)
        status = scan.status()
        self.assertEqual(status["state"], "partial")
        self.assertEqual(status["page_failed"], 1)
        self.assertEqual([e["page"] for e in status["failed_pages"]], [2])
        self.assertFalse(self.db.has_full_scan("original"))
        run = self.db.get_scan_run(status["run_id"])
        self.assertEqual(run["state"], "partial")
        # 第 2 页的条目本轮没入库；修好后重扫应补扫并标记全量。
        scraper.fail_pages = {}
        fetched_before = len(scraper.fetched)
        scan2 = self._run_scan(scraper)
        self.assertEqual(scan2.status()["state"], "done")
        self.assertEqual(scraper.fetched[fetched_before:], [1, 2, 3])
        self.assertTrue(self.db.has_full_scan("original"))
        self.assertEqual(scan2.status()["failed_pages"], [])

    def test_b02_detail_failures_are_partial_not_done(self):
        cards = {1: [self._card("a", 1), self._card("b", 1)]}
        scraper = FakeScraper(pages=1, cards=cards, detail_fail_ids={"b"})
        scan = self._run_scan(scraper)
        status = scan.status()
        self.assertEqual(status["state"], "partial")
        self.assertEqual(status["detail_failed"], 1)
        self.assertEqual(status["detail_done"], 2)
        run = self.db.get_scan_run(status["run_id"])
        self.assertEqual(run["state"], "partial")

    def test_b02_non_scrape_error_does_not_abort_other_modules(self):
        scraper = FakeScraper(pages=1, fail_modules={"original"})
        scraper.cards = None  # 默认每页 1 张卡
        scan = self._run_scan(scraper, modules=["original", "duanju"])
        self.assertEqual(scan.status()["state"], "partial")
        self.assertIsNotNone(self.db.get_drama_by_site_id("s1"))
        # original 模块的页失败记在 failed_pages 里，duanju 仍被扫到。
        self.assertTrue(any(
            entry["module"] == "original"
            for entry in scan.status()["failed_pages"]
        ))

    def test_b02_page_count_failure_falls_back_to_probe(self):
        scraper = FakeScraper(pages=3, fail_page_count=True)
        scan = self._run_scan(scraper)
        # 分页接口失败不丢弃整模块：第 1 页探测仍抓到卡片，最终为 partial。
        self.assertEqual(scan.status()["state"], "partial")
        self.assertEqual(scan.status()["found"], 1)
        self.assertEqual([e["page"] for e in scan.status()["failed_pages"]], [0])


# --------------------------------------------------------------------- B03
class SubscriptionAutoDownloadTests(ScanFixBase):
    def test_b03_detail_failure_still_triggers_auto_download(self):
        drama_id = self._make_drama("sub1", total_ep=1)
        self.db.set_subscription(drama_id, True, "hevc", True)
        downloads = FakeDownloads(queued=2)
        scraper = FakeScraper(
            pages=1, cards={1: [self._card("sub1", 3)]},
            detail_fail_ids={"sub1"})
        scan = self._run_scan(scraper, downloads=downloads)
        self.assertEqual(scan.status()["detail_failed"], 1)
        self.assertEqual(downloads.calls, [drama_id])

    def test_b03_details_off_still_triggers_auto_download(self):
        drama_id = self._make_drama("sub2", total_ep=1)
        self.db.set_subscription(drama_id, True, "hevc", True)
        downloads = FakeDownloads(queued=1)
        scraper = FakeScraper(pages=1, cards={1: [self._card("sub2", 2)]})
        self._run_scan(scraper, downloads=downloads, details=False)
        self.assertEqual(downloads.calls, [drama_id])

    def test_b03_missed_trigger_retried_next_scan_without_episode_change(self):
        drama_id = self._make_drama("sub3", total_ep=1)
        self.db.set_subscription(drama_id, True, "hevc", True)
        downloads = FakeDownloads(queued=0)  # 首轮入队 0 集（分集未同步）
        scraper = FakeScraper(
            pages=1, cards={1: [self._card("sub3", 3)]},
            detail_fail_ids={"sub3"})
        self._run_scan(scraper, downloads=downloads)
        self.assertEqual(downloads.calls, [drama_id])
        pending = self.db.get_settings().get("scan_pending_auto_download") or ""
        self.assertIn(str(drama_id), pending)
        # 下次扫描集数不变（仍是 3 集），待处理应再次触发。
        scan2 = ScanManager(self.db, self.settings, {"huangguo": scraper},
                            downloads=downloads)
        started, _ = scan2.start(["original"], details=True)
        self.assertTrue(started)
        scan2.thread.join(timeout=60)
        self.assertEqual(downloads.calls, [drama_id, drama_id])


# --------------------------------------------------------------------- B05/B06
class SubscriptionDownloadTests(ScanFixBase):
    def _make_subscriptions(self, count, with_update=True):
        ids = []
        for index in range(count):
            site_id = f"sub{index}"
            drama_id, _, _ = self.db.upsert_card(self._card(site_id, 1))
            if with_update:
                self.db.upsert_card(self._card(site_id, 2))
            self.db.set_subscription(drama_id, True, "hevc", True)
            ids.append(drama_id)
        return ids

    def test_b05_list_all_subscriptions_pages_beyond_first_50(self):
        ids = self._make_subscriptions(60)
        scan = ScanManager(self.db, self.settings, {"huangguo": FakeScraper()})
        rows = scan.list_all_subscriptions()
        self.assertEqual(len(rows), 60)
        self.assertEqual({int(r["id"]) for r in rows}, set(ids))

    def test_b05_batch_download_counts_failures(self):
        ids = self._make_subscriptions(3)
        downloads = FakeDownloads(queued=2, fail_ids={ids[1]})
        scan = ScanManager(self.db, self.settings, {"huangguo": FakeScraper()},
                           downloads=downloads)
        result = scan.download_subscriptions()
        self.assertEqual(result["queued"], 4)
        self.assertEqual(result["failed"], 1)
        self.assertEqual(len(result["errors"]), 1)
        self.assertIn("磁盘空间不足", result["errors"][0])

    def test_b05_single_download_empty_episodes_gives_clear_message(self):
        drama_id = self._make_drama("empty1", total_ep=0)
        self.db.set_subscription(drama_id, True, "hevc", True)
        scraper = FakeScraper(detail={"episodes": [], "total_ep": 0})
        scan = ScanManager(self.db, self.settings, {"huangguo": scraper},
                           downloads=FakeDownloads())
        result = scan.download_subscription_now(drama_id)
        self.assertFalse(result["ok"])
        self.assertEqual(result["queued"], 0)
        self.assertIn("暂无分集", result["message"])

    def test_b05_single_download_refills_episodes_first(self):
        drama_id = self._make_drama("fill1", total_ep=2)
        self.db.set_subscription(drama_id, True, "hevc", True)
        episodes = [{"ep": 1, "title": "第1集"}, {"ep": 2, "title": "第2集"}]
        scraper = FakeScraper(detail=lambda sid: self._detail(sid, 2, episodes=episodes))
        downloads = FakeDownloads(queued=2)
        scan = ScanManager(self.db, self.settings, {"huangguo": scraper},
                           downloads=downloads)
        result = scan.download_subscription_now(drama_id)
        self.assertTrue(result["ok"])
        self.assertEqual(result["queued"], 2)
        self.assertEqual(len(self.db.get_episodes(drama_id)), 2)

    def test_b06_batch_download_counts_disk_errors(self):
        ids = []
        for index in range(3):
            site_id = f"batch{index}"
            drama_id = self._make_drama(
                site_id, total_ep=2,
                episodes=[{"ep": 1, "title": "第1集"}, {"ep": 2, "title": "第2集"}])
            ids.append(drama_id)
        downloads = FakeDownloads(queued=2, fail_ids={ids[1]})
        scan = ScanManager(self.db, self.settings, {"huangguo": FakeScraper()},
                           downloads=downloads)
        result = scan.download_batch(ids, action="download_new")
        self.assertEqual(result["queued"], 4)
        self.assertEqual(result["failed"], 1)
        self.assertIn("磁盘空间不足", result["errors"][0])

    def test_b06_batch_detail_is_tracked_and_rejects_concurrent_run(self):
        def slow_detail(site_id):
            if site_id == "slow1":
                time.sleep(0.6)
            if site_id == "slow2":
                raise ScrapeError("详情失败 slow2")
            return self._detail(site_id, 1)

        for site_id in ("slow1", "slow2"):
            self._make_drama(site_id, total_ep=1)
        scraper = FakeScraper(detail=slow_detail)
        scan = ScanManager(self.db, self.settings, {"huangguo": scraper})
        ids = [self.db.get_drama_by_site_id(s)["id"] for s in ("slow1", "slow2")]
        started, _ = scan.start_batch_detail(ids)
        self.assertTrue(started)
        # 重复点击不并发跑多份。
        started2, message2 = scan.start_batch_detail(ids)
        self.assertFalse(started2)
        self.assertIn("进行中", message2)
        scan.thread.join(timeout=60)
        status = scan.batch_detail_status()
        self.assertEqual(status["state"], "partial")
        self.assertEqual(status["detail_total"], 2)
        self.assertEqual(status["detail_done"], 2)
        self.assertEqual(status["detail_failed"], 1)
        run = self.db.get_scan_run(status["run_id"])
        self.assertEqual(run["state"], "partial")


# --------------------------------------------------------------------- B07/B08
class DetailRetryTests(ScanFixBase):
    def test_b07_empty_description_not_refetched_every_scan(self):
        scraper = FakeScraper(pages=1)
        self._run_scan(scraper)
        self.assertEqual(len(scraper.detail_calls), 1)
        self._run_scan(scraper)
        self.assertEqual(len(scraper.detail_calls), 1)

    def test_b08_cancel_stops_detail_batch_quickly(self):
        self.settings.update({"scan_workers": "1"})
        self.settings.reload()
        cards = {page: [self._card(f"c{page}-{i}", 1) for i in range(10)]
                 for page in (1, 2, 3)}
        scraper = FakeScraper(pages=3, cards=cards, detail_sleep=1.0)
        scan = ScanManager(self.db, self.settings, {"huangguo": scraper})
        started, _ = scan.start(["original"], details=True)
        self.assertTrue(started)
        deadline = time.time() + 15
        while time.time() < deadline and scan.status()["detail_total"] == 0:
            time.sleep(0.1)
        self.assertGreater(scan.status()["detail_total"], 0)
        time.sleep(0.3)
        scan.cancel()
        scan.thread.join(timeout=10)
        self.assertFalse(scan.thread.is_alive(), "取消后扫描线程应在 10s 内退出")
        status = scan.status()
        self.assertEqual(status["state"], "canceled")
        self.assertLess(status["detail_done"], 30)


# --------------------------------------------------------------------- 调度器
class SchedulerFixBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = Database(self.root / "test.db")
        self.settings = Settings(self.db)
        self.settings.update({"download_root": str(self.root / "lib"), "write_nfo": "0"})
        self.settings.reload()

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def _due_schedule(self, name, modules, time_text="03:00", next_run="2020-01-01 03:00:00"):
        return self.db.create_schedule(
            name, time_text, [0, 1, 2, 3, 4, 5, 6], modules, True, True, next_run)

    def _scheduler(self, scan=None, photos=None):
        return Scheduler(self.db, self.settings, scan=scan, photos=photos)


class SchedulerC01Tests(SchedulerFixBase):
    def test_c01_failed_start_does_not_block_later_due_schedules(self):
        first = self._due_schedule("任务1", ["original"])
        second = self._due_schedule("任务2", ["duanju"])
        scan = FakeScan(self.db)
        scan.results = [(False, "扫描被占用"), (True, "started")]
        scheduler = self._scheduler(scan=scan)
        scheduler.tick()
        first_row = self.db.get_schedule(first)
        self.assertEqual(first_row["last_status"], "error")
        self.assertIn("启动失败", first_row["last_message"])
        # 失败任务的下次执行时间已推进，不再是过期时间。
        self.assertNotEqual(first_row["next_run_at"], "2020-01-01 03:00:00")
        second_row = self.db.get_schedule(second)
        self.assertEqual(second_row["last_status"], "running")
        self.assertEqual(len(scan.starts), 2)


class SchedulerC02Tests(SchedulerFixBase):
    def test_c02_drama_scan_busy_does_not_block_photo_schedule(self):
        drama = self._due_schedule("剧集任务", ["original"])
        photo = self._due_schedule("写真任务", ["xr"])
        scan = FakeScan(self.db)
        scan.state = {"state": "running", "run_id": 0}
        photos = FakePhotos(busy=False)
        scheduler = self._scheduler(scan=scan, photos=photos)
        scheduler.tick()
        self.assertEqual(len(photos.starts), 1)
        self.assertEqual(self.db.get_schedule(drama)["last_status"], "跳过")

    def test_c02_photo_busy_does_not_block_drama_schedule(self):
        drama = self._due_schedule("剧集任务", ["original"])
        photo = self._due_schedule("写真任务", ["xr"])
        scan = FakeScan(self.db)
        photos = FakePhotos(busy=True)
        scheduler = self._scheduler(scan=scan, photos=photos)
        scheduler.tick()
        self.assertEqual(len(scan.starts), 1)
        scheduler.tick()
        self.assertEqual(self.db.get_schedule(photo)["last_status"], "跳过")


class SchedulerC03Tests(SchedulerFixBase):
    def test_c03_run_now_does_not_move_next_run_or_clobber_tracking(self):
        schedule_id = self.db.create_schedule(
            "定时任务", "03:00", [0, 1, 2, 3, 4, 5, 6], ["original"],
            True, True, "2030-01-01 03:00:00")
        scan = FakeScan(self.db)
        scheduler = self._scheduler(scan=scan)
        scheduler._track(999, {"kind": "scan", "run_id": None, "manual": False})
        started, _ = scheduler.run_now(schedule_id)
        self.assertTrue(started)
        row = self.db.get_schedule(schedule_id)
        self.assertEqual(row["next_run_at"], "2030-01-01 03:00:00")
        self.assertEqual(row["last_status"], "running")
        # 正在跟踪的其它任务未被顶替，手动执行另记一条。
        self.assertIn(999, scheduler._tracked)
        self.assertIn(schedule_id, scheduler._tracked)
        self.assertEqual(scheduler.active_schedule_id, 999)


class SchedulerC04Tests(SchedulerFixBase):
    def test_c04_scheduled_result_comes_from_own_run_record(self):
        schedule_id = self._due_schedule("定时任务", ["original"])
        scan = FakeScan(self.db)
        scheduler = self._scheduler(scan=scan)
        scheduler.tick()
        self.assertEqual(self.db.get_schedule(schedule_id)["last_status"], "running")
        # 定时扫描已结束（运行记录为 done），随后用户手动启动了新扫描且失败。
        scan.finish_last("done", "完成：发现 1 部")
        scan.state = {"state": "error", "run_id": 9999}
        scheduler.tick()
        row = self.db.get_schedule(schedule_id)
        self.assertEqual(row["last_status"], "done")
        self.assertIn("发现 1 部", row["last_message"])
        # 之后的手动扫描不再回写到定时记录。
        scheduler.tick()
        self.assertEqual(self.db.get_schedule(schedule_id)["last_status"], "done")


class SchedulerC05Tests(SchedulerFixBase):
    def test_c05_missed_run_marked_and_made_up_on_next_tick(self):
        schedule_id = self._due_schedule("定时任务", ["original"])
        scan = FakeScan(self.db)
        scheduler = self._scheduler(scan=scan)
        scheduler._bootstrap()
        row = self.db.get_schedule(schedule_id)
        self.assertEqual(row["last_status"], "已错过")
        self.assertEqual(row["next_run_at"], "2020-01-01 03:00:00")
        scheduler.tick()
        row = self.db.get_schedule(schedule_id)
        self.assertEqual(row["last_status"], "running")
        self.assertNotEqual(row["next_run_at"], "2020-01-01 03:00:00")

    def test_c05_disabled_schedule_not_marked_missed(self):
        schedule_id = self.db.create_schedule(
            "已停用", "03:00", [0, 1, 2, 3, 4, 5, 6], ["original"],
            True, False, "2020-01-01 03:00:00")
        scheduler = self._scheduler(scan=FakeScan(self.db))
        scheduler._bootstrap()
        self.assertNotEqual(self.db.get_schedule(schedule_id)["last_status"], "已错过")

    def test_c05_backup_failure_recorded_and_exposed(self):
        scheduler = self._scheduler(scan=FakeScan(self.db))
        scheduler._record_backup_failure("磁盘满了，无法写入快照")
        status = dict(scheduler.backup_status)
        self.assertEqual(status["state"], "error")
        self.assertEqual(status["failures"], 1)
        self.assertIn("磁盘满了", status["last_error"])
        self.assertIn("磁盘满了",
                      self.db.get_settings().get("scheduler_backup_last_error") or "")
        self.assertEqual(scheduler.status()["backup"]["state"], "error")
        scheduler._record_backup_success()
        self.assertEqual(scheduler.backup_status["state"], "ok")
        self.assertEqual(scheduler.backup_status["failures"], 0)


class SchedulerC06Tests(SchedulerFixBase):
    def test_c06_merge_failure_is_not_done(self):
        photos = FakePhotos(busy=False)
        photos.jobs["scan"] = _photo_job("done", found=2, new=2, done=1)
        photos.jobs["collect"] = _photo_job("done", done=2, failed=0)
        photos.jobs["tag"] = _photo_job("done", done=1)
        photos.jobs["merge"] = _photo_job("done", done=0, failed=1,
                                          errors=["#7: 合并失败"])
        scheduler = self._scheduler(photos=photos)
        busy, state, message = scheduler._photo_status()
        self.assertFalse(busy)
        self.assertEqual(state, "error")
        self.assertIn("合并", message)

    def test_c06_partial_collect_failure_is_partial(self):
        photos = FakePhotos(busy=False)
        photos.jobs["scan"] = _photo_job("done", found=3, new=3, done=1)
        photos.jobs["collect"] = _photo_job("done", done=2, failed=1,
                                           errors=["#8: 下载失败"])
        photos.jobs["tag"] = _photo_job("done", done=1)
        photos.jobs["merge"] = _photo_job("done", done=1, failed=0)
        scheduler = self._scheduler(photos=photos)
        _, state, _ = scheduler._photo_status()
        self.assertEqual(state, "partial")

    def test_c06_all_categories_failed_is_error(self):
        photos = FakePhotos(busy=False)
        photos.jobs["scan"] = _photo_job("done", found=0, new=0, done=3,
                                         errors=["分类A：限流", "分类B：限流"])
        scheduler = self._scheduler(photos=photos)
        _, state, _ = scheduler._photo_status()
        self.assertEqual(state, "error")

    def test_c06_clean_run_is_done_and_written_back(self):
        schedule_id = self._due_schedule("写真任务", ["xr"])
        photos = FakePhotos(busy=False)
        photos.jobs["scan"] = _photo_job("done", found=1, new=1, done=1)
        photos.jobs["collect"] = _photo_job("done", done=1)
        photos.jobs["tag"] = _photo_job("done", done=1)
        photos.jobs["merge"] = _photo_job("done", done=1)
        scheduler = self._scheduler(scan=FakeScan(self.db), photos=photos)
        scheduler.tick()
        self.assertEqual(len(photos.starts), 1)
        # 合并失败后，下一轮 tick 不得把定时记录写成 done。
        photos.jobs["merge"] = _photo_job("done", done=0, failed=1,
                                          errors=["#9: 合并失败"])
        scheduler.tick()
        self.assertEqual(self.db.get_schedule(schedule_id)["last_status"], "error")


if __name__ == "__main__":
    unittest.main()
