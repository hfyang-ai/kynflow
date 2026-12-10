import os
import uuid

os.environ.setdefault("DATABASE_URL", "sqlite+pysqlite:///:memory:")

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from app.api.routes import repos as repo_routes
from app.db.models import (
    AgentRun,
    AgentTaskRun,
    AgentWorkflowRun,
    Base,
    ChatMessage,
    ChatSession,
    Conversation,
    EvidenceItem,
    KnowledgeGraphEdge,
    MemoryCandidate,
    ProjectIndexState,
    RecallEvent,
    Repository,
    Workspace,
)


def _db_session():
    engine = create_engine("sqlite+pysqlite:///:memory:")

    @event.listens_for(engine, "connect")
    def _enable_foreign_keys(dbapi_connection, _connection_record):
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def test_delete_repo_removes_all_conversation_and_workflow_dependencies() -> None:
    db = _db_session()
    repo = Repository(
        owner="kynflow",
        name="delete-me",
        full_name=f"kynflow/delete-{uuid.uuid4().hex[:8]}",
    )
    db.add(repo)
    db.flush()

    workspace = Workspace(name="deletion-test", repo_ids=[str(repo.id)])
    conversation = Conversation(repo_id=repo.id, title="delete regression")
    db.add_all([workspace, conversation])
    db.flush()

    session = ChatSession(
        repo_id=None,
        conversation_id=conversation.id,
        route="test",
        transcript_json={},
        digest="delete regression",
    )
    workflow = AgentWorkflowRun(
        repo_id=None,
        conversation_id=conversation.id,
        goal="delete regression",
    )
    db.add_all([session, workflow])
    db.flush()

    db.add_all(
        [
            MemoryCandidate(
                repo_id=None,
                conversation_id=conversation.id,
                session_id=session.id,
                kind="fact",
                title="candidate",
                content="must be deleted before the session",
            ),
            RecallEvent(
                repo_id=None,
                conversation_id=conversation.id,
                tool_name="memory.search",
            ),
            AgentTaskRun(
                workflow_id=workflow.id,
                task_id="task-1",
                agent_name="test-agent",
                task_type="test",
            ),
            AgentRun(
                repo_id=None,
                conversation_id=conversation.id,
                user_message="delete",
                route="test",
                tool_calls=[],
                final_answer="deleted",
            ),
            ChatMessage(
                repo_id=None,
                conversation_id=conversation.id,
                role="user",
                content="delete this project",
            ),
            EvidenceItem(
                repo_id=None,
                conversation_id=conversation.id,
                source_type="test",
                source_id="delete-test",
                title="evidence",
                content="delete regression",
            ),
            KnowledgeGraphEdge(
                repo_id=repo.id,
                from_type="issue",
                from_id="1",
                to_type="pull_request",
                to_id="2",
                relation="related",
            ),
            ProjectIndexState(repo_id=repo.id),
        ]
    )
    db.commit()

    stored_paths = repo_routes._delete_repo_db(db, repo.id)

    assert stored_paths == []
    assert db.get(Repository, repo.id) is None
    assert db.query(Conversation).count() == 0
    assert db.query(ChatSession).count() == 0
    assert db.query(MemoryCandidate).count() == 0
    assert db.query(RecallEvent).count() == 0
    assert db.query(AgentWorkflowRun).count() == 0
    assert db.query(AgentTaskRun).count() == 0
    assert db.query(AgentRun).count() == 0
    assert db.query(ChatMessage).count() == 0
    assert db.query(EvidenceItem).count() == 0
    assert db.query(KnowledgeGraphEdge).count() == 0
    assert db.query(ProjectIndexState).count() == 0
    assert db.get(Workspace, workspace.id).repo_ids == []


@pytest.mark.asyncio
async def test_delete_repo_runs_in_db_and_cleans_milvus(monkeypatch, tmp_path) -> None:
    captured: dict = {}

    async def fake_run_in_db(func, repo_id):
        captured["func"] = func
        captured["repo_id"] = repo_id
        stored = tmp_path / "stored.txt"
        stored.write_text("x")
        return [stored]

    monkeypatch.setattr(repo_routes, "run_in_db", fake_run_in_db)

    vector_calls = []

    def fake_delete_milvus_documents(**kwargs):
        vector_calls.append(kwargs)
        return True

    monkeypatch.setattr(
        repo_routes, "delete_milvus_documents", fake_delete_milvus_documents
    )

    repo_id = uuid.uuid4()
    result = await repo_routes.delete_repo(repo_id)

    assert result["deleted"] is True
    assert result["cleanup"]["milvus_deleted"] is True
    assert result["cleanup"]["removed_files"] == 1
    assert result["cleanup"]["file_errors"] == []
    assert captured["func"] == repo_routes._delete_repo_db
    assert captured["repo_id"] == repo_id
    assert vector_calls == [{"repo_id": repo_id, "strict": False}]
