"""Gitee（码云）平台适配器（REST API v5）。

Gitee 的 REST 与 GitHub 高度相似，字段基本对齐；主要差异：

- 认证：``access_token`` 走 query 参数（而非 header）；
- 分页：返回 ``X-Total-Pages`` / ``Link`` header，这里按页数自翻页；
- CI（Gitee Go）：与 GitHub Actions / GitLab CI 差异较大，暂不支持，
  通过 ``unsupported_sources`` 标记为 unsupported。
"""

import httpx

from app.services.providers.base import (
    BaseApiClient,
    PaginatedItems,
    ProviderClient,
    ProviderRateLimitError,
)


def _login(user: dict | None) -> str | None:
    return (user or {}).get("login")


class GiteeProvider(BaseApiClient, ProviderClient):
    provider_name = "gitee"
    unsupported_sources = frozenset({"workflow_runs"})

    def _headers(self) -> dict[str, str]:
        return {"Accept": "application/json"}

    def _auth_params(self) -> dict[str, str]:
        return {"access_token": self.token} if self.token else {}

    def _next_page_url(
        self, response: httpx.Response, current_url: str, query: dict | None
    ) -> str | None:
        total_pages = response.headers.get("X-Total-Pages")
        if not total_pages or not total_pages.isdigit():
            return None
        parsed = httpx.URL(current_url)
        page = int(parsed.params.get("page", "1"))
        if page >= int(total_pages):
            return None
        params = {"page": str(page + 1)}
        if query and "per_page" in query:
            params["per_page"] = str(query["per_page"])
        if self.token:
            params["access_token"] = self.token
        return str(parsed.copy_with(params=params))

    def _raise_for_status(self, response: httpx.Response) -> None:
        if (
            response.status_code in {403, 429}
            and response.headers.get("X-RateLimit-Remaining") == "0"
        ):
            raise ProviderRateLimitError("Gitee 限流：请稍后再试")
        response.raise_for_status()

    # ---- 规范化 ----
    def _normalize_issue(self, item: dict) -> dict:
        state = item.get("state")
        if state in {"open", "progressing", "reopened"}:
            state = "open"
        elif state in {"closed", "rejected", "finished"}:
            state = "closed"
        return {
            "id": item.get("id"),
            "number": item.get("number"),
            "title": item.get("title") or "",
            "body": item.get("body"),
            "state": state or "open",
            "labels": [
                {"name": label.get("name") if isinstance(label, dict) else label}
                for label in item.get("labels") or []
            ],
            "user": {"login": _login(item.get("user"))},
            "assignees": [
                {"login": _login(a)}
                for a in item.get("assignees") or []
                if _login(a)
            ],
            "created_at": item.get("created_at"),
            "updated_at": item.get("updated_at"),
            "closed_at": item.get("finished_at") or item.get("closed_at"),
        }

    def _normalize_mr(self, item: dict) -> dict:
        state = item.get("state")
        state = "closed" if state in {"merged", "closed"} else "open"
        return {
            "id": item.get("id"),
            "number": item.get("number"),
            "title": item.get("title") or "",
            "body": item.get("body"),
            "state": state,
            "user": {"login": _login(item.get("user"))},
            "base": {"ref": (item.get("base") or {}).get("ref")},
            "head": {"ref": (item.get("head") or {}).get("ref")},
            "merged_at": item.get("merged_at"),
            "created_at": item.get("created_at"),
            "updated_at": item.get("updated_at"),
        }

    def _normalize_file(self, item: dict) -> dict:
        return {
            "filename": item.get("filename") or "",
            "status": item.get("status") or "modified",
            "additions": item.get("additions") or 0,
            "deletions": item.get("deletions") or 0,
            "patch": item.get("patch"),
        }

    def _normalize_comment(self, item: dict) -> dict:
        return {
            "id": item.get("id"),
            "body": item.get("body"),
            "path": item.get("path"),
            "line": item.get("line") or item.get("position"),
            "user": {"login": _login(item.get("user"))},
            "created_at": item.get("created_at"),
            "updated_at": item.get("updated_at"),
        }

    # ---- 业务方法 ----
    async def get_repo(self, owner: str, repo: str) -> dict:
        payload = await self.get(f"/repos/{owner}/{repo}")
        return {
            "id": payload.get("id"),
            "description": payload.get("description"),
            "default_branch": payload.get("default_branch") or "master",
            "clone_url": payload.get("clone_url") or payload.get("html_url"),
        }

    async def list_issues(self, owner: str, repo: str, *, limit: int | None = None):
        raw = await self.get_paginated(
            f"/repos/{owner}/{repo}/issues", {"state": "all"}, limit=limit
        )
        return PaginatedItems(
            [self._normalize_issue(i) for i in raw],
            complete=raw.complete,
            pages=raw.pages,
        )

    async def list_merge_requests(
        self, owner: str, repo: str, *, limit: int | None = None
    ):
        raw = await self.get_paginated(
            f"/repos/{owner}/{repo}/pulls", {"state": "all"}, limit=limit
        )
        return PaginatedItems(
            [self._normalize_mr(i) for i in raw],
            complete=raw.complete,
            pages=raw.pages,
        )

    async def list_merge_request_files(self, owner: str, repo: str, number: int):
        raw = await self.get_paginated(
            f"/repos/{owner}/{repo}/pulls/{number}/files", {}, limit=None
        )
        return PaginatedItems(
            [self._normalize_file(i) for i in raw],
            complete=raw.complete,
            pages=raw.pages,
        )

    async def list_merge_request_comments(self, owner: str, repo: str, number: int):
        raw = await self.get_paginated(
            f"/repos/{owner}/{repo}/pulls/{number}/comments", {}, limit=None
        )
        return PaginatedItems(
            [self._normalize_comment(i) for i in raw],
            complete=raw.complete,
            pages=raw.pages,
        )

    async def list_workflow_runs(
        self, owner: str, repo: str, *, limit: int | None = None
    ):
        return PaginatedItems([], complete=True, pages=0)

    async def list_workflow_run_jobs(self, owner: str, repo: str, run_id: int):
        return PaginatedItems([], complete=True, pages=0)

    async def get_workflow_run_logs(
        self, owner: str, repo: str, run_id: int, max_chars: int = 80000
    ) -> str:
        return ""
