import asyncio

import pytest

from app.services import scheduler


def test_list_syncable_repo_ids_closes_session_on_error(monkeypatch) -> None:
    class FakeSession:
        def __init__(self) -> None:
            self.closed = False

        def query(self, *_args, **_kwargs):
            raise RuntimeError("db down")

        def close(self) -> None:
            self.closed = True

    session = FakeSession()
    monkeypatch.setattr(scheduler, "SessionLocal", lambda: session)

    with pytest.raises(RuntimeError):
        scheduler._list_syncable_repo_ids()

    assert session.closed is True


def test_list_syncable_repo_ids_returns_ids(monkeypatch) -> None:
    class FakeSession:
        def __init__(self) -> None:
            self.closed = False
            self._result = []

        def query(self, *_args, **_kwargs):
            return self

        def filter(self, *_args, **_kwargs):
            return self

        def all(self):
            return self._result

        def close(self) -> None:
            self.closed = True

    monkeypatch.setattr(scheduler, "SessionLocal", FakeSession)

    assert scheduler._list_syncable_repo_ids() == []


@pytest.mark.asyncio
async def test_run_sync_round_propagates_list_error(monkeypatch) -> None:
    def fake_list_sync() -> list:
        raise RuntimeError("db down")

    monkeypatch.setattr(scheduler, "_list_syncable_repo_ids", fake_list_sync)

    with pytest.raises(RuntimeError):
        await scheduler._run_sync_round()


@pytest.mark.asyncio
async def test_periodic_loop_survives_round_crash(monkeypatch) -> None:
    monkeypatch.setattr(scheduler.settings, "auto_sync_enabled", True)
    rounds = {"count": 0}

    async def fake_run_round() -> None:
        rounds["count"] += 1
        raise RuntimeError("db down")

    monkeypatch.setattr(scheduler, "_run_sync_round", fake_run_round)

    sleep_calls = {"count": 0}

    async def fake_sleep(_seconds: float) -> None:
        sleep_calls["count"] += 1
        if sleep_calls["count"] >= 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(scheduler.asyncio, "sleep", fake_sleep)

    with pytest.raises(asyncio.CancelledError):
        await scheduler.periodic_repo_sync_loop()

    # 第一轮异常被兜底捕获后，循环走到了下一轮 sleep（在 sleep 处才被取消），
    # 说明异常没有让后台任务静默死亡。
    assert rounds["count"] == 1
