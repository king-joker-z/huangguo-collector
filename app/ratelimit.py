"""按 host 的全局最小请求间隔（P2：request_delay 真正全局限速）。

以前 ``request_delay`` 是每个线程各睡各的：8 个扫描线程 + 0.15s 的聚合
QPS 约 53，24 个下载线程能到 160，用户以为「每 0.15 秒一次」其实完全
不是。更麻烦的是各适配器自己实现：写真源没有 delay，Danryoku 又把 delay
封顶 1 秒，新适配器很容易把站点打急，429/封 IP 最后被误判成「站点改版」。

这里用一个进程级、按 host 的「预约下一个发送时间」：

- 线程进 ``wait()`` 先在锁内预约一个发送时刻，再在锁外睡到那个时刻；
- 同一 host 的所有线程因此严格按 ``delay`` 排队，聚合 QPS ≈ 1/delay；
- 不同 host 互不影响（页面站和图片 CDN 不会互相拖）；
- delay<=0 直接放行，零开销。

只做「最小间隔」，不做令牌桶突发：采集器不需要突发，稳定更重要。
"""
from __future__ import annotations

import threading
import time
from urllib.parse import urlparse

_lock = threading.Lock()
_next_at: dict[str, float] = {}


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
    if delay <= 0 or not host:
        return
    with _lock:
        now = time.monotonic()
        slot = max(now, _next_at.get(host, 0.0))
        _next_at[host] = slot + delay
    pause = slot - now
    if pause > 0:
        time.sleep(pause)


def reset() -> None:
    """清空预约表（测试用；运行期重启进程也会清空）。"""
    with _lock:
        _next_at.clear()


def pending_hosts() -> dict[str, float]:
    """当前预约表快照，便于诊断/测试。"""
    with _lock:
        return dict(_next_at)
