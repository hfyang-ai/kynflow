"""Provider 抽象层与 GitLab / Gitee 适配器的单元测试。"""

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.api.routes import webhooks
from app.api.routes.repos import (
    _effective_api_base_url,
    _infer_provider,
    _parse_git_remote_url,
)
from app.db.models import Base, Issue, Repository
from app.schemas.repos import RepoSyncRequest
from app.services.providers.base import PaginatedItems
from app.services.providers.gitee import GiteeProvider
from app.services.providers.github import GitHubProvider
from app.services.providers.gitlab import GitLabProvider
from app.services.providers.registry import get_provider
from app.services.repos_sync import sync_repository


def _db_session():
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


# ---------------------------------------------------------------------------
# 工厂
# ---------------------------------------------------------------------------
def test_get_provider_returns_platform_clients() -> None:
    assert isinstance(get_provider("github"), GitHubProvider)
    assert isinstance(get_provider("github_compatible"), GitHubProvider)
    assert isinstance(get_provider("gitlab"), GitLabProvider)
    assert isinstance(get_provider("gitee"), GiteeProvider)


def test_get_provider_rejects_unknown_platform() -> None:
    with pytest.raises(ValueError):
        get_provider("bitbucket")


# ---------------------------------------------------------------------------
# GitLab 规范化
# ---------------------------------------------------------------------------
def test_gitlab_project_id_encodes_nested_group() -> None:
    assert GitLabProvider()._project_id("group/subgroup", "proj") == (
        "group%2Fsubgroup%2Fproj"
    )


def test_gitlab_issue_normalization() -> None:
    normalized = GitLabProvider()._normalize_issue(
        {
            "id": 101,
            "iid": 7,
            "title": "标题",
            "description": "正文",
            "state": "opened",
            "labels": ["bug", "frontend"],
            "author": {"username": "alice"},
            "assignees": [{"username": "bob"}],
            "created_at": "2024-01-01T00:00:00Z",
            "updated_at": "2024-01-02T00:00:00Z",
            "closed_at": None,
        }
    )
    assert normalized["id"] == 101
    assert normalized["number"] == 7
    assert normalized["state"] == "open"
    assert normalized["labels"] == [{"name": "bug"}, {"name": "frontend"}]
    assert normalized["user"] == {"login": "alice"}
    assert normalized["assignees"] == [{"login": "bob"}]


def test_gitlab_mr_normalization_maps_branches_and_merged_state() -> None:
    normalized = GitLabProvider()._normalize_mr(
        {
            "id": 202,
            "iid": 9,
            "title": "feat",
            "state": "merged",
            "author": {"username": "alice"},
            "source_branch": "feature/x",
            "target_branch": "main",
            "merged_at": "2024-01-03T00:00:00Z",
        }
    )
    assert normalized["number"] == 9
    assert normalized["state"] == "closed"
    assert normalized["base"] == {"ref": "main"}
    assert normalized["head"] == {"ref": "feature/x"}


def test_gitlab_pipeline_normalization_maps_two_phase_status() -> None:
    assert GitLabProvider()._normalize_pipeline({"id": 1, "status": "running"})["status"] == (
        "in_progress"
    )
    ok = GitLabProvider()._normalize_pipeline({"id": 1, "status": "success", "ref": "main"})
    assert ok["status"] == "completed"
    assert ok["conclusion"] == "success"
    failed = GitLabProvider()._normalize_pipeline({"id": 1, "status": "failed"})
    assert failed["conclusion"] == "failure"


def test_gitlab_change_counts_diff_additions_deletions() -> None:
    change = GitLabProvider()._normalize_change(
        {
            "new_path": "a.py",
            "old_path": "a.py",
            "new_file": False,
            "renamed_file": False,
            "deleted_file": False,
            "diff": "@@ -1,2 +1,3 @@\n-old line\n+new line\n+another\n",
        }
    )
    assert change["status"] == "modified"
    assert change["additions"] == 2
    assert change["deletions"] == 1


def test_gitlab_next_page_url() -> None:
    provider = GitLabProvider("tok", "https://gitlab.com/api/v4")
    url = "https://gitlab.com/api/v4/projects/group%2Fproj/issues"
    request = httpx.Request("GET", url)
    response = httpx.Response(200, headers={"X-Next-Page": "2"}, request=request)
    next_url = provider._next_page_url(response, url, {"per_page": 100})
    assert httpx.URL(next_url).params["page"] == "2"
    assert httpx.URL(next_url).params["per_page"] == "100"


# ---------------------------------------------------------------------------
# Gitee 规范化
# ---------------------------------------------------------------------------
def test_gitee_issue_normalization_maps_finished_at() -> None:
    normalized = GiteeProvider()._normalize_issue(
        {
            "id": 33,
            "number": 5,
            "title": "issue",
            "state": "closed",
            "labels": [{"name": "bug"}],
            "user": {"login": "alice"},
            "finished_at": "2024-01-04T00:00:00Z",
        }
    )
    assert normalized["number"] == 5
    assert normalized["state"] == "closed"
    assert normalized["closed_at"] == "2024-01-04T00:00:00Z"
    assert normalized["labels"] == [{"name": "bug"}]


def test_gitee_mr_normalization_maps_merged_to_closed() -> None:
    normalized = GiteeProvider()._normalize_mr(
        {
            "id": 44,
            "number": 8,
            "title": "pr",
            "state": "merged",
            "user": {"login": "bob"},
            "base": {"ref": "master"},
            "head": {"ref": "dev"},
        }
    )
    assert normalized["state"] == "closed"
    assert normalized["base"] == {"ref": "master"}


def test_gitee_next_page_url_includes_access_token_and_stops_at_end() -> None:
    provider = GiteeProvider("tok", "https://gitee.com/api/v5")
    url = "https://gitee.com/api/v5/repos/o/r/issues"
    request = httpx.Request("GET", url)
    response = httpx.Response(200, headers={"X-Total-Pages": "3"}, request=request)
    next_url = provider._next_page_url(response, url, {"per_page": 100})
    assert httpx.URL(next_url).params["page"] == "2"
    assert httpx.URL(next_url).params["access_token"] == "tok"
    # 最后一页不再翻页。
    last_url = "https://gitee.com/api/v5/repos/o/r/issues?page=3"
    last = httpx.Response(200, headers={"X-Total-Pages": "3"}, request=httpx.Request("GET", last_url))
    assert provider._next_page_url(last, last_url, {"per_page": 100}) is None


# ---------------------------------------------------------------------------
# 连接解析（provider 推断 / 嵌套 group）
# ---------------------------------------------------------------------------
def test_infer_provider_recognizes_known_hosts() -> None:
    assert _infer_provider("github", "gitlab.com") == "gitlab"
    assert _infer_provider("github", "gitee.com") == "gitee"
    assert _infer_provider("github", "github.example.com") == "github_compatible"
    assert _infer_provider("github", "github.com") == "github"


def test_effective_api_base_url_defaults_per_provider() -> None:
    assert _effective_api_base_url("gitlab", None, None) == "https://gitlab.com/api/v4"
    assert _effective_api_base_url("gitee", None, None) == "https://gitee.com/api/v5"
    assert _effective_api_base_url("github", None, None) == "https://api.github.com"


def test_parse_git_remote_url_supports_nested_group() -> None:
    parsed = _parse_git_remote_url(
        "https://gitlab.com/group/subgroup/project.git"
    )
    assert parsed.owner == "group/subgroup"
    assert parsed.repo == "project"
    assert parsed.host == "gitlab.com"


# ---------------------------------------------------------------------------
# repos_sync 与 provider 分发
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_sync_repository_accepts_gitlab_provider(monkeypatch) -> None:
    async def fake_issues(provider, owner, repo, *, token=None, limit=None, base_url=None):
        return PaginatedItems(
            [
                {
                    "id": 1,
                    "number": 1,
                    "title": "GL issue",
                    "state": "open",
                    "user": {"login": "alice"},
                    "labels": [],
                    "assignees": [],
                }
            ],
            complete=True,
            pages=1,
        )

    async def fake_empty(provider, owner, repo, *args, **kwargs):
        return PaginatedItems([], complete=True, pages=1)

    monkeypatch.setattr("app.services.repos_sync.list_issues", fake_issues)
    monkeypatch.setattr("app.services.repos_sync.list_pull_requests", fake_empty)
    monkeypatch.setattr("app.services.repos_sync.list_workflow_runs", fake_empty)

    db = _db_session()
    repo = Repository(
        owner="group/subgroup",
        name="proj",
        full_name="group/subgroup/proj",
        provider="gitlab",
        api_base_url="https://gitlab.com/api/v4",
    )
    db.add(repo)
    db.commit()

    result = await sync_repository(db, repo, RepoSyncRequest())
    assert result.status == "completed"
    assert db.query(Issue).one().title == "GL issue"


@pytest.mark.asyncio
async def test_gitee_unsupported_workflow_runs_skipped_without_calling_loader(
    monkeypatch,
) -> None:
    async def fake_empty(provider, owner, repo, *args, **kwargs):
        return PaginatedItems([], complete=True, pages=1)

    called = {"runs": False}

    async def fake_runs(provider, owner, repo, *args, **kwargs):
        called["runs"] = True
        return PaginatedItems([], complete=True, pages=1)

    monkeypatch.setattr("app.services.repos_sync.list_issues", fake_empty)
    monkeypatch.setattr("app.services.repos_sync.list_pull_requests", fake_empty)
    monkeypatch.setattr("app.services.repos_sync.list_workflow_runs", fake_runs)

    db = _db_session()
    repo = Repository(
        owner="o",
        name="r",
        full_name="o/r",
        provider="gitee",
        api_base_url="https://gitee.com/api/v5",
    )
    db.add(repo)
    db.commit()

    result = await sync_repository(db, repo, RepoSyncRequest())
    assert called["runs"] is False
    assert result.sources["workflow_runs"]["status"] == "unsupported"


# ---------------------------------------------------------------------------
# webhook 端点
# ---------------------------------------------------------------------------
def _webhook_client() -> TestClient:
    app = FastAPI()
    app.include_router(webhooks.router, prefix="/api/webhooks")
    return TestClient(app)


def test_gitlab_webhook_schedules_sync(monkeypatch) -> None:
    scheduled: list[str] = []
    monkeypatch.setattr(webhooks, "_secret", lambda: "test-secret")

    class FakeRepo:
        id = "repo-1"

    monkeypatch.setattr(webhooks, "find_repo_by_full_name", lambda full_name: FakeRepo())
    monkeypatch.setattr(
        webhooks, "_schedule_sync", lambda repo, bg: scheduled.append(repo.id)
    )

    response = _webhook_client().post(
        "/api/webhooks/gitlab",
        json={"project": {"path_with_namespace": "group/proj"}},
        headers={"X-Gitlab-Event": "Push Hook", "X-Gitlab-Token": "test-secret"},
    )
    assert response.status_code == 200
    assert response.json()["action"] == "sync_scheduled"
    assert scheduled == ["repo-1"]


def test_gitlab_webhook_rejects_bad_token(monkeypatch) -> None:
    monkeypatch.setattr(webhooks, "_secret", lambda: "s3cret")
    response = _webhook_client().post(
        "/api/webhooks/gitlab",
        json={},
        headers={"X-Gitlab-Token": "wrong"},
    )
    assert response.status_code == 401


def test_webhook_without_secret_returns_503(monkeypatch) -> None:
    monkeypatch.setattr(webhooks, "_secret", lambda: None)
    response = _webhook_client().post("/api/webhooks/gitlab", json={})
    assert response.status_code == 503


def test_github_webhook_verifies_signature(monkeypatch) -> None:
    import hashlib
    import hmac

    secret = "s3cret"
    body = b'{"repository": {"full_name": "owner/repo"}}'
    signature = "sha256=" + hmac.new(
        secret.encode(), body, hashlib.sha256
    ).hexdigest()

    monkeypatch.setattr(webhooks, "_secret", lambda: secret)

    class FakeRepo:
        id = "repo-3"

    monkeypatch.setattr(webhooks, "find_repo_by_full_name", lambda fn: FakeRepo())
    monkeypatch.setattr(webhooks, "_schedule_sync", lambda repo, bg: None)

    response = _webhook_client().post(
        "/api/webhooks/github",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "push",
            "X-Hub-Signature-256": signature,
        },
    )
    assert response.status_code == 200
    assert response.json()["action"] == "sync_scheduled"


def test_gitee_webhook_uses_repository_full_name(monkeypatch) -> None:
    scheduled: list[str] = []
    monkeypatch.setattr(webhooks, "_secret", lambda: "test-secret")

    class FakeRepo:
        id = "repo-2"

    monkeypatch.setattr(webhooks, "find_repo_by_full_name", lambda full_name: FakeRepo())
    monkeypatch.setattr(
        webhooks, "_schedule_sync", lambda repo, bg: scheduled.append(repo.id)
    )

    response = _webhook_client().post(
        "/api/webhooks/gitee",
        json={"repository": {"full_name": "owner/repo"}},
        headers={"X-Gitee-Event": "Merge Request Hook", "X-Gitee-Token": "test-secret"},
    )
    assert response.status_code == 200
    assert response.json()["action"] == "sync_scheduled"
    assert scheduled == ["repo-2"]
