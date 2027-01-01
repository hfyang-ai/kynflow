export default function Loading() {
  return (
    <div
      role="status"
      aria-busy="true"
      aria-live="polite"
      className="mx-auto w-full max-w-[1500px] px-2 py-3"
    >
      <span className="sr-only">页面加载中…</span>
      <div className="mb-6 flex flex-col gap-2 border-b border-line pb-5">
        <div className="h-8 w-48 animate-pulse rounded-md bg-panel-3" />
        <div className="h-4 w-96 max-w-full animate-pulse rounded-sm bg-panel-3" />
      </div>
      <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
        {Array.from({ length: 6 }).map((_, index) => (
          <div
            key={index}
            className="h-28 animate-pulse rounded-md border border-line bg-panel"
          />
        ))}
      </div>
    </div>
  );
}
