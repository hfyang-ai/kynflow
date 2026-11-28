import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, Literal, TypedDict

from langchain_core.messages import (
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.tools import StructuredTool
from langchain_openai import ChatOpenAI
from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, ConfigDict, Field

from app.core.config import settings
from app.services import interject
from app.services.agents.base import BaseAgent
from app.services.context_compression import (
    calculate_context_pressure,
    clip_to_token_budget,
    default_context_budget,
    estimate_tokens,
    is_context_overflow_error,
    prompt_cache_model_kwargs,
)
from app.services.skills import SkillRegistry, SkillRegistryError
from app.tools.schemas import TOOL_PARAMS

ConversationTool = Callable[[dict[str, Any], dict[str, Any]], Awaitable[dict[str, Any]]]
ToolErrorKind = Literal[
    "unknown_tool",
    "timeout",
    "rate_limited",
    "transient_network",
    "permission_denied",
    "data_not_found",
    "model_output_invalid",
    "tool_runtime_error",
]

_FIXED_BUDGET_TOOLS = frozenset(
    {
        "workspace.read_file",
        "code.read_symbol",
        "code.outline",
        "code.find_symbol",
        "code.pr_changed_symbols",
    }
)

_FIXED_TOOL_BUDGET_TOKENS = 4000


def _as_positive_int(value: Any, default: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed >= 1 else default


def _clip_with_notice(text: str, budget: int) -> str:
    """按 token 预算裁剪，并在真的裁掉内容时留一行痕迹。

    read_file 的头部自带「还有 N 行未读，续读请用 start_line=X」，即使尾部被裁，
    模型也知道要续读；但 read_symbol 的头部只有符号名与行区间，尾部被静默切掉时
    模型会误以为函数体就到这里结束，进而基于不完整的代码作答。符号体被工具层
    按 SYMBOL_MAX_LINES 截断时也有提示，投影层不应该比它更沉默。
    """
    clipped = clip_to_token_budget(text, budget)
    if len(clipped) >= len(text):
        return clipped
    return (
        f"{clipped}\n[已截断：本条结果超出 {budget} tokens 观测预算，末尾内容未显示。"
        "完整结果保存在本轮 transcript，需要剩余部分请按工具返回的行号续读。]"
    )


class GenericToolArgs(BaseModel):
    model_config = ConfigDict(extra="allow")

    message: str | None = Field(default=None, description="原始用户消息")
    query: str | None = Field(default=None, description="搜索查询")
    keyword: str | None = Field(default=None, description="关键词过滤")
    limit: int | None = Field(default=None, description="结果数量上限")
    repo_id: str | None = Field(default=None, description="仓库 UUID")
    repo_full_name: str | None = Field(default=None, description="仓库完整名称")
    conversation_id: str | None = Field(default=None, description="会话 UUID")
    session_id: str | None = Field(default=None, description="会话片段 UUID")
    message_id: str | None = Field(default=None, description="需要精确读取的消息 UUID")
    before_message_id: str | None = Field(
        default=None, description="只读取该消息之前的记录"
    )
    after_message_id: str | None = Field(
        default=None, description="只读取该消息之后的记录"
    )
    offset: int | None = Field(
        default=None, description="从消息正文的字符偏移量开始读取"
    )
    max_chars: int | None = Field(default=None, description="本次最多返回的正文字符数")
    include_transcript: bool | None = Field(
        default=None, description="读取封存会话时是否包含原始 transcript"
    )
    route: str | None = Field(default=None, description="仓库路由或意图")
    path: str | None = Field(default=None, description="相对工作区的文件或目录路径")
    pattern: str | None = Field(default=None, description="文本或 glob 模式")
    start_line: int | None = Field(
        default=None, description="读取文件时从第几行开始，行号从 1 开始"
    )
    line_count: int | None = Field(default=None, description="最多读取多少行")


class ConversationState(TypedDict, total=False):
    message: str
    context: dict[str, Any]
    tools: dict[str, StructuredTool]
    tool_name_map: dict[str, str]
    observations: list[dict[str, Any]]
    agent_events: list[dict[str, Any]]
    tool_calls: list[dict[str, Any]]
    citations: list[dict[str, Any]]
    pending_tool_calls: list[dict[str, Any]]
    stream_events: list[dict[str, Any]]
    route: str
    step: int
    final_answer: str
    stop_reason: str
    completion_status: str
    tool_call_counts: dict[str, int]
    read_coverage: dict[str, list[list[int]]]
    redundant_read_counts: dict[str, int]
    search_query_counts: dict[str, int]
    overlap_reread_counts: dict[str, int]
    symbol_search_streak: int
    evaluation_trace: dict[str, Any]
    model_usage: list[dict[str, Any]]
    prompt_diagnostics: list[dict[str, Any]]
    runtime_context_stats: dict[str, Any]
    context_overflow_recovery_attempted: bool


class ChatAgent(BaseAgent):
    name = "chat_agent"
    description = (
        "使用原生工具调用的对话 Agent。LLM 选择 LangChain 工具，记忆工具通过 MCP 执行。"
    )
    available_tools = [
        "kynflow_search_evidence",
        "kynflow_get_thread_context",
        "kynflow_read_session_events",
        "workspace.list_files",
        "workspace.read_file",
        "workspace.search_code",
        "code.read_symbol",
        "code.outline",
        "code.find_symbol",
        "code.pr_changed_symbols",
        "repo_health.generate_summary",
        "rag.search_similar_documents",
        "issue_agent.analyze_issue",
        "pr_review_agent.analyze_pr",
        "ci_debug_agent.analyze_workflow_run",
        "report_agent.generate_weekly_report",
        "safety_agent.classify_action_risk",
        "workflow.run_engineering_review",
    ]

    # 单个模型决策回合的上限（非工具调用次数）。每回合可并行多个工具调用，
    # guard 拦截后的重决策也计入。由 AGENT_MAX_STEPS 配置，默认 24。
    max_steps = settings.agent_max_steps
    max_repeated_tool_calls = 2
    # 同一文件请求的区间没有任何新行（完全重复）时，最多容忍 1 次（模型可能
    # 只是想确认），第 2 次仍无新行才触发 guard。guard 不再终止 Loop，只注入
    # 指引让模型换路继续。合法续读哪怕只带来 1 个新行都不算重复。
    max_redundant_reads = 1
    # 同一 query（忽略 path/limit）第 2 次搜索就拦截。换 path 重搜同一个词几乎
    # 一定是在做无用功：path 默认 "." 的全库搜索已覆盖所有子目录，收窄只会得到
    # 子集。guard 注入"已搜过该词、请换关键词或改读文件"的引导。
    max_repeated_search_queries = 1
    # read_file 从已覆盖区间内重新开始读（而非从「已读末尾+1」续读）时，最多容忍
    # 1 次，第 2 次仍重叠重读才拦截。拦截后引导用 start_line=已读末尾+1 续读。
    max_overlap_rereads = 1
    # 连续用「符号名」做代码搜索（class X / def x / X( / X =）的次数上限。模型在
    # 猜某个功能的实现符号名时会穷举多个 query，正确做法是直接 read_file 打开已
    # 定位到的文件。中间一旦穿插 read_file/list_files 等其它动作就重置计数。
    max_symbol_search_streak = 3
    # 仅用于 prompt 投影折叠：旧读取被后续读取覆盖超过该比例才折叠。
    read_coverage_ratio = 0.9
    tool_retry_attempts = 1

    def __init__(self, model: ChatOpenAI | None = None) -> None:
        self.model = model
        if self.model is None and settings.llm_api_key:
            self.model = ChatOpenAI(
                model=settings.llm_model,
                api_key=settings.llm_api_key,
                base_url=settings.llm_base_url,
                temperature=0,
                timeout=60,
                model_kwargs=prompt_cache_model_kwargs(),
            )

    async def run(
        self, input_data: dict[str, Any], context: dict[str, Any]
    ) -> dict[str, Any]:
        final: dict[str, Any] | None = None
        async for event in self.run_stream(input_data, context):
            if event["event"] == "final":
                final = event["data"]
        return final or {
            "run_id": "",
            "route": "unknown",
            "tool_calls": [],
            "answer": "没有生成最终回答。",
            "citations": [],
        }

    async def run_stream(
        self, input_data: dict[str, Any], context: dict[str, Any]
    ) -> AsyncIterator[dict[str, Any]]:
        message = str(input_data.get("message") or "")
        runtime_context = dict(context)
        try:
            active_skills = self._activate_skills(message, runtime_context)
        except SkillRegistryError as exc:
            answer = f"Skill 激活失败：{exc}"
            async for chunk in self._stream_answer(answer):
                yield chunk
            yield self._event(
                "final",
                {
                    "run_id": "",
                    "route": "skill_error",
                    "tool_calls": [],
                    "agent_events": [
                        {"type": "skill_activation_error", "error": str(exc)}
                    ],
                    "answer": answer,
                    "citations": [],
                    "completion": {
                        "status": "blocked",
                        "reason": "skill_activation_error",
                        "steps": 0,
                        "tool_call_count": 0,
                        "tool_error_count": 0,
                    },
                },
            )
            return
        runtime_context["active_skills"] = active_skills
        raw_tools: dict[str, ConversationTool] = runtime_context["tools"]
        tools = self._build_langchain_tools(raw_tools, runtime_context)
        state: ConversationState = {
            "message": message,
            "context": runtime_context,
            "tools": tools,
            "tool_name_map": self._tool_name_map(raw_tools),
            "observations": [],
            "agent_events": [],
            "tool_calls": [],
            "citations": [],
            "pending_tool_calls": [],
            "stream_events": [],
            "route": "direct_answer",
            "step": 0,
            "final_answer": "",
            "stop_reason": "",
            "completion_status": "running",
            "tool_call_counts": {},
            "read_coverage": {},
            "redundant_read_counts": {},
            "search_query_counts": {},
            "overlap_reread_counts": {},
            "symbol_search_streak": 0,
            "model_usage": [],
            "prompt_diagnostics": [],
            "runtime_context_stats": {},
            "context_overflow_recovery_attempted": False,
        }
        if context.get("evaluation_mode"):
            state["evaluation_trace"] = self._initial_evaluation_trace(message, context)
        self._append_agent_event(
            state,
            "agent_loop_start",
            {
                "mode": "langgraph_tool_calling_loop",
                "max_steps": self.max_steps,
                "available_tools": list(self._tool_name_map(raw_tools).values()),
            },
        )
        for skill in active_skills:
            activation_event = {
                key: value
                for key, value in skill.items()
                if key
                in {
                    "skill_name",
                    "skill_title",
                    "skill_version",
                    "entrypoint",
                    "tools",
                    "workflow_steps",
                    "output_contract",
                    "safety_level",
                    "activation_mode",
                    "activation_reason",
                    "instruction_digest",
                }
            }
            activation_event["resources"] = [
                {key: value for key, value in resource.items() if key != "content"}
                for resource in skill.get("resources") or []
                if isinstance(resource, dict)
            ]
            self._append_agent_event(
                state,
                "skill_activated",
                activation_event,
            )
        prefetched_evidence = (
            context.get("evidence") if isinstance(context.get("evidence"), list) else []
        )
        pre_retrieval_enabled = "evidence" in context
        reasoning_retrieval_enabled = "rag.search_similar_documents" in raw_tools
        pre_retrieval_sources = [
            {
                "source_id": str(item.get("source_id") or item.get("id") or ""),
                "source_type": str(item.get("source_type") or "evidence"),
                "title": str(item.get("title") or "未命名证据"),
                "score": item.get("score")
                if isinstance(item.get("score"), (int, float))
                else None,
            }
            for item in prefetched_evidence[:8]
            if isinstance(item, dict)
        ]
        self._append_agent_event(
            state,
            "rag_strategy",
            {
                "mode": "hybrid_rag"
                if pre_retrieval_enabled and reasoning_retrieval_enabled
                else "tool_calling",
                "pre_retrieval": {
                    "enabled": pre_retrieval_enabled,
                    "evidence_count": len(prefetched_evidence),
                    "query": message,
                    "sources": pre_retrieval_sources,
                },
                "reasoning_retrieval": {
                    "enabled": reasoning_retrieval_enabled,
                    "supports_query_rewrite": reasoning_retrieval_enabled,
                    "supports_multiple_searches": reasoning_retrieval_enabled,
                },
            },
        )

        memory_policy = self._memory_context_policy(message, context)
        if memory_policy:
            self._append_agent_event(state, "context_policy", memory_policy)
        if memory_policy and memory_policy.get("mode") == "direct_recent_history":
            state["final_answer"] = await self._direct_answer_from_recent_history(state)
            answer = str(state.get("final_answer") or "").strip()
            if not answer:
                answer = self._local_recent_history_answer(state)
            self._stop_loop(state, "recent_history_available", "completed")
            self._record_skill_validation(state)
            async for chunk in self._stream_answer(answer):
                yield chunk
            yield self._event(
                "final",
                {
                    "run_id": "",
                    "route": "direct_answer",
                    "tool_calls": [],
                    "agent_events": state.get("agent_events") or [],
                    "answer": answer,
                    "citations": [],
                    "completion": self._completion_summary(state),
                    **self._runtime_metadata(state),
                    **self._evaluation_result(state),
                },
            )
            return

        required_memory_tool = str((memory_policy or {}).get("tool") or "") or None
        if required_memory_tool and required_memory_tool in raw_tools:
            async for event in self._prefetch_memory_context(
                state, required_memory_tool
            ):
                yield event
            state["final_answer"] = await self._final_from_observations(state)
            answer = str(state.get("final_answer") or "").strip()
            if not answer:
                answer = await self._fallback_answer(state)
            self._stop_loop(
                state,
                "required_memory_context_loaded",
                self._tool_completion_status(state),
            )
            self._record_skill_validation(state)
            async for chunk in self._stream_answer(answer):
                yield chunk
            yield self._event(
                "final",
                {
                    "run_id": "",
                    "route": state.get("route") or required_memory_tool,
                    "tool_calls": state.get("tool_calls") or [],
                    "agent_events": state.get("agent_events") or [],
                    "answer": answer,
                    "citations": state.get("citations") or [],
                    "completion": self._completion_summary(state),
                    **self._runtime_metadata(state),
                    **self._evaluation_result(state),
                },
            )
            return

        if self._asks_project_overview(message):
            async for event in self._prefetch_project_context(state):
                yield event
            state["final_answer"] = await self._final_from_observations(state)
            answer = str(state.get("final_answer") or "").strip()
            if not answer:
                answer = await self._fallback_answer(state)
            self._stop_loop(
                state, "project_context_loaded", self._tool_completion_status(state)
            )
            self._record_skill_validation(state)
            async for chunk in self._stream_answer(answer):
                yield chunk
            yield self._event(
                "final",
                {
                    "run_id": "",
                    "route": state.get("route") or "workspace_read_file",
                    "tool_calls": state.get("tool_calls") or [],
                    "agent_events": state.get("agent_events") or [],
                    "answer": answer,
                    "citations": state.get("citations") or [],
                    "completion": self._completion_summary(state),
                    **self._runtime_metadata(state),
                    **self._evaluation_result(state),
                },
            )
            return

        if self.model is None:
            answer = self._local_prefetched_evidence_answer(state) or (
                "当前没有取得足够证据。请先确认仓库已连接并完成同步；开放式对话还需要配置 LLM。"
            )
            evidence = (state.get("context") or {}).get("evidence")
            has_evidence = isinstance(evidence, list) and any(
                isinstance(item, dict) for item in evidence
            )
            self._stop_loop(
                state,
                "prefetched_evidence_available"
                if has_evidence
                else "llm_not_configured",
                "completed" if has_evidence else "blocked",
            )
            self._record_skill_validation(state)
            async for chunk in self._stream_answer(answer):
                yield chunk
            yield self._event(
                "final",
                {
                    "run_id": "",
                    "route": "prefetched_evidence" if has_evidence else "direct_answer",
                    "tool_calls": [],
                    "agent_events": state.get("agent_events") or [],
                    "answer": answer,
                    "citations": self._prefetched_evidence_citations(state),
                    "completion": self._completion_summary(state),
                    **self._runtime_metadata(state),
                    **self._evaluation_result(state),
                },
            )
            return

        graph = self._build_agent_graph(self._tool_model(tools))
        async for event in self._stream_agent_graph(graph, state):
            yield event

        answer = str(state.get("final_answer") or "").strip()
        if not answer:
            answer = await self._fallback_answer(state)
        if state.get("completion_status") == "running":
            self._stop_loop(
                state, "fallback_answer_ready", self._tool_completion_status(state)
            )
        self._record_skill_validation(state)
        async for chunk in self._stream_answer(answer):
            yield chunk
        yield self._event(
            "final",
            {
                "run_id": "",
                "route": state.get("route") or "direct_answer",
                "tool_calls": state.get("tool_calls") or [],
                "agent_events": state.get("agent_events") or [],
                "answer": answer,
                "citations": state.get("citations") or [],
                "completion": self._completion_summary(state),
                **self._runtime_metadata(state),
                **self._evaluation_result(state),
            },
        )

    def _build_agent_graph(self, tool_model: Any):
        async def model_decision_node(state: ConversationState) -> dict[str, Any]:
            return await self._graph_model_decision(state, tool_model)

        graph = StateGraph(ConversationState)
        graph.add_node("model_decision", model_decision_node)
        graph.add_node("tool_action", self._graph_tool_action)
        graph.add_node("max_steps_stop", self._graph_max_steps_stop)
        graph.add_edge(START, "model_decision")
        graph.add_conditional_edges(
            "model_decision",
            self._route_after_model_decision,
            {
                "tools": "tool_action",
                "end": END,
                "model": "model_decision",
                "limit": "max_steps_stop",
            },
        )
        graph.add_conditional_edges(
            "tool_action",
            self._route_after_tool_action,
            {
                "tools": "tool_action",
                "model": "model_decision",
                "limit": "max_steps_stop",
            },
        )
        graph.add_edge("max_steps_stop", END)
        return graph.compile(name="chat_agent_tool_calling_graph")

    async def _stream_agent_graph(
        self, graph: Any, state: ConversationState
    ) -> AsyncIterator[dict[str, Any]]:
        current_state: ConversationState = dict(state)
        config = {"recursion_limit": self.max_steps * 8 + 20}
        async for graph_event in graph.astream(
            current_state, config=config, stream_mode="debug"
        ):
            if not isinstance(graph_event, dict):
                continue
            payload = (
                graph_event.get("payload")
                if isinstance(graph_event.get("payload"), dict)
                else {}
            )
            node_name = str(payload.get("name") or "")
            if graph_event.get("type") == "task" and node_name == "tool_action":
                preview = self._preview_tool_use_event(payload.get("input"))
                if preview:
                    yield self._event("tool_use", preview)
                continue
            if graph_event.get("type") != "task_result":
                continue
            result = payload.get("result")
            if not isinstance(result, dict):
                continue
            for key, value in result.items():
                if key != "stream_events":
                    current_state[key] = value
                    state[key] = value
            for event in result.get("stream_events") or []:
                if isinstance(event, dict):
                    yield event

    async def _graph_model_decision(
        self, state: ConversationState, tool_model: Any
    ) -> dict[str, Any]:
        next_state: ConversationState = dict(state)
        step = int(next_state.get("step") or 0) + 1
        next_state["step"] = step
        self._append_agent_event(
            next_state, "agent_step", {"step": step, "phase": "model_decision"}
        )
        system_prompt = self._tool_calling_system_prompt()
        user_prompt = self._tool_calling_user_prompt(next_state)
        messages: list[BaseMessage] = [
            SystemMessage(content=system_prompt),
            HumanMessage(content=user_prompt),
        ]
        self._inject_redirects(next_state, messages)
        estimated_prompt_tokens = self._record_prompt_diagnostics(
            next_state,
            phase="model_decision",
            system_prompt=system_prompt,
            user_prompt=user_prompt,
        )
        try:
            response = await tool_model.ainvoke(messages)
        except Exception as exc:
            if not is_context_overflow_error(exc) or next_state.get(
                "context_overflow_recovery_attempted"
            ):
                raise
            next_state["context_overflow_recovery_attempted"] = True
            next_state["runtime_context_stats"] = {
                **(next_state.get("runtime_context_stats") or {}),
                "reactive_compaction": "aggressive_retry",
                "overflow_error": str(exc),
            }
            self._append_agent_event(
                next_state,
                "context_overflow_recovery",
                {
                    "phase": "model_decision",
                    "strategy": "aggressive_runtime_projection",
                },
            )
            user_prompt = self._tool_calling_user_prompt(next_state, aggressive=True)
            messages = [
                SystemMessage(content=system_prompt),
                HumanMessage(content=user_prompt),
            ]
            self._inject_redirects(next_state, messages)
            estimated_prompt_tokens = self._record_prompt_diagnostics(
                next_state,
                phase="model_decision_reactive_retry",
                system_prompt=system_prompt,
                user_prompt=user_prompt,
            )
            response = await tool_model.ainvoke(messages)
        self._record_model_usage(
            next_state,
            response,
            phase="model_decision",
            estimated_prompt_tokens=estimated_prompt_tokens,
        )
        response_text = self._message_content(response).strip()
        raw_tool_calls = getattr(response, "tool_calls", None) or []
        tool_calls = [dict(call) for call in raw_tool_calls if isinstance(call, dict)]
        stream_events: list[dict[str, Any]] = []
        if response_text and tool_calls:
            self._append_agent_event(next_state, "thought", {"content": response_text})
            stream_events.append(self._event("thought", {"content": response_text}))
        if not tool_calls:
            next_state["final_answer"] = response_text
            next_state["pending_tool_calls"] = []
            self._stop_loop(next_state, "model_final_answer", "completed")
        else:
            repeated = self._repeated_tool_call(tool_calls, next_state)
            if repeated:
                # 拦截本次重复调用，但不终止整个 Loop：注入一条 guard 观察，
                # 让模型换一条路继续（续读未读部分 / 读其他文件 / 直接回答），
                # 由 max_steps 兜底防无限重试。
                next_state["pending_tool_calls"] = []
                next_state["route"] = "tool_loop_guard"
                guard_hint = self._guard_hint(repeated, next_state)
                next_state["observations"] = [
                    *(next_state.get("observations") or []),
                    {
                        "tool_name": repeated["tool_name"],
                        "arguments": repeated["arguments"],
                        "observation": {
                            "route": "tool_loop_guard",
                            "reason": repeated.get("reason"),
                            "answer_preview": guard_hint,
                            "repeat_count": repeated["repeat_count"],
                            "fingerprint": repeated["fingerprint"],
                        },
                    },
                ]
                self._append_agent_event(
                    next_state,
                    "tool_loop_guard",
                    {
                        "tool_name": repeated["tool_name"],
                        "arguments": repeated["arguments"],
                        "guard": repeated.get("reason"),
                        "repeat_count": repeated["repeat_count"],
                    },
                )
                return self._graph_state_update(next_state, stream_events)
            next_state["pending_tool_calls"] = tool_calls
        return self._graph_state_update(next_state, stream_events)

    def _inject_redirects(
        self, state: ConversationState, messages: list[BaseMessage]
    ) -> None:
        """把用户在执行中追加的要求（redirect）软注入到本轮模型决策消息。

        不中断流、不回滚已输出内容，只让模型在下一个决策回合看到新方向。
        """
        run_key = str((state.get("context") or {}).get("run_key") or "")
        if not run_key:
            return
        redirects = interject.drain_redirects(run_key)
        if not redirects:
            return
        messages.append(
            HumanMessage(
                content=(
                    "【用户追加要求】执行过程中用户补充了以下要求，"
                    "请据此调整后续步骤，不要重述已经完成的部分：\n"
                    + "\n".join(f"- {item}" for item in redirects)
                )
            )
        )

    async def _graph_tool_action(self, state: ConversationState) -> dict[str, Any]:
        next_state: ConversationState = dict(state)
        pending = list(next_state.get("pending_tool_calls") or [])
        if not pending:
            return self._graph_state_update(next_state, [])
        tool_call = pending[0]
        next_state["pending_tool_calls"] = pending[1:]
        (
            public_action,
            action_input,
            observation,
            _tool_message,
            _tool_use_event,
            tool_result_event,
        ) = await self._execute_tool_call(tool_call, next_state)
        stream_events = [
            self._event("tool_result", tool_result_event),
            self._event(
                "action", {"tool_name": public_action, "arguments": action_input}
            ),
            self._event(
                "observation", {"tool_name": public_action, "content": observation}
            ),
        ]
        return self._graph_state_update(next_state, stream_events)

    async def _graph_max_steps_stop(self, state: ConversationState) -> dict[str, Any]:
        next_state: ConversationState = dict(state)
        next_state["route"] = "tool_loop_budget_exhausted"
        next_state["final_answer"] = (
            "这轮 Agent Loop 已达到步骤预算上限。下面的结论只能基于已经完成的工具调用和观察结果，"
            "如果还需要继续，我会从当前证据继续缩小范围。"
        )
        self._stop_loop(
            next_state,
            "max_steps_exhausted",
            "budget_exhausted",
            {"max_steps": self.max_steps},
        )
        return self._graph_state_update(next_state, [])

    def _route_after_model_decision(self, state: ConversationState) -> str:
        if state.get("pending_tool_calls"):
            return "tools"
        if str(state.get("final_answer") or "").strip():
            return "end"
        # guard 拦截后回模型重新决策；仍有步骤预算就继续，否则交 max_steps 收尾。
        if int(state.get("step") or 0) >= self.max_steps:
            return "limit"
        return "model"

    def _route_after_tool_action(self, state: ConversationState) -> str:
        if state.get("pending_tool_calls"):
            return "tools"
        if (
            int(state.get("step") or 0) >= self.max_steps
            and not str(state.get("final_answer") or "").strip()
        ):
            return "limit"
        return "model"

    def _graph_state_update(
        self, state: ConversationState, stream_events: list[dict[str, Any]]
    ) -> dict[str, Any]:
        keys = [
            "observations",
            "agent_events",
            "tool_calls",
            "citations",
            "pending_tool_calls",
            "route",
            "step",
            "final_answer",
            "stop_reason",
            "completion_status",
            "tool_call_counts",
            "read_coverage",
            "redundant_read_counts",
            "search_query_counts",
            "overlap_reread_counts",
            "symbol_search_streak",
            "evaluation_trace",
            "model_usage",
            "prompt_diagnostics",
            "runtime_context_stats",
            "context_overflow_recovery_attempted",
        ]
        update = {key: state[key] for key in keys if key in state}
        update["stream_events"] = stream_events
        return update

    def _stop_loop(
        self,
        state: ConversationState,
        reason: str,
        completion_status: str,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        state["stop_reason"] = reason
        state["completion_status"] = completion_status
        return self._append_agent_event(
            state,
            "agent_loop_stop",
            {"reason": reason, "completion_status": completion_status, **(extra or {})},
        )

    def _guard_hint(self, repeated: dict[str, Any], state: ConversationState) -> str:
        """为被 guard 拦截的调用生成「换条路走」的引导语。

        引导必须指向当前会话真实可用的工具：没有 code.* 工具时不要提它，
        否则模型会调用一个只会返回「未关联仓库」的工具。
        """
        reason = str(repeated.get("reason") or "")
        arguments = repeated.get("arguments") or {}
        if reason == "redundant_read":
            return (
                f"这次 {repeated['tool_name']} 请求的 "
                f"{arguments.get('path')} 这一段之前已经完整读过，"
                f"没有新增内容，因此本次没有执行。请不要重复读取同一段；"
                f"需要后续内容请从 start_line={repeated.get('next_start_line')} 续读，"
                f"或改读其他文件，或直接基于已读到的内容回答。"
            )
        if reason == "overlap_reread":
            return (
                f"这次 {repeated['tool_name']} 从 start_line="
                f"{arguments.get('start_line')} 重新读取了 "
                f"{arguments.get('path')} 已经读过的内容，"
                f"只新增了尾部少量行，因此本次没有执行。请改用 "
                f"start_line={repeated.get('next_start_line')} 续读未读部分，"
                f"不要从头或从已读位置重读；也可以改读其他文件或直接回答。"
            )
        if reason == "repeated_search_query":
            return (
                f"你已经多次用 query='{repeated.get('query')}' 搜索代码，"
                f"只是换了 path 参数，结果已在之前的搜索结果里，因此本次没有执行。"
                f"请不要换 path 重复搜同一个词；若没找到需要的内容，请换一个更精确"
                f"或不同的关键词，或用 code.find_symbol 按符号名定位定义，"
                f"或改用 read_file 直接读文件。"
            )
        if reason == "symbol_search_exhaustion":
            available = set((state.get("tool_name_map") or {}).values())
            if "code.find_symbol" in available:
                return (
                    f"你已经连续多次用符号名（如 '{repeated.get('query')}'）搜索代码，"
                    f"看起来在逐个猜测实现符号。本次搜索没有执行。"
                    f"请改用 code.find_symbol 按符号名定位定义（只匹配符号定义，"
                    f"不匹配调用点和注释；同名符号可用 Class.method 限定名），"
                    f"拿到 path 后直接用 code.read_symbol 读符号体；"
                    f"确认没有该符号时，再用 workspace.read_file 打开已定位的文件。"
                )
            return (
                f"你已经连续多次用符号名（如 '{repeated.get('query')}'）搜索代码，"
                f"看起来在逐个猜测实现符号。与其继续穷举符号名，不如用 read_file "
                f"直接打开已定位到的相关文件查看完整内容，效率更高。本次搜索没有执行。"
            )
        return (
            "刚才请求的工具和参数与此前完全相同，本次没有执行。"
            "请更换检索/分析路径，或基于已有结果回答。"
        )

    def _repeated_tool_call(
        self, tool_calls: list[dict[str, Any]], state: ConversationState
    ) -> dict[str, Any] | None:
        counts = dict(state.get("tool_call_counts") or {})
        redundant_counts = dict(state.get("redundant_read_counts") or {})
        search_counts = dict(state.get("search_query_counts") or {})
        overlap_counts = dict(state.get("overlap_reread_counts") or {})
        symbol_streak = int(state.get("symbol_search_streak") or 0)

        def _persist() -> None:
            state["tool_call_counts"] = counts
            state["redundant_read_counts"] = redundant_counts
            state["search_query_counts"] = search_counts
            state["overlap_reread_counts"] = overlap_counts
            state["symbol_search_streak"] = symbol_streak

        for tool_call in tool_calls:
            safe_action, public_action, _tool_use_id, action_input = (
                self._tool_call_parts(tool_call, state)
            )

            # 方向 1：workspace.search_code 按 query 归一化判重（忽略 path/limit）。
            # 换 path 重搜同一个词只会得到子集，直接拦截并引导换关键词 / 改读文件。
            query = ""
            if public_action == "workspace.search_code":
                query = str(action_input.get("query") or "")
                query_key = self._normalize_search_query(query)
                if query_key:
                    search_repeat = search_counts.get(query_key, 0) + 1
                    search_counts[query_key] = search_repeat
                    if search_repeat > self.max_repeated_search_queries:
                        _persist()
                        return {
                            "reason": "repeated_search_query",
                            "tool_name": public_action,
                            "arguments": action_input,
                            "fingerprint": f"search:{query_key}",
                            "repeat_count": search_repeat,
                            "query": query,
                        }
                # 方向 4：符号穷举检测。模型在猜某个功能的实现符号名时，会连续用
                # class X / def x / X( 这类 query 穷举；正确做法是 read_file 打开已
                # 定位到的文件。连续 N 次即拦，穿插 read_file/list_files 则重置。
                if self._is_symbol_lookup_query(query):
                    symbol_streak += 1
                else:
                    symbol_streak = 0
            else:
                # 读文件 / 列目录打断符号穷举，重置 streak。
                symbol_streak = 0

            if symbol_streak > self.max_symbol_search_streak:
                _persist()
                return {
                    "reason": "symbol_search_exhaustion",
                    "tool_name": public_action,
                    "arguments": action_input,
                    "fingerprint": f"symbol:{self._normalize_search_query(query)}",
                    "repeat_count": symbol_streak,
                    "query": query,
                }

            fingerprint = self._tool_call_fingerprint(safe_action, action_input)
            repeat_count = counts.get(fingerprint, 0) + 1
            counts[fingerprint] = repeat_count
            if repeat_count > self.max_repeated_tool_calls:
                _persist()
                return {
                    "reason": "identical_tool_call",
                    "tool_name": public_action,
                    "arguments": action_input,
                    "fingerprint": fingerprint,
                    "repeat_count": repeat_count,
                }
            uncovered = self._uncovered_read_lines(state, public_action, action_input)
            path = str(action_input.get("path") or "").strip()
            if uncovered is not None and uncovered <= 0:
                # 参数/区间都换过，但本次请求的行全部在之前读到过（0 个新行），
                # 指纹判定抓不到，这里按"是否还有未读行"单独计数。合法续读只要
                # 带来哪怕 1 个新行都不算重复，避免把"读完文件最后一小段"误杀。
                redundant = redundant_counts.get(path, 0) + 1
                redundant_counts[path] = redundant
                if redundant > self.max_redundant_reads:
                    _persist()
                    return {
                        "reason": "redundant_read",
                        "tool_name": public_action,
                        "arguments": action_input,
                        "fingerprint": fingerprint,
                        "repeat_count": redundant,
                        "uncovered_lines": uncovered,
                        "next_start_line": self._read_coverage_end(state, path) + 1,
                    }
            elif uncovered is not None and uncovered > 0 and path:
                # 方向 2：read_file 从已覆盖区间的最早起点或更早重新开始读（start
                # 回退到已读内容），只是把 line_count 调大带来尾部少量新行。这不是
                # "推进式续读"，而是从头/前缀重读，累计超过阈值后引导续读。
                # 注意用 covered_start 而非 covered_end 判定：start 递增的滑动窗口
                # （如 1-160 → 101-200 → 191-250）是合法推进，不应被误伤。
                span = self._read_request_span(action_input)
                covered_start = self._read_coverage_start(state, path)
                covered_end = self._read_coverage_end(state, path)
                if span is not None and covered_start > 0 and span[0] <= covered_start:
                    overlap = overlap_counts.get(path, 0) + 1
                    overlap_counts[path] = overlap
                    if overlap > self.max_overlap_rereads:
                        _persist()
                        return {
                            "reason": "overlap_reread",
                            "tool_name": public_action,
                            "arguments": action_input,
                            "fingerprint": fingerprint,
                            "repeat_count": overlap,
                            "uncovered_lines": uncovered,
                            "next_start_line": covered_end + 1,
                        }
        _persist()
        return None

    @staticmethod
    def _read_request_span(action_input: dict[str, Any]) -> tuple[int, int] | None:
        """把一次读取请求换算成闭区间行号（与工具侧默认值保持一致）。"""
        if not str(action_input.get("path") or "").strip():
            return None
        start = _as_positive_int(action_input.get("start_line"), 1)
        count = _as_positive_int(action_input.get("line_count"), 160)
        return start, start + count - 1

    @staticmethod
    def _range_covered_ratio(ranges: list[list[int]], start: int, end: int) -> float:
        if not ranges:
            return 0.0
        covered = 0
        for item_start, item_end in ranges:
            low = max(start, int(item_start))
            high = min(end, int(item_end))
            if high >= low:
                covered += high - low + 1
        return covered / max(1, end - start + 1)

    @staticmethod
    def _uncovered_line_count(ranges: list[list[int]], start: int, end: int) -> int:
        """区间内尚未被 ranges 覆盖的行数（0 表示本次请求没有任何新行）。"""
        covered = 0
        for item_start, item_end in ranges:
            low = max(start, int(item_start))
            high = min(end, int(item_end))
            if high >= low:
                covered += high - low + 1
        return max(0, (end - start + 1) - covered)

    def _uncovered_read_lines(
        self,
        state: ConversationState,
        public_action: str,
        action_input: dict[str, Any],
    ) -> int | None:
        """本次读取请求里还有多少行是之前没读到过的。

        返回 None 表示该调用不是 workspace.read_file，不参与区间判定。
        """
        if public_action != "workspace.read_file":
            return None
        path = str(action_input.get("path") or "").strip()
        span = self._read_request_span(action_input)
        if not path or span is None:
            return None
        ranges = (state.get("read_coverage") or {}).get(path) or []
        start, end = span
        return self._uncovered_line_count(ranges, start, end)

    @staticmethod
    def _read_coverage_end(state: ConversationState, path: str) -> int:
        ranges = (state.get("read_coverage") or {}).get(path) or []
        return max((int(item[1]) for item in ranges), default=0)

    @staticmethod
    def _read_coverage_start(state: ConversationState, path: str) -> int:
        ranges = (state.get("read_coverage") or {}).get(path) or []
        return min((int(item[0]) for item in ranges), default=0)

    @staticmethod
    def _merge_read_ranges(
        ranges: list[list[int]], start: int, end: int
    ) -> list[list[int]]:
        merged: list[list[int]] = []
        for item_start, item_end in sorted([*ranges, [start, end]]):
            if merged and int(item_start) <= merged[-1][1] + 1:
                merged[-1][1] = max(merged[-1][1], int(item_end))
            else:
                merged.append([int(item_start), int(item_end)])
        return merged

    def _record_read_coverage(
        self,
        state: ConversationState,
        public_action: str,
        action_input: dict[str, Any],
        observation: dict[str, Any],
    ) -> None:
        """记录成功读到的行区间，供后续判定"重复读取"使用。

        覆盖两类读路径：workspace.read_file 回传 ``read_range``，code.read_symbol
        也回传 ``read_range``（符号体实际切片区间）。两者共用同一 read_coverage
        命名空间，使 read_symbol 之后重读同一区间的 read_file 能被 redundant_read
        正确识别。
        """
        read_range = observation.get("read_range")
        if isinstance(read_range, dict):
            path = str(read_range.get("path") or action_input.get("path") or "").strip()
            start = int(read_range.get("start_line") or 0)
            end = int(read_range.get("end_line") or 0)
        elif public_action == "workspace.read_file":
            # read_file 未回传区间（自定义/测试替身）时按请求区间计。
            path = str(action_input.get("path") or "").strip()
            span = self._read_request_span(action_input)
            if span is None:
                return
            start, end = span
        else:
            # 其他工具未回传 read_range，不参与区间记录。
            return
        if not path or start < 1 or end < start:
            return
        coverage = {
            key: [list(item) for item in value]
            for key, value in (state.get("read_coverage") or {}).items()
        }
        coverage[path] = self._merge_read_ranges(coverage.get(path) or [], start, end)
        state["read_coverage"] = coverage

    def _tool_call_fingerprint(
        self, safe_action: str, action_input: dict[str, Any]
    ) -> str:
        return f"{safe_action}:{json.dumps(action_input, ensure_ascii=False, sort_keys=True, default=str)}"

    @staticmethod
    def _normalize_search_query(query: str) -> str:
        """把搜索 query 归一化，用于"换 path 重搜同一词"的判重。

        只保留核心检索词，去掉大小写 / 空白 / 尾随运算符差异，使
        "MAX_OUTPUT_TOKENS" 与 "MAX_OUTPUT_TOKENS =" 归并为同一指纹。
        """
        normalized = " ".join(str(query or "").lower().split())
        if not normalized:
            return ""
        return re.sub(r"[\s=:()<>]+$", "", normalized).strip()

    @staticmethod
    def _is_symbol_lookup_query(query: str) -> bool:
        """判断一次 search_code 是否在「猜符号名」而非自然语言检索。

        命中「class/def 声明」或「单个标识符（可带 . 或尾随 ( = :）」即视为
        符号查找。模型围绕某个功能穷举符号名（class Bash → def create_sandbox
        → sandbox= …）时，正确做法是 read_file 打开已定位到的文件看内容。
        """
        q = " ".join(str(query or "").strip().split())
        if not q:
            return False
        if re.match(r"^(?:class|def|async def)\b", q):
            return True
        return bool(re.match(r"^[A-Za-z_][\w]*(?:\.[A-Za-z_][\w]*)*\s*[\(=\:]?$", q))

    def _completion_summary(self, state: ConversationState) -> dict[str, Any]:
        tool_calls = [
            call for call in state.get("tool_calls") or [] if isinstance(call, dict)
        ]
        error_calls = [call for call in tool_calls if call.get("status") == "error"]
        status = state.get("completion_status") or "completed"
        if status == "completed" and error_calls:
            status = "completed_with_tool_errors"
        return {
            "status": status,
            "reason": state.get("stop_reason") or "model_final_answer",
            "steps": int(state.get("step") or 0),
            "tool_call_count": len(tool_calls),
            "tool_error_count": len(error_calls),
        }

    def _tool_completion_status(self, state: ConversationState) -> str:
        calls = [
            call for call in state.get("tool_calls") or [] if isinstance(call, dict)
        ]
        if calls and not any(call.get("status") == "success" for call in calls):
            return "blocked"
        return "completed"

    def _preview_tool_use_event(self, raw_state: Any) -> dict[str, Any] | None:
        if not isinstance(raw_state, dict):
            return None
        pending = raw_state.get("pending_tool_calls")
        if (
            not isinstance(pending, list)
            or not pending
            or not isinstance(pending[0], dict)
        ):
            return None
        _safe_action, public_action, tool_use_id, action_input = self._tool_call_parts(
            pending[0], raw_state
        )
        return {
            "type": "tool_use",
            "step": raw_state.get("step", 0),
            "id": tool_use_id,
            "tool_name": public_action,
            "arguments": action_input,
            **self._skill_event_metadata(public_action, raw_state),
        }

    async def _execute_tool_call_events(
        self,
        tool_call: dict[str, Any],
        state: ConversationState,
    ) -> AsyncIterator[dict[str, Any]]:
        safe_action, public_action, tool_use_id, action_input, tool_use_event = (
            self._prepare_tool_call(tool_call, state)
        )
        yield self._event("tool_use", tool_use_event)
        observation, _tool_message, tool_result_event = await self._complete_tool_call(
            safe_action,
            public_action,
            tool_use_id,
            action_input,
            state,
        )
        yield self._event("tool_result", tool_result_event)
        yield self._event(
            "action", {"tool_name": public_action, "arguments": action_input}
        )
        yield self._event(
            "observation", {"tool_name": public_action, "content": observation}
        )

    async def _execute_tool_call(
        self,
        tool_call: dict[str, Any],
        state: ConversationState,
    ) -> tuple[
        str, dict[str, Any], dict[str, Any], ToolMessage, dict[str, Any], dict[str, Any]
    ]:
        safe_action, public_action, tool_use_id, action_input, tool_use_event = (
            self._prepare_tool_call(tool_call, state)
        )
        observation, tool_message, tool_result_event = await self._complete_tool_call(
            safe_action,
            public_action,
            tool_use_id,
            action_input,
            state,
        )
        return (
            public_action,
            action_input,
            observation,
            tool_message,
            tool_use_event,
            tool_result_event,
        )

    def _prepare_tool_call(
        self,
        tool_call: dict[str, Any],
        state: ConversationState,
    ) -> tuple[str, str, str, dict[str, Any], dict[str, Any]]:
        safe_action, public_action, tool_use_id, action_input = self._tool_call_parts(
            tool_call, state
        )
        tool_use_event = self._append_agent_event(
            state,
            "tool_use",
            {
                "id": tool_use_id,
                "tool_name": public_action,
                "arguments": action_input,
                **self._skill_event_metadata(public_action, state),
            },
        )
        return safe_action, public_action, tool_use_id, action_input, tool_use_event

    def _tool_call_parts(
        self,
        tool_call: dict[str, Any],
        state: ConversationState | dict[str, Any],
    ) -> tuple[str, str, str, dict[str, Any]]:
        safe_action = str(tool_call.get("name") or "").strip()
        public_action = self._public_tool_name(safe_action, state)  # type: ignore[arg-type]
        tool_use_id = str(
            tool_call.get("id")
            or f"tool_use_{len(state.get('agent_events') or []) + 1}"
        )
        raw_args = tool_call.get("args") if isinstance(tool_call, dict) else {}
        if isinstance(raw_args, str):
            try:
                raw_args = json.loads(raw_args)
            except json.JSONDecodeError:
                raw_args = {}
        action_input = self._normalize_action_input(
            public_action, raw_args if isinstance(raw_args, dict) else {}, state
        )  # type: ignore[arg-type]
        return safe_action, public_action, tool_use_id, action_input

    async def _complete_tool_call(
        self,
        safe_action: str,
        public_action: str,
        tool_use_id: str,
        action_input: dict[str, Any],
        state: ConversationState,
    ) -> tuple[dict[str, Any], ToolMessage, dict[str, Any]]:
        tools = state.get("tools") or {}
        skill_violation = self._explicit_skill_tool_violation(public_action, state)
        if skill_violation:
            error = skill_violation
            error_kind: ToolErrorKind = "permission_denied"
            observation = {
                "route": "tool_error",
                "answer": error,
                "citations": [],
                "tool_calls": [
                    {
                        "tool_name": public_action,
                        "arguments": action_input,
                        "status": "error",
                        "error": error,
                        "error_kind": error_kind,
                        "retryable": False,
                        "attempts": 1,
                        "tool_use_id": tool_use_id,
                    }
                ],
                "error_kind": error_kind,
                "retryable": False,
            }
        elif safe_action not in tools:
            error = f"未知工具：{public_action}。可用工具：{', '.join(state.get('tool_name_map', {}).values())}"
            error_kind: ToolErrorKind = "unknown_tool"
            observation = {
                "route": "tool_error",
                "answer": error,
                "citations": [],
                "tool_calls": [
                    {
                        "tool_name": public_action,
                        "arguments": action_input,
                        "status": "error",
                        "error": error,
                        "error_kind": error_kind,
                        "retryable": False,
                        "attempts": 1,
                        "tool_use_id": tool_use_id,
                    }
                ],
                "error_kind": error_kind,
                "retryable": False,
            }
        else:
            observation = await self._invoke_tool_with_recovery(
                tools[safe_action],
                public_action,
                tool_use_id,
                action_input,
                state,
            )

        if not observation.get("tool_calls"):
            observation["tool_calls"] = [
                {
                    "tool_name": public_action,
                    "arguments": action_input,
                    "status": "success",
                    "tool_use_id": tool_use_id,
                    **self._skill_event_metadata(public_action, state),
                }
            ]
        for call in observation.get("tool_calls", []):
            if isinstance(call, dict):
                call.setdefault("tool_use_id", tool_use_id)
                if observation.get("attempts") is not None:
                    call.setdefault("attempts", observation.get("attempts"))
                if observation.get("error_kind") is not None:
                    call.setdefault("error_kind", observation.get("error_kind"))
                if observation.get("retryable") is not None:
                    call.setdefault("retryable", observation.get("retryable"))
                call.update(
                    self._skill_event_metadata(
                        str(call.get("tool_name") or public_action), state
                    )
                )
        self._capture_evaluation_observation(
            state,
            tool_name=public_action,
            arguments=action_input,
            observation=observation,
        )
        summary = self._summarize_observation(observation)
        status = (
            "error"
            if any(
                call.get("status") == "error"
                for call in observation.get("tool_calls", [])
                if isinstance(call, dict)
            )
            else "success"
        )
        if status == "success":
            self._record_read_coverage(state, public_action, action_input, observation)
        tool_result_event = self._append_agent_event(
            state,
            "tool_result",
            {
                "tool_use_id": tool_use_id,
                "tool_name": public_action,
                "status": status,
                "route": observation.get("route"),
                "error_kind": observation.get("error_kind"),
                "retryable": observation.get("retryable"),
                "content": summary,
                **self._skill_event_metadata(public_action, state),
            },
        )
        state["observations"] = [
            *(state.get("observations") or []),
            {
                "tool_name": public_action,
                "arguments": action_input,
                "observation": summary,
            },
        ]
        state["tool_calls"] = [
            *(state.get("tool_calls") or []),
            *observation.get("tool_calls", []),
        ]
        state["citations"] = [
            *(state.get("citations") or []),
            *observation.get("citations", []),
        ]
        extra_events = observation.get("agent_events")
        if isinstance(extra_events, list):
            state["agent_events"] = [
                *(state.get("agent_events") or []),
                *[event for event in extra_events if isinstance(event, dict)],
            ]
        observation_route = str(observation.get("route") or "")
        has_successful_tool = any(
            call.get("status") == "success" for call in state.get("tool_calls") or []
        )
        if observation_route and (
            observation_route != "tool_error" or not has_successful_tool
        ):
            state["route"] = observation_route

        tool_message = ToolMessage(
            content=json.dumps(summary, ensure_ascii=False),
            tool_call_id=tool_use_id,
        )
        return summary, tool_message, tool_result_event

    async def _invoke_tool_with_recovery(
        self,
        tool: StructuredTool,
        public_action: str,
        tool_use_id: str,
        action_input: dict[str, Any],
        state: ConversationState,
    ) -> dict[str, Any]:
        max_attempts = 1 + self.tool_retry_attempts
        last_error: Exception | None = None
        last_error_kind: ToolErrorKind = "tool_runtime_error"
        retryable = False
        for attempt in range(1, max_attempts + 1):
            try:
                observation = await tool.ainvoke(action_input)
                if isinstance(observation, dict):
                    observation.setdefault("attempts", attempt)
                    return observation
                return {
                    "route": public_action,
                    "answer": str(observation),
                    "citations": [],
                    "tool_calls": [],
                    "attempts": attempt,
                }
            except Exception as exc:
                last_error = exc
                last_error_kind = self._classify_tool_error(exc)
                retryable = self._is_retriable_tool_error(
                    last_error_kind, public_action
                )
                if not retryable or attempt >= max_attempts:
                    break
                self._append_agent_event(
                    state,
                    "tool_retry",
                    {
                        "tool_use_id": tool_use_id,
                        "tool_name": public_action,
                        "attempt": attempt,
                        "next_attempt": attempt + 1,
                        "error_kind": last_error_kind,
                        "error": str(exc),
                    },
                )
        error_text = str(last_error or "unknown tool failure")
        return {
            "route": "tool_error",
            "answer": f"工具 {public_action} 执行失败：{error_text}",
            "citations": [],
            "tool_calls": [
                {
                    "tool_name": public_action,
                    "arguments": action_input,
                    "status": "error",
                    "error": error_text,
                    "error_kind": last_error_kind,
                    "retryable": retryable,
                    "attempts": max_attempts if retryable else 1,
                    "tool_use_id": tool_use_id,
                }
            ],
            "error_kind": last_error_kind,
            "retryable": retryable,
            "attempts": max_attempts if retryable else 1,
        }

    def _classify_tool_error(self, exc: Exception) -> ToolErrorKind:
        if isinstance(exc, TimeoutError):
            return "timeout"
        text = str(exc).lower()
        if any(token in text for token in ["timeout", "timed out", "deadline"]):
            return "timeout"
        if any(token in text for token in ["rate limit", "429", "too many requests"]):
            return "rate_limited"
        if any(
            token in text
            for token in [
                "connection",
                "temporarily",
                "unavailable",
                "reset by peer",
                "503",
                "502",
                "504",
            ]
        ):
            return "transient_network"
        if any(
            token in text
            for token in ["permission", "forbidden", "unauthorized", "401", "403"]
        ):
            return "permission_denied"
        if any(token in text for token in ["not found", "missing", "404"]):
            return "data_not_found"
        if any(token in text for token in ["validation", "schema", "json"]):
            return "model_output_invalid"
        return "tool_runtime_error"

    def _is_retriable_tool_error(
        self, error_kind: ToolErrorKind, public_action: str
    ) -> bool:
        if error_kind not in {"timeout", "rate_limited", "transient_network"}:
            return False
        return public_action not in {
            "safety_agent.classify_action_risk",
            "report_agent.generate_weekly_report",
            "workflow.run_engineering_review",
        }

    def _tool_model(self, tools: dict[str, StructuredTool]):
        if self.model is None:
            raise RuntimeError(
                "ChatAgent requires an LLM for open-ended tool selection"
            )
        return self.model.bind_tools(list(tools.values()))

    def _tool_calling_system_prompt(self) -> str:
        return (
            "你是 Kynflow 的对话控制器。这个稳定前缀会被缓存。"
            "请像长任务软件 Agent 一样工作：先规划，调用工具，读取 tool_result 观察结果，修正计划，"
            "持续推进直到用户请求真正完成，或步骤预算耗尽。"
            "当需要仓库、记忆、工作区代码或写操作安全上下文时，使用原生工具调用。"
            "绝不要编造工具结果。"
            "工程结论必须说明 WHY，并区分证据、推断和不确定项；证据不足时直接说缺什么，不要硬猜。"
            "当输出审查结论时，不要用 looks good、没什么问题这类空话代替检查；必须给出风险、级别和下一步。"
            "当回答交接、总结或工作流结论时，尽量保留 What、Why、Tradeoff、Open Questions、Next Action。"
            "当用户询问负责人、已分配人员、责任人或任务分配时，只能从明确的 Kynflow team_members "
            "或工具返回的现有 GitHub assignees 中推荐人员。仓库文档、Issue 文本、代码、示例、模型名、"
            "角色设定、团队比喻和记忆片段都不能当成人，除非它们同时出现在 Kynflow team_members 中。"
            "如果没有配置团队成员，请说明这一点，并要求用户先添加开发者后再分配任务。"
            "当用户请求 GitHub 写入、关闭、打标签、评论、发布、回复或发送时，必须先调用安全工具；"
            "除非存在单独的已确认写入工具，否则只返回草稿。"
            "对于合并就绪度、当前阻塞、优先级规划，或需要 Issue + PR + CI + RAG 综合判断的跨领域工程决策，"
            "优先使用 workflow.run_engineering_review 工具。"
            "如果在消息末尾看到「【用户追加要求】」，说明用户在执行过程中补充了新方向，"
            "必须优先据此调整后续步骤，不要忽略、不要重述已经完成的部分。"
        )

    def _tool_calling_user_prompt(
        self, state: ConversationState, *, aggressive: bool = False
    ) -> str:
        prompt_observations, prompt_events, runtime_stats = self._runtime_tool_context(
            state,
            aggressive=aggressive,
        )
        state["runtime_context_stats"] = {
            **(state.get("runtime_context_stats") or {}),
            **runtime_stats,
        }
        context = state.get("context") or {}
        server_context = self._server_context(context)
        history = self._history_messages(context)
        if aggressive:
            budget = default_context_budget()
            server_context = clip_to_token_budget(
                server_context, max(512, budget.available_prompt_tokens // 3)
            )
            history = self._compress_history_for_retry(
                history, max(512, budget.recent_tokens // 2)
            )
        budget_warning = self._step_budget_warning(state)
        return (
            "上下文使用规则：如果服务端提供的最近消息已经包含回答所需的完整原文，直接基于这些消息回答，"
            "不要为了展示工具调用而重复读取记忆。只有目标消息不在最近窗口、内容被截断或压缩、用户明确要求"
            "核实原话，或者问题跨越会话时，才调用一个最匹配的 MCP 记忆工具。当前会话原始消息使用 "
            "kynflow_get_thread_context；封存会话和跨会话摘要使用 kynflow_read_session_events；项目长期记忆、"
            "历史决策和仓库证据使用 kynflow_search_evidence。询问当前会话原话时，不要额外调用 "
            "kynflow_search_evidence。\n\n"
            "硬性规则：如果用户询问这个项目/仓库做什么、技术栈、架构、启动方式、依赖或源码行为，"
            "回答前必须检查工作区文件。优先读取 README、package 或 manifest 文件；如果工作区文件不可用，要明确说明。\n\n"
            "涉及源码的问题，按「先定位符号、再读符号体、最后整文件」的顺序选工具："
            "已知函数/类/方法名时先用 code.find_symbol 跨文件定位定义（默认精确匹配，可加 parent 限定名）；"
            "要看某个文件的结构时用 code.outline 拿符号地图（结果按页返回，next_offset 不为 null 时用 offset 续读）；"
            "定位到符号后优先用 code.read_symbol 按符号体读取（按 tree-sitter 行号切片，比整文件读省大量 token）；"
            "PR 审查先用 code.pr_changed_symbols 列出变更文件里的符号，再逐个 read_symbol。"
            "符号表只收录解析出的定义、不含注释与调用点，所以自然语言描述的功能问题、"
            "以及工具返回「未索引 / 没有符号」时，退回 workspace.search_code、workspace.list_files、"
            "workspace.read_file。"
            "涉及已索引的仓库历史和上传知识，使用 rag.search_similar_documents 或 kynflow_search_evidence。\n\n"
            "混合 RAG 约定：服务端上下文中的 [Related Evidence] 是根据原始问题完成的调用前检索。"
            "如果这些证据不足、互相冲突，或问题包含多个子问题，请改写为更具体的 query 调用 "
            "rag.search_similar_documents；可以用不同 query 连续补查，并在最终回答前比较多次 tool_result。\n\n"
            "工作流硬性规则：如果用户请求多 Agent 审查、合并就绪度、当前阻塞、工程状态、跨 Agent 综合，"
            "或依赖 Issue、PR、CI 与仓库证据共同判断的决策，必须先调用 workflow.run_engineering_review，"
            "再给出最终建议。\n\n"
            "分配硬性规则：如果用户询问谁应该负责、处理、接手或被分配某个 Issue/PR/任务，"
            "可选人员只能来自下方列出的 Kynflow team_members，以及工具明确返回的现有 GitHub assignees。"
            "不要把仓库内容、项目角色设定、模型名、示例、作者或虚构标签当成团队成员。"
            "如果 team_members 为空且没有现有 assignee，请回答当前还没有添加项目成员，"
            "并要求用户在团队面板中添加开发者。可以说明可能需要的能力方向，但不要点名具体人员。\n\n"
            "循环约定：每次工具调用都会先记录为 tool_use，再记录为 tool_result。决定下一步前必须阅读之前的 tool_result 内容。"
            "如果目录列表里出现值得继续查看的 README、manifest、代码文件、Issue、PR 或 CI 记录，不要停在目录列表。"
            "除非新证据使重复调用有必要，不要用相同参数重复调用同一个工具。\n\n"
            f"当前 Agent 配置的运行模型：{settings.llm_model}\n\n"
            f"可用原生工具：\n{self._tool_help(state)}\n\n"
            f"已注册的 Kynflow 技能：\n{self._registered_skills_context(state.get('context') or {})}\n\n"
            f"本轮按需加载的 Skill 完整指令：\n{self._active_skill_prompt(state.get('context') or {})}\n\n"
            f"Kynflow 团队上下文：\n{self._team_assignment_context(state.get('context') or {})}\n\n"
            f"服务端上下文：\n{server_context}\n\n"
            f"上下文覆盖度：\n{json.dumps(self._history_coverage(context), ensure_ascii=False)}\n\n"
            f"最近消息：\n{json.dumps(history, ensure_ascii=False)}\n\n"
            f"已有观察结果（已按总预算投影，完整结果保存在会话转录）：\n{json.dumps(prompt_observations, ensure_ascii=False)}\n\n"
            f"工具调用/结果索引：\n{json.dumps(prompt_events, ensure_ascii=False)}\n\n"
            f"用户消息：{state.get('message') or ''}"
            f"{budget_warning}"
        )

    def _step_budget_warning(self, state: ConversationState) -> str:
        """步骤预算接近上限时，向模型注入收敛提示，让它主动作答而非被硬 cut。"""
        step = int(state.get("step") or 0)
        remaining = self.max_steps - step
        if remaining > 3:
            return ""
        return (
            "\n\n【步骤预算预警】当前剩余决策回合已不足 "
            f"{max(remaining, 0)} 步。请基于已经收集到的工具结果直接给出结论，"
            "不要再发起新的探索性工具调用；确有必要也只做一次最小验证。"
        )

    def _normalize_action_input(
        self, action: str, action_input: dict[str, Any], state: ConversationState
    ) -> dict[str, Any]:
        normalized = dict(action_input)
        message = str(state.get("message") or "")
        context = state.get("context") or {}

        if action in {
            "repo_health.generate_summary",
            "rag.search_similar_documents",
            "issue_agent.analyze_issue",
            "pr_review_agent.analyze_pr",
            "ci_debug_agent.analyze_workflow_run",
            "report_agent.generate_weekly_report",
            "safety_agent.classify_action_risk",
            "workflow.run_engineering_review",
            "workspace.search_code",
        }:
            normalized.setdefault("message", message)
        if action == "workspace.search_code":
            normalized.setdefault("query", message)
        if action == "rag.search_similar_documents":
            normalized.setdefault("query", str(normalized.get("message") or message))
        if (
            action == "workspace.read_file"
            and not normalized.get("path")
            and self._asks_project_overview(message)
        ):
            normalized["path"] = "README.md"
        if action == "workspace.read_file":
            # 把工具默认值显式化：指纹与读区间判定都依赖这两个值，
            # 否则"省略参数"与"显式传默认值"会被当成两次不同的调用。
            normalized["start_line"] = _as_positive_int(normalized.get("start_line"), 1)
            normalized["line_count"] = _as_positive_int(
                normalized.get("line_count"), 160
            )
        if action == "kynflow_search_evidence":
            normalized.setdefault("query", message)
        if action == "kynflow_get_thread_context":
            normalized.setdefault("limit", 20)
        if action == "kynflow_read_session_events":
            normalized.setdefault("limit", 5)
        if action.startswith("kynflow_") and context.get("repo_id"):
            normalized["repo_id"] = context["repo_id"]
            normalized.pop("repo_full_name", None)
        if action.startswith("kynflow_") and context.get("conversation_id"):
            normalized["conversation_id"] = context["conversation_id"]
        return normalized

    def _asks_project_overview(self, message: str) -> bool:
        lowered = message.lower()
        if any(
            token in lowered
            for token in ["issue", "pull request", "pr #", "ci", "未关闭", "待处理"]
        ):
            return False
        return any(
            token in lowered
            for token in [
                "what is this project",
                "what does this project",
                "project about",
                "repository about",
                "tech stack",
                "architecture",
                "setup",
                "项目介绍",
                "项目概览",
                "这个项目",
                "该项目",
                "这个仓库",
                "该仓库",
                "\u505a\u4ec0\u4e48",
                "\u67b6\u6784",
                "\u6280\u672f\u6808",
            ]
        )

    def _required_memory_tool(
        self, message: str, context: dict[str, Any] | None = None
    ) -> str | None:
        policy = self._memory_context_policy(message, context or {})
        return str((policy or {}).get("tool") or "") or None

    def _memory_context_policy(
        self, message: str, context: dict[str, Any]
    ) -> dict[str, Any] | None:
        lowered = message.lower()
        for tool_name in [
            "kynflow_search_evidence",
            "kynflow_get_thread_context",
            "kynflow_read_session_events",
        ]:
            if tool_name in lowered:
                return {
                    "mode": "required_tool",
                    "tool": tool_name,
                    "reason": "explicit_tool_request",
                }
        if any(
            token in lowered
            for token in [
                "历史证据",
                "历史决策",
                "项目记忆",
                "historical evidence",
                "past decision",
            ]
        ):
            return {
                "mode": "required_tool",
                "tool": "kynflow_search_evidence",
                "reason": "project_history_request",
            }
        if any(
            token in lowered
            for token in [
                "封存会话",
                "会话摘要",
                "上次会话",
                "上个会话",
                "跨会话",
                "session digest",
                "session events",
                "previous session",
                "previous conversation",
            ]
        ):
            return {
                "mode": "required_tool",
                "tool": "kynflow_read_session_events",
                "reason": "cross_session_request",
            }

        immediate_recall = any(
            token in lowered
            for token in [
                "刚刚说",
                "刚才说",
                "上一条消息",
                "上一句话",
                "上一句",
                "what did i just say",
                "my last message",
            ]
        )
        broad_recall = immediate_recall or any(
            token in lowered
            for token in [
                "之前说过",
                "上次讨论",
                "聊天历史",
                "会话历史",
                "你记得",
                "前面说过",
                "what did we say",
                "earlier in this chat",
            ]
        )
        if not broad_recall:
            return None

        requires_exact_verification = any(
            token in lowered
            for token in [
                "原话",
                "逐字",
                "准确核实",
                "精确核实",
                "审计",
                "verbatim",
                "exact quote",
                "verify the record",
            ]
        )
        if requires_exact_verification:
            return {
                "mode": "required_tool",
                "tool": "kynflow_get_thread_context",
                "reason": "exact_verification_requested",
            }

        if self._recent_history_can_answer(
            message, context, immediate=immediate_recall
        ):
            return {
                "mode": "direct_recent_history",
                "tool": None,
                "reason": "exact_recent_messages_available",
            }
        return {
            "mode": "required_tool",
            "tool": "kynflow_get_thread_context",
            "reason": "recent_history_incomplete",
        }

    def _recent_history_can_answer(
        self, message: str, context: dict[str, Any], *, immediate: bool
    ) -> bool:
        history = self._history_messages(context)
        prior_user_index = self._last_prior_user_index(history, message)
        if prior_user_index is None:
            return False
        coverage = self._history_coverage(context)
        if not coverage:
            return True
        if immediate:
            exact_suffix = int(coverage.get("exact_suffix_messages") or 0)
            distance_from_end = len(history) - prior_user_index
            return exact_suffix >= distance_from_end
        return bool(coverage.get("complete_and_exact"))

    def _last_prior_user_index(
        self, history: list[dict[str, str]], message: str
    ) -> int | None:
        normalized_current = self._normalize_history_text(message)
        indexes = [
            index for index, item in enumerate(history) if item.get("role") == "user"
        ]
        if (
            indexes
            and self._normalize_history_text(history[indexes[-1]].get("content") or "")
            == normalized_current
        ):
            indexes.pop()
        return indexes[-1] if indexes else None

    def _normalize_history_text(self, value: str) -> str:
        return re.sub(r"\s+", " ", str(value or "").strip().lower())

    async def _direct_answer_from_recent_history(self, state: ConversationState) -> str:
        if self.model is None:
            return self._local_recent_history_answer(state)
        history = self._history_messages(state.get("context") or {})
        try:
            system_prompt = (
                "请直接根据提供的近期原始消息回答，不要声称调用了任何工具。"
                "最后一条与当前问题相同的 user 消息是本轮问题，不要把它当成用户要回忆的上一条内容。"
                "只回答上下文能证明的内容；如果用户问上一条消息，优先简洁复述上一条 user 消息。"
            )
            user_prompt = (
                f"近期原始消息：{json.dumps(history, ensure_ascii=False)}\n"
                f"当前用户问题：{state.get('message') or ''}"
            )
            estimated = self._record_prompt_diagnostics(
                state,
                phase="direct_recent_history",
                system_prompt=system_prompt,
                user_prompt=user_prompt,
            )
            response = await self.model.ainvoke(
                [
                    SystemMessage(content=system_prompt),
                    HumanMessage(content=user_prompt),
                ]
            )
            self._record_model_usage(
                state,
                response,
                phase="direct_recent_history",
                estimated_prompt_tokens=estimated,
            )
            return self._message_content(
                response
            ).strip() or self._local_recent_history_answer(state)
        except Exception:
            return self._local_recent_history_answer(state)

    def _local_recent_history_answer(self, state: ConversationState) -> str:
        history = self._history_messages(state.get("context") or {})
        prior_user_index = self._last_prior_user_index(
            history, str(state.get("message") or "")
        )
        if prior_user_index is None:
            return "当前上下文里没有可确认的上一条用户消息。"
        content = history[prior_user_index].get("content") or ""
        return f"你刚刚说的是：{content}"

    def _history_coverage(self, context: dict[str, Any]) -> dict[str, Any]:
        compression_stats = context.get("compression_stats") or {}
        if not isinstance(compression_stats, dict):
            return {}
        coverage = compression_stats.get("history_coverage") or {}
        return coverage if isinstance(coverage, dict) else {}

    async def _prefetch_memory_context(
        self, state: ConversationState, public_name: str
    ) -> AsyncIterator[dict[str, Any]]:
        tools = state.get("tools") or {}
        tool_names = state.get("tool_name_map") or {}
        safe_name = next(
            (safe for safe, public in tool_names.items() if public == public_name), None
        )
        if not safe_name or safe_name not in tools:
            return
        message = str(state.get("message") or "")
        args: dict[str, Any]
        if public_name == "kynflow_search_evidence":
            args = {"query": message, "limit": 5}
        elif public_name == "kynflow_get_thread_context":
            args = {"keyword": "", "limit": 20}
        else:
            args = {"limit": 5}
        async for event in self._execute_tool_call_events(
            {
                "name": safe_name,
                "args": args,
                "id": f"required_{public_name}_{len(state.get('agent_events') or [])}",
            },
            state,
        ):
            yield event

    async def _prefetch_project_context(
        self, state: ConversationState
    ) -> AsyncIterator[dict[str, Any]]:
        tools = state.get("tools") or {}
        tool_names = state.get("tool_name_map") or {}
        safe_by_public = {public: safe for safe, public in tool_names.items()}

        async def call(
            public_name: str, args: dict[str, Any]
        ) -> AsyncIterator[dict[str, Any]]:
            safe_name = safe_by_public.get(public_name)
            if not safe_name or safe_name not in tools:
                return
            async for event in self._execute_tool_call_events(
                {
                    "name": safe_name,
                    "args": args,
                    "id": f"prefetch_{public_name}_{len(state.get('agent_events') or [])}",
                },
                state,
            ):
                yield event

        async for event in call("workspace.list_files", {"path": ".", "limit": 120}):
            yield event
        observed_paths: set[str] = set()
        for item in state.get("observations") or []:
            if not isinstance(item, dict) or not isinstance(
                item.get("observation"), dict
            ):
                continue
            preview = str(item["observation"].get("answer_preview") or "")
            observed_paths.update(
                token.strip("'\"`[](),").lower() for token in preview.split()
            )
        for path in ["README.md", "README.zh-CN.md", "package.json", "SETUP.md"]:
            if path.lower() in observed_paths:
                async for event in call(
                    "workspace.read_file", {"path": path, "line_count": 220}
                ):
                    yield event

    def _build_langchain_tools(
        self, raw_tools: dict[str, ConversationTool], context: dict[str, Any]
    ) -> dict[str, StructuredTool]:
        wrapped: dict[str, StructuredTool] = {}
        for name, func in raw_tools.items():

            async def call_tool(
                _func: ConversationTool = func, **kwargs: Any
            ) -> dict[str, Any]:
                input_data = {
                    key: value for key, value in kwargs.items() if value is not None
                }
                return await _func(input_data, context)

            safe_name = self._safe_tool_name(name)
            call_tool.__name__ = safe_name
            wrapped[safe_name] = StructuredTool.from_function(
                coroutine=call_tool,
                name=safe_name,
                description=self._tool_description(name, context),
                args_schema=TOOL_PARAMS.get(name, GenericToolArgs),
                infer_schema=False,
            )
        return wrapped

    def _tool_name_map(self, raw_tools: dict[str, ConversationTool]) -> dict[str, str]:
        return {self._safe_tool_name(name): name for name in raw_tools}

    def _safe_tool_name(self, name: str) -> str:
        return re.sub(r"[^a-zA-Z0-9_-]", "__", name)

    def _public_tool_name(self, safe_name: str, state: ConversationState) -> str:
        return (state.get("tool_name_map") or {}).get(safe_name, safe_name)

    def _tool_description(
        self, name: str, context: dict[str, Any] | None = None
    ) -> str:
        descriptions = {
            "kynflow_search_evidence": "MCP 记忆工具。搜索持久记忆、会话摘要、仓库证据、Issue、PR、CI 和 Agent 运行记录。",
            "kynflow_get_thread_context": "MCP 记忆工具。跨压缩边界读取当前仓库会话的完整原始聊天转录，支持消息 UUID 和字符偏移分页。",
            "kynflow_read_session_events": "MCP 记忆工具。读取已封存的会话摘要、原始消息和工具事件。",
            "workspace.list_files": "列出所选仓库本地 checkout 下的文件。只读，用于探索源码树。",
            "workspace.read_file": "从所选仓库 checkout 中读取文本文件，可指定 start_line 和 line_count。只读。",
            "workspace.search_code": "在所选仓库 checkout 中搜索代码或文档文本。只读。",
            "code.read_symbol": "按符号名直接读取单个函数/类/方法的完整函数体（基于 tree-sitter 符号表定位行号）。先用 code.outline 或 code.find_symbol 拿到符号名，再用本工具定向读取，避免整文件盲读。同名符号用 Class.method 限定名或 kind 消歧。只读。",
            "code.outline": "返回一个文件的符号地图（每个符号的 name/kind/起止行号，方法带 parent 与 qualified）。用于快速了解文件结构，再用 code.read_symbol 定向读取具体符号。结果按页返回：返回体里有 total_symbols / returned / next_offset，next_offset 不为 null 时说明还有符号未返回，用 offset=next_offset 续读。只读。",
            "code.find_symbol": "跨文件按符号名查找定义位置（返回 symbols 列表，含 path/kind/起止行号/限定名）。默认精确匹配（支持 Class.method）；用 match=prefix 或 match=contains 可做前缀/子串模糊搜索。单次最多返回 20 条，truncated 为 true 时结果不完整，请用更精确的名字缩小范围。只命中解析出的符号定义，不含注释、文档或调用点。只读。",
            "code.pr_changed_symbols": "列出某个 PR 变更文件内的符号清单（touched-file 近似：变更文件里的所有符号，非精确增删改集）。单次最多 40 条，超出时会提示结果不完整。配合 code.read_symbol 只读变更符号体，替代读整份 diff。只读。",
            "repo_health.generate_summary": "总结当前仓库健康状态。",
            "rag.search_similar_documents": "搜索项目历史与非结构化知识，包括 Issue 描述、PR 说明与 Review 讨论、失败 CI 日志、项目文档、上传知识和已批准的长期记忆。可传入改写后的 query，并用不同 query 连续调用以补查和交叉验证。源码优先使用 workspace 工具，团队成员和实时状态使用对应结构化工具。",
            "issue_agent.analyze_issue": "分析最新同步的 Issue。",
            "pr_review_agent.analyze_pr": "分析最新同步的 PR。",
            "ci_debug_agent.analyze_workflow_run": "分析最新失败的 CI 运行。",
            "report_agent.generate_weekly_report": "生成仓库报告。",
            "safety_agent.classify_action_risk": "安全起草有风险的写操作或外部发送动作。",
            "workflow.run_engineering_review": "运行 Planner -> 专用 Agent -> Observer -> Synthesis 工作流，用于 PR 就绪度、阻塞项、优先级和多 Agent 仓库审查等跨领域工程决策。",
        }
        suffixes = {}
        if context:
            raw_suffixes = context.get("skill_description_by_tool") or {}
            if isinstance(raw_suffixes, dict):
                suffixes = raw_suffixes
        return f"公开工具：{name}。{descriptions.get(name, 'Kynflow 工具。')}{suffixes.get(name, '')}"

    def _tool_help(self, state: ConversationState) -> str:
        tools = state.get("tools") or {}
        return "\n".join(
            f"- {name}: {tool.description}" for name, tool in tools.items()
        )

    async def _final_from_observations(self, state: ConversationState) -> str:
        if self.model is None:
            return self._local_observation_answer(state)
        try:
            system_prompt = (
                "请使用用户的语言回答，并且只能基于观察结果、tool_result 记录和上下文。"
                "关键判断要说明 WHY；把证据、推断、不确定项和下一步区分开。"
                "如果是审查或合并建议，不能用 looks good、没什么问题一笔带过，必须保留风险和阻塞项。"
                "对于负责人、已分配人员、责任人或任务分配问题，只能从明确的 Kynflow team_members "
                "或工具返回的现有 GitHub assignees 中推荐人员。仓库文档、Issue 文本、代码、示例、"
                "角色设定、模型名和团队比喻都不能当成人。如果没有配置团队成员，也没有观察到现有 assignee，"
                "请说明当前还没有添加项目成员，并要求用户在团队面板中添加开发者。"
            )
            prompt_observations, prompt_events, runtime_stats = (
                self._runtime_tool_context(state)
            )
            state["runtime_context_stats"] = {
                **(state.get("runtime_context_stats") or {}),
                **runtime_stats,
            }
            user_prompt = (
                f"用户消息：{state.get('message') or ''}\n"
                f"当前 Agent 配置的运行模型：{settings.llm_model}\n"
                f"Kynflow 团队上下文：{self._team_assignment_context(state.get('context') or {})}\n"
                f"上下文：{self._server_context(state.get('context') or {})}\n"
                f"观察结果：{json.dumps(prompt_observations, ensure_ascii=False)}\n"
                f"工具调用/结果索引：{json.dumps(prompt_events, ensure_ascii=False)}"
            )
            estimated = self._record_prompt_diagnostics(
                state,
                phase="final_from_observations",
                system_prompt=system_prompt,
                user_prompt=user_prompt,
            )
            response = await self.model.ainvoke(
                [
                    SystemMessage(content=system_prompt),
                    HumanMessage(content=user_prompt),
                ]
            )
            self._record_model_usage(
                state,
                response,
                phase="final_from_observations",
                estimated_prompt_tokens=estimated,
            )
            return self._message_content(response)
        except Exception:
            return self._local_observation_answer(state)

    def _local_observation_answer(self, state: ConversationState) -> str:
        observations = state.get("observations") or []
        excerpts: list[str] = []
        for item in observations:
            if not isinstance(item, dict):
                continue
            value = (
                item.get("answer")
                or item.get("content")
                or item.get("result")
                or item.get("message")
            )
            if not value and isinstance(item.get("observation"), dict):
                nested = item["observation"]
                if nested.get("route") == "tool_error":
                    continue
                value = (
                    nested.get("answer_preview")
                    or nested.get("answer")
                    or nested.get("content")
                )
            if isinstance(value, (dict, list)):
                value = json.dumps(value, ensure_ascii=False)
            text = " ".join(str(value or "").split())
            if text:
                excerpts.append(text[:600])
        if not excerpts:
            evidence_answer = self._local_prefetched_evidence_answer(state)
            if evidence_answer:
                return evidence_answer
            context_text = " ".join(
                self._server_context(state.get("context") or {}).split()
            )
            if context_text:
                return "已读取当前仓库上下文。\n\n" + context_text[:1200]
            return "当前没有取得足够证据。请先确认仓库已连接并完成同步；开放式对话还需要配置 LLM。"
        return "已读取当前仓库证据。\n\n" + "\n\n".join(
            f"{index + 1}. {excerpt}" for index, excerpt in enumerate(excerpts[:4])
        )

    def _local_prefetched_evidence_answer(self, state: ConversationState) -> str:
        context = state.get("context") or {}
        raw_evidence = context.get("evidence")
        if not isinstance(raw_evidence, list):
            return ""
        evidence = [item for item in raw_evidence if isinstance(item, dict)]
        if not evidence:
            return ""

        message = str(state.get("message") or "").lower()
        asks_open_issues = "issue" in message and any(
            token in message for token in ["未关闭", "待处理", "open", "开放"]
        )
        if asks_open_issues:
            open_issues = [
                item
                for item in evidence
                if str(item.get("source_type") or "") == "issue"
                and str((item.get("metadata") or {}).get("state") or "").lower()
                == "open"
            ]
            if open_issues:
                lines = ["根据本轮预检索证据，当前仓库有这些未关闭的 Issue："]
                for item in open_issues[:8]:
                    title = str(item.get("title") or "未命名 Issue").strip()
                    snippet = " ".join(str(item.get("snippet") or "").split())
                    lines.append(
                        f"- {title}" + (f"：{snippet[:240]}" if snippet else "")
                    )
                lines.append(
                    "\n数据来自当前仓库已同步的 Issue 证据；本轮没有调用工作区源码工具。"
                )
                return "\n".join(lines)

        rendered = [self._render_evaluation_context(item) for item in evidence[:8]]
        rendered = [item for item in rendered if item]
        if not rendered:
            return ""
        return "根据当前仓库已同步的证据：\n\n" + "\n\n".join(
            f"{index + 1}. {item}" for index, item in enumerate(rendered)
        )

    def _prefetched_evidence_citations(
        self, state: ConversationState
    ) -> list[dict[str, str]]:
        context = state.get("context") or {}
        evidence = context.get("evidence")
        if not isinstance(evidence, list):
            return []
        return [
            {
                "type": str(item.get("source_type") or "evidence"),
                "id": str(item.get("source_id") or item.get("id") or ""),
                "title": str(item.get("title") or "未命名证据"),
            }
            for item in evidence[:8]
            if isinstance(item, dict)
        ]

    def _append_agent_event(
        self, state: ConversationState, event_type: str, data: dict[str, Any]
    ) -> dict[str, Any]:
        event = {
            "type": event_type,
            "step": state.get("step", 0),
            **data,
        }
        state["agent_events"] = [*(state.get("agent_events") or []), event]
        return event

    def _tool_event_transcript(self, state: ConversationState) -> list[dict[str, Any]]:
        return [
            event
            for event in state.get("agent_events") or []
            if event.get("type")
            in {
                "tool_use",
                "tool_result",
                "tool_retry",
                "agent_step",
                "agent_loop_stop",
            }
        ]

    @staticmethod
    def _observation_read_key(item: dict[str, Any]) -> tuple[str, str] | None:
        if str(item.get("tool_name") or "") != "workspace.read_file":
            return None
        arguments = item.get("arguments")
        if not isinstance(arguments, dict):
            return None
        path = str(arguments.get("path") or "").strip()
        return ("workspace.read_file", path) if path else None

    @staticmethod
    def _observation_span(item: dict[str, Any]) -> tuple[int, int] | None:
        observation = item.get("observation")
        read_range = (
            observation.get("read_range") if isinstance(observation, dict) else None
        )
        if isinstance(read_range, dict):
            start = int(read_range.get("start_line") or 0)
            end = int(read_range.get("end_line") or 0)
            if start >= 1 and end >= start:
                return start, end
        arguments = item.get("arguments")
        if isinstance(arguments, dict):
            return ChatAgent._read_request_span(arguments)
        return None

    def _drop_superseded_reads(
        self, observations: list[dict[str, Any]]
    ) -> tuple[list[dict[str, Any]], list[str]]:
        """同一文件的旧读取若已被后续读取完整覆盖，就不再进 prompt。

        读取结果被逐次截断时，模型会反复重读同一文件，观测条数随之膨胀；
        而每条观察的预算按「总预算 ÷ 条数」均分，于是越读每条能看到的越少，
        反过来又促使它继续重读——形成正反馈。这里只折叠「区间已被后面的读取
        完整覆盖」的旧条目，同一文件的不同区间仍然各自保留。
        """
        later_ranges: dict[str, list[list[int]]] = {}
        keep_flags = [True] * len(observations)
        superseded_paths: list[str] = []
        for index in range(len(observations) - 1, -1, -1):
            item = observations[index]
            key = self._observation_read_key(item)
            span = self._observation_span(item)
            if key is None or span is None:
                continue
            path = key[1]
            start, end = span
            covered = self._range_covered_ratio(
                later_ranges.get(path) or [], start, end
            )
            if covered >= self.read_coverage_ratio:
                keep_flags[index] = False
                if path not in superseded_paths:
                    superseded_paths.append(path)
            later_ranges[path] = self._merge_read_ranges(
                later_ranges.get(path) or [], start, end
            )
        kept = [item for index, item in enumerate(observations) if keep_flags[index]]
        return kept, superseded_paths

    def _runtime_tool_context(
        self,
        state: ConversationState,
        *,
        aggressive: bool = False,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
        """Project complete tool state into a bounded prompt-only view.

        The full observations and events remain in ``state`` and are sealed in
        ChatSession.  Only this derived view is shortened for the next model
        call, matching Claude Code's separation between durable transcript and
        active context.
        """
        raw_observations, superseded_reads = self._drop_superseded_reads(
            [item for item in state.get("observations") or [] if isinstance(item, dict)]
        )
        budget = default_context_budget().tool_observation_tokens
        if aggressive:
            budget = max(512, budget // 4)
        per_item_budget = max(160, min(1400, budget // max(len(raw_observations), 1)))
        remaining = budget
        kept_reversed: list[dict[str, Any]] = []
        omitted = 0
        for item in reversed(raw_observations):
            tool_name = str(item.get("tool_name") or "")
            item_budget = (
                _FIXED_TOOL_BUDGET_TOKENS
                if tool_name in _FIXED_BUDGET_TOOLS
                else per_item_budget
            )
            next_item = dict(item)
            observation = next_item.get("observation")
            if isinstance(observation, dict):
                next_observation = dict(observation)
                preview = str(
                    next_observation.get("answer_preview")
                    or next_observation.get("answer")
                    or next_observation.get("content")
                    or ""
                )
                if preview:
                    next_observation["answer_preview"] = _clip_with_notice(
                        preview, item_budget
                    )
                    next_observation.pop("answer", None)
                    next_observation.pop("content", None)
                next_item["observation"] = next_observation
            else:
                next_item["observation"] = _clip_with_notice(
                    str(observation or ""), item_budget
                )

            serialized = json.dumps(next_item, ensure_ascii=False, default=str)
            cost = estimate_tokens(serialized)
            if cost > remaining and kept_reversed:
                omitted += 1
                continue
            if cost > remaining:
                next_item = {
                    "tool_name": str(item.get("tool_name") or "tool"),
                    "observation": clip_to_token_budget(
                        serialized, max(120, remaining)
                    ),
                    "compacted": True,
                }
                cost = estimate_tokens(json.dumps(next_item, ensure_ascii=False))
            kept_reversed.append(next_item)
            remaining = max(0, remaining - cost)
            if remaining <= 0:
                omitted += max(0, len(raw_observations) - len(kept_reversed))
                break

        prompt_observations = list(reversed(kept_reversed))
        if superseded_reads:
            prompt_observations.insert(
                0,
                {
                    "compacted": True,
                    "superseded_reads": superseded_reads[:8],
                    "recovery": (
                        "同一文件的更早读取已被最后一次读取取代，请以最后一次为准，"
                        "不要重复读取同一段；需要后续内容请按工具返回的 start_line 续读。"
                    ),
                },
            )
        if omitted:
            prompt_observations.insert(
                0,
                {
                    "compacted": True,
                    "omitted_old_observations": omitted,
                    "recovery": "完整工具结果保存在本轮 ChatSession transcript，可按 session 读取。",
                },
            )

        prompt_events: list[dict[str, Any]] = []
        for event in self._tool_event_transcript(state):
            summary = {
                key: value
                for key, value in event.items()
                if key
                in {
                    "type",
                    "step",
                    "id",
                    "tool_use_id",
                    "tool_name",
                    "arguments",
                    "status",
                    "route",
                    "error_kind",
                    "retryable",
                    "reason",
                }
            }
            if "arguments" in summary:
                args_text = json.dumps(
                    summary["arguments"], ensure_ascii=False, default=str
                )
                if estimate_tokens(args_text) > 240:
                    summary["arguments"] = clip_to_token_budget(args_text, 240)
            prompt_events.append(summary)

        original_tokens = estimate_tokens(
            json.dumps(raw_observations, ensure_ascii=False, default=str)
        )
        prompt_tokens = estimate_tokens(
            json.dumps(prompt_observations, ensure_ascii=False, default=str)
        )
        return (
            prompt_observations,
            prompt_events,
            {
                "mode": "runtime_tool_projection",
                "aggressive": aggressive,
                "observation_budget_tokens": budget,
                "original_observation_tokens": original_tokens,
                "prompt_observation_tokens": prompt_tokens,
                "estimated_tokens_saved": max(0, original_tokens - prompt_tokens),
                "source_observations": len(raw_observations),
                "prompt_observations": len(prompt_observations),
                "superseded_read_observations": len(superseded_reads),
                "omitted_observations": omitted,
                "tool_event_index_entries": len(prompt_events),
            },
        )

    def _compress_history_for_retry(
        self,
        history: list[dict[str, str]],
        max_tokens: int,
    ) -> list[dict[str, str]]:
        kept: list[dict[str, str]] = []
        used = 0
        for item in reversed(history):
            content = clip_to_token_budget(
                item.get("content") or "", max(120, min(700, max_tokens // 3))
            )
            cost = estimate_tokens(item.get("role")) + estimate_tokens(content)
            if kept and used + cost > max_tokens:
                break
            kept.append({"role": item.get("role") or "user", "content": content})
            used += cost
        return list(reversed(kept))

    def _record_prompt_diagnostics(
        self,
        state: ConversationState,
        *,
        phase: str,
        system_prompt: str,
        user_prompt: str,
    ) -> int:
        system_tokens = estimate_tokens(system_prompt)
        user_tokens = estimate_tokens(user_prompt)
        tool_schema_tokens = self._tool_schema_estimated_tokens(state)
        total = system_tokens + user_tokens + tool_schema_tokens
        pressure = calculate_context_pressure(total)
        diagnostic = {
            "phase": phase,
            "estimated_prompt_tokens": total,
            "system_tokens": system_tokens,
            "user_context_tokens": user_tokens,
            "tool_schema_tokens": tool_schema_tokens,
            "pressure": pressure.as_dict(),
        }
        state["prompt_diagnostics"] = [
            *(state.get("prompt_diagnostics") or []),
            diagnostic,
        ]
        return total

    def _tool_schema_estimated_tokens(self, state: ConversationState) -> int:
        total = 0
        for tool in (state.get("tools") or {}).values():
            total += estimate_tokens(str(getattr(tool, "name", "")))
            total += estimate_tokens(str(getattr(tool, "description", "")))
            args_schema = getattr(tool, "args_schema", None)
            try:
                schema = args_schema.model_json_schema() if args_schema else {}
            except (AttributeError, TypeError, ValueError):
                schema = {}
            total += estimate_tokens(
                json.dumps(schema, ensure_ascii=False, default=str)
            )
        return total

    def _record_model_usage(
        self,
        state: ConversationState,
        response: Any,
        *,
        phase: str,
        estimated_prompt_tokens: int,
    ) -> None:
        usage = self._normalize_model_usage(response)
        usage.update(
            {
                "phase": phase,
                "estimated_prompt_tokens": estimated_prompt_tokens,
                "source": "provider"
                if usage.get("input_tokens") is not None
                else "estimate",
            }
        )
        if usage.get("input_tokens") is None:
            usage["input_tokens"] = estimated_prompt_tokens
        if usage.get("total_tokens") is None:
            usage["total_tokens"] = int(usage.get("input_tokens") or 0) + int(
                usage.get("output_tokens") or 0
            )
        state["model_usage"] = [*(state.get("model_usage") or []), usage]

    def _normalize_model_usage(self, response: Any) -> dict[str, Any]:
        raw = getattr(response, "usage_metadata", None)
        if raw is not None and not isinstance(raw, dict) and hasattr(raw, "model_dump"):
            raw = raw.model_dump()
        raw = raw if isinstance(raw, dict) else {}
        response_metadata = getattr(response, "response_metadata", None)
        response_metadata = (
            response_metadata if isinstance(response_metadata, dict) else {}
        )
        token_usage = (
            response_metadata.get("token_usage") or response_metadata.get("usage") or {}
        )
        token_usage = token_usage if isinstance(token_usage, dict) else {}
        input_details = raw.get("input_token_details") or {}
        input_details = input_details if isinstance(input_details, dict) else {}
        return {
            "input_tokens": raw.get("input_tokens", token_usage.get("prompt_tokens")),
            "output_tokens": raw.get(
                "output_tokens", token_usage.get("completion_tokens")
            ),
            "total_tokens": raw.get("total_tokens", token_usage.get("total_tokens")),
            "cache_read_input_tokens": input_details.get(
                "cache_read", token_usage.get("cache_read_input_tokens", 0)
            ),
            "cache_creation_input_tokens": input_details.get(
                "cache_creation", token_usage.get("cache_creation_input_tokens", 0)
            ),
            "model": response_metadata.get("model_name") or settings.llm_model,
        }

    def _runtime_metadata(self, state: ConversationState) -> dict[str, Any]:
        return {
            "model_usage": state.get("model_usage") or [],
            "context_diagnostics": {
                "prompt_calls": state.get("prompt_diagnostics") or [],
                "runtime_tool_context": state.get("runtime_context_stats") or {},
                "reactive_overflow_retry": bool(
                    state.get("context_overflow_recovery_attempted")
                ),
            },
        }

    async def _fallback_answer(self, state: ConversationState) -> str:
        return await self._final_from_observations(state)

    def _history_messages(self, context: dict[str, Any]) -> list[dict[str, str]]:
        raw_messages = context.get("server_messages") or context.get("messages") or []
        if not isinstance(raw_messages, list):
            return []
        messages: list[dict[str, str]] = []
        for item in raw_messages:
            if not isinstance(item, dict):
                continue
            role = item.get("role")
            content = item.get("content")
            if (
                role in {"user", "assistant"}
                and isinstance(content, str)
                and content.strip()
            ):
                messages.append({"role": role, "content": content})
        return messages

    def _server_context(self, context: dict[str, Any]) -> str:
        value = context.get("server_context")
        return str(value) if value else ""

    def _registered_skills_context(self, context: dict[str, Any]) -> str:
        value = context.get("registered_skills")
        return str(value) if value else "当前没有注册 Kynflow 技能。"

    def _activate_skills(
        self, message: str, context: dict[str, Any]
    ) -> list[dict[str, Any]]:
        registry = context.get("_skill_registry")
        if not isinstance(registry, SkillRegistry):
            return []
        requested_name = context.get("requested_skill") or context.get("skill_name")
        activations = registry.activate(
            message,
            requested_name=str(requested_name).strip() if requested_name else None,
        )
        return [activation.model_dump(mode="json") for activation in activations]

    def _active_skills(self, context: dict[str, Any]) -> list[dict[str, Any]]:
        skills = context.get("active_skills") or []
        return (
            [item for item in skills if isinstance(item, dict)]
            if isinstance(skills, list)
            else []
        )

    def _active_skill_prompt(self, context: dict[str, Any]) -> str:
        skills = self._active_skills(context)
        if not skills:
            return "本轮没有匹配到需要加载完整正文的 Skill；仅保留轻量目录摘要。"
        blocks = []
        for skill in skills:
            resources = (
                skill.get("resources")
                if isinstance(skill.get("resources"), list)
                else []
            )
            resource_sections = []
            for resource in resources:
                if (
                    not isinstance(resource, dict)
                    or not str(resource.get("content") or "").strip()
                ):
                    continue
                resource_sections.append(
                    f"### 资源：{resource.get('path')}\n{resource.get('content')}"
                )
            resource_text = (
                "\n\n按需读取的资源：\n" + "\n\n".join(resource_sections)
                if resource_sections
                else ""
            )
            blocks.append(
                f"## {skill.get('skill_title')} ({skill.get('skill_name')} v{skill.get('skill_version')})\n"
                f"激活方式：{skill.get('activation_mode')}；原因：{skill.get('activation_reason')}\n"
                f"允许工具：{', '.join(str(item) for item in skill.get('tools') or []) or '无'}\n"
                f"输出契约：{skill.get('output_contract')}；安全级别：{skill.get('safety_level')}\n\n"
                f"{str(skill.get('instructions') or '').strip()}"
                f"{resource_text}"
            )
        return clip_to_token_budget(
            "\n\n".join(blocks), 6000, suffix="\n[Skill 指令因上下文预算被截断]"
        )

    def _explicit_skill_tool_violation(
        self, tool_name: str, state: ConversationState
    ) -> str | None:
        context = state.get("context") or {}
        explicit = [
            skill
            for skill in self._active_skills(context)
            if skill.get("activation_mode") == "explicit"
        ]
        if not explicit:
            return None
        allowed = {str(tool) for skill in explicit for tool in skill.get("tools") or []}
        if tool_name in allowed:
            return None
        skill_names = "、".join(str(skill.get("skill_name")) for skill in explicit)
        return f"工具 {tool_name} 不在显式 Skill（{skill_names}）声明的允许工具列表中，已拒绝执行。"

    def _record_skill_validation(self, state: ConversationState) -> None:
        context = state.get("context") or {}
        active = self._active_skills(context)
        if not active:
            return
        observed_tools = [
            str(event.get("tool_name") or "")
            for event in state.get("agent_events") or []
            if isinstance(event, dict)
            and event.get("type") == "tool_use"
            and event.get("tool_name")
        ]
        successful_tools = [
            str(event.get("tool_name") or "")
            for event in state.get("agent_events") or []
            if isinstance(event, dict)
            and event.get("type") == "tool_result"
            and event.get("status") == "success"
            and event.get("tool_name")
        ]
        explicit_allowed = {
            str(tool)
            for skill in active
            if skill.get("activation_mode") == "explicit"
            for tool in skill.get("tools") or []
        }
        explicit_violations = [
            tool
            for tool in observed_tools
            if explicit_allowed and tool not in explicit_allowed
        ]
        for skill in active:
            allowed = {str(tool) for tool in skill.get("tools") or []}
            used = [tool for tool in observed_tools if tool in allowed]
            entrypoint_called = str(skill.get("entrypoint") or "") in used
            successful_used = [tool for tool in successful_tools if tool in allowed]
            entrypoint_succeeded = str(skill.get("entrypoint") or "") in successful_used
            delegated_tasks = [
                event
                for event in state.get("agent_events") or []
                if isinstance(event, dict)
                and event.get("type") == "workflow_task_result"
                and event.get("skill_name") == skill.get("skill_name")
                and event.get("status") == "success"
            ]
            if explicit_violations and skill.get("activation_mode") == "explicit":
                status = "violated"
            elif entrypoint_succeeded or successful_used or delegated_tasks:
                status = "completed"
            elif used:
                status = "failed"
            else:
                status = "not_executed"
            self._append_agent_event(
                state,
                "skill_validation",
                {
                    "skill_name": skill.get("skill_name"),
                    "skill_title": skill.get("skill_title"),
                    "skill_version": skill.get("skill_version"),
                    "status": status,
                    "instructions_loaded": bool(
                        str(skill.get("instructions") or "").strip()
                    ),
                    "instruction_digest": skill.get("instruction_digest"),
                    "declared_steps": skill.get("workflow_steps") or [],
                    "observed_tools": used,
                    "entrypoint_called": entrypoint_called,
                    "entrypoint_succeeded": entrypoint_succeeded,
                    "delegated_task_ids": [
                        str(event.get("task_id") or "") for event in delegated_tasks
                    ],
                    "tool_contract_violations": explicit_violations
                    if skill.get("activation_mode") == "explicit"
                    else [],
                    "step_verification": (
                        "entrypoint_completed"
                        if entrypoint_succeeded
                        else "delegated_entrypoint_completed"
                        if delegated_tasks
                        else "supporting_tools_observed"
                        if successful_used
                        else "skill_tool_failed"
                        if used
                        else "no_skill_tool_observed"
                    ),
                },
            )

    def _skill_event_metadata(
        self, tool_name: str, state: ConversationState
    ) -> dict[str, Any]:
        context = state.get("context") or {}
        active = self._active_skills(context)
        selected = next(
            (skill for skill in active if skill.get("entrypoint") == tool_name), None
        )
        if selected is None:
            selected = next(
                (skill for skill in active if tool_name in (skill.get("tools") or [])),
                None,
            )
        if selected is None:
            selected = next(
                (
                    skill
                    for skill in active
                    if skill.get("activation_mode") == "explicit"
                ),
                None,
            )
        if selected is not None:
            return {
                "skill_name": selected.get("skill_name"),
                "skill_title": selected.get("skill_title"),
                "skill_version": selected.get("skill_version"),
                "skill_steps": selected.get("workflow_steps") or [],
                "skill_activation_mode": selected.get("activation_mode"),
                "skill_activation_reason": selected.get("activation_reason"),
                "skill_instruction_digest": selected.get("instruction_digest"),
            }
        mapping = context.get("skill_trace_by_tool") or {}
        if not isinstance(mapping, dict):
            return {}
        metadata = mapping.get(tool_name)
        if not isinstance(metadata, dict):
            return {}
        return {
            key: value
            for key, value in metadata.items()
            if key in {"skill_name", "skill_title", "skill_version", "skill_steps"}
        }

    def _team_assignment_context(self, context: dict[str, Any]) -> str:
        members = self._team_members(context)
        if not members:
            return "team_members: []（当前仓库还没有配置 Kynflow 团队成员。）"
        return "team_members: " + json.dumps(members, ensure_ascii=False)

    def _team_members(self, context: dict[str, Any]) -> list[dict[str, str]]:
        raw_members = context.get("team_members") or []
        if not isinstance(raw_members, list):
            return []
        members: list[dict[str, str]] = []
        for member in raw_members:
            if not isinstance(member, dict):
                continue
            name = str(member.get("name") or "").strip()
            if not name:
                continue
            members.append(
                {
                    "name": name,
                    "role": str(member.get("role") or "").strip(),
                    "strengths": str(member.get("strengths") or "").strip(),
                    "techStack": str(
                        member.get("techStack") or member.get("tech_stack") or ""
                    ).strip(),
                }
            )
        return members[:20]

    def _summarize_observation(self, observation: dict[str, Any]) -> dict[str, Any]:
        answer = str(observation.get("answer") or "")
        budget = default_context_budget()
        limit = (
            budget.tool_observation_tokens
            if str(observation.get("route") or "").startswith("workspace_")
            else max(300, budget.tool_observation_tokens // 3)
        )
        compressed = clip_to_token_budget(answer, limit)
        summary = {
            "route": observation.get("route"),
            "answer_preview": compressed,
            "compression": {
                "mode": "tool_observation_budget",
                "original_estimated_tokens": estimate_tokens(answer),
                "compressed_estimated_tokens": estimate_tokens(compressed),
                "budget_tokens": limit,
            },
            "citations_count": len(observation.get("citations", [])),
        }
        read_range = observation.get("read_range")
        if isinstance(read_range, dict):
            # 保留结构化区间，供读覆盖判定与日志排障使用；体积远小于正文。
            summary["read_range"] = read_range
        return summary

    def _initial_evaluation_trace(
        self, message: str, context: dict[str, Any]
    ) -> dict[str, Any]:
        evidence = (
            context.get("evidence") if isinstance(context.get("evidence"), list) else []
        )
        contexts: list[str] = []
        sources: list[dict[str, Any]] = []
        for item in evidence:
            if not isinstance(item, dict):
                continue
            rendered_context = self._render_evaluation_context(item)
            if rendered_context:
                contexts.append(rendered_context)
            sources.append(
                {
                    "id": str(item.get("id") or ""),
                    "source_id": str(item.get("source_id") or ""),
                    "source_type": str(item.get("source_type") or ""),
                    "title": str(item.get("title") or ""),
                    "score": item.get("score"),
                }
            )
        retrievals = []
        if contexts or sources:
            retrievals.append(
                {
                    "stage": "prefetch",
                    "query": message,
                    "contexts": contexts,
                    "sources": sources,
                }
            )
        return {
            "target": "ChatAgent",
            "retrievals": retrievals,
            "tool_observations": [],
        }

    def _capture_evaluation_observation(
        self,
        state: ConversationState,
        *,
        tool_name: str,
        arguments: dict[str, Any],
        observation: dict[str, Any],
    ) -> None:
        if not (state.get("context") or {}).get("evaluation_mode"):
            return
        trace = dict(state.get("evaluation_trace") or {})
        tool_observations = list(trace.get("tool_observations") or [])
        tool_observations.append(
            {
                "tool_name": tool_name,
                "arguments": arguments,
                "status": "error"
                if any(
                    call.get("status") == "error"
                    for call in observation.get("tool_calls", [])
                    if isinstance(call, dict)
                )
                else "success",
                "content": str(observation.get("answer") or ""),
            }
        )
        trace["tool_observations"] = tool_observations

        raw_sources = observation.get("retrieval_results")
        sources = (
            [dict(item) for item in raw_sources if isinstance(item, dict)]
            if isinstance(raw_sources, list)
            else []
        )
        contexts = [self._render_evaluation_context(item) for item in sources]
        contexts = [item for item in contexts if item]
        if not contexts:
            contexts = [
                str(item).strip()
                for item in observation.get("retrieved_contexts", [])
                if str(item).strip()
            ]
        if tool_name == "rag.search_similar_documents" or contexts or sources:
            retrievals = list(trace.get("retrievals") or [])
            retrievals.append(
                {
                    "stage": "agent_tool",
                    "query": str(
                        arguments.get("query") or arguments.get("message") or ""
                    ),
                    "contexts": contexts,
                    "sources": sources,
                }
            )
            trace["retrievals"] = retrievals
        state["evaluation_trace"] = trace

    @staticmethod
    def _render_evaluation_context(item: dict[str, Any]) -> str:
        """Render the same title/source/snippet evidence shape shown to ChatAgent."""

        source_type = str(item.get("source_type") or "").strip()
        title = str(item.get("title") or "").strip()
        snippet = str(item.get("snippet") or item.get("content") or "").strip()
        heading = " ".join(
            part
            for part in ([f"[{source_type}]" if source_type else "", title])
            if part
        )
        if heading and snippet:
            return f"{heading}: {snippet}"
        return heading or snippet

    def _evaluation_result(self, state: ConversationState) -> dict[str, Any]:
        if not (state.get("context") or {}).get("evaluation_mode"):
            return {}
        trace = dict(state.get("evaluation_trace") or {})
        contexts: list[str] = []
        seen: set[str] = set()
        for retrieval in trace.get("retrievals") or []:
            if not isinstance(retrieval, dict):
                continue
            for item in retrieval.get("contexts") or []:
                text = str(item).strip()
                if text and text not in seen:
                    seen.add(text)
                    contexts.append(text)
        trace["retrieved_contexts"] = contexts
        trace["agent_events"] = self._tool_event_transcript(state)
        return {"evaluation_trace": trace}

    def _message_content(self, message: BaseMessage) -> str:
        content = message.content
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts: list[str] = []
            for item in content:
                if isinstance(item, str):
                    parts.append(item)
                elif isinstance(item, dict):
                    parts.append(str(item.get("text") or item.get("content") or ""))
            return "".join(parts)
        return str(content or "")

    async def _stream_answer(self, answer: str) -> AsyncIterator[dict[str, Any]]:
        for part in self._chunk_text(answer):
            yield self._event("delta", {"content": part})

    def _chunk_text(self, text: str, size: int = 36) -> list[str]:
        if not text:
            return []
        return [text[index : index + size] for index in range(0, len(text), size)]

    def _event(self, event: str, data: dict[str, Any]) -> dict[str, Any]:
        return {"event": event, "data": data}


def encode_sse(event: dict[str, Any]) -> str:
    return f"event: {event['event']}\ndata: {json.dumps(event['data'], ensure_ascii=False)}\n\n"
