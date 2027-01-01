"use client";

import { useQuery, type UseQueryOptions } from "@tanstack/react-query";

import { apiGet } from "@/lib/api";
import type { Repository } from "@/lib/types";

export const reposQueryKey = ["repos"] as const;

/**
 * 仓库列表是几乎所有页面的前置数据：共享同一个 query key 与缓存，
 * 与 WorkspaceChatProvider 的 ["repos"] 查询去重，跨路由不再重复请求。
 */
export function useRepos() {
  return useQuery<Repository[]>({
    queryKey: reposQueryKey,
    queryFn: () => apiGet<Repository[]>("/api/repos"),
    staleTime: 60_000,
  });
}

/**
 * 简化只读接口的 useQuery 封装。
 * path 传 null 时查询保持禁用（用于依赖前置数据、尚未确定 id 的场景）。
 */
export function useApiQuery<T>(
  key: readonly unknown[],
  path: string | null,
  options?: Omit<UseQueryOptions<T>, "queryKey" | "queryFn">,
) {
  const { enabled, ...rest } = options ?? {};
  return useQuery<T>({
    queryKey: key,
    queryFn: () => apiGet<T>(path as string),
    ...rest,
    enabled: Boolean(path) && (enabled ?? true),
  });
}
