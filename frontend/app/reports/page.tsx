"use client";

import { useMemo, useState } from "react";

import { Card, PageTitle, PrimaryButton } from "@/components/ui/card";
import { ErrorBanner } from "@/components/ui/error-banner";
import { getFriendlyError } from "@/app/home/utils";
import { apiPost } from "@/lib/api";
import { useRepos } from "@/lib/queries";

type WeeklyReportResponse = {
  report_markdown: string;
};

function toDateInput(date: Date) {
  return date.toISOString().slice(0, 10);
}

export default function ReportsPage() {
  const today = useMemo(() => new Date(), []);
  const weekStart = useMemo(() => {
    const date = new Date(today);
    date.setDate(date.getDate() - 6);
    return date;
  }, [today]);

  const reposQuery = useRepos();
  const repos = reposQuery.data ?? [];
  const [repoId, setRepoId] = useState("");
  const effectiveRepoId = repoId || repos[0]?.id || "";
  const [startDate, setStartDate] = useState(toDateInput(weekStart));
  const [endDate, setEndDate] = useState(toDateInput(today));
  const [report, setReport] = useState("");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function generateReport() {
    if (!effectiveRepoId) return;
    setLoading(true);
    setError(null);
    try {
      const data = await apiPost<WeeklyReportResponse>("/api/reports/weekly", {
        repo_id: effectiveRepoId,
        start_date: startDate,
        end_date: endDate,
      });
      setReport(data.report_markdown);
    } catch (reason) {
      setError(`周报生成失败：${getFriendlyError(reason)}`);
    } finally {
      setLoading(false);
    }
  }

  return (
    <>
      <PageTitle
        title="研发周报生成"
        description="按时间范围统计 Issues、PRs、Merged PRs、Open PRs 和失败 CI，生成适合发给团队负责人的 Markdown 周报。"
      />
      {reposQuery.error ? (
        <ErrorBanner
          message={`仓库列表加载失败：${getFriendlyError(reposQuery.error)}`}
          className="mb-4"
        />
      ) : null}
      <ErrorBanner message={error} onDismiss={() => setError(null)} className="mb-4" />

      <div className="grid gap-4 lg:grid-cols-[360px_1fr]">
        <Card>
          <div className="grid gap-4">
            <label className="text-sm font-medium text-ink">
              仓库
              <select
                className="mt-2 w-full rounded-md border border-line bg-panel px-3 py-2 outline-none transition focus:border-sage-600 focus:ring-2 focus:ring-sage-100"
                value={effectiveRepoId}
                onChange={(event) => setRepoId(event.target.value)}
              >
                {repos.map((repo) => (
                  <option key={repo.id} value={repo.id}>
                    {repo.full_name}
                  </option>
                ))}
              </select>
            </label>

            <label className="text-sm font-medium text-ink">
              开始日期
              <input
                type="date"
                className="mt-2 w-full rounded-md border border-line bg-panel px-3 py-2 outline-none transition focus:border-sage-600 focus:ring-2 focus:ring-sage-100"
                value={startDate}
                onChange={(event) => setStartDate(event.target.value)}
              />
            </label>

            <label className="text-sm font-medium text-ink">
              结束日期
              <input
                type="date"
                className="mt-2 w-full rounded-md border border-line bg-panel px-3 py-2 outline-none transition focus:border-sage-600 focus:ring-2 focus:ring-sage-100"
                value={endDate}
                onChange={(event) => setEndDate(event.target.value)}
              />
            </label>

            <PrimaryButton onClick={generateReport} disabled={!effectiveRepoId || loading}>
              {loading ? "生成中..." : "生成周报"}
            </PrimaryButton>
          </div>
        </Card>

        <Card>
          <h2 className="font-semibold text-ink">Markdown 周报</h2>
          {report ? (
            <pre className="mt-4 max-h-[640px] overflow-auto rounded-md border border-stone-200 bg-stone-100 p-4 text-sm leading-7 text-ink">
              {report}
            </pre>
          ) : (
            <div className="mt-4 rounded-md border border-line bg-panel p-4 text-sm text-muted">
              选择仓库和时间范围后生成周报。
            </div>
          )}
        </Card>
      </div>
    </>
  );
}
