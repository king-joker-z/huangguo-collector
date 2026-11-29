"""日志初始化：控制台 + data/logs/app.log（按天滚动，保留 7 天）。

`downloader` / `translate` 等模块用 `logging.getLogger(__name__)` 写日志，
这里统一挂一次 handler，避免每个模块各自配置。
"""
from __future__ import annotations

import logging
from logging.handlers import TimedRotatingFileHandler

from .config import LOG_DIR

_CONFIGURED = False


def setup_logging(level: int = logging.INFO) -> None:
    global _CONFIGURED
    if _CONFIGURED:
        return
    _CONFIGURED = True

    formatter = logging.Formatter(
        "%(asctime)s %(levelname)-5s %(name)s | %(message)s", "%Y-%m-%d %H:%M:%S"
    )
    root = logging.getLogger()
    root.setLevel(level)

    if not any(
        isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler)
        for h in root.handlers
    ):
        stream = logging.StreamHandler()
        stream.setFormatter(formatter)
        root.addHandler(stream)

    try:
        file_handler = TimedRotatingFileHandler(
            LOG_DIR / "app.log", when="midnight", backupCount=7, encoding="utf-8"
        )
        file_handler.setFormatter(formatter)
        root.addHandler(file_handler)
    except OSError:
        # 日志目录不可写时不影响主流程
        pass
