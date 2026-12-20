"""Provider 工厂与注册表。

新增异构平台只需：实现 ``ProviderClient``，然后在此处注册 provider 名。
"""

from app.services.providers.base import ProviderClient
from app.services.providers.gitee import GiteeProvider
from app.services.providers.github import GitHubProvider
from app.services.providers.gitlab import GitLabProvider

# provider 名 -> 客户端类。github_compatible 复用 GitHub 客户端（改 base_url）。
_PROVIDER_CLASSES: dict[str, type[ProviderClient]] = {
    "github": GitHubProvider,
    "github_compatible": GitHubProvider,
    "gitlab": GitLabProvider,
    "gitee": GiteeProvider,
}

# 支持真实同步的平台集合（scheduler / connect 用它做筛选）。
SUPPORTED_SYNC_PROVIDERS = list(_PROVIDER_CLASSES)

# 进程级缓存：按 (provider, token, base_url) 复用 ProviderClient 实例，
# 让一次 sync 内的多次请求共享同一个底层 HTTP 连接池（避免每次请求新建连接）。
_provider_cache: dict[tuple[str, str | None, str | None], ProviderClient] = {}


def get_provider(
    provider: str, token: str | None = None, base_url: str | None = None
) -> ProviderClient:
    """按 provider 名返回客户端（进程级缓存）。未注册的平台抛 ``ValueError``。"""
    key = (provider, token, base_url)
    cached = _provider_cache.get(key)
    if cached is not None:
        return cached
    cls = _PROVIDER_CLASSES.get(provider)
    if cls is None:
        raise ValueError(f"Unsupported git provider: {provider!r}")
    client = cls(token, base_url)
    _provider_cache[key] = client
    return client


async def aclose_provider_cache() -> None:
    """关闭所有缓存 ProviderClient 持有的 HTTP 客户端（供应用 shutdown 调用）。"""
    for client in _provider_cache.values():
        close = getattr(client, "aclose", None)
        if close is not None:
            await close()
    _provider_cache.clear()
