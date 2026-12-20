import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api.routes import (
    action_drafts,
    chat,
    ci,
    code_graph,
    conversations,
    evaluations,
    feedback,
    issues,
    knowledge,
    logs,
    project_index,
    pull_requests,
    rag,
    reports,
    repos,
    search,
    skills,
    webhooks,
    workspaces,
)
from app.core.config import settings
from app.core.logging import configure_logging
from app.db.migrations import apply_column_migrations
from app.db.models import Base
from app.db.session import engine
from app.services.providers.registry import aclose_provider_cache
from app.services.rag.vector_store import (
    MilvusUnavailableError,
    delete_milvus_documents,
    milvus_runtime_status,
)
from app.services.scheduler import periodic_repo_sync_loop

logger = logging.getLogger(__name__)


def _guard_single_worker() -> None:
    """多 worker 下进程内运行状态会断裂，生产环境拒绝启动，开发环境明确告警。"""
    if settings.web_workers <= 1:
        return
    message = (
        f"检测到多 worker 部署（web_workers={settings.web_workers}），但任务停止/插话/后台同步"
        "仍使用进程内运行状态，无法跨 worker 共享，会导致 stop/插话失效、后台同步重复执行。"
    )
    if settings.app_env.lower() == "production":
        raise RuntimeError(
            message + " 生产环境请使用单 worker，或将运行状态迁移到共享存储（如 Redis）。"
        )
    logger.warning(message)


def _cors_origins() -> list[str]:
    return [
        origin.strip() for origin in settings.cors_origins.split(",") if origin.strip()
    ]


def _cors_origin_regex() -> str | None:
    if settings.app_env.lower() == "production":
        return None
    return r"^https?://(localhost|127\.0\.0\.1|\[::1\])(:\d+)?$"


def _run_startup_db_work() -> None:
    """同步执行建表 + 列迁移 + 业务初始化（在线程池中运行，避免阻塞事件循环）。"""
    Base.metadata.create_all(bind=engine)
    apply_column_migrations(engine)
    from app.db.session import SessionLocal
    from app.services.code_analysis import purge_legacy_code_documents
    from app.services.conversations import backfill_all_default_conversations

    db = SessionLocal()
    try:
        backfill_all_default_conversations(db)
        if purge_legacy_code_documents(db):
            db.commit()
    finally:
        db.close()


@asynccontextmanager
async def lifespan(app: FastAPI):
    _guard_single_worker()
    # 同步 DB 迁移 / 初始化丢线程池，避免阻塞事件循环（否则健康检查会超时）。
    await asyncio.to_thread(_run_startup_db_work)
    # Milvus 客户端是同步的，同样丢线程池。
    app.state.rag_vector_status = await asyncio.to_thread(milvus_runtime_status)
    await asyncio.to_thread(
        delete_milvus_documents, source_types=["code_file"], strict=False
    )
    if settings.auto_sync_enabled:
        app.state.repo_sync_task = asyncio.create_task(periodic_repo_sync_loop())
    try:
        yield
    finally:
        task = getattr(app.state, "repo_sync_task", None)
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        await aclose_provider_cache()


def create_app() -> FastAPI:
    app = FastAPI(title=settings.app_name, version="0.1.0", lifespan=lifespan)

    @app.exception_handler(MilvusUnavailableError)
    async def milvus_unavailable_handler(
        _request, exc: MilvusUnavailableError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=503,
            content={"detail": str(exc), "service": "milvus", "status": "degraded"},
        )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=_cors_origins(),
        allow_origin_regex=_cors_origin_regex(),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    app.include_router(repos.router, prefix="/api/repos", tags=["repos"])
    app.include_router(
        conversations.router, prefix="/api/repos", tags=["conversations"]
    )
    app.include_router(workspaces.router, prefix="/api/workspaces", tags=["workspaces"])
    app.include_router(issues.router, prefix="/api", tags=["issues"])
    app.include_router(pull_requests.router, prefix="/api", tags=["pull_requests"])
    app.include_router(ci.router, prefix="/api", tags=["ci"])
    app.include_router(chat.router, prefix="/api/chat", tags=["chat"])
    app.include_router(
        feedback.router, prefix="/api/chat/feedback", tags=["chat_feedback"]
    )
    app.include_router(
        action_drafts.router, prefix="/api/action-drafts", tags=["action_drafts"]
    )
    app.include_router(reports.router, prefix="/api/reports", tags=["reports"])
    app.include_router(search.router, prefix="/api/search", tags=["search"])
    app.include_router(skills.router, prefix="/api/skills", tags=["skills"])
    app.include_router(knowledge.router, prefix="/api/repos", tags=["knowledge"])
    app.include_router(
        project_index.router, prefix="/api/repos", tags=["project_index"]
    )
    app.include_router(rag.router, prefix="/api/rag", tags=["rag"])
    app.include_router(code_graph.router, prefix="/api", tags=["code_graph"])
    app.include_router(evaluations.router, prefix="/api/evals", tags=["evaluations"])
    app.include_router(logs.router, prefix="/api/logs", tags=["logs"])
    app.include_router(webhooks.router, prefix="/api/webhooks", tags=["webhooks"])

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "app": settings.app_name}

    return app


configure_logging()
app = create_app()
