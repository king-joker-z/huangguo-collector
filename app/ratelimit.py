"""按 host 的全局最小请求间隔（P2：request_delay 真正全局限速）。

以前 ``request_delay`` 是每个线程各睡各的：8 个扫描线程 + 0.15s 的聚合
QPS 约 53，24 个下载线程能到 160，用户以为「每 0.15 秒一次」其实完全
不是。更麻烦的是各适配器自己实现：写真源没有 delay，Danryoku 又把 delay
封顶 1 秒，新适配器很容易把站点打急，429/封 IP 最后被误判成「站点改版」。

这里用一个进程级、按 host 的「预约下一个发送时间」：

- 线程进 ``wait()`` 先在锁内预约一个发送时刻，再在锁外睡到那个时刻；
- 同一 host 的所有线程因此严格按 ``delay`` 排队，聚合 QPS ≈ 1/delay；
- 不同 host 互不影响（页面站和图片 CDN 不会互相拖）；
- ``penalty()`` 用于 403/429：同一 host 整体冷却，冷却结束后重新排队；
- delay<=0 正常时直接放行，但冷却期间仍会等待，避免旧预约点在冷却中放行。

只做「最小间隔」，不做令牌桶突发：采集器不需要突发，稳定更重要。
"""
from __future__ import annotations

import threading
import time
from urllib.parse import urlparse

_lock = threading.Lock()
_next_at: dict[str, float] = {}
_blocked_until: dict[str, float] = {}


def host_of(url: str) -> str:
    try:
        return (urlparse(str(url or "")).netloc or "").lower()
    except Exception:
        return ""


def wait(host: str, delay: float) -> None:
    """预约并等待该 host 的下一个发送时刻。delay<=0 时立即返回。"""
    try:
        delay = float(delay or 0.0)
    except (TypeError, ValueError):
        delay = 0.0
    if not host:
        return
    reserved = False
    while True:
        with _lock:
            now = time.monotonic()
            blocked = _blocked_until.get(host, 0.0)
            if blocked > now:
                # 冷却期间不占预约位；冷却结束后重新排队。已经预约过
                # 的线程也要丢掉旧预约，不能在冷却中按旧时刻放行。
                reserved = False
                pause = blocked - now
            elif not reserved:
                slot = max(now, _next_at.get(host, 0.0))
                if delay > 0:
                    _next_at[host] = slot + delay
                else:
                    _next_at[host] = max(_next_at.get(host, 0.0), slot)
                reserved = True
                pause = slot - now
            else:
                # 已经睡到自己的预约时刻，且没有冷却，放行。
                pause = 0
        if pause <= 0:
            return
        time.sleep(pause)


def penalty(host: str, seconds: float) -> None:
    """站点返回 403/429 时让同一 host 的所有线程一起冷却。"""
    if not host:
        return
    try:
        seconds = float(seconds or 0.0)
    except (TypeError, ValueError):
        seconds = 0.0
    if seconds <= 0:
        return
    with _lock:
        now = time.monotonic()
        until = max(now, _blocked_until.get(host, 0.0), _next_at.get(host, 0.0)) + seconds
        _blocked_until[host] = until
        # 已经预约的请求也推到冷却结束之后，避免冷却期间继续打站点。
        _next_at[host] = max(_next_at.get(host, 0.0), until)


def blocked_for(host: str) -> float:
    """当前 host 还需冷却多少秒（诊断/测试用）。"""
    with _lock:
        return max(0.0, _blocked_until.get(host, 0.0) - time.monotonic())


def reset() -> None:
    """清空预约/冷却表（测试用；运行期重启进程也会清空）。"""
    with _lock:
        _next_at.clear()
        _blocked_until.clear()


def pending_hosts() -> dict[str, float]:
    """当前预约表快照，便于诊断/测试。"""
    with _lock:
        return dict(_next_at)
