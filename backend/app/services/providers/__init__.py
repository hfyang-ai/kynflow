"""Provider 抽象层。

注意：这里只 re-export 无依赖的 ``base`` 模块，避免与 ``github`` 包形成循环
import（``github/client.py`` 依赖 ``providers.base``，而 ``registry`` 又依赖
``github``）。工厂 ``get_provider`` 请从 ``app.services.providers.registry`` 显式导入。
"""

from app.services.providers.base import (
    BaseApiClient,
    PaginatedItems,
    ProviderClient,
    ProviderRateLimitError,
)

__all__ = [
    "BaseApiClient",
    "PaginatedItems",
    "ProviderClient",
    "ProviderRateLimitError",
]
