"""轻量声明式列迁移。

项目用 ``Base.metadata.create_all`` 建表、无 Alembic 迁移框架。这里把「建表之外
为既有库补齐后加列」的手工 ALTER 收敛成数据驱动映射，幂等执行：只对缺失的列
执行 ``ALTER TABLE ... ADD COLUMN``，重复启动不会重复执行、也不报错。

仅覆盖「后加的列」；建表本身由 ``create_all`` 负责。新增列时在此登记即可。
"""

from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

# 表名 -> {列名: DDL 片段}。只登记「后加的列」。
_COLUMN_MIGRATIONS: dict[str, dict[str, str]] = {
    "users": {"role": "VARCHAR(80) DEFAULT 'owner'"},
    "repositories": {
        "provider": "VARCHAR(80) DEFAULT 'github'",
        "api_base_url": "TEXT",
        "clone_url": "TEXT",
        "local_path": "TEXT",
        "checkout_mode": "VARCHAR(80) DEFAULT 'managed'",
        "github_token_encrypted": "TEXT",
        "sync_metadata": "JSON",
    },
    "workflow_runs": {"jobs": "JSON"},
    "code_symbols": {"pr_id": "UUID", "pr_number": "INTEGER"},
    "code_relations": {"pr_id": "UUID", "pr_number": "INTEGER"},
    "chat_messages": {"conversation_id": "UUID"},
    "chat_sessions": {"conversation_id": "UUID"},
    "agent_runs": {"conversation_id": "UUID"},
    "evidence_items": {"conversation_id": "UUID"},
    "thread_memories": {
        "facts": "JSON",
        "tasks": "JSON",
        "user_preferences": "JSON",
        "repo_context": "JSON",
        "citations": "JSON",
    },
    "conversation_memories": {
        "facts": "JSON",
        "tasks": "JSON",
        "user_preferences": "JSON",
        "repo_context": "JSON",
        "citations": "JSON",
    },
}

# 一次性清理：列若存在则 DROP（迁移旧库遗留的、已不再使用的列）。
_DROP_COLUMN_MIGRATIONS: dict[str, list[str]] = {
    "documents": ["embedding"],
}


def apply_column_migrations(engine: Engine) -> None:
    """幂等补齐后加列，并执行一次性 DROP 清理。"""
    inspector = inspect(engine)
    existing_tables = set(inspector.get_table_names())

    for table_name, columns in _COLUMN_MIGRATIONS.items():
        if table_name not in existing_tables:
            continue
        existing_columns = {column["name"] for column in inspector.get_columns(table_name)}
        for column_name, ddl in columns.items():
            if column_name in existing_columns:
                continue
            with engine.begin() as connection:
                connection.execute(
                    text(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {ddl}")
                )

    for table_name, column_names in _DROP_COLUMN_MIGRATIONS.items():
        if table_name not in existing_tables:
            continue
        existing_columns = {column["name"] for column in inspector.get_columns(table_name)}
        for column_name in column_names:
            if column_name not in existing_columns:
                continue
            with engine.begin() as connection:
                connection.execute(
                    text(f"ALTER TABLE {table_name} DROP COLUMN {column_name}")
                )
