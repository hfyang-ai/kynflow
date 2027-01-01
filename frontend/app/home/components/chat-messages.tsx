"use client";

import { memo, useCallback, useEffect, useRef } from "react";

import { FeedbackControls, type ChatFeedbackRecord } from "@/components/feedback-controls";
import { useWorkspaceMessages } from "@/components/workspace-chat-provider";
import type { Repository } from "@/lib/types";

import type { ChatMessage, ProjectConversation, ProjectIndexState } from "../types";
import {
  ChatTraceInline,
  ContextDiagnostics,
  MarkdownMessage,
  WorkflowPlanCard,
} from "./chat";
import { MemoryIndexPromptCard } from "./memory";

type ChatMessageRowProps = {
  item: ChatMessage;
  loading: boolean;
  repoId?: string;
  conversationId?: string;
  onExecutePlan: (messageId: string) => void;
  onToggleTrace: (messageId: string) => void;
  onToggleContext: (messageId: string) => void;
  onFeedbackSaved: (messageId: string, feedback: ChatFeedbackRecord) => void;
};

/**
 * 单条消息行用 memo 隔离：流式 flush 时只有正在写入的那一条消息对象变了，
 * 其余历史消息（及其 markdown 解析）不会跟着重渲染。
 */
const ChatMessageRow = memo(function ChatMessageRow({
  item,
  loading,
  repoId,
  conversationId,
  onExecutePlan,
  onToggleTrace,
  onToggleContext,
  onFeedbackSaved,
}: ChatMessageRowProps) {
  const isWelcome = item.id.startsWith("welcome-");
  const traceItems = item.traceItems ?? [];
  const failedTools = (item.toolCalls ?? []).filter((call) => call.status === "error");
  const failedToolTitle = failedTools
    .map((call) => `${call.tool_name}: ${call.error ?? "failed"}`)
    .join("\n");

  return (
    <div className={`flex ${item.role === "user" ? "justify-end" : "justify-start"}`}>
      <div
        className={`${isWelcome ? "w-full max-w-none rounded-md" : "max-w-[80%] rounded-xl"} px-4 py-3 text-sm leading-7 ${
          item.role === "user"
            ? "bg-accent text-accent-ink"
            : "border border-line bg-panel text-ink"
        }`}
      >
        {item.role === "assistant" ? (
          <>
            {item.workflowPlan && (
              <WorkflowPlanCard
                plan={item.workflowPlan}
                status={item.planStatus ?? "ready"}
                disabled={
                  loading || Boolean(item.responsePending) || item.planStatus === "done"
                }
                onExecute={() => onExecutePlan(item.id)}
              />
            )}
            {item.content.trim() ? (
              <div className={item.workflowPlan ? "mt-3" : ""}>
                <MarkdownMessage content={item.content} />
              </div>
            ) : traceItems.length === 0 ? (
              <div className="text-faint">Agent 正在分析...</div>
            ) : null}
          </>
        ) : (
          <div className="whitespace-pre-wrap">{item.content}</div>
        )}
        {item.route && (
          <div className="mt-3 flex flex-wrap gap-2 border-t border-line pt-2 text-xs text-faint">
            <span>route: {item.route}</span>
            <span>tools: {item.toolCalls?.length ?? 0}</span>
            {failedTools.length > 0 && (
              <span className="text-rose-600" title={failedToolTitle}>
                failed: {failedTools.length}
              </span>
            )}
          </div>
        )}
        {item.role === "assistant" &&
          item.compressionStats &&
          Object.keys(item.compressionStats).length > 0 && (
            <ContextDiagnostics
              compressionStats={item.compressionStats}
              progressiveCompaction={item.progressiveCompaction ?? {}}
              modelUsage={item.modelUsage ?? []}
              contextDiagnostics={item.contextDiagnostics ?? {}}
              collapsed={item.contextCollapsed !== false}
              onToggle={() => onToggleContext(item.id)}
            />
          )}
        {item.role === "assistant" && traceItems.length > 0 && (
          <div className="mt-3">
            <ChatTraceInline
              traceItems={traceItems}
              collapsed={item.responsePending ? false : Boolean(item.traceCollapsed)}
              responsePending={Boolean(item.responsePending)}
              onToggle={() => onToggleTrace(item.id)}
            />
          </div>
        )}
        {item.role === "assistant" &&
          item.responsePending &&
          (traceItems.length > 0 || item.content.trim()) && (
            <div className="mt-3 flex items-center gap-2 rounded-md border border-sage-700 bg-sage-100 px-3 py-2 text-xs text-muted">
              <span className="h-2 w-2 shrink-0 animate-pulse rounded-full bg-accent" />
              <span>Agent 正在回复，工具结果已收集，正在整理最终回答...</span>
            </div>
          )}
        {item.role === "assistant" &&
          item.messageId &&
          !item.responsePending &&
          repoId &&
          conversationId && (
            <FeedbackControls
              repoId={repoId}
              conversationId={conversationId}
              messageId={item.messageId}
              initialFeedback={item.feedback}
              onSaved={(feedback) => onFeedbackSaved(item.id, feedback)}
            />
          )}
      </div>
    </div>
  );
});

export type ChatMessagesProps = {
  loading: boolean;
  selectedRepo?: Repository;
  selectedConversation?: ProjectConversation;
  selectedProjectIndexState?: ProjectIndexState;
  indexSnoozed: boolean;
  indexScanningRepoId: string | null;
  indexActionError: string | null;
  onStartScan: () => void;
  onSnooze: () => void;
  onExecuteWorkflowPlan: (messageId: string) => void;
};

export function ChatMessages({
  loading,
  selectedRepo,
  selectedConversation,
  selectedProjectIndexState,
  indexSnoozed,
  indexScanningRepoId,
  indexActionError,
  onStartScan,
  onSnooze,
  onExecuteWorkflowPlan,
}: ChatMessagesProps) {
  // 只订阅消息流 context：流式 token 更新时，重渲染范围止于本组件。
  const { messages, setMessages } = useWorkspaceMessages();
  const chatScrollRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const node = chatScrollRef.current;
    if (!node) return;
    node.scrollTo({ top: node.scrollHeight, behavior: loading ? "smooth" : "auto" });
  }, [messages, loading]);

  const handleToggleTrace = useCallback(
    (messageId: string) => {
      setMessages((items) =>
        items.map((item) =>
          item.id === messageId ? { ...item, traceCollapsed: !item.traceCollapsed } : item,
        ),
      );
    },
    [setMessages],
  );

  const handleToggleContext = useCallback(
    (messageId: string) => {
      setMessages((items) =>
        items.map((item) =>
          item.id === messageId ? { ...item, contextCollapsed: !item.contextCollapsed } : item,
        ),
      );
    },
    [setMessages],
  );

  const handleFeedbackSaved = useCallback(
    (messageId: string, feedback: ChatFeedbackRecord) => {
      setMessages((current) =>
        current.map((message) =>
          message.id === messageId ? { ...message, feedback } : message,
        ),
      );
    },
    [setMessages],
  );

  const isEmptyConversation =
    messages.length === 0 || (messages.length === 1 && messages[0]?.id.startsWith("welcome-"));

  return (
    <div ref={chatScrollRef} className="min-h-0 flex-1 overflow-y-auto px-6 py-5">
      <div className="flex w-full flex-col gap-4">
        {messages.map((item) => (
          <ChatMessageRow
            key={item.id}
            item={item}
            loading={loading}
            repoId={selectedRepo?.id}
            conversationId={selectedConversation?.id}
            onExecutePlan={onExecuteWorkflowPlan}
            onToggleTrace={handleToggleTrace}
            onToggleContext={handleToggleContext}
            onFeedbackSaved={handleFeedbackSaved}
          />
        ))}
        {selectedRepo &&
          isEmptyConversation &&
          selectedProjectIndexState &&
          !indexSnoozed &&
          selectedProjectIndexState.status !== "ready" && (
            <MemoryIndexPromptCard
              repo={selectedRepo}
              state={selectedProjectIndexState}
              scanning={
                indexScanningRepoId === selectedRepo.id ||
                selectedProjectIndexState.status === "building"
              }
              error={indexActionError}
              onStartScan={onStartScan}
              onSnooze={onSnooze}
            />
          )}
      </div>
    </div>
  );
}
