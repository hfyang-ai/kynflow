import pytest

from app.core.config import settings
from app.core.runtime_state import runtime_state


def test_chat_routes_bind_to_runtime_state() -> None:
    from app.api.routes import chat as chat_routes

    assert chat_routes._active_stops is runtime_state.active_stops
    assert chat_routes._conversation_runs is runtime_state.conversation_runs


def test_interject_binds_to_runtime_state() -> None:
    from app.services import interject

    assert interject._redirect_queues is runtime_state.redirect_queues
    assert interject._run_goals is runtime_state.run_goals


def test_guard_single_worker_allows_single(monkeypatch) -> None:
    from app.main import _guard_single_worker

    monkeypatch.setattr(settings, "web_workers", 1)
    monkeypatch.setattr(settings, "app_env", "production")
    _guard_single_worker()


def test_guard_single_worker_rejects_multi_in_production(monkeypatch) -> None:
    from app.main import _guard_single_worker

    monkeypatch.setattr(settings, "web_workers", 4)
    monkeypatch.setattr(settings, "app_env", "production")
    with pytest.raises(RuntimeError):
        _guard_single_worker()


def test_guard_single_worker_warns_multi_in_development(monkeypatch) -> None:
    from app.main import _guard_single_worker

    monkeypatch.setattr(settings, "web_workers", 4)
    monkeypatch.setattr(settings, "app_env", "development")
    _guard_single_worker()
