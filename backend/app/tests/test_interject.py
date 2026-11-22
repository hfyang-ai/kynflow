import os
import uuid

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

os.environ.setdefault("DATABASE_URL", "sqlite+pysqlite:///:memory:")

from app.api.routes import chat as chat_routes
from app.db.models import Base, Conversation, Repository
from app.schemas.chat import ChatInterjectRequest
from app.services import interject


def _db_session():
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def _repo(db):
    repo = Repository(
        owner="kynflow", name="demo", full_name=f"kynflow/demo-{uuid.uuid4().hex[:8]}"
    )
    db.add(repo)
    db.flush()
    return repo


def _conversation(db, repo):
    conversation = Conversation(repo_id=repo.id, title="插话测试", status="active")
    db.add(conversation)
    db.flush()
    return conversation


@pytest.fixture
def clear_interject_state():
    interject._redirect_queues.clear()
    interject._run_goals.clear()
    chat_routes._active_stops.clear()
    chat_routes._conversation_runs.clear()
    yield
    interject._redirect_queues.clear()
    interject._run_goals.clear()
    chat_routes._active_stops.clear()
    chat_routes._conversation_runs.clear()


# ---------------------------------------------------------------------------
# 分类器
# ---------------------------------------------------------------------------


class _FakeLLMClient:
    def __init__(self, result):
        self.result = result

    async def chat_json(self, system_prompt, user_payload):
        return self.result


@pytest.mark.asyncio
async def test_classify_falls_back_to_queue_on_empty_result(monkeypatch):
    monkeypatch.setattr(interject, "LLMClient", lambda **kw: _FakeLLMClient({}))
    assert await interject.classify_interjection("算了别搞了", "review this PR") == "queue"


@pytest.mark.asyncio
async def test_classify_returns_valid_kinds(monkeypatch):
    async def run(kind: str) -> str:
        monkeypatch.setattr(
            interject, "LLMClient", lambda **kw: _FakeLLMClient({"kind": kind})
        )
        return await interject.classify_interjection("插话", "goal")

    assert await run("cancel") == "cancel"
    assert await run("redirect") == "redirect"
    assert await run("queue") == "queue"


@pytest.mark.asyncio
async def test_classify_falls_back_to_queue_on_unknown_kind(monkeypatch):
    monkeypatch.setattr(
        interject, "LLMClient", lambda **kw: _FakeLLMClient({"kind": "whatever"})
    )
    assert await interject.classify_interjection("插话", "goal") == "queue"


# ---------------------------------------------------------------------------
# redirect 注入槽
# ---------------------------------------------------------------------------


def test_redirect_slot_push_and_drain(clear_interject_state):
    interject.attach_run("rk1", "goal1")
    interject.push_redirect("rk1", "重点看 X")
    interject.push_redirect("rk1", "跳过 A")

    assert interject.drain_redirects("rk1") == ["重点看 X", "跳过 A"]
    # drain 后槽空
    assert interject.drain_redirects("rk1") == []
    # 未注册的 run 返回空
    assert interject.drain_redirects("rk-nonexistent") == []


def test_redirect_slot_detach_cleans_goal_and_queue(clear_interject_state):
    interject.attach_run("rk1", "goal1")
    interject.detach_run("rk1")

    assert interject.active_goals() == {}
    interject.push_redirect("rk1", "should be ignored")
    assert interject.drain_redirects("rk1") == []


def test_active_goals_tracks_run_goals(clear_interject_state):
    interject.attach_run("rk1", "goal A")
    interject.attach_run("rk2", "goal B")
    assert interject.active_goals() == {"rk1": "goal A", "rk2": "goal B"}
    interject.attach_run("rk3", "")  # 空 goal 不记录
    assert "rk3" not in interject.active_goals()


# ---------------------------------------------------------------------------
# interject 端点三分类分发
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_interject_endpoint_cancel_stops_active_runs(
    monkeypatch, clear_interject_state
):
    db = _db_session()
    repo = _repo(db)
    conversation = _conversation(db, repo)
    db.commit()

    _, event_a = chat_routes._register_stream(conversation.id, "review PR")
    _, event_b = chat_routes._register_stream(conversation.id, "review PR")

    async def fake_classify(text, goal):
        return "cancel"

    monkeypatch.setattr(interject, "classify_interjection", fake_classify)

    payload = ChatInterjectRequest(
        repo_id=repo.id, conversation_id=conversation.id, message="算了别搞了"
    )
    result = await chat_routes.chat_interject(payload, db)

    assert result["kind"] == "cancel"
    assert result["status"] == "cancelled"
    assert event_a.is_set() is True
    assert event_b.is_set() is True


@pytest.mark.asyncio
async def test_interject_endpoint_redirect_pushes_to_slot(
    monkeypatch, clear_interject_state
):
    db = _db_session()
    repo = _repo(db)
    conversation = _conversation(db, repo)
    db.commit()

    run_key, _ = chat_routes._register_stream(conversation.id, "review PR")

    async def fake_classify(text, goal):
        return "redirect"

    monkeypatch.setattr(interject, "classify_interjection", fake_classify)

    payload = ChatInterjectRequest(
        repo_id=repo.id, conversation_id=conversation.id, message="重点看错误处理"
    )
    result = await chat_routes.chat_interject(payload, db)

    assert result["kind"] == "redirect"
    assert interject.drain_redirects(run_key) == ["重点看错误处理"]


@pytest.mark.asyncio
async def test_interject_endpoint_queue_does_not_stop_or_redirect(
    monkeypatch, clear_interject_state
):
    db = _db_session()
    repo = _repo(db)
    conversation = _conversation(db, repo)
    db.commit()

    run_key, stop_event = chat_routes._register_stream(conversation.id, "review PR")

    async def fake_classify(text, goal):
        return "queue"

    monkeypatch.setattr(interject, "classify_interjection", fake_classify)

    payload = ChatInterjectRequest(
        repo_id=repo.id, conversation_id=conversation.id, message="顺便查下另一个仓库"
    )
    result = await chat_routes.chat_interject(payload, db)

    assert result["kind"] == "queue"
    assert result["status"] == "queued"
    assert stop_event.is_set() is False
    assert interject.drain_redirects(run_key) == []


@pytest.mark.asyncio
async def test_interject_endpoint_redirect_without_active_run_degrades_to_queue(
    monkeypatch, clear_interject_state
):
    db = _db_session()
    repo = _repo(db)
    conversation = _conversation(db, repo)
    db.commit()

    async def fake_classify(text, goal):
        return "redirect"

    monkeypatch.setattr(interject, "classify_interjection", fake_classify)

    # 未注册任何活跃 run。
    payload = ChatInterjectRequest(
        repo_id=repo.id, conversation_id=conversation.id, message="重点看错误处理"
    )
    result = await chat_routes.chat_interject(payload, db)

    assert result["kind"] == "queue"
    assert result["status"] == "queued"
