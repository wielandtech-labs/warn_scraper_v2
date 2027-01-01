"""DB-backed custom Prometheus collector for warn-v2.

All metrics are computed from the database on every Prometheus scrape so they
stay accurate without needing instrumentation in ephemeral CronJob pods (which
die before they can be scraped).

Registered in warn_v2.api at startup:
    from prometheus_client import REGISTRY
    from warn_v2.observability.collector import WarnCollector
    REGISTRY.register(WarnCollector())
"""
from __future__ import annotations

import logging
from datetime import UTC
from typing import Any

from prometheus_client.core import (
    CounterMetricFamily,
    GaugeMetricFamily,
    SummaryMetricFamily,
)
from prometheus_client.registry import Collector

log = logging.getLogger(__name__)


class WarnCollector(Collector):
    """Yields DB-derived metrics on each Prometheus scrape."""

    def describe(self) -> list:
        # Return empty list so prometheus_client doesn't pre-check for conflicts.
        return []

    def collect(self):
        try:
            yield from self._collect()
        except Exception:
            log.exception("WarnCollector.collect() failed — returning empty metric set")

    def _collect(self):
        from sqlalchemy import func, select

        from warn_v2.db.models import (
            SCRAPER_SUCCESS_STATUSES,
            Company,
            Notice,
            ScraperRun,
            Subscription,
        )
        from warn_v2.db.session import get_session_factory
        from warn_v2.pipeline.events import restated_by_state

        # Age of the written reports. They ship in the image, not the database.
        yield from _report_metrics()

        with get_session_factory()() as s:
            # ------------------------------------------------------------------
            # 1. Enrichment backlog — companies where enriched_at IS NULL
            # ------------------------------------------------------------------
            backlog = s.scalar(select(func.count()).where(Company.enriched_at.is_(None))) or 0
            yield GaugeMetricFamily(
                "warn_enrichment_backlog",
                "Number of companies awaiting enrichment (enriched_at IS NULL).",
                value=float(backlog),
            )

            # ------------------------------------------------------------------
            # 2. Total companies — denominator for enrichment coverage %.
            # ------------------------------------------------------------------
            companies = s.scalar(select(func.count()).select_from(Company)) or 0
            yield GaugeMetricFamily(
                "warn_companies",
                "Total company records in the database.",
                value=float(companies),
            )

            # ------------------------------------------------------------------
            # 2b. Notices tracked by state (total count) and workers affected
            #     (sum of counted_layoffs). These are point-in-time totals; graphed
            #     over time in Grafana they give the "notices/workers tracked"
            #     growth curve, and their sum() gives the current totals. Both
            #     are collector-only (NOT declared in metrics.py) — same as
            #     warn_companies — to avoid a duplicate-registration conflict.
            # ------------------------------------------------------------------
            rows: Any = s.execute(
                select(Notice.state, func.count()).group_by(Notice.state)
            ).all()
            g = GaugeMetricFamily(
                "warn_notices",
                "Total WARN notices stored, by state.",
                labels=["state"],
            )
            for state, count in rows:
                g.add_metric([state], float(count))
            yield g

            rows = s.execute(
                select(Notice.state, func.coalesce(func.sum(Notice.counted_layoffs), 0))
                .group_by(Notice.state)
            ).all()
            g = GaugeMetricFamily(
                "warn_workers_affected",
                "Total workers affected across stored WARN notices, by state "
                "(sum of counted_layoffs: a restated layoff counts once; notices with an "
                "unknown count are excluded).",
                labels=["state"],
            )
            for state, total in rows:
                g.add_metric([state], float(total or 0))
            yield g

            # Workers event grouping (warn_v2.pipeline.events) counts once
            # instead of again: listed minus counted, live notices only. A
            # sudden move means a parser started re-emitting (or stopped
            # emitting) restatements, or grouping changed: WarnRestatedJump.
            g = GaugeMetricFamily(
                "warn_workers_restated",
                "Workers listed on live notices that restate an earlier notice's layoff "
                "and so are counted once (sum of layoff_count - counted_layoffs), by state.",
                labels=["state"],
            )
            for state, total in restated_by_state(s).items():
                g.add_metric([state], float(total))
            yield g

            # ------------------------------------------------------------------
            # 3. Provider attempts and misses. A miss stamps
            #    provider_attempted_at but leaves enriched_at NULL — the company
            #    queues for the backup tiers (edgar/claude). Hit rate =
            #    1 - misses/attempts; untried pool = backlog - misses.
            # ------------------------------------------------------------------
            attempted = (
                s.scalar(
                    select(func.count()).where(Company.provider_attempted_at.isnot(None))
                )
                or 0
            )
            c = CounterMetricFamily(
                "warn_enrichment_provider_attempts",
                "Companies the provider tier has attempted (hit or miss).",
            )
            c.add_metric([], float(attempted))
            yield c

            misses = (
                s.scalar(
                    select(func.count()).where(
                        Company.provider_attempted_at.isnot(None),
                        Company.enriched_at.is_(None),
                    )
                )
                or 0
            )
            yield GaugeMetricFamily(
                "warn_enrichment_provider_misses",
                "Provider-attempted companies still unenriched — the backup-tier "
                "(edgar/claude) queue depth.",
                value=float(misses),
            )

            # ------------------------------------------------------------------
            # 4. Total enriched companies by source tier
            #    CounterMetricFamily appends _total suffix automatically.
            # ------------------------------------------------------------------
            rows = s.execute(
                select(Company.enrichment_source, func.count())
                .where(Company.enriched_at.isnot(None))
                .group_by(Company.enrichment_source)
            ).all()
            c = CounterMetricFamily(
                "warn_enrichment",
                "Total companies enriched, by source tier (provider/edgar/claude).",
                labels=["source"],
            )
            for source, count in rows:
                c.add_metric([source or "unknown"], float(count))
            yield c

            # ------------------------------------------------------------------
            # 5. Scraper run outcomes by state + status (cumulative count)
            # ------------------------------------------------------------------
            rows = s.execute(
                select(ScraperRun.state, ScraperRun.status, func.count())
                .group_by(ScraperRun.state, ScraperRun.status)
            ).all()
            c = CounterMetricFamily(
                "warn_scrape_attempts",
                "Total scraper runs by state and outcome status.",
                labels=["state", "status"],
            )
            for state, status, count in rows:
                c.add_metric([state, status], float(count))
            yield c

            # ------------------------------------------------------------------
            # 6. Net-new notices persisted by state (cumulative sum of rows_new)
            # ------------------------------------------------------------------
            rows = s.execute(
                select(ScraperRun.state, func.sum(ScraperRun.rows_new))
                .group_by(ScraperRun.state)
            ).all()
            c = CounterMetricFamily(
                "warn_scrape_new_rows",
                "Total net-new notices persisted by state (cumulative).",
                labels=["state"],
            )
            for state, total in rows:
                c.add_metric([state], float(total or 0))
            yield c

            # ------------------------------------------------------------------
            # 7. Scraper duration summary by state (sum + count of seconds).
            #    Dashboard uses rate(sum[1h]) / rate(count[1h]) for avg duration.
            # ------------------------------------------------------------------
            rows = s.execute(
                select(
                    ScraperRun.state,
                    func.sum(
                        func.extract("epoch", ScraperRun.finished_at - ScraperRun.started_at)
                    ),
                    func.count(),
                )
                .where(ScraperRun.finished_at.isnot(None))
                .group_by(ScraperRun.state)
            ).all()
            summary = SummaryMetricFamily(
                "warn_scrape_duration_seconds",
                "Wall-clock duration of scraper runs by state (sum + count).",
                labels=["state"],
            )
            for state, dur_sum, count in rows:
                # add_metric(labels, count_value, sum_value) — there is no
                # quantiles arg on SummaryMetricFamily.
                summary.add_metric([state], int(count), float(dur_sum or 0.0))
            yield summary

            # ------------------------------------------------------------------
            # 8. Last *successful* scrape timestamp per state (unix seconds).
            #    Emitted as an absolute timestamp so alerting can do
            #    `time() - warn_scrape_last_success_timestamp_seconds > N`,
            #    mirroring kube_cronjob_status_last_successful_time. A state with
            #    no ok run ever (blocked source) is simply absent — no false page.
            # ------------------------------------------------------------------
            rows = s.execute(
                select(ScraperRun.state, func.max(ScraperRun.started_at))
                .where(ScraperRun.status.in_(SCRAPER_SUCCESS_STATUSES))
                .group_by(ScraperRun.state)
            ).all()
            g = GaugeMetricFamily(
                "warn_scrape_last_success_timestamp_seconds",
                "Unix timestamp of the most recent successful "
                "(ok or not_modified) scrape, per state.",
                labels=["state"],
            )
            for state, ts in rows:
                if ts is not None:
                    # started_at is stored in UTC. Postgres returns it tz-aware;
                    # some drivers/SQLite return it naive — normalize so
                    # .timestamp() doesn't silently apply the host's local offset.
                    if ts.tzinfo is None:
                        ts = ts.replace(tzinfo=UTC)
                    g.add_metric([state], ts.timestamp())
            yield g

            # ------------------------------------------------------------------
            # 9. Email alert subscriptions, by state filter, frequency, and
            #    confirmation status. A live row is a current subscriber
            #    (unsubscribe deletes the row); confirmed_at IS NOT NULL means
            #    the double-opt-in was completed. state is nullable ("any").
            #    No email/PII in labels — cardinality is bounded (states x
            #    frequency x {confirmed,pending}). The per-subscriber list lives
            #    in Grafana's Postgres datasource, not here.
            # ------------------------------------------------------------------
            confirmed_expr = Subscription.confirmed_at.isnot(None)
            rows = s.execute(
                select(
                    Subscription.state,
                    Subscription.frequency,
                    confirmed_expr.label("confirmed"),
                    func.count(),
                ).group_by(Subscription.state, Subscription.frequency, confirmed_expr)
            ).all()
            g = GaugeMetricFamily(
                "warn_subscriptions",
                "Email alert subscriptions by state filter, frequency, and "
                "confirmation status (confirmed=true once double-opt-in completes).",
                labels=["state", "frequency", "confirmed"],
            )
            for state, frequency, confirmed, count in rows:
                g.add_metric(
                    [state or "any", frequency, "true" if confirmed else "false"],
                    float(count),
                )
            yield g

            # ------------------------------------------------------------------
            # 10. ML model health (warn_v2/ml/train.py), from each model's
            #     latest weekly run. Kept in the 100-year warn_* store, so the
            #     backtest and realized-performance history survives. NaN
            #     values (e.g. realized PR-AUC before any score has matured)
            #     are omitted rather than exported.
            # ------------------------------------------------------------------
            yield from _ml_metrics(s)

            # What the questions to the language model used and cost.
            yield from _ask_metrics(s)

            # ------------------------------------------------------------------
            # 11. Stale-scraper detection (warn_v2/observability/freshness.py):
            #     Poisson probability that a state's silence since it last
            #     gained a notice is chance, its first-seen timestamp, and
            #     whether its landing page drifted after that. Last, because it
            #     reads source_checks — a failure here must not cost the rest.
            # ------------------------------------------------------------------
            yield from _freshness_metrics(s)


def _report_metrics():
    from datetime import datetime, time

    from warn_v2.reports.history import PUBLISHED_DIR, generated_on

    dates = [generated_on(p.read_text(encoding="utf-8")) for p in PUBLISHED_DIR.glob("*.md")]
    known = [d for d in dates if d is not None]
    if known:
        yield GaugeMetricFamily(
            "warn_reports_oldest_generated_timestamp_seconds",
            "Date (00:00 UTC) of the oldest published sentiment report, so a "
            "partly refreshed set still counts as stale.",
            value=datetime.combine(min(known), time.min, tzinfo=UTC).timestamp(),
        )


def _ask_metrics(s):
    from sqlalchemy import func, select

    from warn_v2.ask import answer, budget
    from warn_v2.db.models import AskQuestion

    yield GaugeMetricFamily(
        "warn_ask_spent_today_usd",
        "Cost of today's (UTC) questions, with the most that running ones can add.",
        value=budget.spent(s) / 1e6,
    )
    yield GaugeMetricFamily(
        "warn_ask_daily_cap_usd", "Spending limit per UTC day.", value=budget.daily_cap() / 1e6
    )
    if found := answer.service():
        yield GaugeMetricFamily(
            "warn_ask_has_budget", "0 once today's spending limit has stopped the questions.",
            value=float(answer.has_budget(s, found[0])),
        )
    kinds = ("input_tokens", "cache_write_tokens", "cache_read_tokens", "output_tokens")
    cost = CounterMetricFamily(
        "warn_ask_cost_usd", "Cost of all questions, at list prices.", labels=["model"])
    questions = CounterMetricFamily(
        "warn_ask_questions", "Questions that reached the model.", labels=["model"])
    tokens = CounterMetricFamily(
        "warn_ask_tokens", "Tokens of all questions.", labels=["model", "kind"])
    rows = s.execute(
        select(
            AskQuestion.model, func.count(), func.sum(AskQuestion.microusd),
            *(func.sum(getattr(AskQuestion, kind)) for kind in kinds),
        ).group_by(AskQuestion.model)
    )
    for model, count, microusd, *used in rows:
        questions.add_metric([model], float(count))
        cost.add_metric([model], float(microusd) / 1e6)
        for kind, number in zip(kinds, used, strict=True):
            tokens.add_metric([model, kind.removesuffix("_tokens")], float(number))
    yield from (cost, questions, tokens)


def _freshness_metrics(s):
    from warn_v2.observability.freshness import cached_freshness

    silence = GaugeMetricFamily(
        "warn_state_silence_probability",
        "Poisson probability of no new notice for this long at the state's "
        "prior-year rate (low = the scraper has likely gone stale).",
        labels=["state"],
    )
    last_new = GaugeMetricFamily(
        "warn_state_last_new_notice_timestamp_seconds",
        "First-seen time of the newest notice dated within the past year, per state.",
        labels=["state"],
    )
    drift = GaugeMetricFamily(
        "warn_source_drift",
        "1 if the state's landing page changed (final URL or data links) after "
        "it last gained a notice, more than 36h ago.",
        labels=["state"],
    )
    for rec in cached_freshness(s):
        if rec.last_new_seen is not None:
            silence.add_metric([rec.state], rec.p_silence)
            last_new.add_metric([rec.state], rec.last_new_seen.timestamp())
        drift.add_metric([rec.state], 1.0 if rec.drift else 0.0)
    yield silence
    yield last_new
    yield drift


def _ml_metrics(s):
    import json
    import math

    from sqlalchemy import func, select

    from warn_v2.db.models import MlModelRun

    newest = (
        select(MlModelRun.model, func.max(MlModelRun.created_at).label("at"))
        .group_by(MlModelRun.model)
        .subquery()
    )
    latest = {}
    runs = s.scalars(
        select(MlModelRun)
        .join(newest, (MlModelRun.model == newest.c.model)
              & (MlModelRun.created_at == newest.c.at))
        .order_by(MlModelRun.id)
    )
    for run in runs:
        latest[run.model] = run  # on a created_at tie, the higher id wins
    families = {
        "warn_ml_last_run_timestamp_seconds": ("Start time of the model's latest weekly run.", []),
        "warn_ml_last_run_promoted": (
            "1 if the latest run's challenger passed the gates and became champion.", []),
        "warn_ml_backtest_pr_auc": (
            "Backtest PR-AUC of the latest challenger (scope: latest_fold, pooled, "
            "pooled_ex_2020).", ["scope"]),
        "warn_ml_backtest_ece": ("Expected calibration error, latest backtest fold.", []),
        "warn_ml_score_psi": (
            "PSI of current scores vs the champion's backtest scores (>0.25: inputs moved).", []),
        "warn_ml_realized_pr_auc": (
            "PR-AUC of first scores whose horizon has closed, graded on what happened.", []),
        "warn_ml_realized_events": ("Matured, graded scores behind the realized PR-AUC.", []),
        "warn_ml_open_events": ("Events with an open horizon (what the champion scores).", []),
    }
    gauges = {
        name: GaugeMetricFamily(name, doc, labels=["model", *extra])
        for name, (doc, extra) in families.items()
    }

    def put(name, value, *labels):
        if value is not None and not (isinstance(value, float) and math.isnan(value)):
            gauges[name].add_metric(list(labels), float(value))

    for model, run in latest.items():
        m = json.loads(run.metrics)
        ts = run.created_at if run.created_at.tzinfo else run.created_at.replace(tzinfo=UTC)
        put("warn_ml_last_run_timestamp_seconds", ts.timestamp(), model)
        put("warn_ml_last_run_promoted", 1.0 if run.promoted else 0.0, model)
        put("warn_ml_backtest_pr_auc", m["latest_fold"]["pr_auc"], model, "latest_fold")
        put("warn_ml_backtest_pr_auc", m["pooled"]["pr_auc"], model, "pooled")
        put("warn_ml_backtest_pr_auc", m["pooled_ex_2020"]["pr_auc"], model, "pooled_ex_2020")
        put("warn_ml_backtest_ece", m["latest_fold"]["ece"], model)
        put("warn_ml_score_psi", m["score_psi"], model)
        put("warn_ml_realized_pr_auc", m["realized"]["pr_auc"], model)
        put("warn_ml_realized_events", m["realized"]["n"], model)
        put("warn_ml_open_events", m["open_events"], model)
    yield from gauges.values()
