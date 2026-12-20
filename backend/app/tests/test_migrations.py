"""app/db/migrations.py 的幂等列迁移测试。"""

from sqlalchemy import create_engine, inspect, text

from app.db.migrations import apply_column_migrations


def _engine():
    return create_engine("sqlite+pysqlite:///:memory:")


def test_apply_column_migrations_adds_missing_columns() -> None:
    engine = _engine()
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE users (id INTEGER PRIMARY KEY)"))
        conn.execute(
            text("CREATE TABLE repositories (id INTEGER PRIMARY KEY, name TEXT)")
        )
        conn.execute(
            text("CREATE TABLE documents (id INTEGER PRIMARY KEY, embedding BLOB)")
        )

    apply_column_migrations(engine)

    inspector = inspect(engine)
    user_cols = {c["name"] for c in inspector.get_columns("users")}
    assert "role" in user_cols

    repo_cols = {c["name"] for c in inspector.get_columns("repositories")}
    assert "provider" in repo_cols
    assert "sync_metadata" in repo_cols

    # 一次性清理：documents.embedding 被 DROP。
    doc_cols = {c["name"] for c in inspector.get_columns("documents")}
    assert "embedding" not in doc_cols


def test_apply_column_migrations_is_idempotent() -> None:
    engine = _engine()
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE users (id INTEGER PRIMARY KEY)"))

    apply_column_migrations(engine)
    # 第二次执行不报错、不重复加列。
    apply_column_migrations(engine)

    inspector = inspect(engine)
    user_cols = {c["name"] for c in inspector.get_columns("users")}
    assert user_cols == {"id", "role"}


def test_apply_column_migrations_skips_missing_tables() -> None:
    engine = _engine()
    # 只有 users 表，repositories 等不存在时应静默跳过而非报错。
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE users (id INTEGER PRIMARY KEY)"))

    apply_column_migrations(engine)

    inspector = inspect(engine)
    assert set(inspector.get_table_names()) == {"users"}
