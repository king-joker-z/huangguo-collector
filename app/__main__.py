"""python -m app 启动入口。"""
from __future__ import annotations

import os

import uvicorn

if __name__ == "__main__":
    # 访问日志默认关闭：前端会按秒级轮询若干接口，访问日志会把每次请求写控制台+文件，
    # 在 Windows/NAS 上放大磁盘 I/O 与杀软扫描开销。需要排障时设 HUANGGUO_ACCESS_LOG=1。
    _access_log = str(os.environ.get("HUANGGUO_ACCESS_LOG", "0")).strip().lower() in {
        "1", "true", "yes", "on"
    }
    uvicorn.run(
        "app.main:app", host="127.0.0.1", port=8765, reload=False, access_log=_access_log
    )
