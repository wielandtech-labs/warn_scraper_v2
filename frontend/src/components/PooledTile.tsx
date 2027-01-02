import type { OutlookPooled } from "../api/types";
import { ciText, signed } from "../lib/outlook";

export function PooledTile({ label, pooled, unit }: { label: string; pooled: OutlookPooled; unit: string }) {
  return (
    <div className="rounded-xl border border-slate-200 p-4 dark:border-slate-800">
      <div className="text-[0.65rem] font-semibold uppercase tracking-[0.12em] text-slate-500 dark:text-slate-400">
        {label}
      </div>
      <div className="mt-1 font-display text-3xl font-semibold tabular-nums">
        {signed(pooled.pct)}
        <span className="ml-1 text-sm font-normal text-slate-500 dark:text-slate-400">{unit}</span>
      </div>
      <div className="text-xs text-slate-500 dark:text-slate-400">
        95% CI {ciText(pooled.ci_lo_pct, pooled.ci_hi_pct)} · {pooled.n_states} states
      </div>
    </div>
  );
}
