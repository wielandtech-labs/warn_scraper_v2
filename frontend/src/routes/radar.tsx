import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { Link, useNavigate, useSearch } from "@tanstack/react-router";
import { useRef } from "react";

import { api } from "../api/client";
import type { CalendarDayOut, RadarCalendarOut } from "../api/types";
import { ClosureBadge } from "../components/ClosureBadge";
import { CompanyLogo } from "../components/CompanyLogo";
import { EstimatedMark } from "../components/EstimatedMark";
import { EMPTY_FILTERS, FilterBar, type FilterValues } from "../components/FilterBar";
import { PageHeader } from "../components/PageHeader";
import { QueryError } from "../components/QueryError";
import { useDocumentTitle } from "../hooks/useDocumentTitle";
import { fmtMonth, fmtNum, fmtRelativeDays } from "../lib/format";

const WEEKDAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
// Employers named in a day's cell; the rest are behind "+N more".
const CELL_EMPLOYERS = 3;

/* A day's background by workers affected, palest first. Fixed bands, so a color
   means the same in every month and under every filter. One red hue (the site's
   "workers" color), kept pale enough that the cell's text stays readable:
   slate-900 / slate-50 on any of them is at least 5.4:1. */
const WORKER_BANDS = [
  { min: 1, label: "1–99", color: "bg-[#fbe0dc] dark:bg-[#40211e]" },
  { min: 100, label: "100–499", color: "bg-[#f6beb6] dark:bg-[#66271f]" },
  { min: 500, label: "500–999", color: "bg-[#ee9a8f] dark:bg-[#8f2a22]" },
  { min: 1000, label: "1,000+", color: "bg-[#e4776b] dark:bg-[#bd3329]" },
] as const;
// A day without a notice, or whose notices give no worker count.
const NO_COUNT = "bg-white dark:bg-slate-900";

const dayColor = (workers: number) =>
  WORKER_BANDS.filter((b) => workers >= b.min).at(-1)?.color ?? NO_COUNT;

const ARROW =
  "inline-flex h-8 w-8 items-center justify-center rounded-full border border-slate-300 text-lg leading-none text-slate-700 hover:bg-slate-100 disabled:opacity-40 disabled:hover:bg-transparent dark:border-slate-700 dark:text-slate-300 dark:hover:bg-slate-800";

const plural = (n: number, word: string) => `${fmtNum(n)} ${word}${n === 1 ? "" : "s"}`;

function fmtUtc(iso: string, options: Intl.DateTimeFormatOptions): string {
  return new Date(`${iso}T00:00:00Z`).toLocaleDateString(undefined, {
    ...options,
    timeZone: "UTC",
  });
}

const fmtDay = (iso: string) => fmtUtc(iso, { weekday: "long", month: "long", day: "numeric" });

/** "2027-01" moved by `delta` months. */
function shiftMonth(month: string, delta: number): string {
  const [y, m] = month.split("-").map(Number);
  return new Date(Date.UTC(y, m - 1 + delta, 1)).toISOString().slice(0, 7);
}

/** The month's dates in whole weeks: null for the days outside the month. */
function monthCells(month: string): (string | null)[] {
  const [y, m] = month.split("-").map(Number);
  const lead = new Date(Date.UTC(y, m - 1, 1)).getUTCDay();
  const length = new Date(Date.UTC(y, m, 0)).getUTCDate();
  return Array.from({ length: Math.ceil((lead + length) / 7) * 7 }, (_, i) => {
    const d = i - lead + 1;
    return d >= 1 && d <= length ? `${month}-${String(d).padStart(2, "0")}` : null;
  });
}

function MonthGrid({
  data,
  selected,
  onSelect,
}: {
  data: RadarCalendarOut;
  selected: string | undefined;
  onSelect: (day: string) => void;
}) {
  const byDate = new Map(data.days.map((d) => [d.date, d]));
  return (
    <div className="overflow-hidden rounded-xl border border-slate-200 bg-slate-200 dark:border-slate-800 dark:bg-slate-800">
      <div aria-hidden className="grid grid-cols-7 gap-px">
        {WEEKDAYS.map((w) => (
          <div
            key={w}
            className="bg-slate-50 py-1.5 text-center text-[0.65rem] font-semibold uppercase tracking-[0.12em] text-slate-500 dark:bg-slate-950 dark:text-slate-400"
          >
            {w}
          </div>
        ))}
      </div>
      <div className="mt-px grid grid-cols-7 gap-px">
        {monthCells(data.month).map((date, i) => {
          if (!date) return <div key={i} className="bg-slate-50 dark:bg-slate-950" />;
          const day = byDate.get(date);
          const number = (
            <span
              className={`inline-flex h-6 min-w-6 items-center justify-center rounded-full text-xs tabular-nums ${
                date === data.today
                  ? "bg-slate-900 font-semibold text-white dark:bg-slate-100 dark:text-slate-900"
                  : day
                    ? ""
                    : "text-slate-500 dark:text-slate-400"
              }`}
            >
              {Number(date.slice(8))}
            </span>
          );
          const cell = "min-h-16 p-1 md:min-h-28 md:p-1.5";
          if (!day)
            return (
              <div key={date} className={`${cell} bg-white dark:bg-slate-900`}>
                {number}
              </div>
            );
          const workers = day.workers > 0 ? fmtNum(day.workers) : "—";
          const more = day.notices.length - CELL_EMPLOYERS;
          return (
            <button
              key={date}
              type="button"
              aria-pressed={date === selected}
              aria-label={`${fmtDay(date)}: ${plural(day.notices.length, "notice")}, ${plural(day.workers, "worker")}`}
              onClick={() => onSelect(date)}
              className={`${cell} ${dayColor(day.workers)} flex min-w-0 flex-col text-left text-slate-900 hover:brightness-95 focus-visible:z-10 dark:text-slate-50 dark:hover:brightness-110 ${
                date === selected
                  ? "z-10 outline outline-2 -outline-offset-2 outline-slate-900 dark:outline-slate-100"
                  : ""
              }`}
            >
              <span className="flex w-full flex-wrap items-center justify-between gap-x-1">
                {number}
                <span className="hidden text-xs font-semibold tabular-nums md:inline">
                  {workers}
                </span>
              </span>
              <span className="mt-0.5 hidden w-full space-y-0.5 text-xs md:block">
                {day.notices.slice(0, CELL_EMPLOYERS).map((n) => (
                  <span key={n.notice_id} className="block truncate">
                    {n.employer}
                  </span>
                ))}
                {more > 0 && <span className="block">+{more} more</span>}
              </span>
              <span className="w-full text-center text-xs font-semibold tabular-nums md:hidden">
                {workers}
              </span>
            </button>
          );
        })}
      </div>
    </div>
  );
}

/** What the day colors mean. */
function WorkersKey() {
  return (
    <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-slate-600 dark:text-slate-400">
      <span className="font-medium">Workers affected that day</span>
      <ul className="flex flex-wrap gap-x-3 gap-y-1">
        {[...WORKER_BANDS, { label: "None reported", color: NO_COUNT }].map((b) => (
          <li key={b.label} className="flex items-center gap-1.5 whitespace-nowrap">
            <span
              aria-hidden
              className={`h-3.5 w-3.5 rounded-sm border border-slate-300 dark:border-slate-700 ${b.color}`}
            />
            {b.label}
          </li>
        ))}
      </ul>
    </div>
  );
}

function DayPanel({ day }: { day: CalendarDayOut }) {
  return (
    <>
      <div className="border-b border-slate-200 px-4 py-3 dark:border-slate-800">
        <h2 className="text-lg font-semibold">{fmtDay(day.date)}</h2>
        <p className="text-xs text-slate-500 dark:text-slate-400">
          {fmtRelativeDays(day.date)} · {plural(day.notices.length, "notice")} ·{" "}
          {plural(day.workers, "worker")}
        </p>
      </div>
      <ul className="divide-y divide-slate-100 xl:max-h-[40rem] xl:overflow-y-auto dark:divide-slate-800">
        {day.notices.map((n) => (
          <li key={n.notice_id}>
            <Link
              to="/notices/$noticeId"
              params={{ noticeId: n.notice_id }}
              className="flex items-center gap-3 px-4 py-2.5 hover:bg-slate-50 dark:hover:bg-slate-800/50"
            >
              <CompanyLogo
                name={n.employer}
                companyId={n.company_id}
                hasLogo={n.has_logo}
                size={28}
              />
              <span className="min-w-0 flex-1">
                <span className="block text-sm font-medium text-slate-900 dark:text-slate-100">
                  {n.employer} <ClosureBadge category={n.closure_category} />
                </span>
                <span className="block truncate text-xs text-slate-500 dark:text-slate-400">
                  {n.city || n.county ? `${n.city || n.county}, ${n.state}` : n.state}
                  {n.effective_date_estimated && (
                    <>
                      {" · date"}
                      <EstimatedMark />
                    </>
                  )}
                </span>
              </span>
              <span className="shrink-0 text-sm font-semibold tabular-nums">
                {fmtNum(n.layoff_count)}
              </span>
            </Link>
          </li>
        ))}
      </ul>
    </>
  );
}

export function RadarPage() {
  useDocumentTitle("Upcoming layoffs calendar — WARN Index");
  const navigate = useNavigate({ from: "/radar" });
  const { month, day, ...filters } = useSearch({ from: "/radar" });
  const panelRef = useRef<HTMLDivElement>(null);

  // Clamped so a mangled link shows a calendar instead of a 422 error.
  const minLayoffs = Math.max(0, Math.round(filters.min_layoffs ?? 0)) || undefined;
  const apiParams = { ...filters, min_layoffs: minLayoffs, month };
  const query = useQuery({
    queryKey: ["radar-calendar", apiParams],
    queryFn: () => api.radarCalendar(apiParams),
    placeholderData: keepPreviousData, // no flash to empty between months
  });
  const industriesQuery = useQuery({
    queryKey: ["stats", "industries"],
    queryFn: () => api.statsIndustries(),
  });

  const handleFilterChange = (next: FilterValues, opts?: { replace?: boolean }) =>
    navigate({ search: (prev) => ({ ...prev, ...next }), replace: opts?.replace });
  const goToMonth = (m: string) =>
    navigate({ search: (prev) => ({ ...prev, month: m, day: undefined }) });

  const data = query.data;
  // The day asked for, else the next one with a notice, else the month's last.
  const selected =
    data &&
    (data.days.find((d) => d.date === day) ??
      data.days.find((d) => d.date >= data.today) ??
      data.days.at(-1));
  const thisMonth = data?.today.slice(0, 7);
  const lastMonth = data?.months.at(-1)?.month;

  const selectDay = async (date: string) => {
    await navigate({
      search: (prev) => ({ ...prev, day: date }),
      replace: true,
      resetScroll: false,
    });
    // Below xl the panel sits under the grid, possibly off screen.
    panelRef.current?.scrollIntoView({ block: "nearest" });
  };

  return (
    <div className="space-y-4">
      <PageHeader
        kicker="Upcoming"
        title="Layoff radar"
        lede="Employers usually have to announce a large layoff at least 60 days ahead. This calendar shows each one on the day it takes effect."
        aside={
          data && (
            <div className="sm:text-right">
              <div className="font-display text-3xl font-semibold tabular-nums">
                {fmtNum(data.upcoming_workers)}
              </div>
              <div className="text-xs text-slate-500 dark:text-slate-400">
                workers in {plural(data.upcoming_notices, "upcoming notice")}
              </div>
            </div>
          )
        }
      />

      <FilterBar
        values={filters}
        onChange={handleFilterChange}
        showEmployer={false}
        showDates={false}
        industries={industriesQuery.data}
      />

      {query.isLoading && (
        <div className="h-[36rem] animate-pulse rounded-xl bg-slate-100 dark:bg-slate-800" />
      )}
      {query.isError && (
        <QueryError message="Error loading the radar." onRetry={() => query.refetch()} />
      )}
      {data && thisMonth && lastMonth && (
        <>
          <div className="flex flex-wrap items-center gap-x-4 gap-y-3">
            <div className="flex items-center gap-2">
              <button
                type="button"
                aria-label="Previous month"
                className={ARROW}
                disabled={data.month <= thisMonth}
                onClick={() => goToMonth(shiftMonth(data.month, -1))}
              >
                ‹
              </button>
              <button
                type="button"
                aria-label="Next month"
                className={ARROW}
                disabled={data.month >= lastMonth}
                onClick={() => goToMonth(shiftMonth(data.month, 1))}
              >
                ›
              </button>
              <h2 className="ml-1 text-xl font-semibold" aria-live="polite">
                {fmtUtc(`${data.month}-01`, { month: "long", year: "numeric" })}
              </h2>
            </div>
            {/* Months with a notice: most of the later ones have none. */}
            <div
              role="group"
              aria-label="Months with upcoming layoffs"
              className="flex flex-wrap gap-1.5"
            >
              {data.months.map((m) => (
                <button
                  key={m.month}
                  type="button"
                  aria-pressed={m.month === data.month}
                  title={`${plural(m.notices, "notice")}, ${plural(m.workers, "worker")}`}
                  onClick={() => goToMonth(m.month)}
                  className={`rounded-full border px-2.5 py-0.5 text-xs font-medium transition-colors ${
                    m.month === data.month
                      ? "border-slate-900 bg-slate-900 text-white dark:border-slate-100 dark:bg-slate-100 dark:text-slate-900"
                      : "border-slate-300 text-slate-600 hover:bg-slate-100 dark:border-slate-700 dark:text-slate-400 dark:hover:bg-slate-800"
                  }`}
                >
                  {fmtMonth(m.month)}{" "}
                  <span className="tabular-nums opacity-70">{fmtNum(m.notices)}</span>
                </button>
              ))}
            </div>
          </div>

          <WorkersKey />

          <div
            className={`grid items-start gap-4 transition-opacity xl:grid-cols-[minmax(0,1fr)_20rem] ${
              query.isPlaceholderData ? "opacity-60" : ""
            }`}
          >
            <MonthGrid data={data} selected={selected?.date} onSelect={selectDay} />
            <div ref={panelRef} className="card scroll-mt-20 overflow-hidden !p-0">
              {selected ? (
                <DayPanel key={selected.date} day={selected} />
              ) : (
                <div className="p-5 text-center text-sm text-slate-600 dark:text-slate-400">
                  <p>No layoffs take effect this month with these filters.</p>
                  {Object.values(filters).some(Boolean) && (
                    <button
                      type="button"
                      className="btn-secondary mt-3"
                      onClick={() => handleFilterChange(EMPTY_FILTERS)}
                    >
                      Clear all filters
                    </button>
                  )}
                </div>
              )}
            </div>
          </div>

          <p className="text-xs text-slate-500 dark:text-slate-400">
            Workers in a layoff filed more than once count once, so a day can total less than its
            notices. Plans change: employers can postpone or cancel, and not every state publishes
            the update. Notices without an effective date, and ones marked rescinded, are not shown.
          </p>
        </>
      )}
    </div>
  );
}
