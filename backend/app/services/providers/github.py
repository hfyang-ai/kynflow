"""GitHub 平台适配器：复用现有 github/ 模块，字段本就是「规范化」基准。"""

from app.services.github.actions import (
    get_workflow_run_logs as _gh_logs,
)
from app.services.github.actions import (
    list_workflow_run_jobs as _gh_jobs,
)
from app.services.github.actions import (
    list_workflow_runs as _gh_runs,
)
from app.services.github.client import GitHubClient
from app.services.github.issues import list_issues as _gh_issues
from app.services.github.pull_requests import (
    list_pull_request_files as _gh_files,
)
from app.services.github.pull_requests import (
    list_pull_request_review_comments as _gh_comments,
)
from app.services.github.pull_requests import (
    list_pull_requests as _gh_prs,
)
from app.services.providers.base import ProviderClient


class GitHubProvider(ProviderClient):
    """GitHub / GitHub-compatible 实现，直接委托现有 github 模块。"""

    provider_name = "github"

    def __init__(self, token: str | None = None, base_url: str | None = None) -> None:
        self._client = GitHubClient(token, base_url)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def get_repo(self, owner: str, repo: str) -> dict:
        return await self._client.get_repo(owner, repo)

    async def list_issues(self, owner: str, repo: str, *, limit: int | None = None):
        return await _gh_issues(
            owner, repo, token=self._client.token, limit=limit, base_url=self._client.base_url
        )

    async def list_merge_requests(self, owner: str, repo: str, *, limit: int | None = None):
        return await _gh_prs(
            owner, repo, token=self._client.token, limit=limit, base_url=self._client.base_url
        )

    async def list_merge_request_files(self, owner: str, repo: str, number: int):
        return await _gh_files(
            owner, repo, number, token=self._client.token, base_url=self._client.base_url
        )

    async def list_merge_request_comments(self, owner: str, repo: str, number: int):
        return await _gh_comments(
            owner, repo, number, token=self._client.token, base_url=self._client.base_url
        )

    async def list_workflow_runs(self, owner: str, repo: str, *, limit: int | None = None):
        return await _gh_runs(
            owner, repo, token=self._client.token, limit=limit, base_url=self._client.base_url
        )

    async def list_workflow_run_jobs(self, owner: str, repo: str, run_id: int):
        return await _gh_jobs(
            owner, repo, run_id, token=self._client.token, base_url=self._client.base_url
        )

    async def get_workflow_run_logs(
        self, owner: str, repo: str, run_id: int, max_chars: int = 80000
    ) -> str:
        return await _gh_logs(
            owner,
            repo,
            run_id,
            token=self._client.token,
            base_url=self._client.base_url,
            max_chars=max_chars,
        )
