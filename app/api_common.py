"""路由共用的小工具。

拆 routers 的第一步：把 `ok/fail` 从 `api.py` 拿出来，避免每个 router 为了两个
三行函数去 import 那个 3000 行的模块（也避免循环 import）。
"""
from __future__ import annotations

from fastapi import HTTPException


def ok(**kwargs):
    return {"ok": True, **kwargs}


def fail(message: str, status: int = 400):
    raise HTTPException(status_code=status, detail=message)
