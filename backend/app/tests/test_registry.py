"""registry 的进程级 ProviderClient 缓存与关闭测试。"""

import pytest

from app.services.providers.registry import (
    _provider_cache,
    aclose_provider_cache,
    get_provider,
)


@pytest.fixture(autouse=True)
def _clear_provider_cache():
    _provider_cache.clear()
    yield
    _provider_cache.clear()


def test_get_provider_caches_by_key() -> None:
    first = get_provider("github")
    assert get_provider("github") is first

    # 不同 token 视为不同客户端（不同凭证/连接池）。
    with_token = get_provider("github", token="tok")
    assert with_token is not first
    assert get_provider("github", token="tok") is with_token


@pytest.mark.asyncio
async def test_aclose_provider_cache_closes_and_clears() -> None:
    client = get_provider("github")
    # 触发底层惰性 HTTP 客户端创建（GitHubProvider -> GitHubClient -> AsyncClient）。
    client._client._http()
    assert client._client._client is not None

    await aclose_provider_cache()

    assert client._client._client is None  # 已关闭
    # 缓存清空后再次获取是全新实例。
    assert get_provider("github") is not client
