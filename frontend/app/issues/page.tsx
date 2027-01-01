"use client";

import { useState } from "react";

import { Card, GhostButton, PageTitle, PrimaryButton } from "@/components/ui/card";
import { ErrorBanner } from "@/components/ui/error-banner";
import { getFriendlyError } from "@/app/home/utils";
import { apiPost } from "@/lib/api";
import { useApiQuery, useRepos } from "@/lib/queries";

type Issue = {
  id: string;
  number: number;
  title: string;
  state: string;
  labels: string[];
  body?: string;
};

const EMPTY_ISSUES: Issue[] = [];

export default function IssuesPage() {
  const reposQuery = useRepos();
  const firstRepo = reposQuery.data?.[0];
  const issuesQuery = useApiQuery<Issue[]>(
    ["repos", firstRepo?.id, "issues"],
    firstRepo ? `/api/repos/${firstRepo.id}/issues` : null,
  );
  const issues = issuesQuery.data ?? EMPTY_ISSUES;
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const selected = issues.find((item) => item.id === selectedId) ?? issues[0] ?? null;
  const [analysis, setAnalysis] = useState("");
  const [analyzing, setAnalyzing] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);

  const loadError = reposQuery.error ?? issuesQuery.error;

  async function analyze() {
    if (!selected || analyzing) return;
    setAnalysis("");
    setActionError(null);
    setAnalyzing(true);
    try {
      const data = await apiPost(`/api/issues/${selected.id}/analyze`, {});
      setAnalysis(JSON.stringify(data, null, 2));
    } catch (error) {
      setActionError(`分析失败：${getFriendlyError(error)}`);
    } finally {
      setAnalyzing(false);
    }
  }

  return (
    <>
      <PageTitle
        title="Issue 智能分析"
        description="自动生成 Issue 分类、优先级、复杂度、负责人建议、相似问题和下一步行动项。"
      />
      {loadError ? (
        <ErrorBanner message={`加载失败：${getFriendlyError(loadError)}`} className="mb-4" />
      ) : null}
      <ErrorBanner
        message={actionError}
        onDismiss={() => setActionError(null)}
        className="mb-4"
      />
      <div className="grid gap-4 lg:grid-cols-[380px_1fr]">
        <Card>
          <div className="flex items-center justify-between">
            <h2 className="font-semibold text-ink">Issue 列表</h2>
            <span className="rounded-full bg-panel px-2.5 py-1 text-xs text-faint">
              {issues.length} 条
            </span>
          </div>
          <div className="mt-4 space-y-2">
            {issuesQuery.isLoading ? (
              <div className="py-6 text-center text-sm text-faint">加载中...</div>
            ) : null}
            {issues.map((issue) => (
              <GhostButton
                key={issue.id}
                onClick={() => setSelectedId(issue.id)}
                className={
                  selected?.id === issue.id ? "border-sage-700 bg-sage-100 text-accent" : ""
                }
              >
                <div className="flex items-center justify-between gap-3">
                  <span>
                    #{issue.number} {issue.title}
                  </span>
                  <span className="rounded-full bg-stone-100 px-2 py-0.5 text-xs">
                    {issue.state}
                  </span>
                </div>
              </GhostButton>
            ))}
          </div>
        </Card>

        <Card>
          <h2 className="font-semibold text-ink">分析结果</h2>
          {selected && (
            <div className="mt-3 rounded-md bg-panel p-3 text-sm leading-6 text-muted">
              <div className="font-medium text-ink">
                #{selected.number} {selected.title}
              </div>
              <div className="mt-1">{selected.body || "暂无正文"}</div>
            </div>
          )}
          <PrimaryButton onClick={analyze} disabled={!selected || analyzing} className="mt-4">
            {analyzing ? "分析中..." : "分析当前 Issue"}
          </PrimaryButton>
          {analysis && (
            <pre className="mt-4 max-h-[520px] overflow-auto rounded-md border border-stone-200 bg-stone-100 p-4 text-xs text-ink">
              {analysis}
            </pre>
          )}
        </Card>
      </div>
    </>
  );
}
