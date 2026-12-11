"""测试包入口：把运行期数据目录隔离到临时目录。

`app.config` 在导入时就会确定 DB/封面/日志路径，所以必须在任何 `app.*`
模块之前设置环境变量。统一用 `python -m unittest discover -s tests -t .`
运行（`-t .` 会让本文件先执行）；否则测试会写进真实 `data/huangguo.db`
和 `data/logs/app.log`，这不是测试该碰的东西。
"""
from __future__ import annotations

import atexit
import os
import shutil
import tempfile
from pathlib import Path

_TEST_ROOT = Path(tempfile.mkdtemp(prefix="huangguo-tests-"))
(_TEST_ROOT / "data").mkdir(parents=True, exist_ok=True)
(_TEST_ROOT / "downloads").mkdir(parents=True, exist_ok=True)
os.environ["HUANGGUO_DATA_DIR"] = str(_TEST_ROOT / "data")
os.environ["HUANGGUO_DOWNLOAD_ROOT"] = str(_TEST_ROOT / "downloads")
# 避免测试把真实代理/令牌带进来。
for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
    os.environ.pop(key, None)


@atexit.register
def _cleanup_test_root() -> None:
    shutil.rmtree(_TEST_ROOT, ignore_errors=True)
