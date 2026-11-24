"""Provider 抽象层：统一多 Git 托管平台的同步能力。

设计分层：

- 传输层（``BaseApiClient``）：沉淀各平台共用的 HTTP / 分页 / 限流 / 错误处理，
  子类通过三个钩子（``_headers`` / ``_auth_params`` / ``_next_page_url`` /
  ``_raise_for_status``）适配不同平台的认证与分页协议。
- 业务层（``ProviderClient``）：定义「仓库同步所需数据源」的统一接口，
  每个平台实现把原生 payload **规范化**成与 GitHub 对齐的结构（字段名与语义
  见 ``repos_sync`` 的字段提取逻辑），使上层无需感知平台差异。
"""

from abc import ABC, abstractmethod
from collections.abc import Callable
from typing import Any

import httpx


class ProviderRateLimitError(Exception):
    retry_after_seconds: int | None = None

    def __init__(self, message: str, *, retry_after_seconds: int | None = None) -> None:
        super().__init__(message)
        if retry_after_seconds is not None:
            self.retry_after_seconds = retry_after_seconds


class PaginatedItems(list[dict]):
    """List-compatible result with coverage information for repository sync."""

    def __init__(self, items: list[dict], *, complete: bool, pages: int) -> None:
        super().__init__(items)
        self.complete = complete
        self.pages = pages


class BaseApiClient:
    """共享的 HTTP 传输层：认证、分页、限流、错误处理。

    子类通过以下钩子适配不同平台：

    - ``_headers``：认证 / 内容协商请求头；
    - ``_auth_params``：需要拼进 query 的认证参数（如 Gitee 的 ``access_token``）；
    - ``_next_page_url``：分页游标解析，返回下一页完整 URL 或 ``None``；
    - ``_raise_for_status``：把限流翻译成 ``ProviderRateLimitError``。
    """

    def __init__(self, token: str | None = None, base_url: str | None = None) -> None:
        self.token = token
        self.base_url = (base_url or "").rstrip("/")

    # ---- 子类钩子 ----
    def _headers(self) -> dict[str, str]:
        return {}

    def _auth_params(self) -> dict[str, str]:
        return {}

    def _next_page_url(
        self, response: httpx.Response, current_url: str, query: dict[str, Any] | None
    ) -> str | None:
        return None

    def _raise_for_status(self, response: httpx.Response) -> None:
        response.raise_for_status()

    # ---- 通用 HTTP ----
    def _merged_params(self, params: dict[str, Any] | None) -> dict[str, Any] | None:
        auth = self._auth_params()
        if not auth:
            return params
        merged = dict(params or {})
        merged.update(auth)
        return merged

    async def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
            response = await client.get(
                f"{self.base_url}{path}",
                headers=self._headers(),
                params=self._merged_params(params),
            )
            self._raise_for_status(response)
            return response.json()

    async def get_paginated(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        item_key: str | None = None,
        limit: int | None = None,
        include: Callable[[dict], bool] | None = None,
    ) -> PaginatedItems:
        if limit is not None and limit < 1:
            raise ValueError("limit must be positive or None")
        query = dict(params or {})
        query["per_page"] = min(limit or 100, 100)
        url = f"{self.base_url}{path}"
        items: list[dict] = []
        visited: set[str] = set()
        pages = 0
        async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
            while url:
                if url in visited:
                    raise ValueError("pagination returned a repeated next page")
                # 绝不把仓库 token 转发到不同 API 源。
                if (
                    httpx.URL(url).scheme != httpx.URL(self.base_url).scheme
                    or httpx.URL(url).netloc != httpx.URL(self.base_url).netloc
                ):
                    raise ValueError("pagination returned a different API origin")
                visited.add(url)
                # 首页把认证参数拼进 query；后续页的 next_url 由子类负责带上认证。
                request_params = (
                    self._merged_params(query) if query is not None else None
                )
                response = await client.get(
                    url, headers=self._headers(), params=request_params
                )
                self._raise_for_status(response)
                payload = response.json()
                batch = (
                    payload.get(item_key)
                    if item_key and isinstance(payload, dict)
                    else payload
                )
                if not isinstance(batch, list) or any(
                    not isinstance(item, dict) for item in batch
                ):
                    raise ValueError("list response has an unexpected shape")
                pages += 1
                accepted = [item for item in batch if include is None or include(item)]
                next_url = self._next_page_url(response, url, query)
                if limit is not None and len(items) + len(accepted) >= limit:
                    remaining = limit - len(items)
                    items.extend(accepted[:remaining])
                    return PaginatedItems(
                        items,
                        complete=not next_url and len(accepted) <= remaining,
                        pages=pages,
                    )
                items.extend(accepted)
                url = str(response.url.join(next_url)) if next_url else ""
                query = None
        return PaginatedItems(items, complete=True, pages=pages)

    async def get_bytes(self, path: str, params: dict[str, Any] | None = None) -> bytes:
        async with httpx.AsyncClient(timeout=60, follow_redirects=True) as client:
            response = await client.get(
                f"{self.base_url}{path}",
                headers=self._headers(),
                params=self._merged_params(params),
            )
            self._raise_for_status(response)
            return response.content

    async def post(self, path: str, payload: dict[str, Any] | None = None) -> Any:
        async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
            response = await client.post(
                f"{self.base_url}{path}",
                headers=self._headers(),
                json=payload,
                params=self._auth_params() or None,
            )
            self._raise_for_status(response)
            return response.json()

    async def patch(self, path: str, payload: dict[str, Any] | None = None) -> Any:
        async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
            response = await client.patch(
                f"{self.base_url}{path}",
                headers=self._headers(),
                json=payload,
                params=self._auth_params() or None,
            )
            self._raise_for_status(response)
            return response.json()


class ProviderClient(ABC):
    """统一数据源接口。

    所有方法返回「规范化结构」，字段名与语义对齐 GitHub（见 ``repos_sync``），
    使上层无需感知平台差异。新增异构平台时实现本接口并在 ``registry`` 注册即可。
    """

    provider_name: str = ""
    # 该平台尚未支持的数据源（如 Gitee 的 CI），同步时会被标记为 unsupported 而非空。
    unsupported_sources: frozenset[str] = frozenset()

    @abstractmethod
    async def get_repo(self, owner: str, repo: str) -> dict[str, Any]:
        """返回含 ``id`` / ``description`` / ``default_branch`` / ``clone_url`` 的信息。"""

    @abstractmethod
    async def list_issues(
        self, owner: str, repo: str, *, limit: int | None = None
    ) -> PaginatedItems: ...

    @abstractmethod
    async def list_merge_requests(
        self, owner: str, repo: str, *, limit: int | None = None
    ) -> PaginatedItems: ...

    @abstractmethod
    async def list_merge_request_files(
        self, owner: str, repo: str, number: int
    ) -> PaginatedItems: ...

    @abstractmethod
    async def list_merge_request_comments(
        self, owner: str, repo: str, number: int
    ) -> PaginatedItems: ...

    @abstractmethod
    async def list_workflow_runs(
        self, owner: str, repo: str, *, limit: int | None = None
    ) -> PaginatedItems: ...

    @abstractmethod
    async def list_workflow_run_jobs(
        self, owner: str, repo: str, run_id: int
    ) -> PaginatedItems: ...

    @abstractmethod
    async def get_workflow_run_logs(
        self, owner: str, repo: str, run_id: int, max_chars: int = 80000
    ) -> str: ...
