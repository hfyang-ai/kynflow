import asyncio
import json
import logging
import random
from collections.abc import AsyncIterator
from typing import Any

import httpx

from app.core.config import settings
from app.services.context_compression import prompt_cache_model_kwargs

logger = logging.getLogger(__name__)

# 可重试的瞬时错误：429 限流 + 5xx 服务端错误。其余 4xx 是请求本身的问题，不重试。
_RETRYABLE_STATUS = {429, 500, 502, 503, 504}


class LLMClient:
    def __init__(
        self,
        *,
        json_timeout_seconds: float = 60,
        json_max_tokens: int | None = None,
        json_fast_review: bool = False,
    ) -> None:
        self.base_url = settings.llm_base_url.rstrip("/")
        self.api_key = settings.llm_api_key
        self.model = settings.llm_model
        self.json_timeout_seconds = json_timeout_seconds
        self.json_max_tokens = json_max_tokens
        self.json_fast_review = json_fast_review
        self._client: httpx.AsyncClient | None = None

    def _http(self) -> httpx.AsyncClient:
        """惰性创建并复用 AsyncClient，避免每个请求新建连接池。"""
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=60)
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}"}

    async def _backoff(self, attempt: int, reason: str) -> None:
        delay = settings.llm_retry_base_backoff_seconds * (2**attempt) + random.uniform(
            0, 0.1
        )
        logger.warning(
            "LLM 请求失败（%s），%.2fs 后重试（第 %d/%d 次）",
            reason,
            delay,
            attempt + 1,
            settings.llm_max_retries,
        )
        await asyncio.sleep(delay)

    async def _post(self, payload: dict[str, Any], *, timeout: float) -> httpx.Response:
        """POST /chat/completions，对瞬时错误有限重试，最终失败向上抛异常。"""
        last_exc: Exception | None = None
        for attempt in range(settings.llm_max_retries + 1):
            try:
                response = await self._http().post(
                    f"{self.base_url}/chat/completions",
                    headers=self._headers(),
                    json=payload,
                    timeout=timeout,
                )
            except httpx.TransportError as exc:
                last_exc = exc
                if attempt < settings.llm_max_retries:
                    await self._backoff(attempt, type(exc).__name__)
                    continue
                raise
            if response.status_code in _RETRYABLE_STATUS and attempt < settings.llm_max_retries:
                await self._backoff(attempt, f"HTTP {response.status_code}")
                continue
            return response
        # 循环结束前总会 return 或 raise；此处仅为类型收口。
        raise last_exc  # pragma: no cover

    async def _stream_response(self, payload: dict[str, Any]) -> httpx.Response:
        """发起流式请求，在读取正文前对瞬时错误有限重试，返回就绪的响应。"""
        last_exc: Exception | None = None
        for attempt in range(settings.llm_max_retries + 1):
            try:
                request = self._http().build_request(
                    "POST",
                    f"{self.base_url}/chat/completions",
                    headers=self._headers(),
                    json=payload,
                )
                response = await self._http().send(request, stream=True)
            except httpx.TransportError as exc:
                last_exc = exc
                if attempt < settings.llm_max_retries:
                    await self._backoff(attempt, type(exc).__name__)
                    continue
                raise
            if response.status_code in _RETRYABLE_STATUS and attempt < settings.llm_max_retries:
                await response.aclose()
                await self._backoff(attempt, f"HTTP {response.status_code}")
                continue
            return response
        raise last_exc  # pragma: no cover

    async def chat_json(
        self, system_prompt: str, user_payload: dict[str, Any]
    ) -> dict[str, Any]:
        if not self.api_key:
            return {}

        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {
                    "role": "user",
                    "content": json.dumps(user_payload, ensure_ascii=False),
                },
            ],
            "response_format": {"type": "json_object"},
        }
        payload.update(prompt_cache_model_kwargs())
        if self.json_max_tokens is not None:
            payload["max_tokens"] = self.json_max_tokens
        if self.json_fast_review:
            from urllib.parse import urlsplit

            if urlsplit(
                self.base_url
            ).hostname == "api.deepseek.com" and self.model.startswith("deepseek"):
                payload["thinking"] = {"type": "disabled"}
        try:
            response = await self._post(payload, timeout=self.json_timeout_seconds)
            response.raise_for_status()
            content = response.json()["choices"][0]["message"]["content"]
            return json.loads(content)
        except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as exc:
            logger.warning("LLM chat_json 调用失败，降级返回空 dict：%s", exc)
            return {}

    async def chat_text(self, system_prompt: str, user_message: str) -> str:
        if not self.api_key:
            return ""

        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_message},
            ],
        }
        payload.update(prompt_cache_model_kwargs())
        try:
            response = await self._post(payload, timeout=60)
            response.raise_for_status()
            return str(response.json()["choices"][0]["message"].get("content") or "")
        except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as exc:
            logger.warning("LLM chat_text 调用失败，降级返回空串：%s", exc)
            return ""

    async def chat_text_stream(
        self, system_prompt: str, messages: list[dict[str, str]]
    ) -> AsyncIterator[str]:
        if not self.api_key:
            return

        payload_messages = [{"role": "system", "content": system_prompt}, *messages]
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": payload_messages,
            "stream": True,
        }
        payload.update(prompt_cache_model_kwargs())
        response: httpx.Response | None = None
        try:
            response = await self._stream_response(payload)
            response.raise_for_status()
            async for line in response.aiter_lines():
                if not line.startswith("data: "):
                    continue
                data = line.removeprefix("data: ").strip()
                if data == "[DONE]":
                    break
                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError:
                    continue
                delta = chunk.get("choices", [{}])[0].get("delta", {})
                content = delta.get("content")
                if content:
                    yield str(content)
        except httpx.HTTPStatusError as exc:
            logger.warning("LLM 流式请求失败：%s", exc)
            return
        finally:
            if response is not None:
                await response.aclose()
