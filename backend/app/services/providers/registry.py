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


def get_provider(
    provider: str, token: str | None = None, base_url: str | None = None
) -> ProviderClient:
    """按 provider 名构建客户端。未注册的平台抛 ``ValueError``。"""
    cls = _PROVIDER_CLASSES.get(provider)
    if cls is None:
        raise ValueError(f"Unsupported git provider: {provider!r}")
    return cls(token, base_url)
