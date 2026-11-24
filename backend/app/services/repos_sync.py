from datetime import UTC, datetime
from uuid import UUID

import httpx
from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.security import decrypt_token
from app.db.models import (
    Issue,
    PRFile,
    PRReviewComment,
    PullRequest,
    Repository,
    WorkflowRun,
)
from app.schemas.repos import RepoSyncRequest, RepoSyncResponse
from app.services.github.client import GitHubRateLimitError
from app.services.providers import ProviderRateLimitError
from app.services.providers.registry import SUPPORTED_SYNC_PROVIDERS, get_provider

# 限流错误统一捕获（GitHub / GitLab / Gitee）。
RATE_LIMIT_ERRORS = (ProviderRateLimitError, GitHubRateLimitError)


# ---------------------------------------------------------------------------
# 模块级 loader：provider 无关的门面，供 sync_repository 调用。
# 保留这些模块级名字，是为了让既有测试能通过 monkeypatch 拦截同步数据源。
# ---------------------------------------------------------------------------
async def list_issues(provider, owner, repo, *, token=None, limit=None, base_url=None):
    return await get_provider(provider, token, base_url).list_issues(
        owner, repo, limit=limit
    )


async def list_pull_requests(provider, owner, repo, *, token=None, limit=None, base_url=None):
    return await get_provider(provider, token, base_url).list_merge_requests(
        owner, repo, limit=limit
    )


async def list_pull_request_files(provider, owner, repo, number, *, token=None, base_url=None):
    return await get_provider(provider, token, base_url).list_merge_request_files(
        owner, repo, number
    )


async def list_pull_request_review_comments(provider, owner, repo, number, *, token=None, base_url=None):
    return await get_provider(provider, token, base_url).list_merge_request_comments(
        owner, repo, number
    )


async def list_workflow_runs(provider, owner, repo, *, token=None, limit=None, base_url=None):
    return await get_provider(provider, token, base_url).list_workflow_runs(
        owner, repo, limit=limit
    )


async def list_workflow_run_jobs(provider, owner, repo, run_id, *, token=None, base_url=None):
    return await get_provider(provider, token, base_url).list_workflow_run_jobs(
        owner, repo, run_id
    )


async def get_workflow_run_logs(provider, owner, repo, run_id, *, token=None, base_url=None, max_chars=80000):
    return await get_provider(provider, token, base_url).get_workflow_run_logs(
        owner, repo, run_id, max_chars=max_chars
    )


def parse_github_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value)


def login_of(user: dict | None) -> str | None:
    return user.get("login") if user else None


async def sync_repository(
    db: Session, repo: Repository, payload: RepoSyncRequest
) -> RepoSyncResponse:
    provider = repo.provider
    if provider not in SUPPORTED_SYNC_PROVIDERS:
        raise HTTPException(
            status_code=400, detail=f"{provider} sync is not implemented yet"
        )

    synced = {"issues": 0, "pull_requests": 0, "workflow_runs": 0}
    token = (
        decrypt_token(repo.github_token_encrypted, settings.token_encryption_key)
        if repo.github_token_encrypted
        else None
    )
    base_url = repo.api_base_url
    client = get_provider(provider, token, base_url)
    # 平台未支持的数据源（如 Gitee 的 CI）标记为 unsupported，而非误报为空。
    sync_issues = payload.sync_issues and "issues" not in client.unsupported_sources
    sync_pull_requests = (
        payload.sync_pull_requests and "pull_requests" not in client.unsupported_sources
    )
    sync_workflow_runs = (
        payload.sync_workflow_runs
        and "workflow_runs" not in client.unsupported_sources
    )
    sources = {
        key: {"status": "skipped", "count": 0, "complete": False, "pages": 0}
        for key in synced
    }
    for source_name, enabled, requested in [
        ("issues", sync_issues, payload.sync_issues),
        ("pull_requests", sync_pull_requests, payload.sync_pull_requests),
        ("workflow_runs", sync_workflow_runs, payload.sync_workflow_runs),
    ]:
        if requested and not enabled:
            sources[source_name]["status"] = "unsupported"
    errors: list[str] = []
    rate_limit_hint: str | None = None
    retry_after_seconds: int | None = None

    async def fetch(source: str, loader, *args, detail: str | None = None, **kwargs):
        nonlocal rate_limit_hint, retry_after_seconds
        try:
            items = await loader(*args, **kwargs)
        except RATE_LIMIT_ERRORS as exc:
            # 限流是可重试的容量问题，单独记录，避免和权限/网络失败混为一谈。
            errors.append(f"{source}{'/' + detail if detail else ''}: {exc}")
            sources[source]["status"] = "partial" if detail else "failed"
            sources[source]["complete"] = False
            if rate_limit_hint is None:
                rate_limit_hint = str(exc)
            if retry_after_seconds is None:
                retry_after_seconds = exc.retry_after_seconds
            return None
        except (httpx.HTTPError, ValueError) as exc:
            reason = (
                f"HTTP {exc.response.status_code}"
                if isinstance(exc, httpx.HTTPStatusError)
                else type(exc).__name__
            )
            message = f"{source}{'/' + detail if detail else ''}: {reason}"
            errors.append(message)
            sources[source]["status"] = "partial" if detail else "failed"
            sources[source]["complete"] = False
            return None
        if detail is None:
            complete = getattr(items, "complete", True)
            sources[source] = {
                "status": ("completed" if items else "empty")
                if complete
                else "partial",
                "count": len(items),
                "complete": complete,
                "pages": getattr(items, "pages", 1),
            }
        return items

    if sync_issues:
        remote_issues = await fetch(
            "issues",
            list_issues,
            provider,
            repo.owner,
            repo.name,
            token=token,
            limit=payload.limit,
            base_url=base_url,
        )
        for item in remote_issues or []:
            issue = (
                db.query(Issue)
                .filter(
                    Issue.repo_id == repo.id, Issue.github_issue_id == item.get("id")
                )
                .one_or_none()
            )
            if issue is None:
                issue = Issue(
                    repo_id=repo.id,
                    github_issue_id=item.get("id"),
                    number=item.get("number", 0),
                    title=item.get("title") or "",
                )
                db.add(issue)
            issue.number = item.get("number", issue.number)
            issue.title = item.get("title") or issue.title
            issue.body = item.get("body")
            issue.state = item.get("state") or "open"
            issue.labels = [
                label.get("name")
                for label in item.get("labels", [])
                if label.get("name")
            ]
            issue.author = login_of(item.get("user"))
            issue.assignees = [
                login_of(user) for user in item.get("assignees", []) if login_of(user)
            ]
            issue.created_at = parse_github_datetime(item.get("created_at"))
            issue.updated_at = parse_github_datetime(item.get("updated_at"))
            issue.closed_at = parse_github_datetime(item.get("closed_at"))
            synced["issues"] += 1

    if sync_pull_requests:
        remote_prs = await fetch(
            "pull_requests",
            list_pull_requests,
            provider,
            repo.owner,
            repo.name,
            token=token,
            limit=payload.limit,
            base_url=base_url,
        )
        for item in remote_prs or []:
            pr = (
                db.query(PullRequest)
                .filter(
                    PullRequest.repo_id == repo.id,
                    PullRequest.github_pr_id == item.get("id"),
                )
                .one_or_none()
            )
            if pr is None:
                pr = PullRequest(
                    repo_id=repo.id,
                    github_pr_id=item.get("id"),
                    number=item.get("number", 0),
                    title=item.get("title") or "",
                )
                db.add(pr)
                db.flush()
            pr.number = item.get("number", pr.number)
            pr.title = item.get("title") or pr.title
            pr.body = item.get("body")
            pr.state = item.get("state") or "open"
            pr.author = login_of(item.get("user"))
            pr.base_branch = (item.get("base") or {}).get("ref")
            pr.head_branch = (item.get("head") or {}).get("ref")
            pr.merged_at = parse_github_datetime(item.get("merged_at"))
            pr.created_at = parse_github_datetime(item.get("created_at"))
            pr.updated_at = parse_github_datetime(item.get("updated_at"))

            files = await fetch(
                "pull_requests",
                list_pull_request_files,
                provider,
                repo.owner,
                repo.name,
                pr.number,
                token=token,
                base_url=base_url,
                detail=f"#{pr.number}/files",
            )
            if files is not None:
                db.query(PRFile).filter(PRFile.pr_id == pr.id).delete()
            for file_item in files or []:
                db.add(
                    PRFile(
                        pr_id=pr.id,
                        filename=file_item.get("filename") or "",
                        status=file_item.get("status") or "modified",
                        additions=file_item.get("additions") or 0,
                        deletions=file_item.get("deletions") or 0,
                        patch=file_item.get("patch"),
                    )
                )
            review_comments = await fetch(
                "pull_requests",
                list_pull_request_review_comments,
                provider,
                repo.owner,
                repo.name,
                pr.number,
                token=token,
                base_url=base_url,
                detail=f"#{pr.number}/comments",
            )
            if review_comments is not None:
                db.query(PRReviewComment).filter(
                    PRReviewComment.pr_id == pr.id
                ).delete()
            for comment_item in review_comments or []:
                db.add(
                    PRReviewComment(
                        pr_id=pr.id,
                        github_comment_id=comment_item.get("id"),
                        body=comment_item.get("body"),
                        path=comment_item.get("path"),
                        line=comment_item.get("line")
                        or comment_item.get("original_line"),
                        author=login_of(comment_item.get("user")),
                        created_at=parse_github_datetime(
                            comment_item.get("created_at")
                        ),
                        updated_at=parse_github_datetime(
                            comment_item.get("updated_at")
                        ),
                    )
                )
            synced["pull_requests"] += 1

    if sync_workflow_runs:
        remote_runs = await fetch(
            "workflow_runs",
            list_workflow_runs,
            provider,
            repo.owner,
            repo.name,
            token=token,
            limit=payload.limit,
            base_url=base_url,
        )
        for item in remote_runs or []:
            run = (
                db.query(WorkflowRun)
                .filter(
                    WorkflowRun.repo_id == repo.id,
                    WorkflowRun.github_run_id == item.get("id"),
                )
                .one_or_none()
            )
            if run is None:
                run = WorkflowRun(
                    repo_id=repo.id,
                    github_run_id=item.get("id"),
                    name=item.get("name") or "workflow",
                )
                db.add(run)
            run.name = item.get("name") or run.name
            run.status = item.get("status") or "unknown"
            run.conclusion = item.get("conclusion")
            run.html_url = item.get("html_url")
            run.created_at = parse_github_datetime(item.get("created_at"))
            run.updated_at = parse_github_datetime(item.get("updated_at"))
            if run.github_run_id:
                jobs = await fetch(
                    "workflow_runs",
                    list_workflow_run_jobs,
                    provider,
                    repo.owner,
                    repo.name,
                    run.github_run_id,
                    token=token,
                    base_url=base_url,
                    detail=f"{run.github_run_id}/jobs",
                )
                if jobs is not None:
                    run.jobs = [
                        {
                            "id": job.get("id"),
                            "name": job.get("name"),
                            "status": job.get("status"),
                            "conclusion": job.get("conclusion"),
                            "html_url": job.get("html_url"),
                            "started_at": job.get("started_at"),
                            "completed_at": job.get("completed_at"),
                            "steps": [
                                {
                                    "name": step.get("name"),
                                    "status": step.get("status"),
                                    "conclusion": step.get("conclusion"),
                                    "number": step.get("number"),
                                }
                                for step in job.get("steps", [])
                            ],
                        }
                        for job in jobs
                    ]
            if run.conclusion == "failure" and run.github_run_id:
                logs = await fetch(
                    "workflow_runs",
                    get_workflow_run_logs,
                    provider,
                    repo.owner,
                    repo.name,
                    run.github_run_id,
                    token=token,
                    base_url=base_url,
                    detail=f"{run.github_run_id}/logs",
                )
                if logs is not None:
                    run.logs_text = logs
            synced["workflow_runs"] += 1

    requested = [
        item
        for item in sources.values()
        if item["status"] not in {"skipped", "unsupported"}
    ]
    if not requested:
        status = "skipped"
    elif all(item["status"] == "failed" for item in requested):
        status = "failed"
    elif any(item["status"] in {"failed", "partial"} for item in requested):
        status = "partial"
    else:
        status = "completed" if any(synced.values()) else "empty"
    now = datetime.now(UTC)
    messages = {
        "completed": "已完成所选数据源的全部分页同步。",
        "empty": "所选数据源请求成功，但未返回记录；不能据此判断仓库健康。",
        "partial": "同步不完整：存在请求失败或数量上限，请查看各数据源状态。",
        "failed": "同步失败，未获取到有效的新数据；保留已有数据。",
        "skipped": "未选择数据源，没有执行同步。",
    }
    if status in {"completed", "empty"}:
        repo.last_sync_at = now
    message = messages[status]
    if rate_limit_hint is not None:
        message = f"{rate_limit_hint}（本次未取到新数据，已保留本地已有记录）"
    result = RepoSyncResponse(
        repo_id=repo.id,
        status=status,
        synced=synced,
        sources=sources,
        errors=errors,
        message=message,
        rate_limited=rate_limit_hint is not None,
        retry_after_seconds=retry_after_seconds,
    )
    repo.sync_metadata = {
        **result.model_dump(mode="json"),
        "attempted_at": now.isoformat(),
        "limit": payload.limit,
    }
    db.flush()
    db.commit()
    return result


async def sync_repository_by_id(
    repo_id: UUID, payload: RepoSyncRequest
) -> RepoSyncResponse | None:
    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        repo = db.get(Repository, repo_id)
        if repo is None:
            return None
        return await sync_repository(db, repo, payload)
    finally:
        db.close()
