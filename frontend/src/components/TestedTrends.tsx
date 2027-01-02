import { useState } from "react";

import type { OutlookTrendRow } from "../api/types";
import { useTheme } from "../hooks/useTheme";
import { fmtMonth } from "../lib/format";
import { ciText, isMissing, Q_GATE, signed, useOutlook, Z_GATE } from "../lib/outlook";
import { CHART_COLORS } from "../lib/themeColors";
import { ForestPlot, type ForestRow } from "./ForestPlot";
import { PooledTile } from "./PooledTile";
import { QueryError } from "./QueryError";
import { Section } from "./Section";
import { SkeletonRows } from "./Skeleton";
import { UsMap } from "./UsMap";

/* The state-trend test results on the map: the same colour meaning as the
   bars below (red = significant rise, blue = significant easing), with a
   lighter tint where a state passes its own test but not the correction for
   testing every state. Untested and flat states keep the neutral fill. */
function TrendMap({ rows, shrunk }: { rows: ForestRow[]; shrunk: boolean }) {
  const { resolved } = useTheme();
  const chart = CHART_COLORS[resolved];
  const byCode = new Map(rows.map((r) => [r.code, r]));
  const fills: Record<string, string> = {};
  for (const r of rows) {
    const color = r.est > 0 ? chart.layoffs : chart.notices;
    if (r.significant) fills[r.code] = color;
    else if (r.individually) fills[r.code] = `${color}80`; // ~50% alpha, as in the forest plot
  }
  return (
    <UsMap
      framed={false}
      fills={fills}
      srLabel={`Map of per-state trends in WARN filings${shrunk ? " (shrunk estimates)" : ""}. The chart beside it lists the same states and values.`}
      tooltip={(code) => {
        const r = byCode.get(code);
        if (!r) return <div className="text-slate-500">Not tested</div>;
        return (
          <>
            <div className="font-medium text-slate-900 dark:text-slate-100">{r.name}</div>
            <div className="tabular-nums text-slate-600 dark:text-slate-400">
              {signed(r.est)}/yr · 95% CI {ciText(r.lo, r.hi)}
            </div>
            <div className="text-slate-600 dark:text-slate-400">
              {r.significant
                ? r.est > 0
                  ? "significant rise"
                  : "significant easing"
                : r.individually
                  ? "significant for this state only"
                  : "not significant"}
            </div>
          </>
        );
      }}
      legend={
        <>
          <LegendSwatch color={chart.layoffs} label="Significant rise" />
          <LegendSwatch color={`${chart.layoffs}80`} label="Rising (this state only)" />
          <LegendSwatch color={`${chart.notices}80`} label="Easing (this state only)" />
          <LegendSwatch color={chart.notices} label="Significant easing" />
        </>
      }
    />
  );
}

function LegendSwatch({ color, label }: { color: string; label: string }) {
  return (
    <span className="inline-flex items-center gap-1.5">
      <span aria-hidden className="h-3 w-3 rounded-sm" style={{ backgroundColor: color }} />
      {label}
    </span>
  );
}

function trendRows(rows: OutlookTrendRow[], shrunk: boolean): ForestRow[] {
  return rows.map((r) => {
    const base = { code: r.code, name: r.name, lo: r.ci_lo_pct, hi: r.ci_hi_pct };
    return shrunk && r.shrunk_z !== undefined && r.shrunk_pct !== undefined
      ? {
          ...base,
          est: r.shrunk_pct,
          raw: r.pct_per_year,
          stat: r.shrunk_z,
          q: null,
          significant: Math.abs(r.shrunk_z) > Z_GATE,
          individually: Math.abs(r.shrunk_z) > Z_GATE,
        }
      : {
          ...base,
          est: r.pct_per_year,
          stat: r.t,
          q: r.q,
          significant: r.q < Q_GATE,
          individually: Math.abs(r.t) > Z_GATE,
        };
  });
}

function ShrinkToggle({ shrunk, onChange }: { shrunk: boolean; onChange: (v: boolean) => void }) {
  const btn = (active: boolean) =>
    "rounded-full px-3 py-1 text-xs font-medium transition-colors " +
    (active
      ? "bg-slate-900 text-white dark:bg-slate-100 dark:text-slate-900"
      : "text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-100");
  return (
    <div
      role="group"
      aria-label="Estimates"
      className="inline-flex rounded-full border border-slate-200 bg-white p-0.5 dark:border-slate-800 dark:bg-slate-900"
    >
      <button type="button" aria-pressed={!shrunk} className={btn(!shrunk)} onClick={() => onChange(false)}>
        Raw estimates
      </button>
      <button type="button" aria-pressed={shrunk} className={btn(shrunk)} onClick={() => onChange(true)}>
        Shrunk (empirical Bayes)
      </button>
    </div>
  );
}

/** Three-year trends by state and industry, each tested for chance. Computed
 *  weekly for the whole country, so the page's filters don't apply. */
export function TestedTrends() {
  const [shrunk, setShrunk] = useState(false);
  const outlook = useOutlook();
  if (outlook.isLoading) return <SkeletonRows rows={6} />;
  if (outlook.isError) {
    if (isMissing(outlook.error)) return null;
    return <QueryError message="Error loading the state trends." onRetry={() => outlook.refetch()} />;
  }
  const o = outlook.data!;
  const excluded = Object.entries(o.trends.excluded);
  const stateRows = trendRows(o.trends.states, shrunk);
  const windowText =
    o.window.first_month && o.window.last_month
      ? `${fmtMonth(o.window.first_month)} – ${fmtMonth(o.window.last_month)}`
      : "—";
  return (
    <>
      <Section
        title="Which states are trending"
        intro={
          <>
            For the whole country, updated weekly; the filters above don&apos;t apply. Yearly trend in
            monthly WARN filings over {windowText}, after removing seasonality,
            with its 95% confidence interval. Solid red and blue mark the states that stay
            significant after correcting for testing every state at once; tints are significant
            on their own test only. The shrunk view pulls noisy small-state estimates toward the
            national pattern (hollow rings show where each started).
          </>
        }
      >
        {o.trends.pooled && (
          <div className="max-w-xs">
            <PooledTile label="Typical state" pooled={o.trends.pooled} unit="per year" />
          </div>
        )}
        <ShrinkToggle shrunk={shrunk} onChange={setShrunk} />
        <div className="grid grid-cols-1 gap-6 lg:grid-cols-2">
          {/* The map stays in view while the per-state list scrolls past. */}
          <div className="lg:sticky lg:top-20 lg:self-start">
            <TrendMap rows={stateRows} shrunk={shrunk} />
          </div>
          <ForestPlot
            label="Per-state yearly trend in WARN filings, with 95% confidence intervals"
            unit="/yr"
            statLabel={shrunk ? "posterior z" : "t"}
            rows={stateRows}
          />
        </div>
        {excluded.length > 0 && (
          <p className="text-xs text-slate-500 dark:text-slate-400">
            Not tested (too little consistent data):{" "}
            {excluded.map(([code, why]) => `${code} (${why})`).join(", ")}.
          </p>
        )}
      </Section>

      {o.sectors.length > 0 && (
        <Section
          title="Industry mix"
          intro="Trend in each industry's share of WARN filings with a known NAICS code. Shares, not counts, because the fraction of notices matched to an industry changes over time."
        >
          <ForestPlot
            label="Per-industry yearly trend in share of WARN filings, with 95% confidence intervals"
            unit="/yr"
            statLabel={shrunk ? "posterior z" : "t"}
            nameWidth="13rem"
            rows={trendRows(o.sectors, shrunk)}
          />
        </Section>
      )}
    </>
  );
}
