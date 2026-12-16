import asyncio
import logging

from app.core.config import settings
from app.db.models import Repository
from app.db.session import SessionLocal
from app.schemas.repos import RepoSyncRequest
from app.services.providers.registry import SUPPORTED_SYNC_PROVIDERS
from app.services.repos_sync import sync_repository_by_id

logger = logging.getLogger(__name__)


def _list_syncable_repo_ids() -> list:
    """列出需要定时同步的仓库 id。session 在这里自建、用完即关，异常由调用方兜底。"""
    db = SessionLocal()
    try:
        repos = (
            db.query(Repository)
            .filter(Repository.provider.in_(SUPPORTED_SYNC_PROVIDERS))
            .all()
        )
        return [repo.id for repo in repos]
    finally:
        db.close()


async def _run_sync_round() -> None:
    """执行一轮同步。查询阶段异常会向上传播，由 periodic_repo_sync_loop 兜底。

    查询放到线程池，避免后台任务里的同步 DB 阻塞事件循环。
    """
    repo_ids = await asyncio.to_thread(_list_syncable_repo_ids)
    for repo_id in repo_ids:
        try:
            await sync_repository_by_id(
                repo_id, RepoSyncRequest(limit=settings.auto_sync_limit)
            )
        except Exception as exc:
            logger.warning("Periodic repo sync failed for %s: %s", repo_id, exc)


async def periodic_repo_sync_loop() -> None:
    await asyncio.sleep(5)
    while settings.auto_sync_enabled:
        try:
            await _run_sync_round()
        except asyncio.CancelledError:
            raise
        except Exception:
            # 单轮（含 DB 查询）异常不终止循环：记录后继续下一轮，
            # 避免 PG 瞬时故障让后台同步永久静默死亡。
            logger.exception("Periodic repo sync round crashed")
        await asyncio.sleep(max(settings.auto_sync_interval_seconds, 30))
