import asyncio
from collections.abc import Callable, Generator
from typing import Any

from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.core.config import settings


class Base(DeclarativeBase):
    pass


engine = create_engine(settings.database_url, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


async def run_in_db(func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """在线程池中执行一段同步 DB 逻辑，避免阻塞事件循环。

    ``func`` 接收一个 ``Session`` 作为第一个位置参数，session 在同一个工作线程内
    创建、使用、关闭，不跨线程（同步 SQLAlchemy Session 不是线程安全的）。
    """

    def _run() -> Any:
        db = SessionLocal()
        try:
            return func(db, *args, **kwargs)
        finally:
            db.close()

    return await asyncio.to_thread(_run)
