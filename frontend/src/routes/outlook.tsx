import { useQuery } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";

import { api } from "../api/client";
import type { Outlook, OutlookClaim } from "../api/types";
import { ForestPlot } from "../components/ForestPlot";
import { PageHeader } from "../components/PageHeader";
import { PooledTile } from "../components/PooledTile";
import { QueryError } from "../components/QueryError";
import { ReportEditions } from "../components/ReportEditions";
import { ReportMarkdown } from "../components/ReportMarkdown";
import { GradeSummary, ScorecardGrid } from "../components/Scorecards";
import { Section } from "../components/Section";
import { SkeletonBlock, SkeletonRows } from "../components/Skeleton";
import { useDocumentTitle } from "../hooks/useDocumentTitle";
import { fmtDate, fmtMonth } from "../lib/format";
import { ciText, isMissing, Q_GATE, signed, useOutlook, Z_GATE } from "../lib/outlook";

const LINK = "font-medium text-sky-700 hover:underline dark:text-sky-400";

// Report sections folded away here: Trends shows the same ground in full.
const TABLES = [
  "Where layoffs are shifting — by state",
  "Industry pressure — NAICS sectors",
  "Monthly trend (last 12 months)",
];

const CONFIDENCE_STYLE: Record<OutlookClaim["confidence"], string> = {
  high: "bg-slate-900 text-white dark:bg-slate-100 dark:text-slate-900",
  medium: "bg-slate-200 text-slate-800 dark:bg-slate-700 dark:text-slate-100",
  watch: "border border-dashed border-slate-400 text-slate-600 dark:border-slate-500 dark:text-slate-300",
};
const HORIZON_LABEL: Record<OutlookClaim["horizon"], string> = {
  near: "Next 3 months",
  mid: "Next 12 months",
  long: "Scenario input",
};

function ClaimList({ claims }: { claims: OutlookClaim[] }) {
  return (
    <ul className="grid grid-cols-1 gap-3 md:grid-cols-2">
      {claims.map((c) => {
        // Trend claims get a direction rule (red = filings rising, blue =
        // easing). The unemployment link is a sensitivity, not a trend, so
        // its sign is not "rising" -- it gets a neutral ink rule.
        const trend = c.kind !== "unemployment_link";
        const rising = c.effect_pct > 0;
        return (
          <li
            key={c.id}
            className={`rounded-xl border border-slate-200 border-l-4 p-4 dark:border-slate-800 ${
              c.confidence === "watch"
                ? "border-l-slate-300 dark:border-l-slate-600"
                : !trend
                  ? "border-l-slate-700 dark:border-l-slate-300"
                  : rising
                  ? "border-l-brand"
                  : "border-l-sky-500"
            }`}
          >
            <div className="flex flex-wrap gap-1.5">
              <span className={`rounded-full px-2 py-0.5 text-xs font-medium ${CONFIDENCE_STYLE[c.confidence]}`}>
                {c.confidence === "watch" ? "watch" : `${c.confidence} confidence`}
              </span>
              <span className="rounded-full bg-slate-100 px-2 py-0.5 text-xs text-slate-600 dark:bg-slate-800 dark:text-slate-400">
                {HORIZON_LABEL[c.horizon]}
              </span>
            </div>
            <div className="mt-3 flex items-center gap-4">
              <div className="font-display text-3xl font-semibold tabular-nums text-slate-900 dark:text-slate-50">
                {signed(c.effect_pct)}
              </div>
              <ClaimInterval claim={c} />
            </div>
            <p className="mt-2 text-sm leading-relaxed text-slate-700 dark:text-slate-300">{c.statement}</p>
          </li>
        );
      })}
    </ul>
  );
}

/* A claim's estimate and 95% interval on a small axis centred on zero, so
   "does the interval clear zero?" -- the whole question -- is visible at a
   glance. */
function ClaimInterval({ claim: c }: { claim: OutlookClaim }) {
  const span = Math.max(5, Math.abs(c.ci_lo_pct), Math.abs(c.ci_hi_pct)) * 1.1;
  const x = (v: number) => ((v + span) / (2 * span)) * 100;
  return (
    <div className="min-w-0 flex-1">
      <div aria-hidden className="relative h-4">
        <span className="absolute inset-x-0 top-1/2 h-px bg-slate-200 dark:bg-slate-700" />
        <span className="absolute inset-y-0 left-1/2 border-l border-dashed border-slate-400 dark:border-slate-500" />
        <span
          className="absolute top-1/2 h-1 -translate-y-1/2 rounded-full bg-slate-400 dark:bg-slate-500"
          style={{ left: `${x(c.ci_lo_pct)}%`, width: `${x(c.ci_hi_pct) - x(c.ci_lo_pct)}%` }}
        />
        <span
          className="absolute top-1/2 h-3 w-3 -translate-x-1/2 -translate-y-1/2 rounded-full bg-slate-900 ring-2 ring-white dark:bg-slate-100 dark:ring-slate-900"
          style={{ left: `${x(c.effect_pct)}%` }}
        />
      </div>
      <div className="mt-0.5 text-[0.65rem] tabular-nums text-slate-500 dark:text-slate-400">
        95% CI {ciText(c.ci_lo_pct, c.ci_hi_pct)}
      </div>
    </div>
  );
}

/* The statistically tested part of the page. */
function TestedFindings({ o }: { o: Outlook }) {
  const established = o.claims.filter((c) => c.confidence !== "watch");
  const watch = o.claims.filter((c) => c.confidence === "watch");
  const link = o.unemployment_link;
  return (
    <>
      <Section
        title="What the longer record shows"
        intro={
          <>
            Patterns from the past three years or more that are unlikely to be chance. Weaker signals
            sit on the watch list. The map of every state&apos;s trend is on{" "}
            <Link to="/stats" className={LINK}>
              Trends
            </Link>
            .
          </>
        }
      >
        {established.length > 0 ? (
          <ClaimList claims={established} />
        ) : (
          <p className="text-sm text-slate-500 dark:text-slate-400">
            No pattern is clear enough this week.
          </p>
        )}
        {watch.length > 0 && (
          <div className="space-y-2 border-t border-slate-200 pt-3 dark:border-slate-800">
            <h3 className="text-sm font-semibold text-slate-700 dark:text-slate-300">Watch list</h3>
            <p className="text-xs text-slate-500 dark:text-slate-400">
              Worth following, but these could still be chance.
            </p>
            <ClaimList claims={watch} />
          </div>
        )}
      </Section>

      {link && link.pooled && (
        <Section
          title="Unemployment and layoff filings"
          defaultOpen={false}
          intro={
            <>
              How WARN filings in each state have moved with that state&apos;s unemployment
              rate: the effect of a 1-point rise in unemployment over the prior year on next
              month&apos;s filings, controlling for trend and season ({fmtMonth(link.first_month)} –{" "}
              {fmtMonth(link.last_month)}). An association, not proof of cause — both respond to
              the same economy.
            </>
          }
        >
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <PooledTile label="Pooled across states" pooled={link.pooled} unit="filings per point" />
            {link.pooled_ex_2020 && (
              <PooledTile label="Excluding 2020–21" pooled={link.pooled_ex_2020} unit="filings per point" />
            )}
          </div>
          <ForestPlot
            directional={false}
            label="Per-state effect of a 1-point unemployment rise on next month's WARN filings, with 95% confidence intervals"
            unit=" per point"
            rows={link.states.map((r) => ({
              code: r.code,
              name: r.name,
              est: r.pct,
              lo: r.ci_lo_pct,
              hi: r.ci_hi_pct,
              stat: r.t,
              q: r.q,
              significant: r.q < Q_GATE,
              individually: Math.abs(r.t) > Z_GATE,
            }))}
          />
        </Section>
      )}

      <Section title="Method" defaultOpen={false}>
        <ul className="list-disc space-y-1 pl-5 text-xs text-slate-600 dark:text-slate-400">
          {Object.entries(o.method).map(([k, v]) => (
            <li key={k}>
              <span className="font-medium">{k.replace(/_/g, " ")}:</span> {String(v)}
            </li>
          ))}
        </ul>
      </Section>
    </>
  );
}

export function OutlookPage() {
  useDocumentTitle("Layoff outlook — WARN Index");
  const outlook = useOutlook();
  // [] until the first weekly report job populates the volume.
  const scorecards = useQuery({
    queryKey: ["reports", "industries"],
    queryFn: api.listIndustryScorecards,
  });
  const national = useQuery({
    queryKey: ["report", "US"],
    queryFn: () => api.getReport("US"),
    retry: (n, error) => !isMissing(error) && n < 2,
  });
  const nationalMissing = national.isError && isMissing(national.error);
  const updated = scorecards.data?.[0]?.generated_at ?? outlook.data?.as_of;

  return (
    <div className="space-y-6">
      <PageHeader
        kicker={updated ? `Weekly · updated ${fmtDate(updated)}` : "Weekly"}
        title="Layoff outlook"
        lede={
          <>
            What is changing in US layoffs and what may come next, from WARN notices. For past
            figures you can filter, see{" "}
            <Link to="/stats" className={LINK}>
              Trends
            </Link>
            .
          </>
        }
      />

      <section>
        <h2 className="mb-2 text-lg font-semibold">This week and the next six months</h2>
        {/* Set as an article: a readable measure, not a full-width card. */}
        <div className="card px-6 py-6 sm:px-10">
          <div className="mx-auto max-w-3xl">
          {national.isLoading ? (
            <div className="space-y-2">
              <SkeletonBlock className="h-4 w-1/3" />
              <SkeletonBlock className="h-24 w-full" />
              <SkeletonBlock className="h-4 w-2/3" />
            </div>
          ) : nationalMissing ? (
            <p className="text-sm text-slate-500 dark:text-slate-400">
              No national report yet — it is generated by a weekly job and will
              appear after its first run.
            </p>
          ) : national.isError ? (
            <QueryError
              message="Error loading the national report."
              onRetry={() => national.refetch()}
            />
          ) : national.data ? (
            <ReportEditions path="US" latest={national.data}>
              {(markdown) => (
                <>
                  <ReportMarkdown markdown={markdown} skipH1 leadWithHeadline skipSections={TABLES} />
                  <details className="mt-6 border-t border-slate-200 pt-4 dark:border-slate-700">
                    <summary className="cursor-pointer font-semibold">
                      Figures by state, industry and month
                    </summary>
                    <div className="mt-3">
                      <ReportMarkdown markdown={markdown} onlySections={TABLES} />
                    </div>
                  </details>
                </>
              )}
            </ReportEditions>
          ) : null}
          </div>
        </div>
      </section>

      <section id="industries" className="scroll-mt-20 space-y-3">
        <div className="flex flex-wrap items-baseline justify-between gap-3">
          <h2 className="text-lg font-semibold">Industry scorecards</h2>
          {scorecards.data && scorecards.data.length > 0 && <GradeSummary cards={scorecards.data} />}
        </div>
        <p className="text-sm text-slate-600 dark:text-slate-400">
          The last 90 days against the 90 before. Scores run from 0 to 100, and higher means fewer
          layoffs. Only notices matched to an industry count, so read them as a direction.
        </p>
        {scorecards.isLoading ? (
          <SkeletonRows rows={4} />
        ) : scorecards.isError ? (
          <QueryError
            message="Error loading industry scorecards."
            onRetry={() => scorecards.refetch()}
          />
        ) : scorecards.data && scorecards.data.length > 0 ? (
          <ScorecardGrid cards={scorecards.data} />
        ) : (
          <div className="card text-sm text-slate-500 dark:text-slate-400">
            No scorecards yet — they are generated by a weekly job and will appear
            after its first run.
          </div>
        )}
      </section>

      {outlook.isLoading ? (
        <SkeletonRows rows={6} />
      ) : outlook.data ? (
        <TestedFindings o={outlook.data} />
      ) : isMissing(outlook.error) ? null : (
        <QueryError message="Error loading the findings." onRetry={() => outlook.refetch()} />
      )}

      <section className="card flex flex-col sm:flex-row items-start sm:items-center justify-between gap-4 p-5">
        <div className="space-y-1">
          <h3 className="font-semibold text-slate-900 dark:text-slate-100">
            Citing our reports in news or research?
          </h3>
          <p className="text-xs text-slate-600 dark:text-slate-400">
            WARN Index data is open for journalistic and academic citation. Access citation formats,
            fast facts, or request custom data cuts for your beat.
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <Link
            to="/cited-by"
            className="rounded-lg border border-slate-300 px-3 py-1.5 text-xs font-semibold text-slate-700 hover:bg-slate-50 dark:border-slate-700 dark:text-slate-200 dark:hover:bg-slate-800"
          >
            Press Kit &amp; Citation Guide &rarr;
          </Link>
          <Link
            to="/api-docs"
            className="rounded-lg bg-brand px-3 py-1.5 text-xs font-semibold text-white hover:bg-brand/90"
          >
            Download Dataset
          </Link>
        </div>
      </section>

      <p className="text-xs text-slate-500 dark:text-slate-400">
        Looking for a specific state? Each{" "}
        <Link to="/states" className="font-medium text-sky-700 hover:underline dark:text-sky-400">
          state page
        </Link>{" "}
        carries its own economic outlook section.
      </p>
    </div>
  );
}
