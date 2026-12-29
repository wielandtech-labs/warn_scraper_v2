import { useState, type ReactNode } from "react";
import { useQuery } from "@tanstack/react-query";

import { api } from "../api/client";
import type { EstimateCheck } from "../api/types";
import { fmtDate, fmtMonth, fmtNum } from "../lib/format";
import { QueryError } from "./QueryError";

/** How one edition's job-loss estimates compare with what was recorded. */
function EstimateTable({ points }: { points: EstimateCheck[] }) {
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-sm">
        <thead>
          <tr className="border-b border-slate-200 text-left text-xs text-slate-500 dark:border-slate-700 dark:text-slate-400">
            <th className="py-1.5 pr-3 font-medium">Month</th>
            <th className="py-1.5 pr-3 text-right font-medium">Estimated workers (80% range)</th>
            <th className="py-1.5 pr-3 text-right font-medium">Recorded so far</th>
            <th className="py-1.5 font-medium">Result</th>
          </tr>
        </thead>
        <tbody>
          {points.map((p) => (
            <tr key={p.month} className="border-b border-slate-100 last:border-0 dark:border-slate-800">
              <td className="py-1.5 pr-3">{fmtMonth(p.month)}</td>
              <td className="py-1.5 pr-3 text-right tabular-nums">
                {fmtNum(p.layoff_total)}{" "}
                <span className="text-slate-500 dark:text-slate-400">
                  ({fmtNum(p.layoff_total_lo)}–{fmtNum(p.layoff_total_hi)})
                </span>
              </td>
              <td className="py-1.5 pr-3 text-right tabular-nums">{fmtNum(p.actual_layoff_total)}</td>
              <td className="py-1.5">
                {p.actual_layoff_total === null
                  ? "Month not over"
                  : p.layoffs_in_range
                    ? "In range"
                    : p.actual_layoff_total > p.layoff_total_hi
                      ? "Above range"
                      : "Below range"}
                {p.status === "preliminary" && (
                  <span className="text-slate-500 dark:text-slate-400"> (preliminary)</span>
                )}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function ForecastRecord({ state, edition }: { state: string; edition: string }) {
  const record = useQuery({
    queryKey: ["report", state, "forecast-record"],
    queryFn: () => api.getForecastRecord(state),
  });
  if (!record.data) return null;
  const { editions, rebuilt, settled, in_range, settled_after_days } = record.data;
  const points = editions.find((e) => e.published_on === edition)?.points ?? [];
  const started = points.some((p) => p.actual_layoff_total !== null);
  if (!started && settled === 0 && rebuilt.length === 0) return null;
  return (
    <section className="mt-6 space-y-2 border-t border-slate-200 pt-4 dark:border-slate-700">
      <h3 className="font-semibold">How our estimates turned out</h3>
      {settled > 0 && (
        <p className="text-sm">
          Across all reports, {in_range} of {settled} settled monthly job-loss estimates fell inside
          their 80% range.
        </p>
      )}
      {started && <EstimateTable points={points} />}
      {rebuilt.length > 0 && (
        <details className="text-sm">
          <summary className="cursor-pointer font-medium">
            Weekly forecasts with no written report ({rebuilt.length})
          </summary>
          <p className="mt-2 text-xs text-slate-500 dark:text-slate-400">
            We recalculated these from database backups of each date. They were never part of a
            published report, so they are not in the tally of settled estimates.
          </p>
          {rebuilt.map((r) => (
            <div key={r.as_of} className="mt-3">
              <h4 className="font-medium">{fmtDate(r.as_of)}</h4>
              <EstimateTable points={r.points} />
            </div>
          ))}
        </details>
      )}
      <p className="text-xs text-slate-500 dark:text-slate-400">
        Recorded figures are today’s counts. States post notices late, so a month stays preliminary
        until {settled_after_days} days after it ends. A gap in our collection from a state also lowers
        its count.
      </p>
    </section>
  );
}

/**
 * A report with a control to step back through its past editions. The page
 * keeps loading the current edition itself (`latest`); only past ones are
 * fetched here. `path` is a state code, "US" or "industries/<sector>";
 * industry reports carry no estimates, so they get no record.
 */
export function ReportEditions({
  path,
  latest,
  children,
}: {
  path: string;
  latest: string;
  children: (markdown: string) => ReactNode;
}) {
  const [picked, setPicked] = useState<string | null>(null);
  const editions = useQuery({
    queryKey: ["report", path, "editions"],
    queryFn: () => api.listReportEditions(path),
  });
  const dates = editions.data ?? [];
  const index = picked === null ? 0 : Math.max(0, dates.indexOf(picked));
  const isPast = index > 0;
  const past = useQuery({
    queryKey: ["report", path, "edition", dates[index]],
    queryFn: () =>
      path.startsWith("industries/")
        ? api.getIndustryReport(path.slice("industries/".length), dates[index])
        : api.getReport(path, dates[index]),
    enabled: isPast,
    // Keep a report mounted while the next one loads, so an expanded one
    // stays expanded.
    placeholderData: (previous) => previous ?? latest,
  });

  const button =
    "rounded-lg border border-slate-300 px-2.5 py-1 text-xs font-semibold text-slate-700 hover:bg-slate-50 disabled:opacity-40 dark:border-slate-700 dark:text-slate-200 dark:hover:bg-slate-800";
  return (
    <>
      {dates.length > 1 && (
        <div className="mb-4 flex flex-wrap items-center gap-2">
          <button
            type="button"
            className={button}
            disabled={index === dates.length - 1}
            onClick={() => setPicked(dates[index + 1])}
          >
            ← Older
          </button>
          <select
            aria-label="Report edition"
            className="rounded-lg border border-slate-300 bg-white px-2 py-1 text-xs dark:border-slate-700 dark:bg-slate-900"
            value={dates[index]}
            onChange={(e) => setPicked(e.target.value)}
          >
            {dates.map((d, i) => (
              <option key={d} value={d}>
                {fmtDate(d)}
                {i === 0 ? " (latest)" : ""}
              </option>
            ))}
          </select>
          <button
            type="button"
            className={button}
            disabled={!isPast}
            onClick={() => setPicked(dates[index - 1])}
          >
            Newer →
          </button>
          {isPast && (
            <span className="text-xs text-slate-500 dark:text-slate-400">
              Past edition: figures are as first published.
            </span>
          )}
        </div>
      )}
      {isPast && past.isError ? (
        <QueryError message="Error loading this edition." onRetry={() => past.refetch()} />
      ) : (
        <div className={isPast && past.isPlaceholderData ? "opacity-40" : ""}>
          {children(isPast ? (past.data ?? latest) : latest)}
        </div>
      )}
      {dates.length > 0 && !path.startsWith("industries/") && (
        <ForecastRecord state={path} edition={dates[index]} />
      )}
    </>
  );
}
