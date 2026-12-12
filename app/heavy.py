"""C3：全局重型算力闸门（转码 / 语音识别 / 写真 PDF 渲染共用）。

这三类活都是「一个就能把 CPU 吃满」：libx264 转码、faster-whisper 识别、
Pillow 解码 + JPEG 编码。以前它们各自限流、互不知情（转码串行、ASR 按
worker 数、PDF 按本内并发），三者可以同时开跑，NAS 直接卡死，连扫描和
页面轮询都被拖住。这里给它们一把共同的计数闸门：全局同时最多
``HEAVY_LIMIT`` 个重型任务，超出的排队等待。

只加「总并发上限」，不改各处内部的并发度与业务逻辑，所以对吞吐的影响
仅限「本来就会互相抢 CPU 的极端重叠场景」。

加锁顺序约定（防死锁）：转码线程先拿 ``downloader._TRANSCODE_SEM``（转码
专有闸门），再拿本闸门；语音识别与 PDF 渲染只拿本闸门。因此只有
「转码线程等本闸门」这一个方向，不存在互相等待的环。
"""
from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager

logger = logging.getLogger("app.heavy")

# 上限取 2：留一个核给扫描 / 接口 / 死锁看门狗之类的轻负载，又不至于让
# 重型任务完全串行（单核 NAS 上真正只想要 1 时，也在这一处改）。
HEAVY_LIMIT = 2

# 用 BoundedSemaphore：万一有调用方没拿到名额就 release，会抛 ValueError 被
# 下面的 release_heavy 拦下来记日志，而不是把计数一路顶高、等于把闸门废掉。
HEAVY_SEM = threading.BoundedSemaphore(HEAVY_LIMIT)

# 带 cancel 时每秒探一次：既不给 CPU 添负担，也能让「点了停止」尽快退出排队。
POLL_SECONDS = 1.0

# 排队超过这么久才记一条日志：排查「任务卡着不动」时能看出是等闸门而不是死锁。
WAIT_LOG_SECONDS = 10.0


def _log_wait(started: float) -> None:
    waited = time.monotonic() - started
    if waited >= WAIT_LOG_SECONDS:
        logger.info("排队等待重型算力闸门 %.1fs 后拿到名额", waited)


def acquire_heavy(timeout: float | None = None,
                  cancel: Callable[[], bool] | None = None) -> bool:
    """申请一个重型名额。

    - ``timeout`` 为 None（默认）：一直等到拿到为止。
    - ``timeout`` 为数值：最多等这么多秒，超时返回 False。
    - ``cancel`` 给了一个返回 bool 的函数：等待期间轮询它，返回 True 就放弃排队
      并返回 False（用于「点了停止 / 任务换代 / 服务要停」及时退出等待）。

    返回 True 表示本次拿到、调用方**必须** ``release_heavy()``；返回 False 表示
    没拿到（超时或被取消），调用方**绝对不能**调用 ``release_heavy()``。
    """
    started = time.monotonic()
    if cancel is None:
        if timeout is None:
            HEAVY_SEM.acquire()
        elif not HEAVY_SEM.acquire(timeout=timeout):
            return False
        _log_wait(started)
        return True

    deadline = None if timeout is None else time.monotonic() + timeout
    while True:
        if cancel():
            return False
        if deadline is None:
            wait = POLL_SECONDS
        else:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            wait = min(POLL_SECONDS, remaining)
        if HEAVY_SEM.acquire(timeout=wait):
            _log_wait(started)
            return True


def release_heavy() -> None:
    """归还重型名额（务必在 finally 里调用，否则闸门会被永久占满）。"""
    try:
        HEAVY_SEM.release()
    except ValueError:
        # 没拿到名额就归还：多还一次会顶高计数，宁可丢掉这一次并留痕排查。
        logger.warning("重型算力闸门被多还了一次，已忽略（调用方可能未成功 acquire）")


@contextmanager
def heavy_slot(timeout: float | None = None,
               cancel: Callable[[], bool] | None = None):
    """``with heavy_slot():`` 形式的重型名额，异常路径也能正确归还。"""
    if not acquire_heavy(timeout, cancel):
        raise TimeoutError("等待重型算力闸门超时，未执行本次重计算")
    try:
        yield
    finally:
        release_heavy()
