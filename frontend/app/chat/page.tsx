"use client";

import { useState } from "react";

import { Card, PageTitle, PrimaryButton } from "@/components/ui/card";
import { ErrorBanner } from "@/components/ui/error-banner";
import { getFriendlyError } from "@/app/home/utils";
import { apiPostStream } from "@/lib/api";
import { useRepos } from "@/lib/queries";

const samples = [
  "Why did the latest CI fail?",
  "Summarize the risk in the latest PR",
  "Who should own the latest Issue?",
  "Generate this week's engineering report",
  "Read backend/app/services/agents/chat_agent.py and explain tool calling",
];

export default function ChatPage() {
  const reposQuery = useRepos();
  const repos = reposQuery.data ?? [];
  const [repoId, setRepoId] = useState("");
  const effectiveRepoId = repoId || repos[0]?.id || "";
  const [message, setMessage] = useState("Why did the latest CI fail?");
  const [result, setResult] = useState("");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function send() {
    if (loading || !effectiveRepoId) return;
    setLoading(true);
    setResult("");
    setError(null);
    try {
      await apiPostStream(
        "/api/chat/stream",
        { repo_id: effectiveRepoId, message, context: { time_range: "7d", messages: [] } },
        (event, rawData) => {
          if (event === "delta") {
            const data = rawData as { content?: string };
            if (data.content) setResult((current) => current + data.content);
          }
          if (event === "final") {
            setResult(JSON.stringify(rawData, null, 2));
          }
        },
      );
    } catch (reason) {
      setError(`请求失败：${getFriendlyError(reason)}`);
    } finally {
      setLoading(false);
    }
  }

  return (
    <>
      <PageTitle
        title="Agent Chat"
        description="Use native tool calling to inspect code, search memory, run specialized analysis, and draft safe actions."
      />
      {reposQuery.error ? (
        <ErrorBanner
          message={`仓库列表加载失败：${getFriendlyError(reposQuery.error)}`}
          className="mb-4"
        />
      ) : null}
      <ErrorBanner message={error} onDismiss={() => setError(null)} className="mb-4" />
      <Card>
        <select
          className="mb-3 w-full rounded-md border border-line bg-panel px-3 py-2 text-sm"
          value={effectiveRepoId}
          onChange={(event) => setRepoId(event.target.value)}
          aria-label="选择仓库"
        >
          {repos.map((repo) => (
            <option key={repo.id} value={repo.id}>
              {repo.full_name}
            </option>
          ))}
        </select>
        <textarea
          className="h-32 w-full rounded-md border border-line bg-panel px-3 py-3 text-sm leading-6 outline-none transition focus:border-sage-600 focus:ring-2 focus:ring-sage-100"
          value={message}
          onChange={(event) => setMessage(event.target.value)}
        />

        <div className="mt-3 flex flex-wrap gap-2 text-xs text-faint">
          {samples.map((sample) => (
            <button
              key={sample}
              onClick={() => setMessage(sample)}
              className="rounded-full border border-line bg-panel px-3 py-1.5 transition hover:border-sage-700 hover:bg-sage-100"
            >
              {sample}
            </button>
          ))}
        </div>

        <PrimaryButton
          onClick={send}
          disabled={loading || !effectiveRepoId || !message.trim()}
          className="mt-4"
        >
          {loading ? "Analyzing..." : "Ask Agent"}
        </PrimaryButton>

        {result && (
          <pre className="mt-4 max-h-[560px] overflow-auto rounded-md border border-stone-200 bg-stone-100 p-4 text-xs text-ink">
            {result}
          </pre>
        )}
      </Card>
    </>
  );
}
