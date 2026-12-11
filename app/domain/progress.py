"""统一进度契约：所有长任务对外只暴露这一组字段。

以前每个管理器自己定义字段（done/total、page/pages、current_done/current_total、
scanned/total、progress……），前端每个页面自己算百分比，于是出现了「running 时
显示 100%」「总数未知时画 3% 假条」「失败不计入完成，条永远到不了 100%」这些问题。

这里把契约固定成一条可断言的数据结构，后端各管理器用 :func:`progress_from_job`
适配旧字段，前端只用 :func:`Progress.to_dict` 的结果渲染。

契约（不是建议，是可测的断言）：

1. ``state=running`` 时 ``percent`` 最多 99，100 只属于终态；
2. ``failed`` 单独计数，不混进 ``done``；已知 ``total`` 时 ``done + failed <= total``；
3. 终态必须带 ``finished_at``，至少保留 10 分钟供前端展示；
4. ``total=None`` 表示总量未知，前端画 indeterminate 条纹，不画假百分比；
5. ``sub_done/sub_total`` 表示「当前子项」的进度（当前分类的页、当前套图的图片），
   与整体的 ``done/total`` 同时展示，两层进度互不覆盖。
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Mapping

IDLE = "idle"
QUEUED = "queued"
RUNNING = "running"
DONE = "done"
ERROR = "error"
PARTIAL = "partial"
CANCELED = "canceled"

ACTIVE_STATES = frozenset({QUEUED, RUNNING})
TERMINAL_STATES = frozenset({DONE, ERROR, PARTIAL, CANCELED})

# 老代码里同一件事有多种写法：失败叫 error/failed，停止叫 stopped/canceled。
_STATE_ALIASES = {
    "idle": IDLE,
    "": IDLE,
    "pending": QUEUED,
    "queued": QUEUED,
    "waiting": QUEUED,
    "running": RUNNING,
    "active": RUNNING,
    "done": DONE,
    "success": DONE,
    "finished": DONE,
    "error": ERROR,
    "failed": ERROR,
    "failure": ERROR,
    "partial": PARTIAL,
    "partially_done": PARTIAL,
    "canceled": CANCELED,
    "cancelled": CANCELED,
    "stopped": CANCELED,
    "interrupted": ERROR,
}

# 终态在数据库里保留多久：10 分钟，足够用户切回来看到「完成 970 / 失败 30」。
TERMINAL_TTL_SECONDS = 600


def normalize_state(value: Any) -> str:
    """把各管理器五花八门的状态名收敛到六个状态。未知状态当作 idle。"""
    return _STATE_ALIASES.get(str(value or "").strip().lower(), IDLE)


def is_terminal(value: Any) -> bool:
    return normalize_state(value) in TERMINAL_STATES


def _int(value: Any, default: int = 0) -> int:
    try:
        if value is None or value == "":
            return default
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _optional_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _clamp_percent(value: float) -> int:
    return max(0, min(100, int(value)))


@dataclass
class Progress:
    """一条任务的进度快照。字段全部可 JSON 序列化。"""

    state: str = IDLE
    phase: str = ""
    done: int = 0
    total: int | None = None
    unit: str = ""
    failed: int = 0
    # 当前子项：当前分类第几页 / 当前套图第几张 / 当前字幕第几条
    sub_done: int | None = None
    sub_total: int | None = None
    sub_unit: str = ""
    message: str = ""
    started_at: str = ""
    updated_at: str = ""
    finished_at: str = ""
    eta_seconds: int | None = None
    # 前端展示用的附加信息（任务名、队列长度等），不参与计算
    title: str = ""
    queue: int = 0

    def __post_init__(self) -> None:
        self.state = normalize_state(self.state)
        self.done = max(0, _int(self.done))
        self.failed = max(0, _int(self.failed))
        total = _optional_int(self.total)
        self.total = total if total and total > 0 else None
        self.sub_done = _optional_int(self.sub_done)
        self.sub_total = _optional_int(self.sub_total)
        if self.sub_total is not None and self.sub_total <= 0:
            self.sub_total = None
            self.sub_done = None
        if self.sub_done is not None:
            self.sub_done = max(0, self.sub_done)
            if self.sub_total is not None:
                self.sub_done = min(self.sub_done, self.sub_total)
        # 契约 2：分母是权威，分子不能超过它。done 是「真实成功数」，优先保留；
        # failed 是附属计数，超出部分被钳掉。约束调用方：done 只能写成功数，
        # 绝不能把「已处理」写进 done（否则真实失败会被这里钳成 0）。
        if self.total is not None:
            self.done = min(self.done, self.total)
            if self.done + self.failed > self.total:
                self.failed = max(0, self.total - self.done)
        self.eta_seconds = _optional_int(self.eta_seconds)
        self.queue = max(0, _int(self.queue))

    # ---------------------------------------------------------------- 派生量
    @property
    def percent(self) -> int | None:
        """百分比；None 表示总量未知，前端应画 indeterminate。"""
        if self.state == IDLE:
            return None
        if self.total is None:
            return 100 if self.state == DONE else None
        if self.state in ACTIVE_STATES:
            # 契约 1：running 永远不到 100，避免「卡在 100% 还在跑」。
            return min(99, _clamp_percent(self.done * 100 / self.total))
        counted = self.done
        if self.state in (PARTIAL, ERROR):
            counted += self.failed
        return _clamp_percent(counted * 100 / self.total)

    @property
    def sub_percent(self) -> int | None:
        if not self.sub_total:
            return None
        done = self.sub_done or 0
        if self.state in ACTIVE_STATES:
            return min(99, _clamp_percent(done * 100 / self.sub_total))
        return _clamp_percent(done * 100 / self.sub_total)

    @property
    def processed(self) -> int:
        """已处理总数 = 成功 + 失败。进度条长度用它，明细用它俩分别展示。"""
        total = self.done + self.failed
        if self.total is not None:
            total = min(total, self.total)
        return max(0, total)

    @property
    def pending(self) -> int | None:
        """剩余未处理数；None 表示总量未知。"""
        if self.total is None:
            return None
        return max(0, self.total - self.processed)

    @property
    def indeterminate(self) -> bool:
        return self.state in ACTIVE_STATES and self.percent is None

    @property
    def terminal(self) -> bool:
        return self.state in TERMINAL_STATES

    @property
    def tone(self) -> str:
        """前端色调：ok / warn / bad / ''。"""
        if self.state == DONE:
            return "ok"
        if self.state == PARTIAL:
            return "warn"
        if self.state == ERROR:
            return "bad"
        if self.state == CANCELED:
            return "warn"
        return ""

    def to_dict(self) -> dict:
        data = asdict(self)
        data.update(
            state=self.state,
            percent=self.percent,
            sub_percent=self.sub_percent,
            indeterminate=self.indeterminate,
            terminal=self.terminal,
            tone=self.tone,
            processed=self.processed,
            pending=self.pending,
            # canceled 也是终态：前端按 finished 决定停止轮询，漏掉它会让
            # 「已停止」的任务一直转圈（T7）。
            finished=self.state in TERMINAL_STATES,
        )
        return data


def progress_from_job(job: Mapping[str, Any] | None, *,
                      unit: str = "", title: str = "") -> Progress:
    """把任一管理器的旧 job dict 适配成统一进度。

    兼容的字段（存在就用）：
    ``state/done/total/failed/unit/phase/message/current``
    ``sub_done/sub_total/current_done/current_total``
    ``page/pages``（扫描分类内的页码）
    ``started_at/updated_at/finished_at/eta_seconds/queue``

    ``current`` 是旧版「当前在做什么」的文案，只在没有 message 时兜底。
    """
    job = dict(job or {})
    total = _optional_int(job.get("total"))
    done = _int(job.get("done"))
    failed = _int(job.get("failed"))

    sub_done = _optional_int(job.get("sub_done"))
    sub_total = _optional_int(job.get("sub_total"))
    sub_unit = str(job.get("sub_unit") or "")
    if not sub_total:
        # 旧字段：写真采集/合并曾把「当前这一本」写进 current_total。
        legacy_total = _optional_int(job.get("current_total"))
        if legacy_total:
            sub_done = _optional_int(job.get("current_done")) or 0
            sub_total = legacy_total
    if not sub_total:
        # 扫描分类内的页码：page/pages 是「当前分类」的子进度。
        pages = _optional_int(job.get("pages"))
        if pages:
            sub_done = max(0, (_optional_int(job.get("page")) or 0) - 1)
            sub_total = pages

    message = str(job.get("message") or "")
    current = str(job.get("current") or "")
    if current and current not in message:
        message = f"{message} · {current}" if message else current

    return Progress(
        state=job.get("state"),
        phase=str(job.get("phase") or ""),
        done=done,
        total=total,
        unit=str(job.get("unit") or unit or ""),
        failed=failed,
        sub_done=sub_done,
        sub_total=sub_total,
        sub_unit=str(job.get("sub_unit") or sub_unit or ""),
        message=message,
        started_at=str(job.get("started_at") or ""),
        updated_at=str(job.get("updated_at") or ""),
        finished_at=str(job.get("finished_at") or ""),
        eta_seconds=_optional_int(job.get("eta_seconds")),
        title=str(job.get("title") or title or ""),
        queue=_int(job.get("queue")),
    )


def attach_progress(job: dict, *, unit: str = "", title: str = "") -> dict:
    """就地补一个 ``progress`` 字段，旧字段原样保留（兼容旧前端/旧脚本）。"""
    job["progress"] = progress_from_job(job, unit=unit, title=title).to_dict()
    return job


__all__ = [
    "Progress",
    "progress_from_job",
    "attach_progress",
    "normalize_state",
    "is_terminal",
    "TERMINAL_STATES",
    "ACTIVE_STATES",
    "TERMINAL_TTL_SECONDS",
    "IDLE",
    "QUEUED",
    "RUNNING",
    "DONE",
    "ERROR",
    "PARTIAL",
    "CANCELED",
]
