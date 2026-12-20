"""LLMClient 的重试退避、静默降级日志与连接复用测试。"""

import json

import httpx
import pytest

from app.core.config import settings
from app.services.llm.client import LLMClient


def _json_response(payload: dict) -> httpx.Response:
    return httpx.Response(
        200, json={"choices": [{"message": {"content": json.dumps(payload)}}]}
    )


def _mock_async_client(monkeypatch, handle) -> None:
    original = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: original(transport=httpx.MockTransport(handle), **kw),
    )


@pytest.mark.asyncio
async def test_chat_json_retries_on_5xx_then_succeeds(monkeypatch) -> None:
    calls = {"n": 0}

    def handle(request):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(503, json={"error": "unavailable"})
        return _json_response({"ok": True})

    _mock_async_client(monkeypatch, handle)
    monkeypatch.setattr(settings, "llm_api_key", "test-key")
    monkeypatch.setattr(settings, "llm_retry_base_backoff_seconds", 0.0)

    result = await LLMClient().chat_json("sys", {"q": 1})
    assert result == {"ok": True}
    assert calls["n"] == 2


@pytest.mark.asyncio
async def test_chat_json_gives_up_after_retries(monkeypatch) -> None:
    calls = {"n": 0}

    def handle(request):
        calls["n"] += 1
        return httpx.Response(503, json={"error": "unavailable"})

    _mock_async_client(monkeypatch, handle)
    monkeypatch.setattr(settings, "llm_api_key", "test-key")
    monkeypatch.setattr(settings, "llm_retry_base_backoff_seconds", 0.0)
    monkeypatch.setattr(settings, "llm_max_retries", 2)

    result = await LLMClient().chat_json("sys", {"q": 1})
    assert result == {}
    assert calls["n"] == 3  # 1 次初始 + 2 次重试


@pytest.mark.asyncio
async def test_chat_json_no_retry_on_4xx(monkeypatch) -> None:
    calls = {"n": 0}

    def handle(request):
        calls["n"] += 1
        return httpx.Response(400, json={"error": "bad request"})

    _mock_async_client(monkeypatch, handle)
    monkeypatch.setattr(settings, "llm_api_key", "test-key")
    monkeypatch.setattr(settings, "llm_retry_base_backoff_seconds", 0.0)

    result = await LLMClient().chat_json("sys", {"q": 1})
    assert result == {}
    assert calls["n"] == 1  # 4xx 是请求错误，不重试


@pytest.mark.asyncio
async def test_chat_json_reuses_single_client(monkeypatch) -> None:
    created = []

    def handle(request):
        return _json_response({"ok": True})

    original = httpx.AsyncClient

    def factory(**kw):
        client = original(transport=httpx.MockTransport(handle), **kw)
        created.append(client)
        return client

    monkeypatch.setattr(httpx, "AsyncClient", factory)
    monkeypatch.setattr(settings, "llm_api_key", "test-key")

    llm = LLMClient()
    await llm.chat_json("sys", {"a": 1})
    await llm.chat_json("sys", {"a": 2})
    assert len(created) == 1  # 同一实例复用同一连接池
    await llm.aclose()


@pytest.mark.asyncio
async def test_chat_json_logs_failure(monkeypatch, caplog) -> None:
    def handle(request):
        return httpx.Response(500, json={"error": "boom"})

    _mock_async_client(monkeypatch, handle)
    monkeypatch.setattr(settings, "llm_api_key", "test-key")
    monkeypatch.setattr(settings, "llm_retry_base_backoff_seconds", 0.0)

    with caplog.at_level("WARNING"):
        result = await LLMClient().chat_json("sys", {"q": 1})

    assert result == {}
    assert any("chat_json" in message for message in caplog.messages)
