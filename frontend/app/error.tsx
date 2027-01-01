"use client";

import { useEffect } from "react";
import { AlertTriangle, RotateCcw } from "lucide-react";

export default function Error({
  error,
  reset,
}: {
  error: Error & { digest?: string };
  reset: () => void;
}) {
  useEffect(() => {
    console.error(error);
  }, [error]);

  return (
    <div
      role="alert"
      className="mx-auto flex w-full max-w-lg flex-col items-center gap-4 rounded-lg border border-line bg-panel px-6 py-10 text-center"
    >
      <span className="flex h-11 w-11 items-center justify-center rounded-full bg-rose-50 text-rose-600">
        <AlertTriangle className="h-5 w-5" aria-hidden="true" />
      </span>
      <div>
        <h1 className="text-lg font-semibold text-ink">页面出错了</h1>
        <p className="mt-2 break-words text-sm leading-6 text-muted">
          {error.message || "渲染过程中发生未知错误，请重试。"}
        </p>
        {error.digest && (
          <p className="mt-1 font-mono text-xs text-faint">错误编号：{error.digest}</p>
        )}
      </div>
      <button
        type="button"
        onClick={reset}
        className="inline-flex items-center gap-1.5 rounded-md bg-accent px-4 py-2 text-sm font-medium text-accent-ink transition-colors hover:bg-accent-bright"
      >
        <RotateCcw className="h-4 w-4" aria-hidden="true" />
        重试
      </button>
    </div>
  );
}
