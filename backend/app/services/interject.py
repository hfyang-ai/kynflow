"""插话（interjection）语义分发：分类器 + redirect 热注入槽。

用户在任务执行中「插话」时，先把插话文本做三分类，再分流到三种处理：

- ``cancel``：立即停止当前任务（复用现有 stop 机制，不在此模块处理）。
- ``queue``：与当前任务无关的新任务，排队等当前任务结束后再执行。
- ``redirect``：补充/调整当前任务方向，通过「注入槽」在下一个模型决策回合
  软注入到 agent loop，不中断流、不回滚已输出内容。

本模块只负责「分类」和「redirect 注入槽」两块；cancel 由 chat.py 的 stop 机制
处理，queue 由前端本地队列 + 再次发起完成。
"""

import asyncio
from typing import Literal

from app.core.runtime_state import get_runtime_state
from app.services.llm.client import LLMClient

InterjectionKind = Literal["cancel", "queue", "redirect"]

# redirect 注入槽：每个活跃 run 一个队列，跨 HTTP 请求把插话传给正在运行的 agent loop。
# _run_goals[run_key] 记录该 run 的任务描述，供分类器判断插话与当前任务的关系。
# 容器统一托管在 runtime_state store 中，这里绑定其引用（见 app.core.runtime_state）。
_redirect_queues = get_runtime_state().redirect_queues
_run_goals = get_runtime_state().run_goals

_CLASSIFY_SYSTEM_PROMPT = (
    "你是对话语义分类器。用户在某个任务执行过程中「插话」，你需要判断这句插话属于哪一类。"
    "只输出一个 JSON 对象，格式为 {\"kind\": \"cancel\"|\"queue\"|\"redirect\"}。\n"
    "三类定义：\n"
    "- cancel：用户想立即停止当前任务（如「算了」「别搞了」「停一下」「不用继续了」）。\n"
    "- redirect：用户想补充或调整当前任务的执行方向（如「继续，但重点看 X」「换个角度」"
    "「先跳过 A」「顺便再确认一下 B」）。\n"
    "- queue：与当前任务无关的、全新的任务请求（如「对了顺便查下 X」「等会儿帮我看看 Y」）。\n"
    "判定规则（务必遵守）：\n"
    "1. 只有明确表达「停止/放弃当前任务」的意图时才判 cancel；拿不准是否要停，一律不判 cancel。\n"
    "2. 与当前任务相关、只是补充/微调/纠偏 → redirect。\n"
    "3. 与当前任务无关的新话题 → queue。\n"
    "4. 无法判断时，默认 queue（最安全，不打断任务）。"
)


def attach_run(run_key: str, goal: str = "") -> None:
    """为一个流式生成 run 注册 redirect 注入槽，并记录其任务目标。"""
    _redirect_queues[run_key] = asyncio.Queue()
    if goal:
        _run_goals[run_key] = goal


def detach_run(run_key: str) -> None:
    """清理一个 run 的注入槽与目标记录。"""
    _redirect_queues.pop(run_key, None)
    _run_goals.pop(run_key, None)


def push_redirect(run_key: str, text: str) -> None:
    """把一条 redirect 插话推入指定 run 的注入槽。"""
    queue = _redirect_queues.get(run_key)
    if queue is not None:
        queue.put_nowait(text)


def drain_redirects(run_key: str) -> list[str]:
    """取出指定 run 当前积压的所有 redirect 插话（非阻塞）。"""
    queue = _redirect_queues.get(run_key)
    if queue is None:
        return []
    drained: list[str] = []
    while not queue.empty():
        try:
            drained.append(queue.get_nowait())
        except asyncio.QueueEmpty:
            break
    return drained


def active_goals() -> dict[str, str]:
    """返回当前所有活跃 run 的 run_key -> 任务目标 映射。"""
    return dict(_run_goals)


async def classify_interjection(text: str, goal: str) -> InterjectionKind:
    """把插话文本分类为 cancel / queue / redirect。

    安全侧设计：分类调用失败、超时、模型输出异常时一律回退到 ``queue``（最安全，
    不打断当前任务）。
    """
    client = LLMClient(json_timeout_seconds=2.0, json_max_tokens=16, json_fast_review=True)
    result = await client.chat_json(
        _CLASSIFY_SYSTEM_PROMPT,
        {"goal": goal, "text": text},
    )
    kind = str(result.get("kind") or "").strip().lower()
    if kind not in ("cancel", "queue", "redirect"):
        return "queue"
    return kind  # type: ignore[return-value]
