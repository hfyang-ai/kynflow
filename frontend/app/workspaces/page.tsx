"use client";

import { useMemo, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";

import { Card, PageTitle, PrimaryButton } from "@/components/ui/card";
import { ErrorBanner } from "@/components/ui/error-banner";
import { getFriendlyError } from "@/app/home/utils";
import { apiPost } from "@/lib/api";
import { useApiQuery, useRepos } from "@/lib/queries";

type Workspace = {
  id: string;
  name: string;
  description?: string | null;
  repo_ids: string[];
};

type MultiRepoReport = {
  report_markdown: string;
  metrics: Record<string, number>;
  repo_summaries: Array<Record<string, unknown>>;
};

const EMPTY_WORKSPACES: Workspace[] = [];

function toDateInput(date: Date) {
  return date.toISOString().slice(0, 10);
}

export default function WorkspacesPage() {
  const queryClient = useQueryClient();
  const today = useMemo(() => new Date(), []);
  const start = useMemo(() => {
    const value = new Date(today);
    value.setDate(value.getDate() - 6);
    return value;
  }, [today]);

  const reposQuery = useRepos();
  const repos = reposQuery.data ?? [];
  const workspacesQuery = useApiQuery<Workspace[]>(["workspaces"], "/api/workspaces");
  const workspaces = workspacesQuery.data ?? EMPTY_WORKSPACES;

  const [name, setName] = useState("研发团队");
  // null 表示沿用默认选择（前两个仓库），避免在 effect 里同步派生状态。
  const [selectedRepoIds, setSelectedRepoIds] = useState<string[] | null>(null);
  const selectedRepos = selectedRepoIds ?? repos.slice(0, 2).map((repo) => repo.id);
  const [workspaceId, setWorkspaceId] = useState("");
  const effectiveWorkspaceId = workspaceId || workspaces[0]?.id || "";
  const [startDate, setStartDate] = useState(toDateInput(start));
  const [endDate, setEndDate] = useState(toDateInput(today));
  const [report, setReport] = useState<MultiRepoReport | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function createWorkspace() {
    if (!name.trim()) return;
    setLoading(true);
    setError(null);
    try {
      await apiPost<Workspace>("/api/workspaces", { name, repo_ids: selectedRepos });
      await queryClient.invalidateQueries({ queryKey: ["workspaces"] });
    } catch (reason) {
      setError(`创建 Workspace 失败：${getFriendlyError(reason)}`);
    } finally {
      setLoading(false);
    }
  }

  async function generateReport() {
    setLoading(true);
    setError(null);
    try {
      const data = await apiPost<MultiRepoReport>("/api/workspaces/multi-repo-report", {
        workspace_id: effectiveWorkspaceId || undefined,
        repo_ids: effectiveWorkspaceId ? [] : selectedRepos,
        start_date: startDate,
        end_date: endDate,
      });
      setReport(data);
    } catch (reason) {
      setError(`生成多仓库周报失败：${getFriendlyError(reason)}`);
    } finally {
      setLoading(false);
    }
  }

  const loadError = reposQuery.error ?? workspacesQuery.error;

  return (
    <>
      <PageTitle
        title="团队工作区"
        description="把多个仓库聚合成 workspace，生成跨仓库研发周报和风险概览。"
      />
      {loadError ? (
        <ErrorBanner message={`加载失败：${getFriendlyError(loadError)}`} className="mb-4" />
      ) : null}
      <ErrorBanner message={error} onDismiss={() => setError(null)} className="mb-4" />
      <div className="grid gap-4 lg:grid-cols-[380px_1fr]">
        <Card>
          <label className="text-sm font-medium text-ink">
            Workspace 名称
            <input
              className="mt-2 w-full rounded-md border border-line px-3 py-2 outline-none"
              value={name}
              onChange={(event) => setName(event.target.value)}
            />
          </label>
          <div className="mt-4 text-sm font-medium text-ink">仓库</div>
          <div className="mt-2 grid gap-2">
            {repos.map((repo) => (
              <label
                key={repo.id}
                className="flex items-center gap-2 rounded-md border border-line px-3 py-2 text-sm"
              >
                <input
                  type="checkbox"
                  checked={selectedRepos.includes(repo.id)}
                  onChange={(event) =>
                    setSelectedRepoIds(
                      event.target.checked
                        ? [...selectedRepos, repo.id]
                        : selectedRepos.filter((id) => id !== repo.id),
                    )
                  }
                />
                {repo.full_name}
              </label>
            ))}
          </div>
          <PrimaryButton
            className="mt-4"
            disabled={loading || selectedRepos.length === 0}
            onClick={createWorkspace}
          >
            创建 Workspace
          </PrimaryButton>

          <div className="mt-6 grid gap-3 border-t border-line pt-4">
            <label className="text-sm font-medium text-ink">
              报表范围
              <select
                className="mt-2 w-full rounded-md border border-line px-3 py-2"
                value={effectiveWorkspaceId}
                onChange={(event) => setWorkspaceId(event.target.value)}
              >
                <option value="">使用上方勾选仓库</option>
                {workspaces.map((item) => (
                  <option key={item.id} value={item.id}>
                    {item.name}
                  </option>
                ))}
              </select>
            </label>
            <input
              className="rounded-md border border-line px-3 py-2"
              type="date"
              value={startDate}
              onChange={(event) => setStartDate(event.target.value)}
            />
            <input
              className="rounded-md border border-line px-3 py-2"
              type="date"
              value={endDate}
              onChange={(event) => setEndDate(event.target.value)}
            />
            <PrimaryButton
              disabled={loading || (!effectiveWorkspaceId && selectedRepos.length === 0)}
              onClick={generateReport}
            >
              生成多仓库周报
            </PrimaryButton>
          </div>
        </Card>

        <div className="grid gap-4">
          <Card>
            <h2 className="font-semibold text-ink">Workspace 列表</h2>
            <div className="mt-3 grid gap-2">
              {workspaces.map((item) => (
                <div
                  key={item.id}
                  className="rounded-md border border-line bg-panel px-3 py-2 text-sm text-ink"
                >
                  {item.name} · {item.repo_ids.length} 个仓库
                </div>
              ))}
              {workspacesQuery.isLoading && (
                <div className="text-sm text-faint">加载中...</div>
              )}
              {!workspacesQuery.isLoading && workspaces.length === 0 && (
                <div className="text-sm text-faint">暂无 workspace。</div>
              )}
            </div>
          </Card>
          <Card>
            <h2 className="font-semibold text-ink">多仓库周报</h2>
            {report ? (
              <pre className="mt-4 max-h-[620px] overflow-auto rounded-md border border-stone-200 bg-stone-100 p-4 text-sm leading-7 text-ink">
                {report.report_markdown}
              </pre>
            ) : (
              <div className="mt-4 rounded-md border border-line bg-panel p-4 text-sm text-muted">
                创建 workspace 或勾选仓库后生成周报。
              </div>
            )}
          </Card>
        </div>
      </div>
    </>
  );
}
