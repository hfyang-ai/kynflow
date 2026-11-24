"""GitLab 平台适配器（REST API v4）。

把 GitLab 的原生字段规范化为与 GitHub 对齐的结构：

- Issue：``iid`` -> ``number``，``author.username`` -> ``user.login``，
  ``labels`` 字符串数组 -> ``[{"name": ...}]``；
- Merge Request：``source_branch``/``target_branch`` -> ``base``/``head``，
  ``state`` 的 opened/closed/merged/locked 归一到 open/closed；
- Pipeline -> WorkflowRun：GitLab 单段 ``status`` 映射到 GitHub 的
  status（queued/in_progress/completed）+ conclusion 二段式；
- CI 日志：GitLab 的 trace 是 job 级纯文本，取首个失败 job 的 trace。
"""

from urllib.parse import quote

import httpx

from app.services.providers.base import (
    BaseApiClient,
    PaginatedItems,
    ProviderClient,
    ProviderRateLimitError,
)


def _username(user: dict | None) -> str | None:
    return (user or {}).get("username")


def _count_diff(diff: str | None) -> tuple[int, int]:
    """从 unified diff 文本统计增删行数（GitLab 的 changes 不直接给出数字）。"""
    if not diff:
        return 0, 0
    additions = deletions = 0
    for line in diff.splitlines():
        if line.startswith(("+++", "---")):
            continue
        if line.startswith("+"):
            additions += 1
        elif line.startswith("-"):
            deletions += 1
    return additions, deletions


class GitLabProvider(BaseApiClient, ProviderClient):
    provider_name = "gitlab"

    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if self.token:
            headers["PRIVATE-TOKEN"] = self.token
        return headers

    def _next_page_url(
        self, response: httpx.Response, current_url: str, query: dict | None
    ) -> str | None:
        next_page = response.headers.get("X-Next-Page")
        if not next_page or not next_page.isdigit():
            return None
        params = {"page": next_page}
        if query and "per_page" in query:
            params["per_page"] = str(query["per_page"])
        return str(httpx.URL(current_url).copy_with(params=params))

    def _raise_for_status(self, response: httpx.Response) -> None:
        if response.status_code == 429:
            retry_after = response.headers.get("Retry-After")
            seconds = (
                int(retry_after) if retry_after and retry_after.isdigit() else None
            )
            raise ProviderRateLimitError(
                "GitLab 限流：请稍后再试", retry_after_seconds=seconds
            )
        response.raise_for_status()

    def _project_id(self, owner: str, repo: str) -> str:
        # owner 可能是嵌套 group（group/subgroup），整体作为 URL-encoded 路径。
        namespace = f"{owner}/{repo}".strip("/")
        return quote(namespace, safe="")

    # ---- 规范化 ----
    def _normalize_issue(self, item: dict) -> dict:
        state = item.get("state")
        return {
            "id": item.get("id"),
            "number": item.get("iid"),
            "title": item.get("title") or "",
            "body": item.get("description"),
            "state": "closed" if state == "closed" else "open",
            "labels": [{"name": name} for name in item.get("labels") or []],
            "user": {"login": _username(item.get("author"))},
            "assignees": [
                {"login": _username(a)}
                for a in item.get("assignees") or []
                if _username(a)
            ],
            "created_at": item.get("created_at"),
            "updated_at": item.get("updated_at"),
            "closed_at": item.get("closed_at"),
        }

    def _normalize_mr(self, item: dict) -> dict:
        state = item.get("state")
        return {
            "id": item.get("id"),
            "number": item.get("iid"),
            "title": item.get("title") or "",
            "body": item.get("description"),
            "state": "closed" if state in {"closed", "merged", "locked"} else "open",
            "user": {"login": _username(item.get("author"))},
            "base": {"ref": item.get("target_branch")},
            "head": {"ref": item.get("source_branch")},
            "merged_at": item.get("merged_at"),
            "created_at": item.get("created_at"),
            "updated_at": item.get("updated_at"),
        }

    def _normalize_change(self, change: dict) -> dict:
        filename = change.get("new_path") or change.get("old_path") or ""
        if change.get("renamed_file"):
            status = "renamed"
        elif change.get("new_file"):
            status = "added"
        elif change.get("deleted_file"):
            status = "removed"
        else:
            status = "modified"
        additions, deletions = _count_diff(change.get("diff"))
        return {
            "filename": filename,
            "status": status,
            "additions": additions,
            "deletions": deletions,
            "patch": change.get("diff"),
        }

    def _normalize_note(self, note: dict) -> dict:
        position = note.get("position") or {}
        return {
            "id": note.get("id"),
            "body": note.get("body"),
            "path": position.get("new_path"),
            "line": position.get("new_line"),
            "user": {"login": _username(note.get("author"))},
            "created_at": note.get("created_at"),
            "updated_at": note.get("updated_at"),
        }

    def _normalize_pipeline(self, item: dict) -> dict:
        status = item.get("status")
        if status in {
            "created",
            "waiting_for_resource",
            "preparing",
            "pending",
            "manual",
            "scheduled",
        }:
            normalized_status = "queued"
        elif status == "running":
            normalized_status = "in_progress"
        else:
            normalized_status = "completed"
        conclusion = {
            "success": "success",
            "failed": "failure",
            "canceled": "cancelled",
            "skipped": "skipped",
        }.get(status)
        return {
            "id": item.get("id"),
            "name": item.get("ref") or "pipeline",
            "status": normalized_status,
            "conclusion": conclusion,
            "html_url": item.get("web_url"),
            "created_at": item.get("created_at"),
            "updated_at": item.get("updated_at"),
        }

    def _normalize_job(self, job: dict) -> dict:
        status = job.get("status")
        conclusion = {
            "success": "success",
            "failed": "failure",
            "canceled": "cancelled",
            "skipped": "skipped",
        }.get(status)
        return {
            "id": job.get("id"),
            "name": job.get("name"),
            "status": status,
            "conclusion": conclusion,
            "html_url": job.get("web_url"),
            "started_at": job.get("started_at"),
            "completed_at": job.get("finished_at"),
            "steps": [],
        }

    # ---- 业务方法 ----
    async def get_repo(self, owner: str, repo: str) -> dict:
        project = self._project_id(owner, repo)
        payload = await self.get(f"/projects/{project}")
        return {
            "id": payload.get("id"),
            "description": payload.get("description"),
            "default_branch": payload.get("default_branch") or "main",
            "clone_url": payload.get("http_url_to_repo") or payload.get("web_url"),
        }

    async def list_issues(self, owner: str, repo: str, *, limit: int | None = None):
        project = self._project_id(owner, repo)
        raw = await self.get_paginated(
            f"/projects/{project}/issues", {"scope": "all", "state": "all"}, limit=limit
        )
        return PaginatedItems(
            [self._normalize_issue(i) for i in raw],
            complete=raw.complete,
            pages=raw.pages,
        )

    async def list_merge_requests(
        self, owner: str, repo: str, *, limit: int | None = None
    ):
        project = self._project_id(owner, repo)
        raw = await self.get_paginated(
            f"/projects/{project}/merge_requests",
            {"state": "all", "scope": "all"},
            limit=limit,
        )
        return PaginatedItems(
            [self._normalize_mr(i) for i in raw],
            complete=raw.complete,
            pages=raw.pages,
        )

    async def list_merge_request_files(self, owner: str, repo: str, number: int):
        project = self._project_id(owner, repo)
        payload = await self.get(f"/projects/{project}/merge_requests/{number}/changes")
        changes = payload.get("changes", []) if isinstance(payload, dict) else []
        return PaginatedItems(
            [self._normalize_change(c) for c in changes], complete=True, pages=1
        )

    async def list_merge_request_comments(self, owner: str, repo: str, number: int):
        project = self._project_id(owner, repo)
        raw = await self.get_paginated(
            f"/projects/{project}/merge_requests/{number}/notes",
            {"sort": "asc"},
            limit=None,
        )
        notes = [n for n in raw if n.get("position")]
        return PaginatedItems(
            [self._normalize_note(n) for n in notes],
            complete=raw.complete,
            pages=raw.pages,
        )

    async def list_workflow_runs(
        self, owner: str, repo: str, *, limit: int | None = None
    ):
        project = self._project_id(owner, repo)
        raw = await self.get_paginated(f"/projects/{project}/pipelines", {}, limit=limit)
        return PaginatedItems(
            [self._normalize_pipeline(i) for i in raw],
            complete=raw.complete,
            pages=raw.pages,
        )

    async def list_workflow_run_jobs(self, owner: str, repo: str, run_id: int):
        project = self._project_id(owner, repo)
        raw = await self.get_paginated(
            f"/projects/{project}/pipelines/{run_id}/jobs", {}, limit=None
        )
        return PaginatedItems(
            [self._normalize_job(i) for i in raw],
            complete=raw.complete,
            pages=raw.pages,
        )

    async def get_workflow_run_logs(
        self, owner: str, repo: str, run_id: int, max_chars: int = 80000
    ) -> str:
        project = self._project_id(owner, repo)
        jobs = await self.get(f"/projects/{project}/pipelines/{run_id}/jobs")
        if not isinstance(jobs, list):
            return ""
        failed = [j for j in jobs if j.get("status") == "failed"]
        if not failed:
            return ""
        job_id = failed[0].get("id")
        try:
            trace = await self.get_bytes(f"/projects/{project}/jobs/{job_id}/trace")
            return trace.decode("utf-8", errors="replace")[:max_chars]
        except httpx.HTTPError:
            return ""
