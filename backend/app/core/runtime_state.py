"""进程内运行状态（可替换 store）。

活跃流的取消信号（active_stops）、会话→run 反向索引（conversation_runs）、
redirect 注入槽（redirect_queues）与 run 任务目标（run_goals）是「跨 HTTP 请求」
协调状态，目前用进程内 asyncio 原语维护。多 worker 部署下它们无法跨进程共享，
stop / 插话会失效。

为消除这种「悄悄失效」，这里把它们收敛到一个统一 store，并用
:class:`RuntimeStateStore` 接口承载，为将来替换成 Redis 等共享实现留扩展点。
当前仅提供进程内实现 :class:`InProcessRuntimeStateStore`。
"""

import asyncio
from typing import Protocol


class RuntimeStateStore(Protocol):
    """运行状态存储接口。进程内实现与将来的共享实现都遵循此契约。"""

    @property
    def active_stops(self) -> dict[str, asyncio.Event]: ...

    @property
    def conversation_runs(self) -> dict[str, set[str]]: ...

    @property
    def redirect_queues(self) -> dict[str, asyncio.Queue[str]]: ...

    @property
    def run_goals(self) -> dict[str, str]: ...


class InProcessRuntimeStateStore:
    """进程内实现：直接用 asyncio 原语维护，仅适用于单 worker 部署。"""

    def __init__(self) -> None:
        self._active_stops: dict[str, asyncio.Event] = {}
        self._conversation_runs: dict[str, set[str]] = {}
        self._redirect_queues: dict[str, asyncio.Queue[str]] = {}
        self._run_goals: dict[str, str] = {}

    @property
    def active_stops(self) -> dict[str, asyncio.Event]:
        return self._active_stops

    @property
    def conversation_runs(self) -> dict[str, set[str]]:
        return self._conversation_runs

    @property
    def redirect_queues(self) -> dict[str, asyncio.Queue[str]]:
        return self._redirect_queues

    @property
    def run_goals(self) -> dict[str, str]:
        return self._run_goals


runtime_state: RuntimeStateStore = InProcessRuntimeStateStore()


def get_runtime_state() -> RuntimeStateStore:
    """返回当前运行状态 store。将来可按配置切换为共享实现。"""
    return runtime_state
