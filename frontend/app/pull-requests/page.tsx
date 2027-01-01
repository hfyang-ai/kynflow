"use client";

import { useState } from "react";

import { Card, GhostButton, PageTitle, PrimaryButton } from "@/components/ui/card";
import { ErrorBanner } from "@/components/ui/error-banner";
import { getFriendlyError } from "@/app/home/utils";
import { apiPost } from "@/lib/api";
import { useApiQuery, useRepos } from "@/lib/queries";

type PullRequest = {
  id: string;
  number: number;
  title: string;
  state: string;
  files: { filename: string; additions: number; deletions: number }[];
};

const EMPTY_PRS: PullRequest[] = [];

export default function PullRequestsPage() {
  const reposQuery = useRepos();
  const firstRepo = reposQuery.data?.[0];
  const prsQuery = useApiQuery<PullRequest[]>(
    ["repos", firstRepo?.id, "pull-requests"],
    firstRepo ? `/api/repos/${firstRepo.id}/pull-requests` : null,
  );
  const prs = prsQuery.data ?? EMPTY_PRS;
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const selected = prs.find((item) => item.id === selectedId) ?? prs[0] ?? null;
  const [analysis, setAnalysis] = useState("");
  const [analyzing, setAnalyzing] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);

  const loadError = reposQuery.error ?? prsQuery.error;

  async function analyze() {
    if (!selected || analyzing) return;
    setAnalysis("");
    setActionError(null);
    setAnalyzing(true);
    try {
      const data = await apiPost(`/api/pull-requests/${selected.id}/analyze`, {});
      setAnalysis(JSON.stringify(data, null, 2));
    } catch (reason) {
      setActionError(`PR 分析失败：${getFriendlyError(reason)}`);
    } finally {
      setAnalyzing(false);
    }
  }

  return (
    <>
      <PageTitle
        title="PR Review 助手"
        description="读取 changed files 和 diff，生成 PR 摘要、风险点、Review Checklist 与测试建议。"
      />
      {loadError ? (
        <ErrorBanner
          message={`加载 Pull Requests 失败：${getFriendlyError(loadError)}`}
          className="mb-4"
        />
      ) : null}
      <ErrorBanner
        message={actionError}
        onDismiss={() => setActionError(null)}
        className="mb-4"
      />
      <div className="grid gap-4 lg:grid-cols-[380px_1fr]">
        <Card>
          <div className="flex items-center justify-between">
            <h2 className="font-semibold text-ink">Pull Requests</h2>
            <span className="rounded-full bg-panel px-2.5 py-1 text-xs text-faint">
              {prs.length} 个
            </span>
          </div>
          <div className="mt-4 space-y-2">
            {prsQuery.isLoading ? (
              <div className="py-6 text-center text-sm text-faint">加载中...</div>
            ) : null}
            {prs.map((pr) => (
              <GhostButton
                key={pr.id}
                onClick={() => setSelectedId(pr.id)}
                className={
                  selected?.id === pr.id ? "border-sage-700 bg-sage-100 text-accent" : ""
                }
              >
                #{pr.number} {pr.title}
              </GhostButton>
            ))}
          </div>
        </Card>

        <Card>
          <h2 className="font-semibold text-ink">Review 报告</h2>
          {selected && (
            <div className="mt-3 rounded-md bg-panel p-3">
              <div className="text-sm font-medium text-ink">
                #{selected.number} {selected.title}
              </div>
              <div className="mt-3 grid gap-2">
                {selected.files.map((file) => (
                  <div
                    key={file.filename}
                    className="flex items-center justify-between rounded-md bg-panel px-3 py-2 text-sm text-muted"
                  >
                    <span className="truncate">{file.filename}</span>
                    <span className="ml-3 whitespace-nowrap text-xs text-faint">
                      +{file.additions} / -{file.deletions}
                    </span>
                  </div>
                ))}
              </div>
            </div>
          )}
          <PrimaryButton onClick={analyze} disabled={!selected || analyzing} className="mt-4">
            {analyzing ? "分析中..." : "生成 PR 分析"}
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
