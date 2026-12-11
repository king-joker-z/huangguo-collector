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

import threading
from contextlib import contextmanager

# 上限取 2：留一个核给扫描 / 接口 / 死锁看门狗之类的轻负载，又不至于让
# 重型任务完全串行（单核 NAS 上真正只想要 1 时，也在这一处改）。
HEAVY_LIMIT = 2

HEAVY_SEM = threading.Semaphore(HEAVY_LIMIT)


def acquire_heavy(timeout: float | None = None) -> bool:
    """申请一个重型名额。``timeout`` 为 None 表示一直等到拿到为止。

    返回 True 表示本次拿到、调用方必须 ``release_heavy()``；False 表示超时
    未拿到（只有显式给 timeout 才会出现）。
    """
    return HEAVY_SEM.acquire(timeout=-1 if timeout is None else timeout)


def release_heavy() -> None:
    """归还重型名额（务必在 finally 里调用，否则闸门会被永久占满）。"""
    HEAVY_SEM.release()


@contextmanager
def heavy_slot(timeout: float | None = None):
    """``with heavy_slot():`` 形式的重型名额，异常路径也能正确归还。"""
    if not acquire_heavy(timeout):
        raise TimeoutError("等待重型算力闸门超时，未执行本次重计算")
    try:
        yield
    finally:
        release_heavy()
