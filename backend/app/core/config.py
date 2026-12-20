from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_env: str = "development"
    app_name: str = "Kynflow"
    api_host: str = "0.0.0.0"
    api_port: int = 8000
    cors_origins: str = "http://localhost:3000,http://127.0.0.1:3000,http://localhost:3001,http://127.0.0.1:3001"

    database_url: str = "postgresql+psycopg://kynflow:kynflow@localhost:5432/kynflow"

    github_token: str | None = None
    github_api_base_url: str = "https://api.github.com"

    llm_api_key: str | None = None
    llm_base_url: str = "https://api.deepseek.com"
    llm_model: str = "deepseek-v4-pro"
    # LLM 调用对瞬时错误（429/5xx/网络超时）做有限次退避重试，缓解抖动导致的静默降级。
    llm_max_retries: int = 2
    llm_retry_base_backoff_seconds: float = 0.5
    rag_llm_enabled: bool = True
    embedding_provider: str = "qwen_local"
    embedding_model: str = "Qwen/Qwen3-Embedding-0.6B"
    embedding_dimensions: int = 1024
    embedding_api_key: str | None = None
    embedding_base_url: str | None = None
    local_embedding_model: str = "Qwen/Qwen3-Embedding-0.6B"
    local_embedding_device: str | None = None
    qwen_embedding_model: str = "Qwen/Qwen3-Embedding-0.6B"
    dashscope_api_key: str | None = None
    dashscope_embedding_base_url: str = (
        "https://dashscope.aliyuncs.com/compatible-mode/v1"
    )
    rerank_api_key: str | None = None
    rerank_base_url: str | None = None
    qwen_rerank_model: str = "qwen3-rerank"
    qwen_retrieval_instruction: str = "Given a user question, retrieve passages that contain the facts needed to answer it."

    milvus_enabled: bool = True
    milvus_uri: str = "http://localhost:19530"
    milvus_token: str | None = None
    milvus_collection: str = "kynflow_rag_qwen1024"
    rag_rerank_top_n: int = 24
    ragas_enabled: bool = True
    ragas_judge_api_key: str | None = None
    ragas_judge_base_url: str | None = None
    ragas_judge_model: str | None = None
    ragas_timeout_seconds: float = 120.0
    ragas_judge_max_tokens: int = 8192
    ragas_answer_relevancy_strictness: int = 1
    ragas_max_cases: int = 5
    ragas_context_precision_min: float = 0.75
    ragas_context_recall_min: float = 0.80
    ragas_faithfulness_min: float = 0.90
    ragas_answer_relevancy_min: float = 0.80
    ragas_agent_goal_accuracy_min: float = 0.80
    ragas_tool_call_accuracy_min: float = 0.90
    ragas_tool_call_f1_min: float = 0.90
    context_max_input_tokens: int = 24000
    context_reserved_response_tokens: int = 3000
    context_dynamic_model_window_enabled: bool = True
    context_model_window_tokens: int | None = None
    context_compact_reserved_output_tokens: int = 12000
    context_auto_compact_enabled: bool = True
    context_warning_buffer_tokens: int = 20000
    context_auto_compact_buffer_tokens: int = 13000
    context_aggressive_buffer_tokens: int = 8000
    context_manual_buffer_tokens: int = 3000
    context_max_compaction_failures: int = 3
    context_microcompact_keep_recent_messages: int = 8
    context_compact_keep_recent_messages: int = 8
    context_compact_summary_tokens: int = 1800
    # 五段预算比例之和保持 1.0。工具观察是代码类 Agent 的主工作集，
    # 从 evidence（预取证据，可被工具按需重取）让出 0.10 给它。
    context_system_ratio: float = 0.12
    context_memory_ratio: float = 0.22
    context_evidence_ratio: float = 0.24
    context_recent_ratio: float = 0.22
    context_tool_ratio: float = 0.20
    agent_max_steps: int = 24
    workflow_task_timeout_seconds: float = 90.0
    workflow_model_timeout_seconds: float = 60.0
    workflow_model_max_input_chars: int = 60000
    workflow_observer_timeout_seconds: float = Field(default=20.0, gt=0, le=60)
    workflow_observer_max_output_tokens: int = Field(default=1800, ge=256, le=4096)
    workflow_synthesis_model_enabled: bool = False
    workflow_replan_model_enabled: bool = False
    prompt_cache_enabled: bool = True
    prompt_cache_key: str | None = "kynflow-agent-v1"
    prompt_cache_retention: str | None = None
    repo_checkout_dir: str = ".data/repos"
    upload_dir: str = ".data/uploads"
    # 本地路径白名单根目录（逗号分隔）。连接本地仓库 / 克隆目标目录必须落在
    # 某个根目录内，防止任意绝对路径读取宿主机文件。为空时回退到 repo_checkout_dir。
    allowed_local_roots: str = ""
    code_parser: Literal["tree_sitter", "regex"] = "tree_sitter"

    token_encryption_key: str = "change-me-in-local-dev"
    demo_mode: bool = True
    github_webhook_secret: str | None = None
    feishu_feedback_webhook_url: str | None = None
    feedback_trace_base_url: str | None = None
    auto_sync_enabled: bool = True
    auto_sync_interval_seconds: int = 300
    auto_sync_limit: int | None = None
    # 多 worker 部署约束：默认单 worker。进程内运行状态（任务停止/插话/后台同步）
    # 无法跨进程共享；多 worker 且未迁移到共享存储时会拒绝启动（生产）或告警（开发）。
    web_workers: int = 1

    model_config = SettingsConfigDict(
        env_file=("../.env", ".env"), env_file_encoding="utf-8", extra="ignore"
    )


settings = Settings()
