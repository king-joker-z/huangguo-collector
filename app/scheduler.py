"""定时全量扫库调度器。"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta

from .db import BACKUP_HOUR, Database, now_str
from .scan import ScanManager
from .settings import Settings

logger = logging.getLogger(__name__)


def parse_hhmm(text: str) -> tuple[int, int] | None:
    try:
        hour, minute = str(text).strip().split(":", 1)
        hour_i, minute_i = int(hour), int(minute)
        if 0 <= hour_i <= 23 and 0 <= minute_i <= 59:
            return hour_i, minute_i
    except (ValueError, AttributeError):
        pass
    return None


def next_run_at(time_text: str, weekdays: list[int], after: datetime | None = None) -> datetime | None:
    parsed = parse_hhmm(time_text)
    if not parsed:
        return None
    hour, minute = parsed
    base = after or datetime.now()
    days = {int(d) for d in (weekdays or []) if 0 <= int(d) <= 6}
    if not days:
        days = set(range(7))
    for offset in range(0, 9):
        day = base.date() + timedelta(days=offset)
        if day.weekday() not in days:
            continue
        candidate = datetime.combine(day, datetime.min.time()).replace(hour=hour, minute=minute)
        if candidate > base + timedelta(seconds=5):
            return candidate
    return None


def parse_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.strptime(str(value), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def format_datetime(value: datetime | None) -> str:
    return value.strftime("%Y-%m-%d %H:%M:%S") if value else ""


class Scheduler:
    def __init__(self, db: Database, settings: Settings, scan: ScanManager, photos=None,
                 comics=None) -> None:
        self.db = db
        self.settings = settings
        self.scan = scan
        self.photos = photos
        self.comics = comics
        self.stop_event = threading.Event()
        self.lock = threading.RLock()
        self.thread: threading.Thread | None = None
        self.active_schedule_id: int | None = None
        # C03/C04：按任务 ID 跟踪正在执行的定时/手动任务，不再只有一个
        # active_schedule_id 槽位。值：{"kind": "scan"|"photo"|"comic",
        # "run_id": int|None, "photo_started_at": str|None, "manual": bool}
        self._tracked: dict[int, dict] = {}
        # C05：备份状态（成功/失败、连续失败次数），供任务中心读取。
        self.backup_status: dict = {
            "state": "ok", "last_success_at": "", "last_error": "",
            "failures": 0, "last_attempt_at": "",
        }

    @staticmethod
    def _photo_schedule(schedule: dict) -> bool:
        return [str(m) for m in (schedule.get("modules") or [])] == ["xr"]

    @staticmethod
    def _comic_schedule(schedule: dict) -> bool:
        return [str(m) for m in (schedule.get("modules") or [])] == ["wnacg"]

    # ------------------------------------------------------- C06：写真完成判定
    @staticmethod
    def _photo_job_outcome(name: str, job: dict) -> tuple[str, str] | None:
        """单个写真子任务的完成判定。返回 None 表示未到终态（running/idle）。

        C06：必须看 failed 计数与 errors，不能只看 state=="done"。
        collect/merge/tag 的 done 只计成功本数；scan 的 done 含失败分类，
        用 found/new 判断是否全军覆没。
        """
        state = str(job.get("state") or "")
        if state in ("running", "idle", ""):
            return None
        if state == "canceled":
            return "partial", job.get("message") or f"写真{name}已停止"
        if state == "error":
            errors = job.get("errors") or []
            return "error", (errors[-1] if errors else job.get("message") or f"写真{name}失败")
        if state not in ("done", "partial"):
            return "error", job.get("message") or f"写真{name}状态异常：{state}"
        failed = int(job.get("failed") or 0)
        done = int(job.get("done") or 0)
        errors = job.get("errors") or []
        if failed:
            message = f"写真{name}：成功 {done}，失败 {failed}"
            if errors:
                message += f"（{errors[-1][:120]}）"
            return ("error" if done == 0 else "partial"), message
        if errors:
            if name == "扫描":
                found = int(job.get("found") or 0)
                new = int(job.get("new") or 0)
                if found == 0 and new == 0:
                    return "error", f"写真{name}全部分类失败：{errors[-1][:160]}"
                return "partial", f"写真{name}部分分类失败：{errors[-1][:160]}"
            return ("error" if done == 0 else "partial"), (
                f"写真{name}部分失败：{errors[-1][:160]}"
            )
        return "done", job.get("message") or f"写真{name}完成"

    def _photo_status(self) -> tuple[bool, str, str]:
        if not self.photos:
            return False, "idle", "写真模块未启用"
        status = self.photos.status()
        busy = self.photos.busy()
        if busy:
            return True, "running", self.photos.schedule_message() or "写真任务执行中"
        # C06：汇总必须包含 merge 子任务；任一子任务失败都不得判 done。
        worst = "done"
        messages: list[str] = []
        for key, name in (("scan", "扫描"), ("collect", "采集"),
                          ("tag", "标签"), ("merge", "合并")):
            outcome = self._photo_job_outcome(name, status.get(key) or {})
            if outcome is None:
                continue
            state, message = outcome
            if state == "error":
                worst = "error"
                messages.append(message)
            elif state == "partial" and worst != "error":
                worst = "partial"
                messages.append(message)
        if worst == "done":
            return False, "done", self.photos.schedule_message() or "写真定时任务完成"
        return False, worst, "；".join(messages)

    @staticmethod
    def _comic_job_outcome(name: str, job: dict) -> tuple[str, str] | None:
        state = str(job.get("state") or "")
        if state in ("running", "idle", ""):
            return None
        if state == "canceled":
            return "partial", job.get("message") or f"漫画{name}已停止"
        if state == "error":
            errors = job.get("errors") or []
            return "error", (errors[-1] if errors else job.get("message") or f"漫画{name}失败")
        if state not in ("done", "partial"):
            return "error", job.get("message") or f"漫画{name}状态异常：{state}"
        failed = int(job.get("failed") or 0)
        done = int(job.get("done") or 0)
        errors = job.get("errors") or []
        if failed:
            message = f"漫画{name}：成功 {done}，失败 {failed}"
            if errors:
                message += f"（{errors[-1][:120]}）"
            return ("error" if done == 0 else "partial"), message
        if errors:
            if name == "扫描":
                found = int(job.get("found") or 0)
                new = int(job.get("new_count") or job.get("new") or 0)
                if found == 0 and new == 0:
                    return "error", f"漫画{name}全部页面失败：{errors[-1][:160]}"
                return "partial", f"漫画{name}部分页面失败：{errors[-1][:160]}"
            return ("error" if done == 0 else "partial"), (
                f"漫画{name}部分失败：{errors[-1][:160]}"
            )
        return "done", job.get("message") or f"漫画{name}完成"

    def _comic_status(self) -> tuple[bool, str, str]:
        if not self.comics:
            return False, "idle", "漫画模块未启用"
        try:
            status = self.comics.status()
        except Exception as exc:
            return False, "error", f"读取漫画状态失败：{exc}"
        if self.comics.busy():
            return True, "running", self.comics.schedule_message() or "漫画任务执行中"
        worst = "done"
        messages: list[str] = []
        for key, name in (("scan", "扫描"), ("collect", "采集"), ("merge", "合并")):
            outcome = self._comic_job_outcome(name, status.get(key) or {})
            if outcome is None:
                continue
            state, message = outcome
            if state == "error":
                worst = "error"
                messages.append(message)
            elif state == "partial" and worst != "error":
                worst = "partial"
                messages.append(message)
        if worst == "done":
            return False, "done", "漫画定时任务完成"
        return False, worst, "；".join(messages)

    def status(self) -> dict:
        """调度器状态（含正在跟踪的任务与备份状态），供任务中心读取。"""
        with self.lock:
            return {
                "active_schedule_id": self.active_schedule_id,
                "tracked": [
                    {"schedule_id": sid, **dict(info)}
                    for sid, info in self._tracked.items()
                ],
                "backup": dict(self.backup_status),
            }

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        if self.thread:
            return
        self._bootstrap()
        self.thread = threading.Thread(target=self._loop, name="scheduler", daemon=True)
        self.thread.start()
        # 每天低峰时段（04:00 之后）生成一份 VACUUM INTO 快照，保留 7 份。
        threading.Thread(target=self._backup_loop, name="db-backup", daemon=True).start()

    def _record_backup_success(self) -> None:
        self.backup_status.update(
            state="ok", last_success_at=now_str(), failures=0, last_error="",
        )

    def _record_backup_failure(self, message: str) -> None:
        """C05：备份失败不再只写日志：记入内存状态 + settings 表持久化，
        供任务中心（Scheduler.status()/backup_status()）读取并告警。
        完整接入任务中心列表仍需 api 层读取本状态（见汇报）。"""
        failures = int(self.backup_status.get("failures") or 0) + 1
        self.backup_status.update(
            state="error", last_error=str(message)[:300], failures=failures,
            last_attempt_at=now_str(),
        )
        logger.error("数据库快照失败（连续 %d 次）：%s", failures, message)
        try:
            self.db.set_setting(
                "scheduler_backup_last_error", f"{now_str()} {message}"[:300]
            )
        except Exception:
            pass

    def _backup_loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                now = datetime.now()
                if now.hour >= BACKUP_HOUR:
                    try:
                        target = self.db.backup()
                    except Exception as exc:
                        self._record_backup_failure(f"数据库快照失败：{exc}")
                        target = None
                    if target is None:
                        self._record_backup_failure("数据库快照失败：未生成快照文件")
                    else:
                        self._record_backup_success()
                        if target.stem.endswith(now.strftime("%Y%m%d")):
                            # 今天的快照已经有了，睡到明天再检查
                            self.stop_event.wait(6 * 3600)
            except Exception:
                logger.exception("数据库快照调度失败")
            self.stop_event.wait(600)

    def stop(self) -> None:
        self.stop_event.set()

    def _bootstrap(self) -> None:
        now = datetime.now()
        for schedule in self.db.list_schedules():
            if schedule.get("last_status") == "running":
                self.db.update_schedule(
                    schedule["id"],
                    last_status="已中断",
                    last_message="程序重启前任务未完成",
                )
            if not schedule.get("enabled"):
                continue
            current = parse_datetime(schedule.get("next_run_at"))
            if current is None:
                target = next_run_at(schedule["time"], schedule.get("weekdays") or [])
                self.db.update_schedule(schedule["id"], next_run_at=format_datetime(target))
            elif current <= now:
                # C05：启动时已过期的执行记为“已错过”，不直接顺延；
                # 保留已过期的 next_run_at，让下一轮 tick 把它当作到期任务
                # 补跑一次（tick 启动成功后会正常推进下次执行时间）。
                self.db.update_schedule(
                    schedule["id"],
                    last_status="已错过",
                    last_message=f"错过 {format_datetime(current)} 的执行，启动后补跑一次",
                )

    # --------------------------------------------------------------------- refresh
    def refresh(self, schedule_id: int) -> None:
        schedule = self.db.get_schedule(schedule_id)
        if not schedule:
            return
        target = next_run_at(schedule["time"], schedule.get("weekdays") or [])
        self.db.update_schedule(schedule_id, next_run_at=format_datetime(target))

    # ------------------------------------------------------------------------ loop
    def _loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                self.tick()
            except Exception as exc:
                # 定时任务失败必须留痕：以前这里静默 pass，用户只能看到“到点了没扫”。
                logger.exception("定时调度 tick 失败")
                try:
                    with self.lock:
                        tracked_ids = list(self._tracked)
                    for schedule_id in tracked_ids:
                        try:
                            self.db.update_schedule(
                                schedule_id,
                                last_status="error",
                                last_message=f"调度异常：{exc}"[:200],
                            )
                        except Exception:
                            logger.exception("记录定时调度失败状态时出错")
                    with self.lock:
                        self._tracked.clear()
                        self.active_schedule_id = None
                except Exception:
                    logger.exception("记录定时调度失败状态时出错")
            # B6：tick 周期 15s→60s。定时任务的精度是「分钟」，15 秒一轮纯属
            # 空转：每轮要查 schedules、读扫描/写真忙状态、写心跳。
            self.stop_event.wait(60)

    # ------------------------------------------------------- C03/C04：运行跟踪
    def _track(self, schedule_id: int, info: dict) -> None:
        with self.lock:
            self._tracked[int(schedule_id)] = dict(info)
            self.active_schedule_id = next(iter(self._tracked), None)

    def _untrack(self, schedule_id: int) -> None:
        with self.lock:
            self._tracked.pop(int(schedule_id), None)
            self.active_schedule_id = next(iter(self._tracked), None) if self._tracked else None

    def _finalize_tracked(self) -> None:
        """C04：按任务运行记录（扫描 run_id / 写真 started_at）跟踪完成，
        不靠轮询全局扫描状态推断；手动扫描不进 _tracked，不会回写到定时记录。"""
        with self.lock:
            tracked = dict(self._tracked)
        for schedule_id, info in tracked.items():
            kind = info.get("kind")
            if kind == "photo":
                if not self.photos:
                    self._untrack(schedule_id)
                    continue
                busy, state, message = self._photo_status()
                if busy:
                    continue
                started_at = info.get("photo_started_at") or ""
                try:
                    current_started = ((self.photos.status().get("scan") or {}).get("started_at") or "")
                except Exception:
                    current_started = ""
                if started_at and current_started and current_started != started_at:
                    # 写真任务已被另一轮手动扫描顶替，无法确认本次定时结果，
                    # 不张冠李戴：停止跟踪，不回写。
                    self._untrack(schedule_id)
                    continue
                self.db.update_schedule(
                    schedule_id,
                    last_status=state,
                    last_message=message or "写真定时任务完成",
                )
                self._untrack(schedule_id)
            elif kind == "comic":
                if not self.comics:
                    self._untrack(schedule_id)
                    continue
                busy, state, message = self._comic_status()
                if busy:
                    continue
                started_at = info.get("photo_started_at") or ""
                try:
                    current_started = ((self.comics.status().get("scan") or {}).get("started_at") or "")
                except Exception:
                    current_started = ""
                if started_at and current_started and current_started != started_at:
                    self._untrack(schedule_id)
                    continue
                self.db.update_schedule(
                    schedule_id,
                    last_status=state,
                    last_message=message or "漫画定时任务完成",
                )
                self._untrack(schedule_id)
            else:
                run_id = info.get("run_id")
                run = self.db.get_scan_run(int(run_id)) if run_id else None
                if not run:
                    self._untrack(schedule_id)
                    continue
                if str(run.get("state") or "") == "running":
                    continue
                # 以该次运行的运行记录为准：即使之后用户手动启动了新扫描，
                # 这里读的仍是本次定时运行自己的终态。
                self.db.update_schedule(
                    schedule_id,
                    last_status=str(run.get("state") or ""),
                    last_message=str(run.get("message") or ""),
                )
                self._untrack(schedule_id)

    def _enabled_schedules(self) -> list[dict]:
        """B6：只取「启用」的定时任务。

        没有任何启用项时（绝大多数时候），tick 会在这里直接返回，不再去读
        扫描/写真忙状态、不再算时间、不再写心跳——省下的都是每个周期都在付的
        固定开销。读列表失败时返回空列表（本轮跳过），不抛出中断循环。
        """
        try:
            items = self.db.list_schedules()
        except Exception:
            logger.exception("读取定时调度列表失败")
            return []
        return [item for item in items if item.get("enabled")]

    def tick(self) -> None:
        self._finalize_tracked()
        schedules = self._enabled_schedules()
        if not schedules:
            return
        now = datetime.now()
        # C02：扫描与写真是两条独立链路，互斥只按各自资源判断。
        scan_busy = bool(self.scan and self.scan.status().get("state") == "running")
        photo_busy = bool(self.photos and self.photos.busy())
        comic_busy = bool(self.comics and self.comics.busy())
        for schedule in schedules:
            if not schedule.get("enabled"):
                continue
            due = parse_datetime(schedule.get("next_run_at"))
            if due is None or due > now:
                continue
            is_photo = self._photo_schedule(schedule)
            is_comic = self._comic_schedule(schedule)
            if is_photo and photo_busy:
                self._skip_schedule(schedule, now, "写真任务正在执行，顺延到下一次")
                continue
            if is_comic and comic_busy:
                self._skip_schedule(schedule, now, "漫画任务正在执行，顺延到下一次")
                continue
            if not is_photo and not is_comic and scan_busy:
                self._skip_schedule(schedule, now, "已有扫描任务在执行，顺延到下一次")
                continue
            try:
                started, message, kind, run_id, photo_started_at = self._start_schedule(schedule)
            except Exception as exc:
                logger.exception("定时任务启动失败 id=%s", schedule.get("id"))
                started, message = False, f"启动异常：{exc}"
                kind = "photo" if is_photo else ("comic" if is_comic else "scan")
                run_id, photo_started_at = None, None
            if not started:
                # C01：启动失败也要推进其下次执行时间并继续处理后面的到期任务，
                # 绝不直接 return 堵住队尾。
                target = next_run_at(
                    schedule["time"], schedule.get("weekdays") or [],
                    datetime.now() + timedelta(minutes=1),
                )
                self.db.update_schedule(
                    schedule["id"],
                    next_run_at=format_datetime(target),
                    last_status="error",
                    last_message=f"启动失败：{message}"[:300],
                )
                continue
            target = next_run_at(
                schedule["time"], schedule.get("weekdays") or [],
                datetime.now() + timedelta(minutes=1),
            )
            self.db.update_schedule(
                schedule["id"],
                last_run_at=now_str(),
                next_run_at=format_datetime(target),
                last_status="running",
                last_message=(
                    "写真定时任务已启动（只扫最新页，自动入队采集）"
                    if is_photo else (
                        "漫画定时任务已启动（首次全量，完成后只扫前三页）"
                        if is_comic else "定时任务已启动（已全量过的模块只扫最新页）"
                    )
                ),
            )
            self._track(int(schedule["id"]), {
                "kind": kind, "run_id": run_id,
                "photo_started_at": photo_started_at, "manual": False,
            })
            # 启动成功后继续处理同一 tick 里其它已到期任务（不能让 return 把它们
            # 全挡到下一次）；同类资源已占用，后面的同类任务走 defer 稍后重试。
            if is_photo:
                photo_busy = True
            elif is_comic:
                comic_busy = True
            else:
                scan_busy = True
            continue

    def _skip_schedule(self, schedule: dict, now: datetime, message: str) -> None:
        # 资源被占用时不要顺延到「下一次计划时间」（每日任务就是次日，会导致
        # 同刻的第二个任务永远轮不到）。改成 10 分钟后重试，等前一个跑完补跑。
        target = now + timedelta(minutes=10)
        self.db.update_schedule(
            schedule["id"],
            next_run_at=format_datetime(target),
            last_status="跳过",
            last_message=f"{message}（10 分钟后重试）",
        )

    def _start_schedule(self, schedule: dict) -> tuple[bool, str, str, int | None, str | None]:
        """启动一次到期任务。返回 (started, message, kind, run_id, task_started_at)。"""
        if self._comic_schedule(schedule):
            if not self.comics:
                return False, "漫画模块未启用", "comic", None, None
            started, message = self.comics.start_scan(
                categories=[], mode="auto", auto_collect=True,
            )
            task_started_at = None
            if started:
                try:
                    task_started_at = (self.comics.status().get("scan") or {}).get("started_at") or ""
                except Exception:
                    task_started_at = ""
            return started, message, "comic", None, task_started_at
        if self._photo_schedule(schedule):
            if not self.photos:
                return False, "写真模块未启用", "photo", None, None
            started, message = self.photos.start_scan(
                categories=[], pages=0, details=False,
                auto_collect=True, incremental=True,
                exclude=schedule.get("photo_exclude") or None,
            )
            photo_started_at = None
            if started:
                try:
                    photo_started_at = (self.photos.status().get("scan") or {}).get("started_at") or ""
                except Exception:
                    photo_started_at = ""
            return started, message, "photo", None, photo_started_at
        if self.scan is None:
            return False, "扫描模块未启用", "scan", None, None
        modules = schedule.get("modules") or ["original", "duanju", "manju", "yeguo"]
        started, message = self.scan.start(
            modules, details=bool(schedule.get("details", 1)), refresh=False,
            incremental=True,
        )
        run_id = None
        if started:
            try:
                run_id = int(self.scan.status().get("run_id") or 0) or None
            except Exception:
                run_id = None
        return started, message, "scan", run_id, None

    # ---------------------------------------------------------------------- manual
    def run_now(self, schedule_id: int) -> tuple[bool, str]:
        schedule = self.db.get_schedule(schedule_id)
        if not schedule:
            return False, "定时任务不存在"
        if self._photo_schedule(schedule):
            if not self.photos:
                return False, "写真模块未启用"
            started, message = self.photos.start_scan(
                categories=[], pages=0, details=False,
                auto_collect=True, incremental=True,
                exclude=schedule.get("photo_exclude") or None,
            )
            success_message = "手动执行写真定时任务"
            kind, run_id, photo_started_at = "photo", None, None
            if started:
                try:
                    photo_started_at = (self.photos.status().get("scan") or {}).get("started_at") or ""
                except Exception:
                    photo_started_at = ""
        elif self._comic_schedule(schedule):
            if not self.comics:
                return False, "漫画模块未启用"
            started, message = self.comics.start_scan(
                categories=[], mode="auto", auto_collect=True,
            )
            success_message = "手动执行漫画定时任务"
            kind, run_id, photo_started_at = "comic", None, None
            if started:
                try:
                    photo_started_at = (self.comics.status().get("scan") or {}).get("started_at") or ""
                except Exception:
                    photo_started_at = ""
        else:
            if self.scan is None:
                return False, "扫描模块未启用"
            modules = schedule.get("modules") or ["original", "duanju", "manju", "yeguo"]
            started, message = self.scan.start(
                modules, details=bool(schedule.get("details", 1)), refresh=False,
                incremental=True,
            )
            success_message = "手动执行定时任务"
            kind, run_id, photo_started_at = "scan", None, None
            if started:
                try:
                    run_id = int(self.scan.status().get("run_id") or 0) or None
                except Exception:
                    run_id = None
        if not started:
            return False, message
        # C03：手动执行不重算 next_run_at（run_now 永远不是本次到期触发），
        # 也不覆盖正在跟踪的其它定时任务：按任务 ID 跟踪本次手动执行。
        self.db.update_schedule(
            schedule_id,
            last_run_at=now_str(),
            last_status="running",
            last_message=success_message,
        )
        self._track(int(schedule_id), {
            "kind": kind, "run_id": run_id,
            "photo_started_at": photo_started_at, "manual": True,
        })
        return True, "已开始执行"
