"use client";

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type Dispatch,
  type ReactNode,
  type SetStateAction,
} from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";

import { apiDelete, apiGet, apiPost, apiPostStream } from "@/lib/api";
import type { Repository } from "@/lib/types";
import type { ChatFeedbackRecord } from "@/components/feedback-controls";

import type {
  ChatHistoryMessage,
  ChatMessage,
  ChatPlanResponse,
  ChatStreamDelta,
  ChatStreamFinal,
  ChatStreamToolResult,
  ChatStreamToolUse,
  ChatTraceItem,
  ConversationDeleteResult,
  MemoryNote,
  ProjectConversation,
  TeamMember,
} from "@/app/home/types";
import {
  finalizedTraceItems,
  getFriendlyError,
  isDraftConversationId,
  makeDraftConversationId,
  makeToolResultTrace,
  makeToolUseTrace,
  summarizeConversationTitle,
  traceItemsFromAgentEvents,
} from "@/app/home/utils";

/**
 * 跨路由依赖注入：page 层每次渲染时同步最新值，供流式回调读取。
 * 使用 ref 而非 state，避免 page 层状态变化反向触发 provider 重渲染。
 */
type WorkspaceChatDeps = {
  teamMembers: TeamMember[];
  memoryNotes: MemoryNote[];
  onWeeklyReport?: (repoId: string) => void | Promise<void>;
};

type WorkspaceChatContextValue = {
  // 会话域状态
  repos: Repository[];
  selectedRepoId: string;
  conversationMap: Record<string, ProjectConversation[]>;
  selectedConversationId: string;
  expandedRepoIds: Record<string, boolean>;
  // 消息流单独拆出一个 context：流式回答高频更新时只重渲染消息列表，
  // 不让整页（含侧栏、总览、Workspace 面板）跟着重渲染。
  loading: boolean;
  // 仓库列表加载失败信息（区分「真的没有项目」与「后端不可用」）
  reposError: string | null;
  // 会话/项目操作的背景失败提示（供工作台显示，可手动清除）
  actionError: string | null;
  clearActionError: () => void;
  // 派生值
  selectedRepo: Repository | undefined;
  selectedRepoConversations: ProjectConversation[];
  selectedConversation: ProjectConversation | undefined;
  isDraftConversation: boolean;
  // setter（供 page 层 connectProject / removeRepo / FeedbackControls 等更新会话域）
  setRepos: Dispatch<SetStateAction<Repository[]>>;
  setSelectedRepoId: Dispatch<SetStateAction<string>>;
  setConversationMap: Dispatch<SetStateAction<Record<string, ProjectConversation[]>>>;
  setSelectedConversationId: Dispatch<SetStateAction<string>>;
  setExpandedRepoIds: Dispatch<SetStateAction<Record<string, boolean>>>;
  setMessages: Dispatch<SetStateAction<ChatMessage[]>>;
  // 方法
  loadRepos: () => Promise<void>;
  loadRepoConversations: (repoId: string) => Promise<ProjectConversation[]>;
  loadChatHistory: (repo: Repository, conversation: ProjectConversation) => Promise<void>;
  selectProject: (repo: Repository) => Promise<void>;
  selectConversation: (repo: Repository, conversation: ProjectConversation) => Promise<void>;
  addConversation: (repo: Repository) => Promise<void>;
  removeConversation: (repo: Repository, conversation: ProjectConversation) => Promise<void>;
  askAgent: (text: string) => Promise<void>;
  createWorkflowPlan: (text: string) => Promise<void>;
  executeWorkflowPlan: (messageId: string) => Promise<void>;
  stopAgentResponse: () => void;
  interject: (text: string) => Promise<void>;
  // 依赖注入
  registerDeps: (deps: WorkspaceChatDeps) => void;
};

const WorkspaceChatContext = createContext<WorkspaceChatContextValue | null>(null);

type WorkspaceChatActions = Pick<
  WorkspaceChatContextValue,
  | "loadRepos"
  | "loadRepoConversations"
  | "loadChatHistory"
  | "selectProject"
  | "selectConversation"
  | "addConversation"
  | "removeConversation"
  | "askAgent"
  | "createWorkflowPlan"
  | "executeWorkflowPlan"
  | "stopAgentResponse"
  | "interject"
  | "registerDeps"
>;

type WorkspaceMessagesValue = {
  messages: ChatMessage[];
  setMessages: Dispatch<SetStateAction<ChatMessage[]>>;
};

const WorkspaceMessagesContext = createContext<WorkspaceMessagesValue | null>(null);

export function useWorkspaceChat(): WorkspaceChatContextValue {
  const ctx = useContext(WorkspaceChatContext);
  if (!ctx) {
    throw new Error("useWorkspaceChat must be used within WorkspaceChatProvider");
  }
  return ctx;
}

export function useWorkspaceMessages(): WorkspaceMessagesValue {
  const ctx = useContext(WorkspaceMessagesContext);
  if (!ctx) {
    throw new Error("useWorkspaceMessages must be used within WorkspaceChatProvider");
  }
  return ctx;
}

/** 流式 delta 合并窗口：一个窗口内到达的所有 token 合并成一次 setMessages。 */
const DELTA_FLUSH_INTERVAL_MS = 50;
const EMPTY_CONVERSATIONS: ProjectConversation[] = [];
const EMPTY_REPOS: Repository[] = [];
const SELECTED_REPO_STORAGE_KEY = "kynflow.selectedRepoId";
const SELECTED_CONVERSATION_STORAGE_KEY = "kynflow.selectedConversationId";

export function WorkspaceChatProvider({ children }: { children: ReactNode }) {
  const queryClient = useQueryClient();
  const reposQuery = useQuery({
    queryKey: ["repos"],
    queryFn: () => apiGet<Repository[]>("/api/repos"),
    staleTime: 60_000,
  });
  const repos = reposQuery.data ?? EMPTY_REPOS;
  const reposError = reposQuery.error ? getFriendlyError(reposQuery.error) : null;
  // 保持 setRepos 的对外 API 不变，但写入 react-query 缓存：跨路由共享、自动去重。
  const setRepos = useCallback<Dispatch<SetStateAction<Repository[]>>>(
    (action) => {
      queryClient.setQueryData<Repository[]>(["repos"], (current) => {
        const previous = current ?? [];
        return typeof action === "function"
          ? (action as (value: Repository[]) => Repository[])(previous)
          : action;
      });
    },
    [queryClient],
  );

  const [selectedRepoId, setSelectedRepoId] = useState("");
  const [conversationMap, setConversationMap] = useState<Record<string, ProjectConversation[]>>({});
  const [selectedConversationId, setSelectedConversationId] = useState("");
  const [expandedRepoIds, setExpandedRepoIds] = useState<Record<string, boolean>>({});
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [loading, setLoading] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);
  const clearActionError = useCallback(() => setActionError(null), []);

  const streamAbortRef = useRef<AbortController | null>(null);
  const streamTargetRef = useRef<{ repoId: string; conversationId: string } | null>(null);
  const skipHistoryLoadRef = useRef(false);
  const depsRef = useRef<WorkspaceChatDeps>({ teamMembers: [], memoryNotes: [] });
  // 执行中插话排队：分类为 queue 的插话先存这里，当前任务结束后依次自动发起。
  const pendingInterjectionsRef = useRef<string[]>([]);
  // 流式 delta 缓冲区：token 先落 ref，按固定窗口合并后再一次性写入 messages。
  const pendingDeltaRef = useRef<{ id: string; text: string } | null>(null);
  const deltaTimerRef = useRef<number | null>(null);

  const discardPendingDelta = useCallback(() => {
    if (deltaTimerRef.current !== null) {
      window.clearTimeout(deltaTimerRef.current);
      deltaTimerRef.current = null;
    }
    pendingDeltaRef.current = null;
  }, []);

  const flushPendingDelta = useCallback(() => {
    if (deltaTimerRef.current !== null) {
      window.clearTimeout(deltaTimerRef.current);
      deltaTimerRef.current = null;
    }
    const pending = pendingDeltaRef.current;
    pendingDeltaRef.current = null;
    if (!pending || !pending.text) return;
    setMessages((items) =>
      items.map((item) =>
        item.id === pending.id
          ? { ...item, content: item.content + pending.text, responsePending: true }
          : item,
      ),
    );
  }, []);

  const queueDelta = useCallback(
    (assistantId: string, chunk: string) => {
      const pending = pendingDeltaRef.current;
      if (pending && pending.id !== assistantId) {
        // 理论上同一时刻只有一个流在跑；防御性地先落盘旧目标。
        flushPendingDelta();
      }
      if (pendingDeltaRef.current && pendingDeltaRef.current.id === assistantId) {
        pendingDeltaRef.current.text += chunk;
      } else {
        pendingDeltaRef.current = { id: assistantId, text: chunk };
      }
      if (deltaTimerRef.current === null) {
        deltaTimerRef.current = window.setTimeout(() => {
          deltaTimerRef.current = null;
          flushPendingDelta();
        }, DELTA_FLUSH_INTERVAL_MS);
      }
    },
    [flushPendingDelta],
  );

  useEffect(() => discardPendingDelta, [discardPendingDelta]);

  const selectedRepo = repos.find((repo) => repo.id === selectedRepoId) ?? repos[0];
  const selectedRepoConversations = selectedRepo
    ? (conversationMap[selectedRepo.id] ?? EMPTY_CONVERSATIONS)
    : EMPTY_CONVERSATIONS;
  const isDraftConversation = isDraftConversationId(selectedConversationId);
  const selectedConversation = isDraftConversation
    ? undefined
    : (selectedRepoConversations.find((item) => item.id === selectedConversationId) ??
      selectedRepoConversations[0]);

  function registerDeps(deps: WorkspaceChatDeps) {
    depsRef.current = deps;
  }

  function welcomeMessage(repo: Repository, conversation?: ProjectConversation): ChatMessage {
    return {
      id: `welcome-${repo.id}-${conversation?.id ?? "default"}`,
      role: "assistant",
      content: `已切换到仓库 ${repo.full_name}${conversation ? ` / ${conversation.title}` : ""}。你可以直接问我 Issue、PR、CI 或周报相关问题。`,
    };
  }

  async function loadRepos() {
    const { data } = await reposQuery.refetch();
    const items = data ?? [];
    setExpandedRepoIds((current) => {
      const firstRepoId = items[0]?.id;
      return firstRepoId && Object.keys(current).length === 0 ? { [firstRepoId]: true } : current;
    });
    // 不再为每个仓库预拉会话列表（原实现是 mount 时 N 次请求）；
    // 会话改为按需加载，由下方「会话选择纠偏」effect 负责。
    setSelectedRepoId((current) =>
      current && items.some((repo) => repo.id === current) ? current : (items[0]?.id ?? ""),
    );
  }

  async function loadRepoConversations(repoId: string) {
    const conversations = await apiGet<ProjectConversation[]>(
      `/api/repos/${repoId}/conversations`,
    );
    setConversationMap((items) => ({ ...items, [repoId]: conversations }));
    return conversations;
  }

  async function loadChatHistory(repo: Repository, conversation: ProjectConversation) {
    async function loadCompleteHistory() {
      const pageSize = 500;
      const history: ChatHistoryMessage[] = [];
      let beforeMessageId: string | undefined;
      while (true) {
        const cursor = beforeMessageId ? `&before_message_id=${beforeMessageId}` : "";
        const page = await apiGet<ChatHistoryMessage[]>(
          `/api/chat/history?repo_id=${repo.id}&conversation_id=${conversation.id}&limit=${pageSize}${cursor}`,
        );
        history.unshift(...page);
        if (page.length < pageSize) break;
        const nextCursor = page[0]?.id;
        if (!nextCursor || nextCursor === beforeMessageId) break;
        beforeMessageId = nextCursor;
      }
      return history;
    }

    const [history, feedbackRows] = await Promise.all([
      loadCompleteHistory(),
      apiGet<ChatFeedbackRecord[]>(
        `/api/chat/feedback?repo_id=${repo.id}&conversation_id=${conversation.id}&limit=200`,
      ),
    ]);
    if (!history.length) {
      setMessages([welcomeMessage(repo, conversation)]);
      return;
    }
    const feedbackByMessage = new Map(
      feedbackRows.map((item) => [item.assistant_message_id, item]),
    );
    setMessages(
      history
        .filter((item) => item.role === "user" || item.role === "assistant")
        .map((item) => ({
          id: item.id,
          messageId: item.id,
          role: item.role,
          content: item.content,
          route: item.route ?? undefined,
          toolCalls: item.tool_calls ?? [],
          traceItems: traceItemsFromAgentEvents(item.agent_events ?? []),
          traceCollapsed: true,
          compressionStats: item.compression_stats,
          progressiveCompaction: item.progressive_compaction,
          modelUsage: item.model_usage,
          contextDiagnostics: item.context_diagnostics,
          contextCollapsed: true,
          responsePending: false,
          feedback: feedbackByMessage.get(item.id),
        })),
    );
  }

  function recentChatHistory() {
    return messages
      .filter((item) => !item.id.startsWith("welcome-") && item.content.trim())
      .slice(-8)
      .map((item) => ({ role: item.role, content: item.content }));
  }

  function chatRequestContext(chatHistory: Array<{ role: string; content: string }>) {
    const { teamMembers, memoryNotes } = depsRef.current;
    return {
      time_range: "7d",
      messages: chatHistory,
      team_members: teamMembers.map(({ name, role, strengths, techStack }) => ({
        name,
        role,
        strengths,
        techStack,
      })),
      project_memory: memoryNotes.map(({ title, content }) => ({ title, content })),
    };
  }

  async function safeEnsureActiveConversation(initialMessage: string) {
    try {
      return await ensureActiveConversation(initialMessage);
    } catch (error) {
      setActionError(`创建会话失败：${getFriendlyError(error)}`);
      return null;
    }
  }

  async function ensureActiveConversation(initialMessage: string) {
    if (!selectedRepo) return null;
    let activeConversation = selectedConversation;
    if (!activeConversation) {
      activeConversation = await apiPost<ProjectConversation>(
        `/api/repos/${selectedRepo.id}/conversations`,
        {
          title: summarizeConversationTitle(initialMessage),
        },
      );
      skipHistoryLoadRef.current = true;
      setConversationMap((items) => {
        const existing = items[selectedRepo.id] ?? [];
        return {
          ...items,
          [selectedRepo.id]: [
            activeConversation!,
            ...existing.filter((item) => item.id !== activeConversation!.id),
          ],
        };
      });
      setExpandedRepoIds((items) => ({ ...items, [selectedRepo.id]: true }));
      setSelectedConversationId(activeConversation.id);
    }
    return activeConversation;
  }

  function stopAgentResponse() {
    streamAbortRef.current?.abort();
    const target = streamTargetRef.current;
    if (target) {
      // fire-and-forget：显式通知后端停止，不依赖 HTTP 断连传播。
      void apiPost("/api/chat/stop", {
        repo_id: target.repoId,
        conversation_id: target.conversationId,
      }).catch((error: unknown) => {
        // 本地流已中止，停止指令仅影响后端任务清理；失败记录到控制台不打断用户。
        console.warn("停止指令未能送达后端", error);
      });
    }
  }

  async function interject(text: string) {
    const trimmed = text.trim();
    if (!selectedRepo || !trimmed) return;
    const target = streamTargetRef.current;
    // 没有活跃流：退化为一轮普通发送。
    if (!target) {
      void askAgent(trimmed);
      return;
    }
    let kind = "queue";
    try {
      const res = await apiPost<{ kind?: string }>("/api/chat/interject", {
        repo_id: target.repoId,
        conversation_id: target.conversationId,
        message: trimmed,
      });
      kind = res.kind ?? "queue";
    } catch (error) {
      // 插话分类失败时退回最保守的「排队」语义，并留下日志便于排查。
      console.warn("插话分类失败，按排队处理", error);
      kind = "queue";
    }
    if (kind === "cancel") {
      stopAgentResponse();
      return;
    }
    if (kind === "redirect") {
      // 无感知：后端已推入注入槽，模型在下一决策回合调整方向。
      return;
    }
    // queue：本地排队，当前任务结束后依次自动发起。
    pendingInterjectionsRef.current.push(trimmed);
  }

  function markAssistantStopped(assistantId: string) {
    setMessages((items) =>
      items.map((item) => {
        if (item.id !== assistantId) return item;
        const content = item.content.trim()
          ? `${item.content.trim()}\n\n已停止响应。`
          : "已停止响应。";
        return { ...item, content, responsePending: false, traceCollapsed: true };
      }),
    );
  }

  function isAbortError(error: unknown) {
    return error instanceof DOMException && error.name === "AbortError";
  }

  function appendAssistantTrace(assistantId: string, traceItem: ChatTraceItem) {
    setMessages((items) =>
      items.map((item) =>
        item.id === assistantId
          ? {
              ...item,
              traceItems: [...(item.traceItems ?? []), traceItem],
              traceCollapsed: false,
              responsePending: true,
            }
          : item,
      ),
    );
  }

  function updateAssistantToolTrace(assistantId: string, result: ChatTraceItem) {
    setMessages((items) =>
      items.map((item) => {
        if (item.id !== assistantId) return item;
        const traceItems = item.traceItems ?? [];
        const lastTool = [...traceItems]
          .reverse()
          .find((trace) => trace.kind === "tool" && trace.toolUseId === result.toolUseId);
        if (lastTool) {
          return {
            ...item,
            traceItems: traceItems.map((trace) =>
              trace.id === lastTool.id ? { ...trace, ...result } : trace,
            ),
          };
        }
        return {
          ...item,
          traceItems: [...traceItems, result],
          traceCollapsed: false,
          responsePending: true,
        };
      }),
    );
  }

  async function askAgent(text: string) {
    const trimmedText = text.trim();
    if (!selectedRepo || !trimmedText) return;
    const activeConversation = await safeEnsureActiveConversation(trimmedText);
    if (!activeConversation) return;

    const userMessage: ChatMessage = {
      id: crypto.randomUUID(),
      role: "user",
      content: trimmedText,
    };
    const assistantId = crypto.randomUUID();
    const chatHistory = recentChatHistory();
    setMessages((items) => [...items, userMessage]);
    setLoading(true);
    const abortController = new AbortController();
    streamAbortRef.current = abortController;
    streamTargetRef.current = {
      repoId: selectedRepo.id,
      conversationId: activeConversation.id,
    };
    try {
      setMessages((items) => [
        ...items,
        {
          id: assistantId,
          role: "assistant",
          content: "",
          traceCollapsed: false,
          responsePending: true,
        },
      ]);
      await apiPostStream(
        "/api/chat/stream",
        {
          repo_id: selectedRepo.id,
          conversation_id: activeConversation.id,
          message: trimmedText,
          context: chatRequestContext(chatHistory),
        },
        (event, rawData) => {
          if (event === "thought") {
            const data = rawData as { content?: string };
            if (data.content?.trim()) {
              appendAssistantTrace(assistantId, {
                id: crypto.randomUUID(),
                kind: "thinking",
                title: "公开思路",
                content: data.content,
                status: "done",
              });
            }
            return;
          }
          if (event === "tool_use") {
            appendAssistantTrace(
              assistantId,
              makeToolUseTrace(rawData as ChatStreamToolUse, crypto.randomUUID()),
            );
            return;
          }
          if (event === "tool_result") {
            updateAssistantToolTrace(
              assistantId,
              makeToolResultTrace(rawData as ChatStreamToolResult, crypto.randomUUID()),
            );
            return;
          }
          if (event === "delta") {
            const data = rawData as ChatStreamDelta;
            if (!data.content) return;
            // 不在每个 token 上直接 setMessages：先进缓冲，按窗口合并后统一 flush。
            queueDelta(assistantId, data.content);
            return;
          }
          if (event === "final") {
            const data = rawData as ChatStreamFinal;
            // final 携带完整回答，缓冲里未落盘的增量直接丢弃，避免定时器在 final 之后回填。
            discardPendingDelta();
            setMessages((items) =>
              items.map((item) =>
                item.id === assistantId
                  ? {
                      ...item,
                      content: data.answer,
                      route: data.route,
                      toolCalls: data.tool_calls,
                      traceItems: finalizedTraceItems(data.agent_events, item.traceItems),
                      compressionStats: data.compression_stats,
                      progressiveCompaction: data.progressive_compaction,
                      modelUsage: data.model_usage,
                      contextDiagnostics: data.context_diagnostics,
                      messageId: data.message_id,
                      contextCollapsed: true,
                      traceCollapsed: true,
                      responsePending: false,
                    }
                  : item,
              ),
            );
            if (data.route === "weekly_report") {
              const onWeeklyReport = depsRef.current.onWeeklyReport;
              if (onWeeklyReport) void onWeeklyReport(selectedRepo.id);
            }
            void loadRepoConversations(selectedRepo.id).catch((error: unknown) => {
              setActionError(`刷新会话列表失败：${getFriendlyError(error)}`);
            });
          }
        },
        { signal: abortController.signal },
      );
    } catch (error) {
      // 先落盘已收到的增量，再写停止/错误文案，保证用户看到的是完整已生成内容。
      flushPendingDelta();
      if (isAbortError(error)) {
        markAssistantStopped(assistantId);
        return;
      }
      setMessages((items) =>
        items.map((item) =>
          item.id === assistantId
            ? {
                ...item,
                content: `请求失败：${getFriendlyError(error)}`,
                responsePending: false,
                traceCollapsed: true,
              }
            : item,
        ),
      );
    } finally {
      // 流可能没有 final 事件就结束：确保缓冲中的增量落盘。
      flushPendingDelta();
      setMessages((items) =>
        items.map((item) =>
          item.id === assistantId
            ? { ...item, traceCollapsed: true, responsePending: false }
            : item,
        ),
      );
      if (streamAbortRef.current === abortController) {
        streamAbortRef.current = null;
        streamTargetRef.current = null;
      }
      setLoading(false);
      // 执行中插话排队：当前任务结束后，依次自动发起排队的插话。
      const nextInterjection = pendingInterjectionsRef.current.shift();
      if (nextInterjection) {
        setTimeout(() => {
          void askAgent(nextInterjection);
        }, 0);
      }
    }
  }

  async function createWorkflowPlan(text: string) {
    const trimmedText = text.trim();
    if (!selectedRepo || !trimmedText) return;
    const activeConversation = await safeEnsureActiveConversation(trimmedText);
    if (!activeConversation) return;

    const userMessage: ChatMessage = {
      id: crypto.randomUUID(),
      role: "user",
      content: trimmedText,
    };
    const assistantId = crypto.randomUUID();
    const chatHistory = recentChatHistory();
    setMessages((items) => [
      ...items,
      userMessage,
      {
        id: assistantId,
        role: "assistant",
        content: "正在创建执行计划...",
        route: "engineering_plan",
        traceCollapsed: false,
        responsePending: true,
      },
    ]);
    setLoading(true);
    try {
      const data = await apiPost<ChatPlanResponse>("/api/chat/plan", {
        repo_id: selectedRepo.id,
        conversation_id: activeConversation.id,
        message: trimmedText,
        context: chatRequestContext(chatHistory),
      });
      setMessages((items) =>
        items.map((item) =>
          item.id === assistantId
            ? {
                ...item,
                content: data.answer,
                route: data.route,
                toolCalls: data.tool_calls,
                traceItems: traceItemsFromAgentEvents(data.agent_events ?? []),
                workflowPlan: data.plan,
                planSourceMessage: trimmedText,
                planStatus: "ready",
                traceCollapsed: true,
                responsePending: false,
              }
            : item,
        ),
      );
      void loadRepoConversations(selectedRepo.id).catch((error: unknown) => {
        setActionError(`刷新会话列表失败：${getFriendlyError(error)}`);
      });
    } catch (error) {
      setMessages((items) =>
        items.map((item) =>
          item.id === assistantId
            ? {
                ...item,
                content: `创建计划失败：${getFriendlyError(error)}`,
                planStatus: "error",
                responsePending: false,
                traceCollapsed: true,
              }
            : item,
        ),
      );
    } finally {
      setLoading(false);
    }
  }

  async function executeWorkflowPlan(messageId: string) {
    if (!selectedRepo || loading) return;
    const planMessage = messages.find((item) => item.id === messageId);
    const workflowPlan = planMessage?.workflowPlan;
    const sourceMessage = planMessage?.planSourceMessage;
    if (!workflowPlan || !sourceMessage) return;
    const activeConversation = await safeEnsureActiveConversation(sourceMessage);
    if (!activeConversation) return;

    const chatHistory = recentChatHistory();
    setLoading(true);
    const abortController = new AbortController();
    streamAbortRef.current = abortController;
    streamTargetRef.current = {
      repoId: selectedRepo.id,
      conversationId: activeConversation.id,
    };
    setMessages((items) =>
      items.map((item) =>
        item.id === messageId
          ? {
              ...item,
              content: "",
              route: "engineering_workflow",
              traceItems: [],
              traceCollapsed: false,
              responsePending: true,
              planStatus: "executing",
            }
          : item,
      ),
    );
    try {
      await apiPostStream(
        "/api/chat/plan/execute/stream",
        {
          repo_id: selectedRepo.id,
          conversation_id: activeConversation.id,
          message: sourceMessage,
          workflow_spec: workflowPlan,
          context: chatRequestContext(chatHistory),
        },
        (event, rawData) => {
          if (event === "tool_use") {
            appendAssistantTrace(
              messageId,
              makeToolUseTrace(rawData as ChatStreamToolUse, crypto.randomUUID()),
            );
            return;
          }
          if (event === "tool_result") {
            updateAssistantToolTrace(
              messageId,
              makeToolResultTrace(rawData as ChatStreamToolResult, crypto.randomUUID()),
            );
            return;
          }
          if (event === "delta") {
            const data = rawData as ChatStreamDelta;
            if (!data.content) return;
            queueDelta(messageId, data.content);
            return;
          }
          if (event === "final") {
            const data = rawData as ChatStreamFinal;
            discardPendingDelta();
            setMessages((items) =>
              items.map((item) =>
                item.id === messageId
                  ? {
                      ...item,
                      content: data.answer,
                      route: data.route,
                      toolCalls: data.tool_calls,
                      traceItems: finalizedTraceItems(data.agent_events, item.traceItems),
                      messageId: data.message_id,
                      traceCollapsed: true,
                      responsePending: false,
                      planStatus: data.route === "error" ? "error" : "done",
                    }
                  : item,
              ),
            );
            void loadRepoConversations(selectedRepo.id).catch((error: unknown) => {
              setActionError(`刷新会话列表失败：${getFriendlyError(error)}`);
            });
          }
        },
        { signal: abortController.signal },
      );
    } catch (error) {
      flushPendingDelta();
      if (isAbortError(error)) {
        markAssistantStopped(messageId);
        return;
      }
      setMessages((items) =>
        items.map((item) =>
          item.id === messageId
            ? {
                ...item,
                content: `执行计划失败：${getFriendlyError(error)}`,
                planStatus: "error",
                responsePending: false,
                traceCollapsed: true,
              }
            : item,
        ),
      );
    } finally {
      flushPendingDelta();
      setMessages((items) =>
        items.map((item) =>
          item.id === messageId ? { ...item, traceCollapsed: true, responsePending: false } : item,
        ),
      );
      if (streamAbortRef.current === abortController) {
        streamAbortRef.current = null;
        streamTargetRef.current = null;
      }
      setLoading(false);
      // 执行中插话排队：当前任务结束后，依次自动发起排队的插话。
      const nextInterjection = pendingInterjectionsRef.current.shift();
      if (nextInterjection) {
        setTimeout(() => {
          void askAgent(nextInterjection);
        }, 0);
      }
    }
  }

  async function selectProject(repo: Repository) {
    setSelectedRepoId(repo.id);
    setExpandedRepoIds((items) => ({ ...items, [repo.id]: !items[repo.id] }));
    const conversations = conversationMap[repo.id]?.length
      ? conversationMap[repo.id]
      : await loadRepoConversations(repo.id);
    setSelectedConversationId((current) =>
      conversations.some((item) => item.id === current) ? current : conversations[0]?.id || "",
    );
  }

  async function selectConversation(repo: Repository, conversation: ProjectConversation) {
    setSelectedRepoId(repo.id);
    setExpandedRepoIds((items) => ({ ...items, [repo.id]: true }));
    setSelectedConversationId(conversation.id);
    await apiPost(`/api/repos/${repo.id}/select`, {});
  }

  async function addConversation(repo: Repository) {
    setExpandedRepoIds((items) => ({ ...items, [repo.id]: true }));
    setSelectedRepoId(repo.id);
    setSelectedConversationId(makeDraftConversationId(repo.id));
    setMessages([]);
  }

  async function removeConversation(repo: Repository, conversation: ProjectConversation) {
    const confirmed = window.confirm(
      `确定删除会话“${conversation.title}”吗？\n\n只会删除这个会话的聊天上下文，不会删除项目知识库。`,
    );
    if (!confirmed) return;
    const result = await apiDelete<ConversationDeleteResult>(
      `/api/repos/${repo.id}/conversations/${conversation.id}`,
    );
    setConversationMap((items) => ({ ...items, [repo.id]: result.conversations }));
    if (selectedConversationId === conversation.id) {
      setSelectedRepoId(repo.id);
      setSelectedConversationId(result.active_conversation_id);
    }
  }

  // 挂载即加载仓库列表（react-query 缓存，跨路由只打一次）。
  useEffect(() => {
    void loadRepos();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // 刷新后恢复上次选中的仓库 / 会话（localStorage 只在客户端可用，放在 effect 里避免水合不一致）。
  useEffect(() => {
    const storedRepo = window.localStorage.getItem(SELECTED_REPO_STORAGE_KEY);
    const storedConversation = window.localStorage.getItem(SELECTED_CONVERSATION_STORAGE_KEY);
    if (storedRepo) setSelectedRepoId((current) => current || storedRepo);
    if (storedConversation) setSelectedConversationId((current) => current || storedConversation);
  }, []);

  useEffect(() => {
    if (!selectedRepoId) return;
    window.localStorage.setItem(SELECTED_REPO_STORAGE_KEY, selectedRepoId);
  }, [selectedRepoId]);

  useEffect(() => {
    if (!selectedConversationId) return;
    window.localStorage.setItem(SELECTED_CONVERSATION_STORAGE_KEY, selectedConversationId);
  }, [selectedConversationId]);

  // 会话选择纠偏：conversationMap 为空时补拉，selectedConversationId 失效时回退。
  useEffect(() => {
    if (!selectedRepo?.id) return;
    if (isDraftConversation) return;
    const conversations = conversationMap[selectedRepo.id] ?? [];
    if (conversations.length === 0) {
      loadRepoConversations(selectedRepo.id)
        .then((items) => {
          setSelectedConversationId((current) =>
            items.some((item) => item.id === current) ? current : items[0]?.id || "",
          );
        })
        .catch((error: unknown) => {
          setActionError(`加载会话列表失败：${getFriendlyError(error)}`);
        });
      return;
    }
    if (!conversations.some((item) => item.id === selectedConversationId)) {
      setSelectedConversationId(conversations[0].id);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedRepo?.id, conversationMap, selectedConversationId, isDraftConversation]);

  // 加载当前会话历史。依赖稳定，切回工作台时不会重新触发，避免覆盖进行中的流式消息。
  useEffect(() => {
    if (isDraftConversation) return;
    if (skipHistoryLoadRef.current) {
      skipHistoryLoadRef.current = false;
      return;
    }
    if (selectedRepo?.id && selectedConversation?.id) {
      loadChatHistory(selectedRepo, selectedConversation).catch((error: unknown) => {
        setMessages([welcomeMessage(selectedRepo, selectedConversation)]);
        setActionError(`聊天记录加载失败：${getFriendlyError(error)}`);
      });
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedRepo?.id, selectedConversation?.id, isDraftConversation]);

  // 方法通过 ref 代理保持稳定引用：provider 自身每次渲染（messages 变化）都不会改变
  // 方法身份，从而让下面的 context value 能真正命中 useMemo，避免整页跟着消息流重渲染。
  const actionsRef = useRef<WorkspaceChatActions | null>(null);
  actionsRef.current = {
    loadRepos,
    loadRepoConversations,
    loadChatHistory,
    selectProject,
    selectConversation,
    addConversation,
    removeConversation,
    askAgent,
    createWorkflowPlan,
    executeWorkflowPlan,
    stopAgentResponse,
    interject,
    registerDeps,
  };
  const actions = useMemo<WorkspaceChatActions>(
    () => ({
      loadRepos: () => actionsRef.current!.loadRepos(),
      loadRepoConversations: (repoId) => actionsRef.current!.loadRepoConversations(repoId),
      loadChatHistory: (repo, conversation) =>
        actionsRef.current!.loadChatHistory(repo, conversation),
      selectProject: (repo) => actionsRef.current!.selectProject(repo),
      selectConversation: (repo, conversation) =>
        actionsRef.current!.selectConversation(repo, conversation),
      addConversation: (repo) => actionsRef.current!.addConversation(repo),
      removeConversation: (repo, conversation) =>
        actionsRef.current!.removeConversation(repo, conversation),
      askAgent: (text) => actionsRef.current!.askAgent(text),
      createWorkflowPlan: (text) => actionsRef.current!.createWorkflowPlan(text),
      executeWorkflowPlan: (messageId) => actionsRef.current!.executeWorkflowPlan(messageId),
      stopAgentResponse: () => actionsRef.current!.stopAgentResponse(),
      interject: (text) => actionsRef.current!.interject(text),
      registerDeps: (deps) => actionsRef.current!.registerDeps(deps),
    }),
    [],
  );

  const value = useMemo<WorkspaceChatContextValue>(
    () => ({
      repos,
      selectedRepoId,
      conversationMap,
      selectedConversationId,
      expandedRepoIds,
      loading,
      reposError,
      actionError,
      clearActionError,
      selectedRepo,
      selectedRepoConversations,
      selectedConversation,
      isDraftConversation,
      setRepos,
      setSelectedRepoId,
      setConversationMap,
      setSelectedConversationId,
      setExpandedRepoIds,
      setMessages,
      ...actions,
    }),
    [
      repos,
      selectedRepoId,
      conversationMap,
      selectedConversationId,
      expandedRepoIds,
      loading,
      reposError,
      actionError,
      clearActionError,
      selectedRepo,
      selectedRepoConversations,
      selectedConversation,
      isDraftConversation,
      setRepos,
      actions,
    ],
  );

  const messagesValue = useMemo<WorkspaceMessagesValue>(
    () => ({ messages, setMessages }),
    [messages],
  );

  return (
    <WorkspaceChatContext.Provider value={value}>
      <WorkspaceMessagesContext.Provider value={messagesValue}>
        {children}
      </WorkspaceMessagesContext.Provider>
    </WorkspaceChatContext.Provider>
  );
}
