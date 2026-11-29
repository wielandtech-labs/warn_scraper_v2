interface PaginationProps {
  total: number;
  limit: number;
  offset: number;
  onPageChange: (newOffset: number) => void;
  /** URL of a page. When set, Prev/Next are real links (crawlers follow
      them; a click still navigates client-side through onPageChange). */
  hrefForPage?: (page: number) => string;
}

export function Pagination({ total, limit, offset, onPageChange, hrefForPage }: PaginationProps) {
  const current = Math.floor(offset / limit) + 1;
  const last = Math.max(1, Math.ceil(total / limit));
  if (last <= 1) return null;

  // A link for an enabled Prev/Next when the list has page URLs; plain
  // clicks stay client-side, modified clicks (new tab) use the href.
  const step = (label: string, page: number, disabled: boolean) =>
    hrefForPage && !disabled ? (
      <a
        className="btn-secondary"
        href={hrefForPage(page)}
        onClick={(e) => {
          if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || e.button !== 0) return;
          e.preventDefault();
          onPageChange((page - 1) * limit);
        }}
      >
        {label}
      </a>
    ) : (
      <button
        className="btn-secondary disabled:cursor-not-allowed disabled:opacity-50"
        disabled={disabled}
        onClick={() => onPageChange((page - 1) * limit)}
      >
        {label}
      </button>
    );

  return (
    <div className="mt-3 flex flex-col gap-2 text-sm text-slate-600 sm:flex-row sm:items-center sm:justify-between dark:text-slate-400">
      <span>
        Page {current} of {last} · {total.toLocaleString()} results
      </span>
      <div className="flex flex-wrap gap-2">
        <button
          className="btn-secondary disabled:cursor-not-allowed disabled:opacity-50"
          disabled={current === 1}
          onClick={() => onPageChange(0)}
        >
          « First
        </button>
        {step("← Prev", current - 1, current === 1)}
        {step("Next →", current + 1, current >= last)}
        <button
          className="btn-secondary disabled:cursor-not-allowed disabled:opacity-50"
          disabled={current >= last}
          onClick={() => onPageChange((last - 1) * limit)}
        >
          Last »
        </button>
      </div>
    </div>
  );
}
