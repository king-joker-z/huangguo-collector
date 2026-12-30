"""下载队列：m3u8 -> ffmpeg 合并 -> 分集落盘 -> NFO/海报。"""
from __future__ import annotations

import inspect
import json
import logging
import os
import queue
import shutil
import subprocess
import threading
import time
from pathlib import Path

from . import nfo
from .config import COVERS_DIR, SITE_BASE, TMP_DIR, module_group
from .db import Database, now_str
from .groupctx import reset_group, set_group
from .heavy import acquire_heavy, release_heavy
from .scraper import ScrapeError, Scraper
from .settings import Settings

QUALITY_LABEL = {"hevc": "1080P HEVC", "h264": "1080P H264", "720p": "720P 压缩"}
logger = logging.getLogger(__name__)
CREATE_NO_WINDOW = 0x08000000

# B7：转码全局闸门。一条 1080p libx264 就能吃满核数，两个任务同时转码会让
# NAS 直接卡死（还拖累同一时刻的扫描/刮削）。这里把「真正的转码」串行化；
# copy 直通与分段合并不占锁，所以正常下载的吞吐不受影响。
_TRANSCODE_SEM = threading.Semaphore(1)
# B7：连续失败熔断阈值（retry_failed 用）。整批失败时无限重试只会反复烧 CPU。
RETRY_CIRCUIT_THRESHOLD = 20


class CanceledError(RuntimeError):
    pass


class StaleGenerationError(RuntimeError):
    """旧代次 worker 的收尾信号：同一任务已取消后又被重新入队（新一代），
    旧 worker 不得再写库、不得清理新一代的临时文件。"""


# D04：无音轨兜底成功的降级标记（写进任务 error，界面与统计可识别）。
DEGRADED_NO_AUDIO_NOTE = "无音轨降级：本次下载使用无音轨兜底成功，文件无声音"
# D05：ffprobe 探测不到时长时的“未校验”标记。
DURATION_UNVERIFIED_NOTE = "时长未校验：ffprobe 探测失败，无法确认文件完整性"
# D07：等磁盘时写进任务 error 的前缀；恢复时只清除以此前缀开头的备注，不动原有错误。
DISK_WAIT_PREFIX = "等待磁盘空间释放"
DISK_GUARD_FAIL_PREFIX = "磁盘信息读取失败（守卫失效），等待恢复"
# D02：停机中断恢复排队时写进任务 error 的备注。
INTERRUPTED_NOTE = "停机中断，已恢复排队，重启后自动续下"


class DownloadManager:
    # 下载停滞看门狗：这么久没有新进度就杀掉 ffmpeg，走失败重试
    # （重试会重新 get_playback，拿到新 token / 换到可用 CDN）。
    STALL_KILL_SECONDS = 90
    MAX_WORKERS = 16

    def __init__(self, db: Database, settings: Settings, scrapers, subtitles=None) -> None:
        self.db = db
        self.settings = settings
        self.subtitles = subtitles
        if isinstance(scrapers, dict):
            self.scrapers = scrapers
        else:
            self.scrapers = {"huangguo": scrapers} if scrapers is not None else {}
        self.scraper = self.scrapers.get("huangguo")
        self.queue: queue.Queue[int] = queue.Queue()
        self.lock = threading.RLock()
        self.procs: dict[int, subprocess.Popen] = {}
        self.canceled: set[int] = set()
        self.paused_ids: set[int] = set()
        self.stop_event = threading.Event()
        self.paused = threading.Event()
        self.workers: list[threading.Thread] = []
        self.active_sources: dict[str, int] = {}
        self.source_lock = threading.Lock()
        self.source_cond = threading.Condition(self.source_lock)
        self._summary_cache: dict[str, tuple[float, dict]] = {}
        self.ffmpeg = shutil.which("ffmpeg") or "ffmpeg"
        # D01 代次：每次（重新）入队分配一个单调递增的代次号，worker 领取时锁定，
        # 收尾只写自己那一代。tasks 表没有代次列（db.py 未改），代次只在进程内有效；
        # 进程重启后 start() 会把 downloading/waiting_disk 统一恢复为 queued，
        # 不存在跨进程的旧 worker，因此进程内代次已能覆盖 D01 的竞态窗口。
        self._generations: dict[int, int] = {}
        self._gen_seq: int = 0
        # D07 等磁盘的任务：按入队顺序暂存，空间恢复后按原顺序恢复排队。
        self._disk_waiting: list[int] = []
        self._disk_lock = threading.Lock()
        # 磁盘分区隔离：单独一个看护线程按各任务所属分区复查剩余空间并恢复，
        # 不再让 worker 卡在某个低盘分区里（旧实现会让一个满盘分区拖死整个池）。
        self._disk_thread: threading.Thread | None = None
        # B7：连续失败计数（任一次成功即清零），供 retry_failed 做熔断判断。
        self._consecutive_failures = 0

    # ------------------------------------------------------------------ lifecycle
    def start(self, count: int | None = None) -> None:
        if self.workers:
            return
        # 上次进程可能被强制结束，遗留的临时分片/字幕工作目录直接清掉。
        # 只清 12 小时前的目录：正常排队中的任务还没建目录，不会误删正在用的文件。
        freed = 0
        removed = 0
        cutoff = time.time() - 12 * 3600
        for stale in TMP_DIR.glob("*.mp4"):
            try:
                freed += stale.stat().st_size
                stale.unlink()
                removed += 1
            except OSError:
                pass
        for pattern in ("*_segs", "sub_*"):
            for stale in TMP_DIR.glob(pattern):
                if not stale.is_dir():
                    continue
                try:
                    if stale.stat().st_mtime > cutoff:
                        continue
                    freed += sum(p.stat().st_size for p in stale.rglob("*") if p.is_file())
                    shutil.rmtree(stale, ignore_errors=True)
                    removed += 1
                except OSError:
                    continue
        if removed:
            logger.info("启动清理临时文件 %d 项，释放 %.1f MB", removed, freed / 1024 / 1024)
        self.db.reset_running_tasks()
        # D02/D07：上次停机中断（已落回 queued）与等磁盘的任务随启动恢复排队。
        self.db.execute("UPDATE tasks SET state='queued' WHERE state='waiting_disk'")
        self.db.execute(
            "UPDATE episodes SET state='pending' WHERE state='downloading'"
        )
        for task in self.db.query("SELECT id FROM tasks WHERE state='queued' ORDER BY priority DESC, id"):
            task_id = int(task["id"])
            self._next_generation(task_id)
            self.queue.put(task_id)
        count = max(1, min(self.MAX_WORKERS, count or self.configured_workers))
        for index in range(count):
            thread = threading.Thread(target=self._worker_loop, name=f"dl-{index + 1}", daemon=True)
            thread.start()
            self.workers.append(thread)
        if not self._disk_thread or not self._disk_thread.is_alive():
            self._disk_thread = threading.Thread(
                target=self._disk_watch_loop, name="dl-disk-watch", daemon=True
            )
            self._disk_thread.start()

    @property
    def configured_workers(self) -> int:
        # H06：下载线程池是全局的，取全局并发设置，不要取所有分区的最大值
        #（否则在一个分区调小不起作用）。
        return max(1, min(self.MAX_WORKERS, self.settings.get_scoped_int("concurrency", 1, group="")))

    @property
    def site_limit(self) -> int:
        # H06：同站上限同样取全局值，不按最宽松分区执行。
        return max(0, self.settings.get_scoped_int("site_concurrency", 0, group=""))

    @property
    def effective_concurrency(self) -> int:
        if not self.workers:
            return 0
        limit = self.site_limit
        return min(len(self.workers), limit) if limit else len(self.workers)

    def shutdown(self) -> None:
        self.stop_event.set()
        # 唤醒正在等同站槽位的 worker，避免停机时多等一个等待周期。
        with self.source_cond:
            self.source_cond.notify_all()
        for proc in list(self.procs.values()):
            # B7：统一走 _kill_proc，停服务时也要 wait 回收子进程并关管道。
            self._kill_proc(proc)

    def pause(self) -> None:
        self.paused.set()

    def resume(self) -> None:
        self.paused.clear()
        with self.source_cond:
            self.source_cond.notify_all()

    @property
    def is_paused(self) -> bool:
        return self.paused.is_set()

    @property
    def worker_count(self) -> int:
        return len(self.workers)

    # ------------------------------------------------------- generation (D01)
    def _next_generation(self, task_id: int) -> int:
        """每次（重新）入队分配新代次。必须在 queue.put 之前调用。"""
        task_id = int(task_id)
        with self.lock:
            self._gen_seq += 1
            self._generations[task_id] = self._gen_seq
            return self._gen_seq

    def _claim_generation(self, task_id: int) -> int:
        """worker 领取时锁定代次；此前未登记（如直接调 _process）则现场登记一代。"""
        task_id = int(task_id)
        with self.lock:
            gen = self._generations.get(task_id)
            if gen is None:
                self._gen_seq += 1
                gen = self._gen_seq
                self._generations[task_id] = gen
            return gen

    def _is_current_generation(self, task_id: int, generation: int | None) -> bool:
        """generation 为 None 表示调用方未携带代次（旧测试直接调用），保持原有行为。"""
        if generation is None:
            return True
        with self.lock:
            return self._generations.get(int(task_id)) == generation

    def _is_stopped(self, task_id: int) -> bool:
        """用户意图的停止：取消或暂停（D03：两者分属不同的集合，不再混用）。"""
        return task_id in self.canceled or task_id in self.paused_ids

    # -------------------------------------------------------------------- enqueue
    def _disk_guard(self, drama_group: str) -> tuple[str, float, float]:
        """返回 (状态, 剩余 GB, 阈值 GB)。状态：ok / low / unknown。
        D07：磁盘信息读不到时不再按“够用”放行，而是 unknown，调用方按守卫失效处理。"""
        try:
            min_free = self.settings.get_float("min_free_gb", 3.0, group=drama_group)
            free = shutil.disk_usage(self.settings.root_for(drama_group)).free / 1024 ** 3
            if min_free <= 0:
                return "ok", free, min_free
            return ("ok" if free >= min_free else "low"), free, min_free
        except (OSError, ValueError):
            return "unknown", 0.0, 0.0

    def enqueue(self, drama_id: int, eps: list[int], quality: str | None = None,
                force: bool = False) -> dict:
        drama = self.db.get_drama(drama_id)
        if not drama:
            raise KeyError("剧集不存在")
        drama_group = module_group(str(drama["module"] or ""))
        quality = quality or self.settings.get("quality", group=drama_group)
        if quality not in QUALITY_LABEL:
            quality = "hevc"
        # 磁盘守卫：剩余空间低于阈值时不再入队，避免下到一半把盘写满。
        # D07：读不到磁盘信息时按守卫失效处理，同样暂停入队并报错。
        disk_state, free, min_free = self._disk_guard(drama_group)
        if disk_state == "unknown":
            return {
                "queued": 0, "skipped": 0, "quality": quality,
                "error": "磁盘信息读取失败，无法确认剩余空间，守卫失效，已暂停入队",
            }
        if disk_state != "ok":
            return {
                "queued": 0, "skipped": 0, "quality": quality,
                "error": f"磁盘剩余 {free:.1f} GB，低于设置的 {min_free:.1f} GB，已暂停入队",
            }
        max_ep = max(int(drama["total_ep"] or 0), max(eps or [0]))
        queued = 0
        skipped = 0
        for ep in sorted({int(e) for e in eps}):
            if ep < 1 or ep > max_ep:
                skipped += 1
                continue
            ep_row = self.db.get_episode(drama_id, ep)
            if not ep_row:
                skipped += 1
                continue
            if ep_row["state"] == "done" and not force:
                skipped += 1
                continue
            task_id = self.db.upsert_task(drama_id, ep, quality, force=force)
            if task_id is None:
                skipped += 1
                continue
            # D01：每次入队都是新一代，旧 worker 的收尾不得再碰这个任务。
            self._next_generation(task_id)
            self.canceled.discard(task_id)
            self.paused_ids.discard(task_id)
            self.db.set_episode_state(drama_id, ep, "queued")
            self.queue.put(task_id)
            queued += 1
        return {"queued": queued, "skipped": skipped, "quality": quality}

    def enqueue_all(self, drama_id: int, quality: str | None = None, force: bool = False) -> dict:
        eps = [int(r["ep"]) for r in self.db.get_episodes(drama_id)]
        return self.enqueue(drama_id, eps, quality, force)

    def enqueue_new(self, drama_id: int, quality: str | None = None, force: bool = False) -> dict:
        # B04：自动入队只入队“从未处理过”的分集——库里没有任何任务行的分集。
        # paused / canceled / failed 的分集不得被订阅扫描或批量“下载新集”复活：
        # 暂停与取消是用户意图，失败只能由用户明确重试（retry_failed / resume_task）
        # 或 force 强制重下恢复。force=True 是用户在界面上明确点的强制下载，走旧口径。
        if force:
            rows = self.db.query(
                "SELECT ep FROM episodes WHERE drama_id=? AND state<>'done' ORDER BY ep", (drama_id,)
            )
        else:
            # B04 + I04：自动入队只入队“从未处理过”的分集。paused / canceled /
            # 普通 failed 的分集不得被复活；但文件对账（I04）把已完成任务打回
            # failed 并写明“本地文件不存在”时，该集就是待重新下载的——只放行
            # 这类任务行，其它任务行仍挡住自动入队。
            rows = self.db.query(
                "SELECT ep FROM episodes WHERE drama_id=? AND state<>'done' "
                "AND NOT EXISTS (SELECT 1 FROM tasks WHERE drama_id=? AND ep=episodes.ep "
                "AND NOT (state='failed' AND error LIKE '%本地文件不存在%')) "
                "ORDER BY ep",
                (drama_id, drama_id),
            )
        return self.enqueue(drama_id, [int(r["ep"]) for r in rows], quality, force)

    def cancel(self, task_id: int) -> bool:
        task = self.db.get_task(task_id)
        if not task:
            return False
        state = str(task["state"] or "")
        # D03：paused 可以取消（paused -> canceled），取消优先于暂停。
        if state not in ("queued", "downloading", "paused"):
            # 已经取消的再点一次不算错（前端重复点击/轮询期间连点很常见）
            return state == "canceled"
        self.canceled.add(task_id)
        self.paused_ids.discard(task_id)
        with self.lock:
            proc = self.procs.get(task_id)
        if proc:
            # B7：统一走 _kill_proc（kill 后 wait 回收 + 关管道）。
            self._kill_proc(proc)
        # 立刻落库：worker 可能正卡在详情采集 / 分片下载（没有 ffmpeg 进程），
        # 只加内存标记的话界面上还会一直显示「下载中」，看着就是取消无效。
        self.db.update_task(task_id, state="canceled", finished_at=now_str(), speed=0)
        self.db.set_episode_state(int(task["drama_id"]), int(task["ep"]), "pending")
        logger.info("下载任务已取消 task=%s（原状态 %s）", task_id, state)
        return True

    def pause_task(self, task_id: int) -> bool:
        """暂停单个任务：排队中直接停；下载中杀掉 ffmpeg，重启后从该集重下。"""
        task = self.db.get_task(task_id)
        if not task:
            return False
        state = str(task["state"] or "")
        if state not in ("queued", "downloading"):
            return state == "paused"
        # D03：暂停只记 paused_ids，不再往取消集合里加标记；取消与暂停是两个意图。
        self.paused_ids.add(task_id)
        with self.lock:
            proc = self.procs.get(task_id)
        if proc:
            # B7：统一走 _kill_proc（kill 后 wait 回收 + 关管道）。
            self._kill_proc(proc)
        self.db.update_task(task_id, state="paused", finished_at=now_str(), speed=0)
        self.db.set_episode_state(int(task["drama_id"]), int(task["ep"]), "pending")
        logger.info("下载任务已暂停 task=%s（原状态 %s）", task_id, state)
        return True

    def resume_task(self, task_id: int) -> bool:
        task = self.db.get_task(task_id)
        if not task or str(task["state"] or "") != "paused":
            return False
        self.paused_ids.discard(task_id)
        self.canceled.discard(task_id)
        self.db.update_task(task_id, state="queued", error="", finished_at=None, speed=0)
        self.db.set_episode_state(int(task["drama_id"]), int(task["ep"]), "queued")
        # D01：恢复是新一代入队，旧 worker（被暂停杀掉 ffmpeg 的那一个）不得再碰它。
        self._next_generation(task_id)
        self.queue.put(task_id)
        logger.info("下载任务已恢复 task=%s", task_id)
        return True

    def bump(self, task_id: int) -> bool:
        """把排队中的任务置顶（持久化 priority，重启后仍优先）。"""
        task = self.db.get_task(task_id)
        if not task or str(task["state"] or "") != "queued":
            return False
        self.db.set_task_priority(task_id, 100)
        with self.queue.mutex:
            items = [item for item in self.queue.queue if item != task_id]
            self.queue.queue.clear()
            self.queue.queue.append(task_id)
            self.queue.queue.extend(items)
            self.queue.not_empty.notify()
        logger.info("下载任务已置顶 task=%s", task_id)
        return True

    def cancel_drama(self, drama_id: int) -> int:
        # D03：整剧取消也要能取消已暂停的任务。
        rows = self.db.query(
            "SELECT id FROM tasks WHERE drama_id=? AND state IN ('queued','downloading','paused')", (drama_id,)
        )
        return sum(1 for row in rows if self.cancel(int(row["id"])))

    def retry_failed(self, group: str = "", limit: int = 50) -> dict:
        """把所有 failed 任务重新入队，保留原任务画质。

        B7：加两道限制，避免「一键重试」把 CPU 拉满：
        - 单次最多入队 limit 条（默认 50），剩下的留在 failed 里下一轮再重试；
        - 熔断：本进程内连续失败已达 RETRY_CIRCUIT_THRESHOLD 次时拒绝入队，
          因为此时多半是站点/网络整体不可用，全量重试只会反复重算重试队列。
        """
        with self.lock:
            streak = self._consecutive_failures
        if streak >= RETRY_CIRCUIT_THRESHOLD:
            logger.warning(
                "重试已熔断：连续失败 %s 次（阈值 %s），暂不入队。"
                "请先确认站点/网络恢复再重试。",
                streak, RETRY_CIRCUIT_THRESHOLD,
            )
            return {"queued": 0, "skipped": 0, "tripped": True, "failed_streak": streak}
        try:
            limit = max(0, int(limit))
        except (TypeError, ValueError):
            limit = 50
        if limit <= 0:
            return {"queued": 0, "skipped": 0, "tripped": False, "failed_streak": streak}
        if group:
            table = self.db.scope_table(group)
            rows = self.db.query(
                f"SELECT t.drama_id,t.ep,t.quality FROM tasks t "
                f"JOIN {table} d ON d.id=t.drama_id "
                "WHERE t.state='failed' ORDER BY t.id LIMIT ?",
                (limit,),
            )
        else:
            rows = self.db.query(
                "SELECT drama_id,ep,quality FROM tasks WHERE state='failed' "
                "ORDER BY id LIMIT ?",
                (limit,),
            )
        queued = skipped = 0
        for row in rows:
            task_id = self.db.upsert_task(
                int(row["drama_id"]), int(row["ep"]), str(row["quality"] or "hevc"), force=True
            )
            if task_id is None:
                skipped += 1
                continue
            # D01：明确重试也是新一代入队。
            self._next_generation(task_id)
            self.canceled.discard(task_id)
            self.paused_ids.discard(task_id)
            self.db.set_episode_state(int(row["drama_id"]), int(row["ep"]), "queued")
            self.queue.put(task_id)
            queued += 1
        return {
            "queued": queued, "skipped": skipped,
            "tripped": False, "failed_streak": streak, "limit": limit,
        }

    # ------------------------------------------------------------------ 子进程收尾
    @staticmethod
    def _kill_proc(proc) -> None:
        """B7：结束 ffmpeg 子进程的统一样式。

        旧实现只 kill() 就 pass，既不 wait 也不关管道：Windows 上会留下僵尸
        条目、Linux 上留僵尸进程，管道 fd 也要等 GC 才释放。长跑服务里这类
        泄漏会累积成「句柄数涨、内存涨」。
        """
        try:
            proc.kill()
        except Exception as exc:  # 进程已退出时 kill 会抛，不算错误
            logger.debug("kill ffmpeg 失败（可能已退出）: %s", exc)
        try:
            proc.wait(timeout=5)
        except Exception as exc:
            logger.warning("等待 ffmpeg 退出超时: %s", exc)
        for stream in (getattr(proc, "stdout", None), getattr(proc, "stderr", None)):
            if stream is None:
                continue
            try:
                stream.close()
            except Exception as exc:
                logger.debug("关闭 ffmpeg 管道失败: %s", exc)

    def _acquire_transcode_gate(self, needed: bool, task_id: int,
                                generation: int | None) -> bool:
        """B7：转码前排队拿全局闸门。

        返回 True 表示本次持锁，调用方必须在 finally 里 release。等待期间每秒
        探一次，任务换代/被取消/服务停止都能立刻退出排队，不会出现「点了停止
        却卡在 semaphore 上直到前一个转码结束」。
        """
        if not needed:
            return False
        while not _TRANSCODE_SEM.acquire(timeout=1.0):
            if (not self._is_current_generation(task_id, generation)
                    or self._is_stopped(task_id)
                    or self.stop_event.is_set()):
                raise CanceledError()
        return True

    def _take_task(self, timeout: float = 1.0) -> int:
        """按 priority 取任务：每次取队头时，在当前队列里按 (priority DESC, id ASC) 挑最优的。
        D08：置顶在运行中即生效，不只在重启重排时生效；同站限流被放回队尾的任务
        也不会因此饿死置顶任务。"""
        task_id = self.queue.get(timeout=timeout)
        with self.queue.mutex:
            if not self.queue.queue:
                return task_id
            ids = [task_id, *[int(i) for i in self.queue.queue]]
            try:
                rows = self.db.query(
                    f"SELECT id, priority FROM tasks WHERE id IN ({','.join('?' for _ in ids)})",
                    ids,
                )
            except Exception:
                return task_id
            prio = {int(r["id"]): int(r["priority"] or 0) for r in rows}
            best = max(ids, key=lambda i: (prio.get(i, 0), -i))
            if best == task_id:
                return task_id
            rest = sorted((i for i in ids if i != best), key=lambda i: (-prio.get(i, 0), i))
            self.queue.queue.clear()
            self.queue.queue.extend(rest)
            return best

    # ------------------------------------------------------- disk wait (D07)
    def _park_disk_waiting(self, task_id: int, disk_state: str,
                           free_gb: float, min_free_gb: float) -> bool:
        """空间不足 / 守卫失效：任务进入 waiting_disk，按原顺序暂存。
        不覆盖原有错误（有错误时保留，只在 error 为空时写等磁盘的备注）。
        返回 False 表示任务已不在可暂存状态（被取消/暂停/已终态），调用方直接丢弃。"""
        try:
            task = self.db.get_task(task_id)
        except Exception:
            return False
        if not task or str(task["state"] or "") not in ("queued", "downloading"):
            return False
        if task_id in self.canceled or task_id in self.paused_ids:
            return False
        if disk_state == "unknown":
            note = DISK_GUARD_FAIL_PREFIX
        else:
            note = f"{DISK_WAIT_PREFIX}：磁盘剩余 {free_gb:.1f} GB，低于 {min_free_gb:.1f} GB"
        with self._disk_lock:
            if task_id not in self._disk_waiting:
                self._disk_waiting.append(task_id)
        error = str(task["error"] or "")
        self.db.update_task(task_id, state="waiting_disk", error=error if error else note)
        logger.warning("下载任务等磁盘 task=%s：%s", task_id, note)
        return True

    def _task_group(self, task: dict) -> str:
        """任务所属分区的下载根（用于按分区判断磁盘）。"""
        try:
            drama = self.db.get_drama(int(task["drama_id"]))
            if drama:
                return module_group(str(dict(drama).get("module") or ""))
        except Exception:
            pass
        return "duanju"

    def _restore_disk_waiting(self) -> None:
        """按各任务所属分区的磁盘状态恢复等磁盘任务（磁盘分区隔离）。

        以前是所有暂存任务一起恢复：A 分区满了被暂存，结果 B 分区空闲时把 A 的
        任务也放出来，然后又被暂存，反复抖动；worker 还会阻塞在 A 分区上拖死整池。
        现在逐条看它自己分区的剩余空间，只有该分区恢复了才恢复该任务。
        """
        with self._disk_lock:
            waiting = list(self._disk_waiting)
            self._disk_waiting.clear()
        restore: list[int] = []
        keep: list[int] = []
        for task_id in waiting:
            try:
                task = self.db.get_task(task_id)
            except Exception:
                continue
            if not task or str(task["state"] or "") != "waiting_disk":
                continue
            state, _free, _min = self._disk_guard(self._task_group(dict(task)))
            if state != "ok":
                keep.append(task_id)
                continue
            error = str(task["error"] or "")
            if error.startswith(DISK_WAIT_PREFIX) or error.startswith(DISK_GUARD_FAIL_PREFIX):
                error = ""
            self.db.update_task(task_id, state="queued", error=error)
            self.db.set_episode_state(int(task["drama_id"]), int(task["ep"]), "queued")
            restore.append(task_id)
            logger.info("磁盘恢复（%s），下载任务恢复排队 task=%s", self._task_group(dict(task)), task_id)
        if keep:
            with self._disk_lock:
                # 保持原顺序：keep 在前，新加入的排在后面之前已在 waiting 的顺序不变。
                self._disk_waiting = keep + self._disk_waiting
        for task_id in restore:
            self.queue.put(task_id)

    def _disk_watch_loop(self) -> None:
        """每 5 秒复查一次等磁盘任务；停机可打断。"""
        while not self.stop_event.wait(5):
            try:
                self._restore_disk_waiting()
            except Exception:
                logger.debug("磁盘看护恢复任务失败", exc_info=True)

    def _wait_for_disk(self, drama_group: str) -> None:
        """等磁盘恢复：每 5 秒复查一次，可被停机打断；暂停期间也继续等，
        恢复后立即把暂存任务放回队列（恢复动作不依赖队列里还有别的任务来触发）。"""
        while not self.stop_event.is_set():
            state, _free, _min = self._disk_guard(drama_group)
            if state == "ok":
                self._restore_disk_waiting()
                return
            self.stop_event.wait(5)

    # --------------------------------------------------------------------- worker
    def _worker_loop(self) -> None:
        while not self.stop_event.is_set():
            if self.paused.is_set():
                self.stop_event.wait(0.5)
                continue
            try:
                task_id = self._take_task(timeout=1.0)
            except queue.Empty:
                try:
                    self._restore_disk_waiting()
                except Exception:
                    logger.debug("空闲时恢复等磁盘任务失败", exc_info=True)
                continue
            if self.stop_event.is_set():
                # P2：刚取到任务就收到停止（并发调小）。必须把任务放回队列，
                # 否则它既不在 queue 也不在 DB 的 downloading，会一直卡到重启。
                # task_done 与 put 成对，保持 unfinished_tasks 计数正确。
                self.queue.put(task_id)
                self.queue.task_done()
                break
            if self.paused.is_set():
                self.queue.put(task_id)
                self.queue.task_done()
                continue
            generation = self._claim_generation(task_id)
            source = ""
            drama_group = "duanju"
            try:
                task = self.db.get_task(task_id)
                if task:
                    drama = self.db.get_drama(int(task["drama_id"]))
                    source = str(dict(drama).get("source") or "huangguo") if drama else "huangguo"
                    if drama:
                        drama_group = module_group(str(dict(drama).get("module") or ""))
            except Exception:
                source = "huangguo"
            # D07：空间不足 / 守卫失效时任务进入 waiting_disk 暂存，不再“取出-报错-
            # 放回队尾睡 60 秒”打乱顺序；空间恢复后按原顺序自动恢复。
            disk_state, free_gb, min_free_gb = self._disk_guard(drama_group)
            if disk_state == "ok":
                self._restore_disk_waiting()
            else:
                # 只暂存本任务，不阻塞 worker：其它分区/盘的任务继续跑，
                # 恢复交给 dl-disk-watch 按各分区复查（磁盘分区隔离）。
                self._park_disk_waiting(task_id, disk_state, free_gb, min_free_gb)
                self.queue.task_done()
                self.stop_event.wait(0.2)
                continue
            limit = self.site_limit
            registered = False
            if limit:
                # 站点打满时等一个槽位释放，而不是立即放回队尾再睡 0.35s。
                # 后者会让所有 worker 反复空转、并把任务顺序打乱；这里最多等 2 秒，
                # 等不到才放回队尾，让其它站点的任务先跑。
                deadline = time.monotonic() + 2.0
                with self.source_cond:
                    while (
                        self.active_sources.get(source, 0) >= limit
                        and not self.stop_event.is_set()
                        and not self.paused.is_set()
                    ):
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            break
                        self.source_cond.wait(min(remaining, 0.5))
                    # D08：等待是因暂停/停机退出的，不得注册并开始下载。
                    if self.stop_event.is_set() or self.paused.is_set():
                        self.queue.put(task_id)
                        self.queue.task_done()
                        continue
                    if self.active_sources.get(source, 0) >= limit:
                        self.queue.put(task_id)
                        self.queue.task_done()
                        continue
                    self.active_sources[source] = self.active_sources.get(source, 0) + 1
                    registered = True
            try:
                self._process(task_id)
            except Exception as exc:
                # worker 里绝不能静默吞异常：否则任务永远停在“下载中”，
                # 界面上没有任何失败原因，也不会被重新排队。
                logger.exception("下载任务异常 task=%s", task_id)
                self._fail_task(task_id, f"内部异常：{exc}"[:400], generation)
            finally:
                if registered:
                    with self.source_cond:
                        left = max(0, self.active_sources.get(source, 1) - 1)
                        if left:
                            self.active_sources[source] = left
                        else:
                            self.active_sources.pop(source, None)
                        # 唤醒正在等同站槽位的其它 worker。
                        self.source_cond.notify_all()
                self.queue.task_done()

    def _fail_task(self, task_id: int, message: str, generation: int | None = None) -> None:
        """把异常退出的任务落成 failed，并同步分集状态。
        D01：只写自己领取的那一代；任务已被重新入队时不碰新一代。"""
        try:
            if not self._is_current_generation(task_id, generation):
                return
            task = self.db.get_task(task_id)
            if not task or str(task["state"]) not in ("queued", "downloading"):
                return
            self.db.update_task(task_id, state="failed", error=message,
                                finished_at=now_str(), speed=0)
            self.db.set_episode_state(int(task["drama_id"]), int(task["ep"]), "failed")
            self.db.invalidate_stats()
        except Exception:
            logger.exception("标记下载任务失败时出错 task=%s", task_id)

    def _process(self, task_id: int) -> None:
        # D01：领取时锁定代次，之后所有收尾只认这一代。
        generation = self._claim_generation(task_id)
        task = self.db.get_task(task_id)
        if not task or task["state"] != "queued":
            return
        drama = self.db.get_drama(int(task["drama_id"]))
        if not drama:
            self.db.update_task(task_id, state="failed", error="剧集或分集不存在")
            return
        # get_drama 返回 sqlite3.Row；下面有些分支（失败清理 / nfo 路径）用 .get()
        # 读字段，统一转 dict，避免失败时清理阶段再抛 AttributeError。
        drama = dict(drama)
        token = set_group(module_group(str(drama["module"] or "")))
        try:
            self._process_drama(task_id, task, drama, generation)
        finally:
            reset_group(token)

    # ------------------------------------------------------------------ helpers
    def _probe_media_duration(self, path: Path) -> float | None:
        """ffprobe 读媒体时长（秒）。
        D05：探测不到返回 None（缺 ffprobe、执行失败、输出非法或时长为 0），
        调用方不得把 None 当作“校验通过”。"""
        ffprobe = shutil.which("ffprobe")
        if not ffprobe:
            candidate = Path(str(self.ffmpeg)).parent / "ffprobe.exe"
            ffprobe = str(candidate) if candidate.exists() else ""
        if not ffprobe:
            return None
        try:
            proc = subprocess.run(
                [
                    ffprobe, "-v", "error",
                    "-show_entries", "format=duration",
                    "-of", "default=noprint_wrappers=1:nokey=1",
                    str(path),
                ],
                capture_output=True, text=True, timeout=90,
                creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            value = float(str(proc.stdout).strip())
            return value if value > 0 else None
        except (ValueError, subprocess.SubprocessError, OSError):
            return None

    def _check_duration(self, tmp: Path, episode: dict,
                        seg_info: dict | None, local_input: bool) -> str:
        """时长校验，返回警告文本（"" 表示通过），可靠基线不足时抛 RuntimeError。
        D05：可靠基线只有分段下载的播放列表总时长；站点分集时长不可靠，
        不作失败判据。ffprobe 探测不到时返回“未校验”警告，不直接放行也不判失败。"""
        reliable: int | None = None
        if local_input and seg_info and seg_info.get("duration"):
            try:
                duration = float(seg_info["duration"])
                if duration > 30:
                    reliable = int(duration)
            except (TypeError, ValueError):
                reliable = None
        actual = self._probe_media_duration(tmp)
        if actual is None:
            return DURATION_UNVERIFIED_NOTE
        if reliable is not None and actual < reliable * 0.9:
            raise RuntimeError(
                f"下载不完整：文件仅 {actual:.0f} 秒 / 流 {reliable} 秒"
                f"（分片中途失效，重试会换新地址）"
            )
        return ""

    def _ensure_metadata(self, drama: dict) -> bool:
        """下载前检查数据是否齐全：缺封面就重新采集一次该影片详情。

        返回 True 表示触发过补采（调用方需从库里重新读 drama）。
        """
        cover_text = str(drama.get("cover_path") or "").strip()
        cover = Path(cover_text) if cover_text else Path("/nonexistent-cover")
        site_cover = COVERS_DIR / f"{drama.get('site_id') or ''}.jpg"
        if cover_text and cover.is_file() and cover.stat().st_size > 0:
            return False
        if site_cover.is_file() and site_cover.stat().st_size > 0:
            self.db.execute(
                "UPDATE dramas SET cover_path=? WHERE site_id=?",
                (str(site_cover), str(drama.get("site_id") or "")),
            )
            return True
        source = str(drama.get("source") or "huangguo")
        scraper = self.scrapers.get(source)
        if scraper is None:
            return False
        try:
            detail = scraper.fetch_detail(str(drama["site_id"]))
        except Exception as exc:
            logger.warning("下载前补采详情失败 id=%s：%s", drama.get("id"), exc)
            return False
        try:
            self.db.apply_detail(str(drama["site_id"]), detail)
        except Exception as exc:
            logger.warning("下载前写回详情失败 id=%s：%s", drama.get("id"), exc)
        cover_url = str(detail.get("cover_url") or "")
        if cover_url:
            try:
                scraper.save_cover(str(drama["site_id"]), cover_url)
                logger.info("下载前补采封面成功 id=%s", drama.get("id"))
            except Exception as exc:
                logger.warning("下载前保存封面失败 id=%s：%s", drama.get("id"), exc)
        return True

    def _process_drama(self, task_id: int, task, drama, generation: int | None = None) -> None:
        episode = self.db.get_episode(int(task["drama_id"]), int(task["ep"]))
        if not episode:
            self.db.update_task(task_id, state="failed", error="剧集或分集不存在")
            return
        # D01：旧代次 worker 在这里就退出，不再碰新一代任务。
        if not self._is_current_generation(task_id, generation):
            return
        if self._is_stopped(task_id):
            self._finish_canceled(task_id, drama, episode, generation)
            return

        # 数据齐全才开下载：缺封面/缺详情时先重新采集一次，避免下完的条目没图
        try:
            if self._ensure_metadata(dict(drama)):
                fresh = self.db.get_drama(int(drama["id"]))
                if fresh:
                    drama = dict(fresh)
        except Exception as exc:
            logger.warning("下载前数据检查异常 id=%s：%s", drama.get("id"), exc)

        # 补采详情/封面期间用户可能已经点了取消：这里必须再确认一次，
        # 并用带条件的 UPDATE 落「下载中」，避免把已取消的任务改回 downloading
        if not self._is_current_generation(task_id, generation):
            return
        if self._is_stopped(task_id):
            self._finish_canceled(task_id, drama, episode, generation)
            return
        now = now_str()
        cur = self.db.execute(
            "UPDATE tasks SET state='downloading', started_at=?, progress=0, speed=0, updated_at=? "
            "WHERE id=? AND state='queued'",
            (now, now, task_id),
        )
        if cur.rowcount == 0:
            logger.info("下载任务已被取消，跳过 task=%s", task_id)
            self._finish_canceled(task_id, drama, episode, generation)
            return
        if not self._is_current_generation(task_id, generation):
            # 领取瞬间被取消又重入队：把新一代任务放回排队，本代直接退出。
            # 新一代若已被另一 worker 领取（state='downloading'），本行不匹配，不会误改。
            self.db.execute(
                "UPDATE tasks SET state='queued', updated_at=? WHERE id=? AND state='downloading'",
                (now_str(), task_id),
            )
            return
        self.db.set_episode_state(int(drama["id"]), int(episode["ep"]), "downloading")

        quality = task["quality"] or self.settings.get("quality", "hevc")
        last_error = ""
        # B7：转码兜底收敛用的两个状态：本代里 copy 连败次数、本代是否已经转过码。
        copy_failures = 0
        transcoded_this_run = False
        for attempt in range(1, 5):
            # D01：旧代次到这里就停，不再下载、不再写库。
            if not self._is_current_generation(task_id, generation):
                return
            if self._is_stopped(task_id) or self.stop_event.is_set():
                self._finish_stopped(task_id, drama, episode, generation)
                return
            if attempt == 4:
                # B7：以前第 4 次还会跑一次「无音轨 + 转码」的极端降级，收益极低
                # 却要独占转码闸门几十秒；现在直接判失败，把错误留给用户看。
                logger.warning(
                    "task=%s 已失败 3 次，不再做无音轨/转码极端降级，直接判定失败",
                    task_id,
                )
                break
            # HEVC 原画在部分 ffmpeg/容器环境可能不兼容；第二次起自动回退 H264。
            attempt_quality = "h264" if quality == "hevc" and attempt >= 2 else quality
            # B7：只有「copy 已连续失败 2 次且本代还没转过码」才允许转一次码。
            transcode_video = copy_failures >= 2 and not transcoded_this_run
            include_audio = attempt < 4
            try:
                warning = self._download_once(
                    task_id, dict(drama), dict(episode), attempt_quality,
                    include_audio=include_audio,
                    transcode_video=transcode_video,
                    deep_probe=attempt >= 2,
                    generation=generation,
                )
                # B7：成功即清零熔断计数。
                with self.lock:
                    self._consecutive_failures = 0
                if transcode_video:
                    transcoded_this_run = True
                if self._is_stopped(task_id) and self._is_current_generation(task_id, generation):
                    # 取消来得太晚：成品已经落盘，就当成功收尾，别把分集状态改回 pending
                    logger.info("取消晚于写入完成，保留成品 task=%s", task_id)
                    self.canceled.discard(task_id)
                    self.paused_ids.discard(task_id)
                    self.db.update_task(task_id, state="done", speed=0,
                                        finished_at=now_str(), error=warning or "")
                return
            except StaleGenerationError:
                # D01：本代已过时，静默退出，不写库、不清理新一代文件。
                return
            except CanceledError:
                self._finish_stopped(task_id, drama, episode, generation)
                return
            except Exception as exc:
                if not self._is_current_generation(task_id, generation):
                    return
                if getattr(exc, "canceled", False) or self._is_stopped(task_id):
                    # 分片下载/ffmpeg 里识别出的取消，不当作失败重试
                    self._finish_stopped(task_id, drama, episode, generation)
                    return
                last_error = str(exc)
                note = "（已回退 H264）" if attempt_quality != quality else ""
                if transcode_video:
                    note += "（视频转码兜底）"
                    transcoded_this_run = True
                else:
                    # 只有 copy 直通失败才累加，转码失败不该再触发转码兜底。
                    copy_failures += 1
                if not include_audio:
                    note += "（无音轨兜底）"
                self.db.update_task(task_id, error=f"第{attempt}次失败{note}: {last_error}")
                self.db.set_episode_state(int(drama["id"]), int(episode["ep"]), "queued")
                if attempt < 3:
                    # B7：指数退避 5/10 秒（上限 60）。固定 2*attempt 秒在站点
                    # 限流时几乎等于立即重试，会把限流窗口一直撑着。
                    delay = min(60.0, 5 * (2 ** (attempt - 1)))
                    # 退避期间可被停止/取消打断，避免停服务要等满退避。
                    self.stop_event.wait(delay)
                    if self._is_stopped(task_id):
                        self._finish_stopped(task_id, drama, episode, generation)
                        return
        # D01：全部尝试失败后落 failed 之前也要确认还是本代，否则新一代会被误判失败。
        if not self._is_current_generation(task_id, generation):
            return
        # B7：熔断计数（连续失败累加，成功在 _process_drama 里清零）。
        with self.lock:
            self._consecutive_failures += 1
        self.db.update_task(
            task_id, state="failed", error=last_error[-500:], finished_at=now_str(), speed=0
        )
        logger.error("download failed task=%s drama=%s ep=%s: %s",
                     task_id, drama["id"], episode["ep"], last_error[-800:])
        self.db.set_episode_state(int(drama["id"]), int(episode["ep"]), "failed")
        self._cleanup_tmp(drama, episode, task_id, generation)

    def _cleanup_tmp(self, drama, episode, task_id: int | None = None,
                     generation: int | None = None) -> None:
        """D06：只删属于本任务本代次的临时文件。
        临时文件名带 task_id 与代次后缀；分片缓存目录同样按任务+代次隔离。
        不再用跨任务的 .hg_{site}_{ep}_*.part.mp4 通配删除。"""
        site_id = drama["site_id"]
        ep = episode["ep"]
        if task_id is None:
            return
        suffix = f"_g{generation}" if generation is not None else ""
        try:
            target = nfo.episode_path(self.settings, drama, int(ep))
            own_tmp = target.parent / f".hg_{site_id}_{ep}_{task_id}{suffix}.part.mp4"
            if own_tmp.exists():
                own_tmp.unlink()
        except OSError:
            pass
        # 分片缓存：只删本任务本代次的目录（同名 glob 也限定 task_id+代次）。
        if generation is not None:
            for seg in TMP_DIR.glob(f"{site_id}_{ep}_*_t{task_id}_g{generation}_segs"):
                shutil.rmtree(seg, ignore_errors=True)

    def _finish_canceled(self, task_id: int, drama, episode,
                         generation: int | None = None) -> None:
        """用户取消/暂停的收尾。D01：只写自己领取的那一代；D03：取消与暂停分开判定，
        取消优先于暂停；没有用户意图时（如领取输给了另一 worker）不写库。"""
        if not self._is_current_generation(task_id, generation):
            return
        if task_id in self.canceled:
            state = "canceled"
        elif task_id in self.paused_ids:
            state = "paused"
        else:
            return
        self.db.update_task(task_id, state=state, finished_at=now_str(), speed=0)
        self.db.set_episode_state(int(drama["id"]), int(episode["ep"]), "pending")
        self.canceled.discard(task_id)
        if state == "canceled":
            self.paused_ids.discard(task_id)
        self._cleanup_tmp(drama, episode, task_id, generation)

    def _finish_interrupted(self, task_id: int, drama, episode,
                            generation: int | None = None) -> None:
        """D02：停机（stop_event）导致的中断不是用户取消：落回 queued，
        重启后自动续下，并留一条备注说明曾经中断过。"""
        if not self._is_current_generation(task_id, generation):
            return
        self.db.update_task(task_id, state="queued", error=INTERRUPTED_NOTE,
                            finished_at=None, speed=0)
        self.db.set_episode_state(int(drama["id"]), int(episode["ep"]), "queued")
        self._cleanup_tmp(drama, episode, task_id, generation)

    def _finish_stopped(self, task_id: int, drama, episode,
                        generation: int | None = None) -> None:
        """worker 停止时的分流：用户取消/暂停按用户意图落库，停机中断落回排队。"""
        if not self._is_current_generation(task_id, generation):
            return
        if task_id in self.canceled or task_id in self.paused_ids:
            self._finish_canceled(task_id, drama, episode, generation)
        elif self.stop_event.is_set():
            self._finish_interrupted(task_id, drama, episode, generation)

    # ------------------------------------------------------------------ one file
    def _download_once(self, task_id: int, drama: dict, episode: dict, quality: str,
                       include_audio: bool = True, transcode_video: bool = False,
                       deep_probe: bool = False, generation: int | None = None) -> str:
        """下载一集，成功返回警告文本（"" 表示正常完成；无音轨降级 / 时长未校验会带备注）。
        D01：中途发现代次已过时抛 StaleGenerationError，调用方静默退出，不写库。"""
        if not self._is_current_generation(task_id, generation):
            raise StaleGenerationError(f"任务已是新一代 task={task_id}")
        source = str(drama.get("source") or "huangguo")
        scraper = self.scrapers.get(source) or self.scraper
        if scraper is None:
            raise ScrapeError(f"未配置站点采集器: {source}")
        payload = scraper.get_playback(str(drama["site_id"]), int(episode["ep"]))
        streams = payload.get("streams") or {}
        # use_hevc 必须始终有值：后面 hvc1 tag 的判断要用（欧美的 mp4 直链没有 hevc 流，恒为 False）。
        use_hevc = quality == "hevc" and bool(streams.get("hevc"))
        url = ""
        # 适配器可实现 stream_url(payload, quality) 自定义画质选择
        # （欧美影视：720p 优先 720 直链，hevc/h264 取最高画质 mp4）。
        stream_url_fn = getattr(scraper, "stream_url", None)
        if callable(stream_url_fn):
            try:
                url = str(stream_url_fn(payload, quality) or "")
            except Exception:
                url = ""
        if not url:
            url = streams.get("hevc") if use_hevc else streams.get("main")
        if not url:
            raise ScrapeError("没有可用的视频流")
        headers = scraper.cdn_headers(payload) if hasattr(scraper, "cdn_headers") else Scraper.cdn_headers(payload)
        header_text = "".join(f"{key}: {value}\r\n" for key, value in headers.items())

        target = nfo.episode_path(self.settings, drama, int(episode["ep"]))
        target.parent.mkdir(parents=True, exist_ok=True)
        # 临时文件必须和最终文件在同一挂载点：Docker 里 /data 与 /downloads
        # 是两个独立 volume，跨挂载点 os.replace 会报 EXDEV。
        # D06：临时文件名带 task_id 与代次，只删本代次的精确路径，不通配清理。
        gen_suffix = f"_g{generation}" if generation is not None else ""
        tmp = target.parent / f".hg_{drama['site_id']}_{episode['ep']}_{task_id}{gen_suffix}.part.mp4"
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass

        # ------------------------------------------------------------------
        # 分段流（欧美影视）：先逐片下载到本地缓存（断点续传，重试不浪费
        # 流量；token 失效自动刷新续传），再让 ffmpeg 本地合并。所选流是
        # HLS 且适配器实现了 download_stream 时启用。
        local_input = False
        # 缓存目录按画质分开：1080p 失败回退 720p 时，绝不能再复用上一个画质的
        # init/分片（track id 对不上，ffmpeg 会报 no tfhd was found）。
        # D06：分片缓存再按任务与代次隔离，同集的另一任务不得共用、不得删除。
        seg_dir = TMP_DIR / f"{drama['site_id']}_{episode['ep']}_{quality}_t{task_id}{gen_suffix}_segs"
        seg_info: dict = {}
        download_stream = getattr(scraper, "download_stream", None)
        if callable(download_stream) and ".m3u8" in url:
            seg_state = {"last_db": 0.0, "bytes": 0, "time": time.time()}

            def seg_progress(done: int, total: int, bytes_done: int) -> None:
                now = time.time()
                if now - seg_state["last_db"] < 1.5:
                    return
                elapsed = max(0.001, now - seg_state["time"])
                speed = max(0.0, (bytes_done - seg_state["bytes"]) / elapsed)
                self.db.update_task(
                    task_id,
                    progress=round(min(99.0, done / max(1, total) * 100), 1),
                    size=bytes_done,
                    speed=round(speed, 0),
                )
                seg_state.update(last_db=now, bytes=bytes_done, time=now)

            stream_kwargs = {
                "progress": seg_progress,
                # 分片阶段也要能取消/暂停/停机：旧实现只看 canceled，导致
                # 「暂停」和停机在 HLS 分片下载期间完全不生效。
                "should_cancel": lambda: (
                    task_id in self.canceled
                    or task_id in self.paused_ids
                    or self.stop_event.is_set()
                ),
            }
            try:
                if "max_speed_kbps" in inspect.signature(download_stream).parameters:
                    stream_kwargs["max_speed_kbps"] = int(
                        self.settings.get_float("max_speed_mbps", 0) * 1024)
            except (TypeError, ValueError) as exc:
                # B13：限速配置写错时以前静默失效（用户以为限速了其实没限），
                # 这里给一条 warning。
                logger.warning("读取限速配置失败，本次不限速: %s: %s",
                               type(exc).__name__, exc)
            seg_info = download_stream(
                payload, str(drama["site_id"]), int(episode["ep"]), quality,
                seg_dir, **stream_kwargs,
            )
            if seg_info.get("playlist"):
                url = str(seg_info["playlist"])
                local_input = True

        # 分片阶段没有 ffmpeg 进程可杀，用户可能在下载中被取消：这里兜一次
        if not self._is_current_generation(task_id, generation):
            raise StaleGenerationError(f"任务已是新一代 task={task_id}")
        if task_id in self.canceled or task_id in self.paused_ids:
            raise CanceledError()

        duration = int(episode.get("duration") or 0)
        # 100M 探测会让 ffmpeg 在正式解码前最多先读 100MB，每集启动多等几秒；
        # 首次尝试用 20M，失败重试时再放宽到 100M 兜底异常流。
        probe_size = "100M" if deep_probe else "20M"
        if local_input:
            # 分段流自带目标画质（1080/720 原生变体），本地合并直接封装，
            # 不再转码；也无需远程请求头/重连参数。
            cmd = [
                self.ffmpeg,
                "-y",
                "-hide_banner",
                "-loglevel", "error",
                "-progress", "pipe:1",
                "-nostats",
                "-analyzeduration", probe_size,
                "-probesize", probe_size,
                "-i", url,
                "-map", "0:v:0",
            ]
            if include_audio:
                cmd += ["-map", "0:a:0?", "-c:a", "aac", "-b:a", "128k"]
            else:
                cmd += ["-an"]
            cmd += ["-c:v", "copy", "-movflags", "+faststart",
                    "-max_muxing_queue_size", "2048", "-f", "mp4", str(tmp)]
        else:
            cmd = [
                self.ffmpeg,
                "-y",
                "-hide_banner",
                "-loglevel", "error",
                "-progress", "pipe:1",
                "-nostats",
                "-headers", header_text,
                # 30 秒无数据即判死连接（默认 120s 太久，卡住的分片会拖住整个任务）
                "-rw_timeout", "30000000",
                # 分片连接被 CDN 掐断时自动重连
                "-reconnect", "1",
                "-reconnect_streamed", "1",
                "-reconnect_delay_max", "5",
                "-analyzeduration", probe_size,
                "-probesize", probe_size,
                "-i", url,
                "-map", "0:v:0",
            ]
            if include_audio:
                cmd += ["-map", "0:a:0?"]
            if quality == "720p":
                cmd += [
                    "-vf", "scale=-2:720",
                    # B7：显式限线程，否则 libx264 默认按核数起线程，NAS 上直接打满。
                    "-threads", "2",
                    "-filter_threads", "1",
                    "-c:v", "libx264",
                    "-preset", "veryfast",
                    "-crf", "23",
                    "-x264-params", "threads=2:lookahead_threads=1",
                ]
                if include_audio:
                    cmd += ["-c:a", "aac", "-b:a", "128k"]
                else:
                    cmd += ["-an"]
            else:
                if transcode_video:
                    # 某些 HLS 流的宽高/SPS 在 copy 时不可用，导致
                    # "dimensions not set / Could not write header"，转码可补齐参数。
                    cmd += [
                        "-c:v", "libx264",
                        "-preset", "veryfast",
                        "-crf", "20",
                        "-pix_fmt", "yuv420p",
                        # B7：同上，转码线程数固定 2，避免独占全部核心。
                        "-threads", "2",
                        "-filter_threads", "1",
                        "-x264-params", "threads=2:lookahead_threads=1",
                    ]
                else:
                    # 视频原样复制；音频统一转 AAC，避开 ADTS/AAC 头不兼容导致
                    # aac_adtstoasc 在 MP4 封装时报 Invalid data。
                    cmd += ["-c:v", "copy"]
                if include_audio:
                    cmd += ["-c:a", "aac", "-b:a", "128k"]
                else:
                    cmd += ["-an"]
                if use_hevc and not transcode_video:
                    cmd += ["-tag:v", "hvc1"]
            cmd += ["-movflags", "+faststart", "-max_muxing_queue_size", "2048", "-f", "mp4", str(tmp)]

        env = os.environ.copy()
        proxy = self.settings.get("proxy").strip()
        if proxy:
            env["http_proxy"] = proxy
            env["https_proxy"] = proxy

        creationflags = CREATE_NO_WINDOW if os.name == "nt" else 0
        started = time.time()
        total_size = 0
        prev_size = 0
        prev_time = started
        last_db = 0.0
        error_lines: list[str] = []
        # B7：真正的转码（720p 压缩 / copy 兜底转码）必须持全局闸门；分段合并
        # 与 copy 直通不占锁，避免正常下载被单个转码任务堵住。
        transcodes = (not local_input) and (quality == "720p" or transcode_video)
        transcode_held = self._acquire_transcode_gate(transcodes, task_id, generation)
        heavy_held = False
        if transcode_held:
            # C3：拿到转码专有闸门后再占一个全局重型名额。顺序固定为「先专有、
            # 后全局」，而语音识别/PDF 渲染只拿全局闸门，因此不存在等待环。
            # 目的是别让转码和识别/PDF 渲染叠在一起把 CPU 全吃满。
            # 等待期间每秒探一次取消，别让「点了停止」卡在排队上；返回值必须接住，
            # 没拿到就归还转码专有闸门退出，否则 finally 里会多还一个 heavy 名额。
            heavy_held = acquire_heavy(cancel=lambda: (
                not self._is_current_generation(task_id, generation)
                or self._is_stopped(task_id)
                or self.stop_event.is_set()))
            if not heavy_held:
                _TRANSCODE_SEM.release()
                transcode_held = False
                raise CanceledError()
        # 停机时绝不启动新的 ffmpeg（shutdown 只会 kill 当时已注册的进程，
        # 这里若放过去就会留下一个没人管的子进程继续跑完整集）。
        if self.stop_event.is_set():
            if heavy_held:
                release_heavy()
                heavy_held = False
            if transcode_held:
                _TRANSCODE_SEM.release()
                transcode_held = False
            raise CanceledError()
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=env,
                creationflags=creationflags,
            )
        except Exception:
            # 起进程都失败时闸门必须立刻归还，否则整个下载池会永久卡死。
            if heavy_held:
                release_heavy()
                heavy_held = False
            if transcode_held:
                _TRANSCODE_SEM.release()
            raise
        with self.lock:
            self.procs[task_id] = proc

        # 停滞看门狗：HLS 分片连接被 CDN 挂住时 ffmpeg 不退出也不报错，
        # 进度会冻住。90 秒无新进度直接杀掉进程，走正常失败重试
        # （重试会重新 get_playback 拿新 token / 换可用 CDN）。
        stall_state = {"last": time.time()}
        stall_event = threading.Event()

        def stall_watchdog():
            while proc.poll() is None:
                time.sleep(5)
                if time.time() - stall_state["last"] > self.STALL_KILL_SECONDS:
                    stall_event.set()
                    # B7：stall 兜底也要 wait + 关管道，否则僵尸 + fd 泄漏。
                    self._kill_proc(proc)
                    return

        watchdog = threading.Thread(target=stall_watchdog, name=f"stall-{task_id}", daemon=True)
        watchdog.start()
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                line = line.strip()
                if not self._is_current_generation(task_id, generation):
                    self._kill_proc(proc)
                    raise StaleGenerationError(f"任务已是新一代 task={task_id}")
                if task_id in self.canceled or task_id in self.paused_ids:
                    self._kill_proc(proc)
                    raise CanceledError()
                if "=" not in line:
                    if line:
                        error_lines.append(line)
                        error_lines = error_lines[-8:]
                    continue
                key, _, value = line.partition("=")
                if key == "total_size":
                    try:
                        new_size = int(value)
                    except ValueError:
                        continue
                    if new_size != total_size:
                        total_size = new_size
                        stall_state["last"] = time.time()
                elif key == "out_time_ms":
                    try:
                        seconds = int(value) / 1_000_000
                    except ValueError:
                        continue
                    stall_state["last"] = time.time()
                    now = time.time()
                    if duration > 0:
                        progress = min(99.0, seconds / duration * 100)
                    else:
                        progress = 0.0
                    if now - last_db >= 1.5:
                        elapsed = max(0.001, now - prev_time)
                        speed = max(0.0, (total_size - prev_size) / elapsed)
                        self.db.update_task(
                            task_id,
                            progress=round(progress, 1),
                            size=total_size,
                            speed=round(speed, 0),
                        )
                        prev_size, prev_time = total_size, now
                        last_db = now
                elif key == "speed" and value.strip() == "N/A":
                    continue
            returncode = proc.wait()
        finally:
            with self.lock:
                self.procs.pop(task_id, None)
            # B7/C3：两道闸门必须在任何退出路径上归还（先还全局、再还转码专有）。
            if heavy_held:
                release_heavy()
                heavy_held = False
            if transcode_held:
                _TRANSCODE_SEM.release()

        if not self._is_current_generation(task_id, generation):
            raise StaleGenerationError(f"任务已是新一代 task={task_id}")
        if task_id in self.canceled or task_id in self.paused_ids:
            raise CanceledError()
        if stall_event.is_set():
            raise RuntimeError(
                f"下载停滞超过 {self.STALL_KILL_SECONDS} 秒（CDN 分片连接挂起），已中断"
            )
        if returncode != 0 or not tmp.exists() or tmp.stat().st_size < 1024:
            detail = " | ".join(error_lines[-4:]) or f"ffmpeg 退出码 {returncode}"
            raise RuntimeError(detail[:600])

        # 时长校验：HLS 分片 token 中途失效时，ffmpeg 会静默跳过剩余分片
        # 并正常退出（exit 0），产出被截断的"成功"文件。校验基线只用
        # 分段下载的播放列表总时长（流的地面真值）；站点解析的时长
        # 可能抓到推荐位视频的数字，不能作为判据（D05）。
        duration_warning = self._check_duration(tmp, episode, seg_info, local_input)
        # D04：第四次降级到无音轨的产物不得判为干净的完成；D05：时长未校验也要留警告。
        # 警告写进任务 error，不清除，界面与统计能看到。
        warnings = []
        if not include_audio:
            warnings.append(DEGRADED_NO_AUDIO_NOTE)
        if duration_warning:
            warnings.append(duration_warning)
        warning_text = "；".join(warnings)

        size = tmp.stat().st_size
        os.replace(tmp, target)
        # 下载成功：清理分片缓存（失败/取消时保留，供下次断点续传）。
        # 本地合并成功要删；回退 ffmpeg 直连时 seg_dir 可能已被建出来但没用上，也一并删。
        shutil.rmtree(seg_dir, ignore_errors=True)
        self.db.set_episode_state(
            int(drama["id"]), int(episode["ep"]), "done", str(target), size
        )
        self.db.update_task(
            task_id,
            state="done",
            progress=100,
            size=size,
            speed=0,
            finished_at=now_str(),
            error=warning_text,
        )
        # 让侧栏「已下载/更新」等统计尽快反映，一次写入 = 一次失效（后台低频重算）。
        self.db.invalidate_stats()

        # 集封面：从刚下载的视频抽帧，写 -thumb.jpg
        try:
            fresh = self._drama_for_nfo(int(drama["id"]))
            episode_info = dict(episode)
            episode_info.update({"file_path": str(target), "state": "done"})
            thumb = nfo.generate_episode_thumb(self.settings, fresh, episode_info, str(target))
            if thumb:
                self.db.set_episode_cover(int(drama["id"]), int(episode["ep"]), thumb)
            episodes = [dict(row) for row in self.db.get_episodes(int(drama["id"]))]
            nfo.prepare_show(self.settings, fresh, episodes)
            nfo.write_episode_nfo(self.settings, fresh, episode_info)
        except Exception as exc:
            # 媒体信息写入失败也要保留已有的降级/未校验警告，不覆盖。
            note = f"媒体信息写入失败: {exc}"[:300]
            if warning_text:
                note = f"{warning_text}；{note}"[:400]
            self.db.update_task(task_id, error=note)

        progress = self.db.refresh_drama_progress(int(drama["id"]))
        if progress["total_ep"] > 0 and progress["done_ep"] >= progress["total_ep"]:
            if self.settings.get_bool("auto_tag_done", True):
                tag_id = self.db.ensure_tag("已下载", "#3fb950", "system")
                self.db.add_tag_to_drama(int(drama["id"]), tag_id)
            self.db.clear_update(int(drama["id"]))

        # 字幕：新下载的片子直接进字幕队列（抽字幕 → 大模型译中文 → 写 .zh.srt）。
        # E04：不要先以“大模型未配置”整集跳过——SubtitleManager 会先抽取视频
        # 自带的中文内嵌字幕，只有既无内嵌字幕、又没配置翻译引擎时才会落为
        # 配置类 skipped，配好后可恢复。
        if self.subtitles is not None and self.settings.get_bool("sub_auto", True):
            try:
                if self.subtitles.enqueue_episode(int(drama["id"]), int(episode["ep"]), str(target)):
                    logger.info("已加入字幕队列：%s", target.name)
            except Exception as exc:
                logger.warning("加入字幕队列失败 %s：%s", target.name, exc)

        return warning_text

    def _drama_for_nfo(self, drama_id: int) -> dict:
        row = self.db.get_drama(drama_id)
        data = dict(row) if row else {}
        try:
            data["tags_site"] = json.loads(data.get("tags_json") or "[]")
        except Exception:
            data["tags_site"] = []
        try:
            data["actors"] = json.loads(data.get("actors_json") or "[]")
        except Exception:
            data["actors"] = []
        if not data.get("cover_path"):
            candidate = COVERS_DIR / f"{data.get('site_id')}.jpg"
            if candidate.exists():
                data["cover_path"] = str(candidate)
        return data

    # -------------------------------------------------------------------- status
    def active(self, group: str = "", drama_id: int = 0) -> list[dict]:
        return self.db.active_tasks(group=group, drama_id=drama_id)

    def summary(self, group: str = "") -> dict:
        # 活动轮询每 2 秒一次，任务总数不需要实时到毫秒；2 秒缓存能显著减少 NAS 上的全表扫描。
        cache_key = group or "__all__"
        now = time.monotonic()
        cached = self._summary_cache.get(cache_key)
        if cached and now - cached[0] < 2.0:
            return dict(cached[1])
        # 队列整体进度与 ETA（审计 P1-1）：以前只有每条任务的百分比，30 集一起下时
        # 不知道总体还剩多久。这里在原来那一条聚合 SQL 里顺手把字节和速度算出来，
        # 不多一次查询，也不改变任何写入逻辑。
        #   remaining_bytes：正在下载的任务按 progress 反推剩余字节
        #   avg_done_size：已完成任务的平均体积，用来估排队中还没开始的任务
        if group:
            table = self.db.scope_table(group)
            query = f"""SELECT
                 SUM(CASE WHEN t.state='downloading' THEN 1 ELSE 0 END) AS downloading,
                 SUM(CASE WHEN t.state='queued' THEN 1 ELSE 0 END) AS queued,
                 SUM(CASE WHEN t.state='done' THEN 1 ELSE 0 END) AS done,
                 SUM(CASE WHEN t.state='failed' THEN 1 ELSE 0 END) AS failed,
                 SUM(CASE WHEN t.state='paused' THEN 1 ELSE 0 END) AS paused_tasks,
                 SUM(CASE WHEN t.state='waiting_disk' THEN 1 ELSE 0 END) AS waiting_disk,
                 SUM(CASE WHEN t.state='done' AND t.error LIKE '%无音轨降级%' THEN 1 ELSE 0 END) AS degraded,
                 SUM(CASE WHEN t.state='downloading' THEN COALESCE(t.speed, 0) ELSE 0 END) AS speed,
                 SUM(CASE WHEN t.state='downloading' AND t.progress > 0
                          THEN COALESCE(t.size, 0) * (100.0 - t.progress) / t.progress ELSE 0 END) AS remaining_bytes,
                 AVG(CASE WHEN t.state='done' AND t.size > 0 THEN t.size END) AS avg_done_size
               FROM tasks t JOIN {table} d ON d.id=t.drama_id"""
        else:
            query = """SELECT
                 SUM(CASE WHEN state='downloading' THEN 1 ELSE 0 END) AS downloading,
                 SUM(CASE WHEN state='queued' THEN 1 ELSE 0 END) AS queued,
                 SUM(CASE WHEN state='done' THEN 1 ELSE 0 END) AS done,
                 SUM(CASE WHEN state='failed' THEN 1 ELSE 0 END) AS failed,
                 SUM(CASE WHEN state='paused' THEN 1 ELSE 0 END) AS paused_tasks,
                 SUM(CASE WHEN state='waiting_disk' THEN 1 ELSE 0 END) AS waiting_disk,
                 SUM(CASE WHEN state='done' AND error LIKE '%无音轨降级%' THEN 1 ELSE 0 END) AS degraded,
                 SUM(CASE WHEN state='downloading' THEN COALESCE(speed, 0) ELSE 0 END) AS speed,
                 SUM(CASE WHEN state='downloading' AND progress > 0
                          THEN COALESCE(size, 0) * (100.0 - progress) / progress ELSE 0 END) AS remaining_bytes,
                 AVG(CASE WHEN state='done' AND size > 0 THEN size END) AS avg_done_size
               FROM tasks"""
        row = self.db.query_one(query)
        speed = float(row["speed"] or 0) if row else 0.0
        remaining = float(row["remaining_bytes"] or 0) if row else 0.0
        avg_size = float(row["avg_done_size"] or 0) if row else 0.0
        pending = (int(row["queued"] or 0) + int(row["paused_tasks"] or 0)
                   + int(row["waiting_disk"] or 0)) if row else 0
        # 排队的任务还没开始，没有字节数，用已完成任务的平均体积估一个；都没有就只报速度。
        remaining += pending * avg_size
        eta = int(remaining / speed) if speed > 0 and remaining > 0 else None
        result = {
            "downloading": int(row["downloading"] or 0) if row else 0,
            "queued": int(row["queued"] or 0) if row else 0,
            "done": int(row["done"] or 0) if row else 0,
            "failed": int(row["failed"] or 0) if row else 0,
            "paused_tasks": int(row["paused_tasks"] or 0) if row else 0,
            "waiting_disk": int(row["waiting_disk"] or 0) if row else 0,
            "degraded": int(row["degraded"] or 0) if row else 0,
            "speed": int(speed),
            "remaining_bytes": int(remaining),
            "eta_seconds": eta,
            "paused": self.paused.is_set(),
            "workers": self.worker_count,
            "ffmpeg": self.ffmpeg,
        }
        self._summary_cache[cache_key] = (now, result)
        return dict(result)
