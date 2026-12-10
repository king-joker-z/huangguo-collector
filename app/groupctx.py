"""当前分区上下文。

后台线程（扫描 / 下载 / 翻译 / 封面）在处理某个剧集时把分区写入
contextvar，Settings 在未显式传 group 时会读取它，从而让代理、Cookie、
画质、目录模板等设置自动落到正确的分区。

I06：contextvar 只是“未显式传分区时的回退”，不能是唯一依据。
后台线程/线程池不会自动继承调用方的 contextvar，新线程里 contextvar
永远是默认值 ``""``，静默落到全局就是用错设置。正确做法：

- 调用方显式传分区：``settings.get(key, group="film")``，或
  ``settings.get_effective(key, group="film")``；
- 起后台线程时用 :func:`run_with_group` / :func:`group_scope` 把分区
  显式带进新线程；
- 分区缺失又必须有分区时用 :func:`require_group` 明确报错，
  不要静默用全局设置顶上去。
"""
from __future__ import annotations

import contextvars
import threading
from contextlib import contextmanager

current_group: contextvars.ContextVar[str] = contextvars.ContextVar(
    "drama_group", default=""
)


def set_group(group: str):
    return current_group.set(group or "")


def reset_group(token) -> None:
    try:
        current_group.reset(token)
    except (ValueError, RuntimeError):
        pass


def get_group() -> str:
    return current_group.get()


def resolve_group(explicit: str | None = None, *, strict: bool = False) -> str:
    """确定本次操作用的分区：显式传入 > 当前 contextvar。

    strict=True 且两处都为空时抛 ValueError，调用方必须给分区，
    不能静默落到全局设置。非 strict 时返回 "" 表示“全局”，调用方
    应清楚自己就是在用全局设置。
    """
    if explicit:
        return str(explicit)
    current = get_group()
    if current:
        return current
    if strict:
        raise ValueError("缺少分区上下文：后台任务必须显式传入 group，不能静默使用全局设置")
    return ""


def require_group(explicit: str | None = None) -> str:
    """必须有分区的场景用：显式传入或 contextvar，二者皆无则明确报错。"""
    return resolve_group(explicit, strict=True)


@contextmanager
def group_scope(group: str):
    """在 with 块内把分区设为 ``group``，退出时恢复（哪怕抛异常也恢复）。

    替代到处手写 set_group / reset_group 的 try/finally，避免只在最后
    恢复一次、中间串话的问题。
    """
    token = set_group(group)
    try:
        yield str(group or "")
    finally:
        reset_group(token)


def run_with_group(group: str, func, *args, **kwargs):
    """包一层可调用对象：在新线程里先显式设定分区再跑 ``func``。

    ``threading.Thread`` / ``ThreadPoolExecutor`` 不继承调用方的
    contextvar，直接把 ``func`` 交给线程池会丢分区；用
    ``Thread(target=run_with_group("film", worker), ...)`` 或
    ``pool.submit(run_with_group("film", worker), ...)`` 才能带过去。
    """

    def wrapped(*inner_args, **inner_kwargs):
        with group_scope(group):
            return func(*inner_args, **inner_kwargs)

    return lambda: wrapped(*args, **kwargs)


def spawn_with_group(group: str, func, *args, name: str | None = None,
                     daemon: bool = True, **kwargs) -> threading.Thread:
    """起一个带显式分区的新线程并启动，返回线程对象。"""
    thread = threading.Thread(
        target=run_with_group(group, func, *args, **kwargs),
        name=name or f"group-{group or 'global'}",
        daemon=daemon,
    )
    thread.start()
    return thread
