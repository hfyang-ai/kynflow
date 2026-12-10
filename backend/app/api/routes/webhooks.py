import hashlib
import hmac

from fastapi import APIRouter, BackgroundTasks, Header, HTTPException, Request
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.models import Repository
from app.db.session import SessionLocal
from app.schemas.repos import RepoSyncRequest
from app.services.repos_sync import sync_repository_by_id

router = APIRouter()

# 触发同步的 webhook 事件（各平台术语不同，统一在此映射）。
GITHUB_SYNC_EVENTS = {
    "issues",
    "pull_request",
    "workflow_run",
    "push",
    "check_suite",
    "check_run",
}
GITLAB_SYNC_EVENTS = {"Issue Hook", "Merge Request Hook", "Pipeline Hook", "Push Hook"}
GITEE_SYNC_EVENTS = {"Issue Hook", "Merge Request Hook", "Push Hook", "Note Hook"}


def _secret() -> str | None:
    return settings.github_webhook_secret


def _require_secret() -> str:
    """webhook 的 secret 是校验请求来源的唯一凭据。"""
    secret = _secret()
    if not secret:
        raise HTTPException(
            status_code=503,
            detail="webhook secret 未配置，无法安全校验请求来源",
        )
    return secret


def verify_signature(body: bytes, signature: str | None) -> None:
    """GitHub：HMAC-SHA256 签名校验。"""
    secret = _require_secret()
    if not signature or not signature.startswith("sha256="):
        raise HTTPException(status_code=401, detail="缺少 GitHub webhook 签名")
    expected = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    actual = signature.removeprefix("sha256=")
    if not hmac.compare_digest(expected, actual):
        raise HTTPException(status_code=401, detail="GitHub webhook 签名无效")


def verify_plain_token(token_header: str | None) -> None:
    """GitLab / Gitee：secret 直接作为 token 比对（非 HMAC）。"""
    secret = _require_secret()
    if not token_header or not hmac.compare_digest(token_header, secret):
        raise HTTPException(status_code=401, detail="webhook token 无效")


def find_repo_by_full_name(full_name: str) -> Repository | None:
    db: Session = SessionLocal()
    try:
        return (
            db.query(Repository).filter(Repository.full_name == full_name).one_or_none()
        )
    finally:
        db.close()


def _schedule_sync(repo: Repository, background_tasks: BackgroundTasks) -> None:
    background_tasks.add_task(
        sync_repository_by_id,
        repo.id,
        RepoSyncRequest(limit=settings.auto_sync_limit),
    )


@router.post("/github")
async def github_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    x_github_event: str | None = Header(default=None),
    x_hub_signature_256: str | None = Header(default=None),
) -> dict:
    body = await request.body()
    verify_signature(body, x_hub_signature_256)
    payload = await request.json()
    repository = payload.get("repository") or {}
    full_name = repository.get("full_name")
    if not full_name:
        return {"accepted": False, "reason": "payload.repository.full_name is missing"}

    repo = find_repo_by_full_name(full_name)
    if repo is None:
        return {"accepted": False, "reason": f"{full_name} is not connected"}

    if x_github_event in GITHUB_SYNC_EVENTS:
        _schedule_sync(repo, background_tasks)
        return {
            "accepted": True,
            "event": x_github_event,
            "repo_id": str(repo.id),
            "action": "sync_scheduled",
        }

    return {
        "accepted": True,
        "event": x_github_event,
        "repo_id": str(repo.id),
        "action": "ignored",
    }


@router.post("/gitlab")
async def gitlab_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    x_gitlab_token: str | None = Header(default=None),
    x_gitlab_event: str | None = Header(default=None),
) -> dict:
    verify_plain_token(x_gitlab_token)
    payload = await request.json()
    project = payload.get("project") or {}
    full_name = project.get("path_with_namespace")
    if not full_name:
        return {
            "accepted": False,
            "reason": "payload.project.path_with_namespace is missing",
        }

    repo = find_repo_by_full_name(full_name)
    if repo is None:
        return {"accepted": False, "reason": f"{full_name} is not connected"}

    if x_gitlab_event in GITLAB_SYNC_EVENTS:
        _schedule_sync(repo, background_tasks)
        return {
            "accepted": True,
            "event": x_gitlab_event,
            "repo_id": str(repo.id),
            "action": "sync_scheduled",
        }

    return {
        "accepted": True,
        "event": x_gitlab_event,
        "repo_id": str(repo.id),
        "action": "ignored",
    }


@router.post("/gitee")
async def gitee_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    x_gitee_token: str | None = Header(default=None),
    x_gitee_event: str | None = Header(default=None),
) -> dict:
    verify_plain_token(x_gitee_token)
    payload = await request.json()
    repository = payload.get("repository") or {}
    full_name = repository.get("full_name") or repository.get("path_with_namespace")
    if not full_name:
        return {
            "accepted": False,
            "reason": "payload.repository.full_name is missing",
        }

    repo = find_repo_by_full_name(full_name)
    if repo is None:
        return {"accepted": False, "reason": f"{full_name} is not connected"}

    if x_gitee_event in GITEE_SYNC_EVENTS:
        _schedule_sync(repo, background_tasks)
        return {
            "accepted": True,
            "event": x_gitee_event,
            "repo_id": str(repo.id),
            "action": "sync_scheduled",
        }

    return {
        "accepted": True,
        "event": x_gitee_event,
        "repo_id": str(repo.id),
        "action": "ignored",
    }
