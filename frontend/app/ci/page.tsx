"use client";

import { useState } from "react";

import { Card, GhostButton, PageTitle, PrimaryButton } from "@/components/ui/card";
import { ErrorBanner } from "@/components/ui/error-banner";
import { getFriendlyError } from "@/app/home/utils";
import { apiPost } from "@/lib/api";
import { useApiQuery, useRepos } from "@/lib/queries";

type WorkflowRun = {
  id: string;
  name: string;
  status: string;
  conclusion?: string | null;
  logs_text?: string | null;
  jobs?: Array<{
    name?: string;
    conclusion?: string;
    steps?: Array<{ name?: string; conclusion?: string }>;
  }>;
};

const EMPTY_RUNS: WorkflowRun[] = [];

export default function CIPage() {
  const reposQuery = useRepos();
  const firstRepo = reposQuery.data?.[0];
  const runsQuery = useApiQuery<WorkflowRun[]>(
    ["repos", firstRepo?.id, "workflow-runs"],
    firstRepo ? `/api/repos/${firstRepo.id}/workflow-runs` : null,
  );
  const runs = runsQuery.data ?? EMPTY_RUNS;
  const [selectedId, setSelectedId] = useState<string | null>(null);
  // 列表接口只返回摘要，选中后再拉取含 jobs / logs_text 的详情。
  const selected =
    runs.find((item) => item.id === selectedId) ??
    runs.find((item) => item.conclusion === "failure") ??
    runs[0] ??
    null;
  const detailQuery = useApiQuery<WorkflowRun>(
    ["workflow-runs", selected?.id],
    selected?.id ? `/api/workflow-runs/${selected.id}` : null,
  );
  const runDetail = detailQuery.data ?? selected;
  const [analysis, setAnalysis] = useState("");
  const [analyzing, setAnalyzing] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);

  const loadError =
    reposQuery.error ?? runsQuery.error ?? (selectedId ? detailQuery.error : null);

  async function analyze() {
    if (!selected || analyzing) return;
    setAnalysis("");
    setActionError(null);
    setAnalyzing(true);
    try {
      const data = await apiPost(`/api/workflow-runs/${selected.id}/analyze`, {});
      setAnalysis(JSON.stringify(data, null, 2));
    } catch (reason) {
      setActionError(`CI 分析失败：${getFriendlyError(reason)}`);
    } finally {
      setAnalyzing(false);
    }
  }

  return (
    <>
      <PageTitle
        title="CI Debug 分析"
        description="聚合 GitHub Actions 运行状态和失败日志，生成失败归因、排查步骤和相关风险提示。"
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
            <h2 className="font-semibold text-ink">Workflow Runs</h2>
            <span className="rounded-full bg-panel px-2.5 py-1 text-xs text-faint">
              {runs.length} 次
            </span>
          </div>
          <div className="mt-4 space-y-2">
            {runsQuery.isLoading ? (
              <div className="py-6 text-center text-sm text-faint">加载中...</div>
            ) : null}
            {runs.map((run) => (
              <GhostButton
                key={run.id}
                onClick={() => setSelectedId(run.id)}
                className={
                  selected?.id === run.id ? "border-sage-700 bg-sage-100 text-accent" : ""
                }
              >
                <div className="flex items-center justify-between gap-3">
                  <span>{run.name}</span>
                  <span
                    className={run.conclusion === "failure" ? "text-amber-600" : "text-emerald-600"}
                  >
                    {run.conclusion ?? run.status}
                  </span>
                </div>
              </GhostButton>
            ))}
          </div>
        </Card>

        <Card>
          <h2 className="font-semibold text-ink">排查建议</h2>
          {detailQuery.isLoading ? (
            <div className="mt-3 text-xs text-faint">正在加载失败日志...</div>
          ) : null}
          {(runDetail?.jobs?.length ?? 0) > 0 && (
            <div className="mt-3 rounded-md border border-line bg-panel p-3 text-xs leading-5 text-ink">
              <div className="font-medium text-ink">失败 Job</div>
              {(runDetail?.jobs ?? [])
                .filter((job) => job.conclusion === "failure")
                .map((job) => (
                  <div key={job.name} className="mt-2">
                    <span className="font-medium">{job.name}</span>
                    {job.steps
                      ?.filter((step) => step.conclusion === "failure")
                      .map((step) => (
                        <span
                          key={step.name}
                          className="ml-2 rounded-full bg-amber-50 px-2 py-0.5 text-amber-600"
                        >
                          {step.name}
                        </span>
                      ))}
                  </div>
                ))}
            </div>
          )}
          {runDetail?.logs_text && (
            <pre className="mt-3 max-h-44 overflow-auto rounded-md border border-line bg-panel p-3 text-xs text-ink">
              {runDetail.logs_text}
            </pre>
          )}
          <PrimaryButton onClick={analyze} disabled={!selected || analyzing} className="mt-4">
            {analyzing ? "分析中..." : "分析失败原因"}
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
