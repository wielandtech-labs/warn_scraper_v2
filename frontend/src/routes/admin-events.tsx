import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";

import { api } from "../api/client";
import type { EventOverrideAction } from "../api/types";
import { useAuth } from "../hooks/useAuth";
import { useDocumentTitle } from "../hooks/useDocumentTitle";
import { fmtDate, fmtNum } from "../lib/format";

// Admin-only: review the notices the count rule grouped with an earlier one
// (warn_v2.pipeline.events). Confirm a restatement, or split a real repeat
// layoff back out. Force-join covers restatements the rules missed. Every
// decision is an override the nightly regroup re-applies.
const PAGE = 100;

export function AdminEventsPage() {
  useDocumentTitle("Review layoff grouping — WARN Index");
  const auth = useAuth();
  const queryClient = useQueryClient();
  const [state, setState] = useState("");
  const [message, setMessage] = useState<string | null>(null);
  const [joinNotice, setJoinNotice] = useState("");
  const [joinTarget, setJoinTarget] = useState("");

  const isAdmin = auth.data?.role === "admin";
  // Filter only on a whole state code; one letter is still being typed.
  const stateFilter = state.length === 2 ? state : undefined;
  const queue = useQuery({
    queryKey: ["admin", "events", "review", stateFilter],
    // One past the page, to tell "100" from "more than 100".
    queryFn: () => api.adminEventReview({ state: stateFilter, limit: PAGE + 1 }),
    enabled: isAdmin,
  });

  const decide = useMutation({
    mutationFn: (v: { noticeId: string; action: EventOverrideAction; target?: string }) =>
      api.adminSetEventOverride(v.noticeId, {
        action: v.action,
        target_notice_id: v.target,
      }),
    onSuccess: async (event, v) => {
      setMessage(
        `${v.action === "confirm" ? "Confirmed" : v.action === "split" ? "Split" : "Joined"}: ` +
          `its event now has ${event.notice_count} filing(s), ${fmtNum(event.counted_layoffs)} workers.`,
      );
      if (v.action === "join") {
        setJoinNotice("");
        setJoinTarget("");
      }
      // The queue, and every notice page and total of the regrouped state.
      await Promise.all(
        ["admin", "notice", "notices", "stats", "company"].map((k) =>
          queryClient.invalidateQueries({ queryKey: [k] }),
        ),
      );
    },
    onError: (e) => setMessage(`Failed: ${(e as Error).message}`),
  });

  if (auth.isLoading) return null;
  if (!isAdmin) {
    return <div className="card text-red-600 dark:text-red-400">Admin access required.</div>;
  }

  const items = (queue.data ?? []).slice(0, PAGE);
  const more = (queue.data?.length ?? 0) > PAGE;

  return (
    <div className="space-y-4">
      <div className="card space-y-3">
        <div className="flex items-baseline justify-between gap-3">
          <h1 className="text-2xl font-semibold">Review layoff grouping</h1>
          <Link to="/admin/companies" className="text-sm text-sky-700 hover:underline dark:text-sky-400">
            Merge companies →
          </Link>
        </div>
        <p className="text-sm text-slate-600 dark:text-slate-400">
          Notices the count rule grouped with an earlier filing (same employer and city, within
          180 days, counts within 15%), most workers removed from totals first. <b>Confirm</b> a
          restatement or <b>split</b> a real repeat layoff. Amendments the state marked itself are
          not listed. Decisions survive the nightly regroup.
        </p>
        <div className="flex flex-wrap items-center gap-2">
          <input
            value={state}
            onChange={(e) => setState(e.target.value.toUpperCase().slice(0, 2))}
            placeholder="State (all)"
            aria-label="State"
            className="w-28 rounded-md border border-slate-300 bg-white px-3 py-1.5 text-sm dark:border-slate-700 dark:bg-slate-900"
          />
          {queue.data && (
            <span className="text-sm text-slate-500 dark:text-slate-400">
              {more ? `${PAGE}+` : items.length} to review
            </span>
          )}
        </div>
        {queue.isError && (
          <div className="text-sm text-red-600 dark:text-red-400">
            Could not load the queue: {(queue.error as Error).message}
          </div>
        )}
        {message && <div className="text-sm text-slate-700 dark:text-slate-300">{message}</div>}
      </div>

      <div className="card overflow-x-auto p-0">
        <table className="w-full text-sm">
          <thead className="text-left text-xs uppercase text-slate-500 dark:text-slate-400">
            <tr>
              <th className="px-3 py-2">Employer</th>
              <th className="px-3 py-2">Earlier filing</th>
              <th className="px-3 py-2">This filing</th>
              <th className="px-3 py-2 text-right">Removed</th>
              <th className="px-3 py-2" />
            </tr>
          </thead>
          <tbody>
            {items.map((r) => (
              <tr key={r.notice_id} className="border-t align-top dark:border-slate-800">
                <td className="px-3 py-2">
                  <div className="font-medium">{r.employer}</div>
                  {r.stale_action && (
                    <div className="text-xs font-medium text-amber-700 dark:text-amber-400">
                      Earlier {r.stale_action} no longer applies
                    </div>
                  )}
                  <div className="text-xs text-slate-500 dark:text-slate-400">
                    {[r.city, r.state].filter(Boolean).join(", ")}
                  </div>
                </td>
                <td className="px-3 py-2 whitespace-nowrap">
                  <Link
                    to="/notices/$noticeId"
                    params={{ noticeId: r.anchor.notice_id }}
                    className="text-sky-700 hover:underline dark:text-sky-400"
                  >
                    {fmtDate(r.anchor.notice_date)}
                  </Link>{" "}
                  · {fmtNum(r.anchor.layoff_count)}
                </td>
                <td className="px-3 py-2 whitespace-nowrap">
                  <Link
                    to="/notices/$noticeId"
                    params={{ noticeId: r.notice_id }}
                    className="text-sky-700 hover:underline dark:text-sky-400"
                  >
                    {fmtDate(r.notice_date)}
                  </Link>{" "}
                  · {fmtNum(r.layoff_count)}
                </td>
                <td className="px-3 py-2 text-right tabular-nums">{fmtNum(r.restated)}</td>
                <td className="px-3 py-2">
                  <div className="flex justify-end gap-2">
                    <button
                      type="button"
                      className="btn-secondary"
                      disabled={decide.isPending}
                      onClick={() => decide.mutate({ noticeId: r.notice_id, action: "confirm" })}
                    >
                      Confirm
                    </button>
                    <button
                      type="button"
                      className="btn-secondary"
                      disabled={decide.isPending}
                      onClick={() => decide.mutate({ noticeId: r.notice_id, action: "split" })}
                    >
                      Split
                    </button>
                  </div>
                </td>
              </tr>
            ))}
            {queue.data && items.length === 0 && (
              <tr>
                <td colSpan={5} className="px-3 py-6 text-center text-slate-500 dark:text-slate-400">
                  Nothing to review.
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>

      <form
        className="card space-y-2"
        onSubmit={(e) => {
          e.preventDefault();
          if (!joinNotice.trim() || !joinTarget.trim()) return;
          decide.mutate({ noticeId: joinNotice.trim(), action: "join", target: joinTarget.trim() });
        }}
      >
        <h2 className="text-lg font-semibold">Join a missed restatement</h2>
        <p className="text-sm text-slate-600 dark:text-slate-400">
          For a filing the rules did not group (different city, a count that changed more than
          15%, no location). The earlier notice must be in the same state.
        </p>
        <div className="flex flex-wrap gap-2">
          <input
            value={joinNotice}
            onChange={(e) => setJoinNotice(e.target.value)}
            placeholder="Later notice id"
            aria-label="Later notice id"
            className="min-w-0 flex-1 rounded-md border border-slate-300 bg-white px-3 py-1.5 font-mono text-sm dark:border-slate-700 dark:bg-slate-900"
          />
          <input
            value={joinTarget}
            onChange={(e) => setJoinTarget(e.target.value)}
            placeholder="Earlier notice id"
            aria-label="Earlier notice id"
            className="min-w-0 flex-1 rounded-md border border-slate-300 bg-white px-3 py-1.5 font-mono text-sm dark:border-slate-700 dark:bg-slate-900"
          />
          <button type="submit" className="btn-primary" disabled={decide.isPending}>
            Join
          </button>
        </div>
      </form>
    </div>
  );
}
