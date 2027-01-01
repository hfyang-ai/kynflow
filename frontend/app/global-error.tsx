"use client";

import { useEffect } from "react";

// 根布局自身崩溃时的兜底：此时全局样式可能已丢失，使用内联样式保证可读。
export default function GlobalError({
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
    <html lang="zh-CN">
      <body
        style={{
          margin: 0,
          minHeight: "100vh",
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          background: "#f7f8f6",
          color: "#17201a",
          fontFamily: "system-ui, -apple-system, sans-serif",
        }}
      >
        <div style={{ maxWidth: 420, padding: 24, textAlign: "center" }}>
          <h1 style={{ fontSize: 18, fontWeight: 600, margin: 0 }}>应用出错了</h1>
          <p style={{ marginTop: 10, fontSize: 14, lineHeight: 1.6, color: "#5f6b63" }}>
            {error.message || "页面无法加载，请重试。"}
          </p>
          <button
            type="button"
            onClick={reset}
            style={{
              marginTop: 18,
              padding: "8px 16px",
              borderRadius: 6,
              border: "none",
              background: "#166534",
              color: "#ffffff",
              fontSize: 14,
              cursor: "pointer",
            }}
          >
            重试
          </button>
        </div>
      </body>
    </html>
  );
}
