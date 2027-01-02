"""warn-v2 CLI."""
from __future__ import annotations

import logging
import os
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import click

from warn_v2.pipeline.runner import run_state
from warn_v2.scrapers.registry import all_states, get_scraper

if TYPE_CHECKING:
    from datetime import datetime

    import pandas as pd
    from sqlalchemy.orm import Session

    from warn_v2.ml.er.run import Fitted


@click.group()
@click.option("--log-level", default="INFO")
def main(log_level: str) -> None:
    logging.basicConfig(
        level=log_level.upper(),
        format="%(asctime)s %(levelname)-5s %(name)s: %(message)s",
    )


@main.command()
@click.option("--state", required=True, help="State abbreviation, e.g. CA")
def scrape(state: str) -> None:
    """Run the scraper for one state against the live source and persist results."""
    from warn_v2.db.models import SCRAPER_SUCCESS_STATUSES

    scraper = get_scraper(state)
    run = run_state(scraper)
    click.echo(
        f"{run.state} status={run.status} rows={run.rows_scraped} new={run.rows_new}"
    )
    if run.status not in SCRAPER_SUCCESS_STATUSES:
        sys.exit(1)


@main.command(name="scrape-all")
@click.option("--states", default=None, help="Comma-separated subset, e.g. CA,TX")
@click.option(
    "--skip",
    default=None,
    help=(
        "Comma-separated states to exclude from the run (slow publishers "
        "scraped on their own less-frequent schedule; see the Helm "
        "scraper.skipStates / slowStates values)."
    ),
)
@click.option(
    "--tolerate",
    default=None,
    help=(
        "Comma-separated states whose failure should NOT fail the run "
        "(known-blocked or chronically-flaky sources, e.g. GA). They are still "
        "scraped and their ScraperRun row still records the failure; they just "
        "don't flip the job's exit code. Prevents one flaky state from marking "
        "every nightly Job as Failed (which churns CronJob history and pod logs)."
    ),
)
def scrape_all(states: str | None, skip: str | None, tolerate: str | None) -> None:
    """Run all registered scrapers.

    Exits non-zero only if a *non-tolerated* state failed. Tolerated-state
    failures are reported on stderr but don't fail the run — sustained outages
    are caught by alerting off the scraper_runs table, not the job exit code.
    """
    from warn_v2.db.models import SCRAPER_SUCCESS_STATUSES

    targets = [s.strip().upper() for s in states.split(",")] if states else all_states()
    if skip:
        skip_set = {s.strip().upper() for s in skip.split(",")}
        targets = [t for t in targets if t not in skip_set]
    tolerated = {s.strip().upper() for s in tolerate.split(",")} if tolerate else set()
    failed: list[str] = []
    tolerated_failures: list[str] = []
    for state in targets:
        scraper = get_scraper(state)
        run = run_state(scraper)
        click.echo(
            f"{run.state} status={run.status} rows={run.rows_scraped} new={run.rows_new}"
        )
        if run.status not in SCRAPER_SUCCESS_STATUSES:
            (tolerated_failures if run.state in tolerated else failed).append(run.state)
    _check_sources_best_effort(targets)
    _group_events_best_effort(targets)
    _assign_county_employment_best_effort(targets)
    if tolerated_failures:
        click.echo(
            f"tolerated failures (not failing run): {', '.join(tolerated_failures)}",
            err=True,
        )
    if failed:
        click.echo(f"failed: {', '.join(failed)}", err=True)
        sys.exit(1)


def _check_sources_best_effort(states: list[str]) -> None:
    """Snapshot the scraped states' landing pages for source-drift detection.

    Never fails the scrape run or changes its exit code: any error is logged.
    """
    try:
        from warn_v2.db.session import get_session_factory
        from warn_v2.observability.freshness import check_sources

        with get_session_factory()() as session:
            rows = check_sources(session, states)
        errors = sum(1 for r in rows if r.last_error)
        click.echo(f"source checks: {len(rows)} states, {errors} fetch errors")
    except Exception:
        logging.getLogger(__name__).exception("source checks failed (scrape run unaffected)")


def _group_events_best_effort(states: list[str]) -> None:
    """Regroup this run's states once at the end (warn_v2.pipeline.events).

    Each scrape already regroups its own state, but a source that answered
    304 is never upserted, and other writers (mark-superseded aside) change
    counts, locations and company merges without regrouping. Only this run's
    states: the tier CronJobs scrape the states the daily run skips, so
    concurrent runs never regroup (and lock) the same rows. Never fails the run.
    """
    from warn_v2.db.session import session_scope
    from warn_v2.pipeline.events import assign_events

    try:
        with session_scope() as session:
            stats = assign_events(session, states)
        click.echo(
            f"events: {stats['joined']} of {stats['notices']} notices grouped, "
            f"{stats['updated']} updated"
        )
    except Exception as e:
        click.echo(f"event grouping failed: {e}", err=True)


def _assign_county_employment_best_effort(states: list[str]) -> None:
    """Give this run's notices their county's employment base
    (warn_v2.pipeline.county_impact). Never fails the run."""
    from warn_v2.db.session import session_scope
    from warn_v2.pipeline.county_impact import assign_county_employment

    try:
        with session_scope() as session:
            stats = assign_county_employment(session, states)
        click.echo(
            f"county employment: {stats['matched']} of {stats['notices']} notices matched, "
            f"{stats['updated']} updated"
        )
    except Exception as e:
        click.echo(f"county employment failed: {e}", err=True)


@main.command(name="group-events")
@click.option("--state", default=None, help="One state (default: all)")
@click.option("--dry-run", is_flag=True, help="Report without writing")
def group_events_cmd(state: str | None, dry_run: bool) -> None:
    """Group notices that restate one layoff so its workers count once.

    Deterministic (warn_v2.pipeline.events). Scrapes run it automatically;
    use this after a manual data fix or to preview the effect.
    """
    from warn_v2.db.session import session_scope
    from warn_v2.pipeline.events import assign_events, restated_by_state

    with session_scope() as session:
        stats = assign_events(session, [state] if state else None)
        restated = restated_by_state(session, state)
        for st, workers in sorted(restated.items(), key=lambda kv: kv[1], reverse=True):
            if workers:
                click.echo(f"{st}: {workers:,} restated workers counted once")
        click.echo(
            f"{stats['joined']} of {stats['notices']} notices grouped, "
            f"{stats['updated']} updated{' (dry run)' if dry_run else ''}"
        )
        if dry_run:
            session.rollback()


@main.command(name="check-sources")
@click.option("--states", default=None, help="Comma-separated subset, e.g. RI,NM")
def check_sources_cmd(states: str | None) -> None:
    """Snapshot each state's landing page (final URL + data-file links) for
    source-drift detection. Also runs at the end of scrape-all."""
    from warn_v2.db.session import get_session_factory
    from warn_v2.observability.freshness import check_sources

    targets = [s.strip().upper() for s in states.split(",")] if states else None
    with get_session_factory()() as session:
        rows = check_sources(session, targets)
        for r in rows:
            if r.last_error:
                status = f"error: {r.last_error[:120]}"
            elif r.changed_at is not None and r.changed_at == r.checked_at:
                status = f"CHANGED final_url={r.final_url} added={r.added_links}"
            else:
                status = "ok"
            click.echo(f"{r.state} {status}")


@main.command(name="freshness")
@click.option("--json", "as_json", is_flag=True, help="Print the records as JSON")
def freshness_cmd(as_json: bool) -> None:
    """Per-state stale-scraper signals: statistical silence and source drift.

    Flagged states are listed first and marked with '!'.
    """
    import json

    from warn_v2.db.session import get_session_factory
    from warn_v2.observability.freshness import compute_freshness

    with get_session_factory()() as session:
        records = compute_freshness(session)
    if as_json:
        click.echo(json.dumps([r.to_dict() for r in records], indent=2))
        return
    for r in records:
        mark = "!" if r.flagged else " "
        reasons = []
        if r.silent:
            reasons.append("SILENT")
        if r.drift:
            reasons.append(f"DRIFT final_url={r.source_final_url} added={r.added_links}")
        if r.last_check_error:
            reasons.append(f"(check error: {r.last_check_error[:80]})")
        age = "-" if r.age_days is None else f"{r.age_days:.0f}d"
        seen = "-" if r.last_new_seen is None else f"{r.last_new_seen:%Y-%m-%d}"
        click.echo(
            f"{mark} {r.state} p={r.p_silence:.2g} age={age} n={r.baseline_n} "
            f"last_new={seen} newest={r.newest_notice_date} {' '.join(reasons)}".rstrip()
        )


@main.command(name="list")
def list_states() -> None:
    """List registered state scrapers."""
    for s in all_states():
        click.echo(s)


# Batch size at or above which a provider run enriching nothing is treated as a
# failure rather than an unlucky draw. The CronJob runs 100; manual --limit
# spot-checks are smaller and stay quiet.
_ZERO_HIT_ALARM_BATCH = 25


@main.command()
@click.option("--limit", default=10, show_default=True, help="Max companies to enrich per run")
@click.option(
    "--recent-limit",
    type=click.IntRange(min=0),
    default=0,
    show_default=True,
    metavar="N",
    help=(
        "Additionally enrich up to N companies ordered by most-recent notice "
        "date (deduped against the impact-ordered --limit batch) — works the "
        "queue from both ends."
    ),
)
@click.option("--state", default=None, help="Only enrich companies from this state's notices")
@click.option(
    "--rerun-below",
    type=float,
    default=None,
    metavar="CONFIDENCE",
    help="Also re-enrich companies whose confidence is below this threshold (e.g. 0.7)",
)
@click.option("--dry-run", is_flag=True, help="Run agents but do not write results to the DB")
@click.option(
    "--sleep-between",
    type=float,
    default=30.0,
    show_default=True,
    metavar="SECONDS",
    help="Seconds to sleep between Claude API calls (throttles TPM usage)",
)
@click.option(
    "--recent-years",
    type=int,
    default=None,
    metavar="N",
    help="Only enrich companies with notices in the last N years (e.g. 2)",
)
@click.option(
    "--tiers",
    default="provider",
    show_default=True,
    help=(
        "Comma-separated tiers to run: provider, edgar, claude. The default "
        "provider-only flow stamps misses and leaves them queued; run the "
        "cheap tiers explicitly as a backup pass (--tiers edgar,claude)."
    ),
)
def enrich(
    limit: int,
    recent_limit: int,
    state: str | None,
    rerun_below: float | None,
    dry_run: bool,
    sleep_between: float,
    recent_years: int | None,
    tiers: str,
) -> None:
    """Enrich company records — provider first, unique-id linkage is the value.

    \b
    Main flow (default, what the CronJob runs):
      provider only. A miss stamps provider_attempted_at and leaves the
      company unenriched (still queued), so thin web data never blocks a
      future provider match.
    Backup flow (explicit, run eventually for the leftovers):
      warn-v2 enrich --tiers edgar,claude — only touches companies the
      provider has already attempted.

    \b
    Examples:
      warn-v2 enrich                        # provider-only on untried companies
      warn-v2 enrich --limit 200            # larger batch
      warn-v2 enrich --limit 25 --recent-limit 25  # 25 biggest + 25 most recent
      warn-v2 enrich --tiers edgar,claude   # backup pass over provider misses
      warn-v2 enrich --tiers provider,edgar,claude  # old full cascade
      warn-v2 enrich --recent-years 2       # only companies with recent notices
      warn-v2 enrich --state CA             # only companies from CA notices
      warn-v2 enrich --dry-run              # test without writing to DB
    """
    from warn_v2.db.session import session_scope
    from warn_v2.enrichment.agent import build_anthropic_client
    from warn_v2.enrichment.provider import load_provider
    from warn_v2.enrichment.worker import (
        _PROVIDER_CLOSE_TIMEOUT_S,
        ALL_TIERS,
        _call_deadline,
        enrich_batch,
    )

    tier_set = frozenset(t.strip().lower() for t in tiers.split(",") if t.strip())
    invalid = tier_set - ALL_TIERS
    if invalid or not tier_set:
        click.echo(f"invalid --tiers (choose from {sorted(ALL_TIERS)}): {tiers!r}", err=True)
        sys.exit(1)

    provider = load_provider()
    if provider:
        click.echo("External enrichment provider loaded.")
    elif tier_set == {"provider"}:
        click.echo(
            "provider-only run but no ENRICHMENT_PROVIDER_MODULE configured — nothing to do",
            err=True,
        )
        sys.exit(1)
    else:
        click.echo("No external provider configured.")

    client = build_anthropic_client()
    try:
        with session_scope() as session:
            stats = enrich_batch(
                session,
                client,
                limit=limit,
                recent_limit=recent_limit,
                state_filter=state,
                rerun_below=rerun_below,
                dry_run=dry_run,
                inter_delay_s=sleep_between,
                provider=provider,
                recent_years=recent_years,
                tiers=tier_set,
            )
    finally:
        if provider:
            try:
                # A provider whose browser has died blocks here forever, which
                # is the same outage as a hung lookup: Forbid means the pod
                # holds the schedule hostage. Leaving the browser orphaned is
                # fine — the container is about to exit anyway.
                with _call_deadline(_PROVIDER_CLOSE_TIMEOUT_S, "provider.close()"):
                    provider.close()
            except Exception:
                pass

    suffix = " (dry run — nothing written)" if dry_run else ""
    click.echo(
        f"enriched={stats['enriched']} "
        f"(provider={stats['provider']} edgar={stats['edgar']} claude={stats['claude']}) "
        f"provider_miss={stats['provider_miss']} "
        f"provider_rejected={stats.get('provider_rejected', 0)} "
        f"provider_alt={stats.get('provider_alt', 0)} "
        f"provider_errors={stats.get('provider_errors', 0)} "
        f"sibling={stats.get('sibling', 0)} "
        f"skipped={stats['skipped']} total={stats['total']}{suffix}"
    )
    if dry_run:
        return
    # Provider misses are EXPECTED outcomes (stamped + left queued), not
    # failures — only genuine agent errors flip the exit code.
    if stats["skipped"]:
        sys.exit(1)
    # ...but a provider run of any size that enriches NOTHING is broken, not
    # unlucky, and used to exit 0 all the same. Both 2026-09 failures hid
    # here: a company the provider choked on paused the tier for the whole
    # run (~24 runs reporting Complete), then a broken search returned an
    # empty dropdown for all 100 — recorded as genuine misses, which also
    # stamp provider_attempted_at and burn the queue. At the provider's ~53% hit rate
    # a batch this size coming back empty has probability ~0, so failing on
    # it is safe; the floor keeps small manual runs quiet.
    if ("provider" in tier_set and stats["total"] >= _ZERO_HIT_ALARM_BATCH
            and not stats["enriched"]):
        click.echo(
            f"provider tier enriched nothing across {stats['total']} companies — "
            "treating the run as failed",
            err=True,
        )
        sys.exit(1)


@main.command("seed-demo")
@click.option("--notices", default=98_000, show_default=True, help="How many notices to make up")
def seed_demo(notices: int) -> None:
    """Fill an EMPTY database with made-up notices, for a review app or a load test.

    Does nothing when the database has any notice. Run the migrations first.
    """
    from warn_v2 import demo_data
    from warn_v2.db.session import session_scope

    with session_scope() as session:
        if demo_data.has_notices(session):
            click.echo("the database already has notices; nothing added")
            return
        written = demo_data.seed(session, notices=notices)
    click.echo(" ".join(f"{table}={rows}" for table, rows in written.items()))


@main.command()
@click.option("--host", default="0.0.0.0", show_default=True, help="Bind host")
@click.option("--port", default=8000, show_default=True, help="Bind port")
@click.option("--reload", is_flag=True, help="Enable auto-reload (dev only)")
def serve(host: str, port: int, reload: bool) -> None:
    """Start the FastAPI HTTP server.

    This is the command run by the K8s api pod (args: [serve]).

    \b
    Examples:
      warn-v2 serve                       # production mode
      warn-v2 serve --reload              # dev mode with auto-reload
      warn-v2 serve --port 9000           # custom port
    """
    import uvicorn

    # proxy_headers: behind Traefik every request arrives from the pod network,
    # so request.client.host is the ingress hop unless uvicorn applies
    # X-Forwarded-For — without it, per-IP rate limiting would collapse all
    # anonymous traffic into one shared bucket. The "*" default (local use)
    # trusts every hop, which lets a client forge X-Forwarded-For to pick its
    # own rate-limit bucket. Deployments set FORWARDED_ALLOW_IPS to the ingress
    # hop only (addresses or CIDRs, e.g. the cluster pod network; the chart's
    # api.extraEnv), so uvicorn takes the address the ingress itself saw.
    uvicorn.run(
        "warn_v2.api:app",
        host=host,
        port=port,
        reload=reload,
        proxy_headers=True,
        forwarded_allow_ips=os.getenv("FORWARDED_ALLOW_IPS", "*"),
    )


@main.command("mark-superseded")
@click.option("--dry-run", is_flag=True, help="Preview matches without writing")
@click.option("--state", default=None, help="Limit to one state abbreviation, e.g. IA")
@click.option("--force", is_flag=True, help="Bypass the 20%% guardrail")
def mark_superseded_cmd(dry_run: bool, state: str | None, force: bool) -> None:
    """Flag duplicate/amended notices as superseded so totals are accurate.

    \b
    Detects two patterns:
      ZIP-variance: same notice, scraped with different ZIP → keep the one with address
      Amendment:    same employer/date/location, updated count → keep the newer one

    Always run with --dry-run first and review the output before committing.

    \b
    Examples:
      warn-v2 mark-superseded --dry-run           # preview all states
      warn-v2 mark-superseded --dry-run --state IA
      warn-v2 mark-superseded --state IA          # commit IA only
      warn-v2 mark-superseded --state IA --force  # override 20%% guardrail
    """
    from warn_v2.scripts.mark_superseded import mark_superseded

    stats = mark_superseded(dry_run=dry_run, state_filter=state, force=force)
    suffix = " (dry run — nothing written)" if dry_run else ""
    click.echo(f"marked={stats['marked']} skipped={stats['skipped']}{suffix}")


@main.command("relink-cities")
@click.option("--state", required=True, help="State abbreviation, e.g. CA")
@click.option("--dry-run", is_flag=True, help="Report what would change, then roll back")
def relink_cities_cmd(state: str, dry_run: bool) -> None:
    """Give city-less notices the city in their address (no re-key).

    \b
    One-shot repair for notices whose address ends "<City> <ST> <zip>" with no
    commas (CA EDD since ~2022), ingested before storage derived that city, and
    NY notices whose location carries a street fragment as the city.

    \b
    Examples:
      warn-v2 relink-cities --state CA --dry-run
      warn-v2 relink-cities --state CA
      warn-v2 relink-cities --state NY --dry-run
    """
    from warn_v2.db.session import get_session_factory
    from warn_v2.scripts.relink_cities import relink_cities

    session = get_session_factory()()
    try:
        stats = relink_cities(session, state)
        if dry_run:
            session.rollback()
        else:
            session.commit()
    finally:
        session.close()
    suffix = " (dry run — nothing written)" if dry_run else ""
    click.echo(
        f"considered={stats['considered']} relinked={stats['relinked']} "
        f"no_city={stats['no_city']}{suffix}"
    )


@main.command("recategorize-closures")
@click.option("--dry-run", is_flag=True, help="Report what would change, then roll back")
def recategorize_closures_cmd(dry_run: bool) -> None:
    """Re-derive closure_category for uncategorized notices from their stored type.

    \b
    One-shot repair after a normalizer improvement: categories are
    first-non-null-wins, so rows no scraper re-reads keep a NULL category.

    \b
    Examples:
      warn-v2 recategorize-closures --dry-run
      warn-v2 recategorize-closures
    """
    from warn_v2.db.session import get_session_factory
    from warn_v2.scripts.recategorize_closures import recategorize_closures

    session = get_session_factory()()
    try:
        filled = recategorize_closures(session)
        if dry_run:
            session.rollback()
        else:
            session.commit()
    finally:
        session.close()
    suffix = " (dry run — nothing written)" if dry_run else ""
    per_state = " ".join(f"{st}={n}" for st, n in sorted(filled.items()))
    click.echo(f"categorized={sum(filled.values())} {per_state}{suffix}")


@main.command("purge-impossible-dates")
@click.option("--dry-run", is_flag=True, help="Preview matches without deleting")
@click.option("--state", default=None, help="Limit to one state abbreviation, e.g. CO")
def purge_impossible_dates_cmd(dry_run: bool, state: str | None) -> None:
    """Delete notices dated before the WARN Act (1988) or far in the future.

    \b
    One-shot cleanup for rows ingested before validate.filter_bad_dates
    existed (e.g. CO's junk 1957 form submission). The scrape-time guard
    keeps purged rows from coming back.

    Always run with --dry-run first and review the output before committing.
    """
    from warn_v2.scripts.purge_impossible_dates import purge_impossible_dates

    stats = purge_impossible_dates(dry_run=dry_run, state_filter=state)
    suffix = " (dry run — nothing deleted)" if dry_run else ""
    click.echo(f"matched={stats['matched']} deleted={stats['deleted']}{suffix}")


@main.command("consolidate-companies")
@click.option("--dry-run", is_flag=True, help="Preview merges without writing")
@click.option("--force", is_flag=True, help="Bypass the 50%% guardrail")
def consolidate_companies_cmd(dry_run: bool, force: bool) -> None:
    """Merge duplicate Company rows (unique-id-first, name-normalization fallback).

    \b
    Non-destructive: sets canonical_company_id on duplicates (never touches
    Notice.company_id or deletes rows), so it's fully reversible. Survivors also
    get a parent_group_key for sibling-under-parent rollup. Re-run safely as
    enrichment fills in more unique ids over time.

    Always run with --dry-run first and review the counts.
    """
    from warn_v2.scripts.consolidate_companies import consolidate_companies

    stats = consolidate_companies(dry_run=dry_run, force=force)
    suffix = " (dry run — nothing written)" if dry_run else ""
    if stats.get("aborted"):
        suffix = " (ABORTED by guardrail — re-run with --force)"
    click.echo(
        f"merged={stats['merged']} unique_id_groups={stats['unique_id_groups']} "
        f"name_groups={stats['name_groups']} total={stats['total']}{suffix}"
    )


@main.command("backfill-geo")
@click.option("--dry-run", is_flag=True, help="Preview impact without writing")
@click.option(
    "--rerun-address",
    is_flag=True,
    help=(
        "Also upgrade locations that already have coordinates but have a "
        "linked notice with a street address (ZIP/city centroid → Census accuracy)"
    ),
)
@click.option("--state", default=None, help="Limit to one state abbreviation, e.g. AZ")
@click.option(
    "--fix-out-of-state",
    is_flag=True,
    help=(
        "Instead of filling NULLs: re-geocode locations whose coordinates fall "
        "outside their own state (HQ address/ZIP pins); clears coords when no "
        "in-state result exists"
    ),
)
def backfill_geo(
    dry_run: bool, rerun_address: bool, state: str | None, fix_out_of_state: bool
) -> None:
    """Populate locations.lat/lon using address geocoding + ZIP centroid fallback.

    By default only targets locations where coordinates are NULL.
    Use --rerun-address to upgrade existing ZIP/city-centroid coordinates to
    Census street-level accuracy wherever a street address is now available.

    \b
    Examples:
      warn-v2 backfill-geo                     # fill NULLs only
      warn-v2 backfill-geo --rerun-address     # also upgrade existing centroids
      warn-v2 backfill-geo --fix-out-of-state  # repair wrong-state pins
      warn-v2 backfill-geo --dry-run           # preview without writing
    """
    if fix_out_of_state and rerun_address:
        raise click.UsageError("--fix-out-of-state and --rerun-address are mutually exclusive")

    if fix_out_of_state:
        from warn_v2.scripts.backfill_geo import fix_out_of_state as fix_oos

        stats = fix_oos(dry_run=dry_run, state_filter=state)
        suffix = " (dry run — nothing written)" if dry_run else ""
        click.echo(
            f"considered={stats['considered']} fixed={stats['fixed']} "
            f"cleared={stats['cleared']}{suffix}"
        )
        return

    from warn_v2.scripts.backfill_geo import backfill

    stats = backfill(dry_run=dry_run, rerun_address=rerun_address, state_filter=state)
    suffix = " (dry run — nothing written)" if dry_run else ""
    click.echo(
        f"considered={stats['considered']} "
        f"upgraded={stats['upgraded_address']} "
        f"filled_address={stats['filled_address']} filled_zip={stats['filled_zip']} "
        f"no_coords={stats['no_coords']}{suffix}"
    )


@main.command("backfill-county")
@click.option("--dry-run", is_flag=True, help="Preview impact without writing")
@click.option("--state", default=None, help="Limit to one state abbreviation, e.g. TX")
@click.option(
    "--repair-names",
    is_flag=True,
    help=(
        "Instead of filling NULLs: rewrite counties stored as bare Census "
        "BASENAMEs to the full NAME (\"Baltimore\" → \"Baltimore city\", "
        "\"Capitol\" → \"Capitol Planning Region\") where the employment key "
        "actually changes"
    ),
)
def backfill_county_cmd(dry_run: bool, state: str | None, repair_names: bool) -> None:
    """Fill NULL locations.county by reverse-geocoding existing coordinates.

    Uses the Census geographies API (free, no key); lookups are memoized per
    coordinate pair. Never overwrites an existing county. Locations without
    coordinates are skipped — run backfill-geo first to minimise those.

    \b
    Examples:
      warn-v2 backfill-county                 # fill NULL counties
      warn-v2 backfill-county --dry-run       # preview without writing
      warn-v2 backfill-county --state TX      # one state only
      warn-v2 backfill-county --repair-names  # fix bare-BASENAME counties
    """
    if repair_names:
        from warn_v2.scripts.backfill_county import repair_county_names

        stats = repair_county_names(dry_run=dry_run, state_filter=state)
        suffix = " (dry run — nothing written)" if dry_run else ""
        click.echo(
            f"considered={stats['considered']} repaired={stats['repaired']} "
            f"unchanged={stats['unchanged']} no_match={stats['no_match']}{suffix}"
        )
        return

    from warn_v2.scripts.backfill_county import backfill_county

    stats = backfill_county(dry_run=dry_run, state_filter=state)
    suffix = " (dry run — nothing written)" if dry_run else ""
    click.echo(
        f"considered={stats['considered']} filled={stats['filled']} "
        f"no_match={stats['no_match']} "
        f"skipped_no_coords={stats['skipped_no_coords']}{suffix}"
    )


@main.command("backfill-effective-dates")
@click.option("--dry-run", is_flag=True, help="Preview count without writing")
@click.option("--state", default=None, help="Limit to one state abbreviation, e.g. KY")
def backfill_effective_dates_cmd(dry_run: bool, state: str | None) -> None:
    """Fill in missing effective_date as notice_date + the state's notice period.

    The period is 60 days (federal WARN) or longer where a state mini-WARN law
    requires it (see warn_v2/notice_period.py). Targets notices that have a
    notice_date but a NULL effective_date — typically from state sources that
    omit the layoff/closure start date. Safe to re-run: notices that already
    have an effective_date are untouched.

    \b
    Examples:
      warn-v2 backfill-effective-dates --dry-run     # preview count
      warn-v2 backfill-effective-dates               # commit all states
      warn-v2 backfill-effective-dates --state KY    # one state only
    """
    from warn_v2.scripts.backfill_effective_dates import backfill_effective_dates

    stats = backfill_effective_dates(dry_run=dry_run, state_filter=state)
    suffix = " (dry run — nothing written)" if dry_run else ""
    click.echo(f"updated={stats['updated']}{suffix}")


@main.command("backfill-notice-dates")
@click.option("--dry-run", is_flag=True, help="Preview count without writing")
@click.option("--state", default=None, help="Limit to one state abbreviation, e.g. MI")
def backfill_notice_dates_cmd(dry_run: bool, state: str | None) -> None:
    """Clamp future notice_date values to the scrape (first-seen) date.

    A WARN notice can't be filed in the future. Some sources (e.g. MI) publish
    only the layoff/effective date, which gets stored as notice_date. This
    rewrites those rows: the forward-looking date is preserved in effective_date
    (when it's NULL) and notice_date is set to scraped_at::date. New inserts are
    already corrected at storage time; this fixes pre-existing rows.

    \b
    Examples:
      warn-v2 backfill-notice-dates --dry-run        # preview count
      warn-v2 backfill-notice-dates                  # commit all states
      warn-v2 backfill-notice-dates --state MI       # one state only
    """
    from warn_v2.scripts.backfill_notice_dates import backfill_notice_dates

    stats = backfill_notice_dates(dry_run=dry_run, state_filter=state)
    suffix = " (dry run — nothing written)" if dry_run else ""
    click.echo(f"updated={stats['updated']}{suffix}")


@main.command("backfill-ny-layoff-counts")
@click.option("--dry-run", is_flag=True, help="Preview counts without writing")
@click.option("--limit", type=int, default=None, help="Max notices to process")
@click.option(
    "--pdf-dir",
    default="/var/pdfs",
    show_default=True,
    type=click.Path(file_okay=False, path_type=Path),
    help="Root directory for stored PDFs (read-only here)",
)
def backfill_ny_layoff_counts_cmd(dry_run: bool, limit: int | None, pdf_dir: Path) -> None:
    """Fill NULL layoff_count on pre-Tableau NY notices from their WARN UNIT PDFs.

    NY notices from the old dol.ny.gov HTML listing (pre-April 2025) have no
    layoff_count and the current Tableau CSV doesn't cover them. Their
    raw_notice_url redirects to the NY DOL WARN UNIT summary PDF, which
    publishes "Total Number of Affected Workers". Fill-only: never overwrites
    an existing count. One-shot — safe to re-run (already-filled rows drop out
    of the candidate set).

    \b
    Examples:
      warn-v2 backfill-ny-layoff-counts --dry-run    # preview
      warn-v2 backfill-ny-layoff-counts              # commit
    """
    from warn_v2.scripts.backfill_ny_layoff_counts import backfill_ny_layoff_counts

    stats = backfill_ny_layoff_counts(dry_run=dry_run, limit=limit, pdf_dir=pdf_dir)
    suffix = " (dry run — nothing written)" if dry_run else ""
    click.echo(
        f"considered={stats['considered']} filled={stats['filled']} "
        f"no_count={stats['no_count']} errors={stats['errors']}{suffix}"
    )
    if stats["errors"] and not stats["filled"]:
        sys.exit(1)


@main.command("backfill-layoff-counts")
@click.option("--dry-run", is_flag=True, help="Preview counts without writing")
@click.option(
    "--state", default=None,
    help="Limit to one state abbreviation (default: CT, HI, WV)",
)
@click.option("--limit", type=int, default=None, help="Max notices to process")
@click.option(
    "--pdf-dir",
    default="/var/pdfs",
    show_default=True,
    type=click.Path(file_okay=False, path_type=Path),
    help="Root directory of stored PDFs",
)
def backfill_layoff_counts_cmd(
    dry_run: bool, state: str | None, limit: int | None, pdf_dir: Path
) -> None:
    """Fill NULL layoff_count from stored per-notice PDFs (CT/HI/WV).

    These states publish no worker counts on their listing pages; the count
    exists only inside the letter PDFs already stored by download-pdfs. Text
    is read via pdfplumber with OCR fallback for scanned letters (HI/WV), and
    the count extracted conservatively: explicit totals preferred, NULL kept
    when ambiguous, existing counts never overwritten (fill-only).

    \b
    Examples:
      warn-v2 backfill-layoff-counts --dry-run       # preview impact
      warn-v2 backfill-layoff-counts                 # CT+HI+WV
      warn-v2 backfill-layoff-counts --state CT      # one state only
    """
    from warn_v2.scripts.backfill_layoff_counts import backfill_layoff_counts

    stats = backfill_layoff_counts(
        state, limit=limit, dry_run=dry_run, pdf_dir=pdf_dir
    )
    suffix = " (dry run — nothing written)" if dry_run else ""
    click.echo(
        f"considered={stats['considered']} filled={stats['filled']} "
        f"no_count={stats['no_count']} no_text={stats['no_text']} "
        f"missing={stats['missing']} errors={stats['errors']}{suffix}"
    )


@main.command("backfill-occupations")
@click.option("--dry-run", is_flag=True, help="Preview rows without writing")
@click.option(
    "--state", default=None,
    help="Limit to one state abbreviation (default: every state with stored PDFs)",
)
@click.option("--limit", type=int, default=None, help="Max notices to process")
@click.option(
    "--pdf-dir",
    default="/var/pdfs",
    show_default=True,
    type=click.Path(file_okay=False, path_type=Path),
    help="Root directory of stored PDFs",
)
def backfill_occupations_cmd(
    dry_run: bool, state: str | None, limit: int | None, pdf_dir: Path
) -> None:
    """Fill notice_occupations from stored per-notice PDFs.

    Many WARN letters carry a "Position Titles / Number Impacted" table
    naming the actual eliminated roles. download-pdfs persists these for
    newly fetched PDFs; this backfill sweeps the already-stored PDFs through
    the same conservative table parser (rows kept only when they sum to the
    table's total). Fill-only — notices that already have occupation rows
    are skipped, so re-runs are idempotent.

    \b
    Examples:
      warn-v2 backfill-occupations --dry-run        # preview impact
      warn-v2 backfill-occupations                  # all stored PDFs
      warn-v2 backfill-occupations --state OH       # one state only
    """
    from warn_v2.scripts.backfill_occupations import backfill_occupations

    stats = backfill_occupations(
        state, limit=limit, dry_run=dry_run, pdf_dir=pdf_dir
    )
    suffix = " (dry run — nothing written)" if dry_run else ""
    click.echo(
        f"considered={stats['considered']} filled={stats['filled']} "
        f"no_table={stats['no_table']} no_text={stats['no_text']} "
        f"missing={stats['missing']} errors={stats['errors']}{suffix}"
    )


@main.command("read-letters")
@click.option("--ollama-url", envvar="OLLAMA_URL", show_default=True,
              default="http://ollama.ai.svc.cluster.local:11434")
@click.option("--model", default="qwen3:14b", show_default=True,
              help="An Ollama model, or a Claude model (claude-...), which is billed")
@click.option("--state", default=None, help="Limit to one state abbreviation")
@click.option("--limit", type=int, default=None, help="Max letters to read")
@click.option("--max-minutes", type=float, default=120, show_default=True,
              help="Stop after this long; the next run continues")
@click.option("--pdf-dir", default="/var/pdfs", show_default=True,
              type=click.Path(file_okay=False, path_type=Path),
              help="Root directory of stored PDFs")
def read_letters_cmd(ollama_url: str, model: str, state: str | None, limit: int | None,
                     max_minutes: float, pdf_dir: Path) -> None:
    """Have a language model read the stored filing letters not read yet.

    Stores what it found in notice_letter_facts and changes no notice;
    apply-letter-facts does that.
    """
    from warn_v2.db.session import session_scope
    from warn_v2.letters.backfill import read_letters
    from warn_v2.letters.models import Claude, Model, Ollama

    logging.getLogger("httpx").setLevel(logging.WARNING)  # a line per letter
    reader: Model = Claude(model) if model.startswith("claude") else Ollama(ollama_url, model)
    with session_scope() as session:
        stats = read_letters(session, reader, pdf_dir=pdf_dir, state=state, limit=limit,
                             max_minutes=max_minutes)
    click.echo(" ".join(f"{k}={v}" for k, v in stats.items()))


@main.command("apply-letter-facts")
@click.option("--dry-run", is_flag=True, help="Print what would be filled, write nothing")
@click.option("--state", default=None, help="Limit to one state abbreviation")
def apply_letter_facts_cmd(dry_run: bool, state: str | None) -> None:
    """Fill what the state did not publish from the letters that were read.

    Only an empty worker count, an empty or estimated effective date and a
    missing job title list are filled, never a value that is there.
    """
    from warn_v2.db.session import session_scope
    from warn_v2.letters.backfill import apply_facts, coverage

    def show(when: str) -> None:
        click.echo(f"{when}: " + " ".join(f"{k}={v}" for k, v in coverage(session).items()))

    with session_scope() as session:
        show("before")
        stats = apply_facts(session, state=state, echo=click.echo)
        show("after")
        if dry_run:
            session.rollback()
    click.echo(" ".join(f"{k}={v}" for k, v in stats.items())
               + (" (dry run, nothing written)" if dry_run else ""))


@main.command("backfill-historical")
@click.option(
    "--state", required=True,
    help="State to backfill: AZ, CA, DC, DE, FL, GA, HI, IL, KS, KY, MA, MD, ME, "
         "MN, MS, NC, NM, NY, OH, PA, TX, VT, WI (CO is already cumulative)",
)
@click.option("--year-start", type=int, default=None,
              help="First year to fetch (default: per-state earliest; "
                   "see docs/historical-sources.md)")
@click.option("--year-end", type=int, default=None,
              help="Last year to fetch (default: current year)")
@click.option("--dry-run", is_flag=True, help="Fetch and parse but do not write to DB")
@click.option("--limit", type=int, default=None,
              help="URL-list states only: process at most N discovered files "
                   "(pilot runs on large archives, e.g. NY's ~4,300 pages)")
def backfill_historical_cmd(
    state: str,
    year_start: int | None,
    year_end: int | None,
    dry_run: bool,
    limit: int | None,
) -> None:
    """Ingest historical WARN data for states where the regular scraper only fetches
    the current year.

    \b
    Supported states: AZ, CA, CO, DC, DE, FL, GA, HI, IL, KS, KY, MA, MD, ME, MN,
    MS, NC, NM, NY, OH, PA, TX, VT, WI.
    Per-state earliest years and the dedup protocol: docs/historical-sources.md.
    Dry runs print a duplicate preview (already_exists / near_miss counts).

    \b
    Examples:
      warn-v2 backfill-historical --state CA
      warn-v2 backfill-historical --state DC --dry-run
      warn-v2 backfill-historical --state VT --year-start 2003 --year-end 2010
      warn-v2 backfill-historical --state NY --limit 100 --dry-run
    """
    from warn_v2.scripts.backfill_historical import backfill_historical

    stats = backfill_historical(
        state,
        year_start=year_start,
        year_end=year_end,
        dry_run=dry_run,
        limit=limit,
    )
    suffix = " (dry run — nothing written)" if dry_run else ""
    click.echo(
        f"years_attempted={stats['years_attempted']} "
        f"years_ok={stats['years_ok']} "
        f"rows_seen={stats['rows_seen']} "
        f"rows_new={stats['rows_new']}"
        f"{suffix}"
    )


@main.command("ingest-file")
@click.option("--state", required=True, help="State the file's notices belong to")
@click.option(
    "--file", "path", required=True,
    type=click.Path(exists=True, dir_okay=False),
    help="Local CSV/XLSX/PDF file to ingest (e.g. a records-request response)",
)
@click.option(
    "--parser", "parser_name", default="scraper", show_default=True,
    help="'scraper' (state's regular parser), 'tabular' (generic CSV/XLSX), "
         "or a registered per-state FOIA parser",
)
@click.option("--source-url", default=None,
              help="source_url to store on the rows (default: file://<name>)")
@click.option("--dry-run", is_flag=True, help="Parse and preview but do not write to DB")
def ingest_file_cmd(
    state: str,
    path: str,
    parser_name: str,
    source_url: str | None,
    dry_run: bool,
) -> None:
    """Ingest a local WARN-notice file (e.g. a public-records response).

    \b
    Runs the same upsert path as the scrapers; dry runs print a duplicate
    preview (already_exists / near_miss counts). Request drafts and per-state
    notes live in docs/foia/.

    \b
    Examples:
      warn-v2 ingest-file --state IA --file response.xlsx --dry-run
      warn-v2 ingest-file --state SC --file notices.csv --parser tabular
    """
    from warn_v2.scripts.ingest_file import ingest_file

    stats = ingest_file(
        state,
        path,
        parser=parser_name,
        source_url=source_url,
        dry_run=dry_run,
    )
    suffix = " (dry run — nothing written)" if dry_run else ""
    click.echo(
        f"rows_seen={stats['rows_seen']} rows_new={stats['rows_new']}{suffix}"
    )


@main.command("enrich-ga")
@click.option("--limit", type=int, default=None, help="Max notices to process per run")
@click.option(
    "--pdf-dir",
    default="/var/pdfs",
    show_default=True,
    type=click.Path(file_okay=False, path_type=Path),
    help="Root directory for PDF storage",
)
@click.option("--dry-run", is_flag=True, help="Fetch and parse but do not write to DB or disk")
def enrich_ga_cmd(limit: int | None, pdf_dir: Path, dry_run: bool) -> None:
    """Enrich GA notices from TCSG entry detail pages.

    Fetches each notice's raw_notice_url and extracts: closure_type,
    effective_date, company address, zip, and the attached PDF (if any).
    Only processes notices that are still missing at least one of those fields.

    \b
    Examples:
      warn-v2 enrich-ga                    # all GA notices missing data
      warn-v2 enrich-ga --limit 20         # first 20
      warn-v2 enrich-ga --dry-run          # preview without writing
    """
    from warn_v2.scripts.enrich_ga import enrich_ga

    stats = enrich_ga(limit=limit, dry_run=dry_run, pdf_dir=pdf_dir)
    suffix = " (dry run — nothing written)" if dry_run else ""
    click.echo(
        f"considered={stats['considered']} enriched={stats['enriched']} "
        f"pdf_fetched={stats['pdf_fetched']} skipped={stats['skipped']} "
        f"errors={stats['errors']}{suffix}"
    )
    if _enrich_run_failed(stats):
        sys.exit(1)


@main.command("requeue-provider-misses")
@click.option(
    "--since",
    required=True,
    metavar="TIMESTAMP",
    help="ISO 8601 UTC instant, e.g. 2026-09-08T00:00:00 — the start of the bad window",
)
@click.option(
    "--until",
    default=None,
    metavar="TIMESTAMP",
    help="Optional end of the window (exclusive); defaults to now",
)
@click.option(
    "--retryable",
    is_flag=True,
    help="Only misses whose name now yields a fallback query (alt_queries) — "
    "for re-trying old misses after the query ladder grows",
)
@click.option("--dry-run", is_flag=True, help="Preview counts without writing")
def requeue_provider_misses_cmd(
    since: str, until: str | None, retryable: bool, dry_run: bool
) -> None:
    """Un-stamp provider misses recorded during a window, re-queueing them.

    \b
    A provider whose search is broken returns zero candidates for every company,
    and nothing downstream can tell that from "the provider has never heard of this
    company" — so the worker records genuine misses and stamps
    ``provider_attempted_at``, which drops each row out of the provider-only
    queue for good. ``reset-enrichment`` cannot bring them back: it only touches
    rows that were actually enriched. This does, for a known-bad window.

    \b
    Only ever clears the stamp on rows that are still UNENRICHED, so a real provider
    hit inside the window keeps its provenance.

    \b
    ``--retryable`` narrows the window to misses a newer ``alt_queries`` would now
    retry with a fallback query ("Aramark at General Mills" -> "Aramark"): those
    were genuine misses on the primary query but never got the fallbacks.

    \b
    Examples:
      warn-v2 requeue-provider-misses --since 2026-09-08T00:00:00 --dry-run
      warn-v2 requeue-provider-misses --since 2026-09-08T00:00:00
      warn-v2 requeue-provider-misses --since 2026-01-01T00:00:00 --retryable
    """
    from datetime import UTC, datetime

    from sqlalchemy import and_, func, select, update

    from warn_v2.companies.normalize import alt_queries
    from warn_v2.db.models import Company
    from warn_v2.db.session import session_scope

    def _parse(value: str) -> datetime:
        try:
            ts = datetime.fromisoformat(value)
        except ValueError:
            click.echo(f"not an ISO 8601 timestamp: {value!r}", err=True)
            sys.exit(1)
        return ts if ts.tzinfo else ts.replace(tzinfo=UTC)

    since_dt = _parse(since)
    until_dt = _parse(until) if until else None
    if until_dt and until_dt <= since_dt:
        click.echo("--until must be after --since", err=True)
        sys.exit(1)

    cond = and_(
        Company.provider_attempted_at.is_not(None),
        Company.provider_attempted_at >= since_dt,
        Company.enriched_at.is_(None),  # never disturb a real hit
    )
    if until_dt is not None:
        cond = and_(cond, Company.provider_attempted_at < until_dt)

    with session_scope() as session:
        if retryable:
            # alt_queries is Python, not SQL: pick the ids here, then filter on them.
            ids = [
                cid
                for cid, name in session.execute(select(Company.id, Company.name).where(cond))
                if alt_queries(name)
            ]
            cond = and_(cond, Company.id.in_(ids))
        total = session.scalar(select(func.count()).where(cond)) or 0
        window = f"{since_dt.isoformat()} .. {until_dt.isoformat() if until_dt else 'now'}"
        if retryable:
            window += ", retryable only"
        if dry_run or total == 0:
            suffix = " (dry run — nothing written)" if dry_run else ""
            click.echo(f"{total} provider misses stamped in {window}{suffix}")
            return
        session.execute(
            update(Company).where(cond).values(provider_attempted_at=None)
        )
    click.echo(f"re-queued {total} companies for another provider attempt ({window})")


def _enrich_run_failed(stats: dict) -> bool:
    """True when an enrichment run erred without accomplishing anything.

    Rate-limited sources (TCSG) block before the queue drains on most runs, so
    errors alongside banked progress are the designed success mode — and once
    the backlog drains, a healthy run is mostly skips. ``skipped`` counts as
    progress: it means pages were fetched and parsed, i.e. the source was
    reachable. Only errors with zero work of any kind is a real failure.
    """
    accomplished = (
        stats.get("enriched", 0) + stats.get("pdf_fetched", 0) + stats.get("skipped", 0)
    )
    return bool(stats.get("errors", 0)) and not accomplished


@main.command("enrich-notices")
@click.option(
    "--state",
    default=None,
    help="Limit to one state (default: run every registered enricher)",
)
@click.option("--limit", type=int, default=None, help="Max notices per state per run")
@click.option(
    "--pdf-dir",
    default="/var/pdfs",
    show_default=True,
    type=click.Path(file_okay=False, path_type=Path),
    help="Root directory for PDF storage",
)
@click.option(
    "--request-delay",
    type=float,
    default=3.0,
    show_default=True,
    metavar="SECONDS",
    help="Base delay between detail-page requests; also seeds 429/503 backoff",
)
@click.option(
    "--dry-run", is_flag=True, help="Fetch and parse but do not write to DB or disk"
)
@click.option(
    "--tolerate",
    default=None,
    help=(
        "Comma-separated states whose failure should NOT fail the run "
        "(known-blocked or chronically-flaky sources, e.g. GA). They are still "
        "enriched and their errors still logged; they just don't flip the exit code."
    ),
)
def enrich_notices_cmd(
    state: str | None,
    limit: int | None,
    pdf_dir: Path,
    request_delay: float,
    dry_run: bool,
    tolerate: str | None,
) -> None:
    """Enrich notices from per-state detail pages / attachments.

    Some state sources publish only a thin list view (employer, date, count);
    this throttled second pass fills location, closure type, effective date and
    PDFs from each notice's detail page. Runs every registered state enricher, or
    just one with --state.

    \b
    Examples:
      warn-v2 enrich-notices                     # all registered states
      warn-v2 enrich-notices --state GA          # GA only
      warn-v2 enrich-notices --request-delay 5   # gentler on rate limits
      warn-v2 enrich-notices --dry-run           # preview without writing
    """
    from warn_v2.enrich_notices.base import STAT_KEYS
    from warn_v2.enrich_notices.registry import all_enrichers, get_enricher

    if state:
        try:
            enrichers = [get_enricher(state)]
        except KeyError as e:
            raise click.BadParameter(str(e), param_hint="--state") from e
    else:
        enrichers = all_enrichers()

    if not enrichers:
        click.echo("No notice enrichers registered.")
        return

    tolerated_set = {s.strip().upper() for s in tolerate.split(",")} if tolerate else set()
    totals = dict.fromkeys(STAT_KEYS, 0)
    failed_states: list[str] = []
    tolerated_failures: list[str] = []
    for enricher in enrichers:
        stats = enricher.run(
            limit=limit, dry_run=dry_run, pdf_dir=pdf_dir, request_delay=request_delay
        )
        for k in STAT_KEYS:
            totals[k] += stats.get(k, 0)
        if _enrich_run_failed(stats):
            (tolerated_failures if enricher.state in tolerated_set else failed_states).append(
                enricher.state
            )
        click.echo(
            f"[{enricher.state}] "
            f"considered={stats.get('considered', 0)} "
            f"enriched={stats.get('enriched', 0)} "
            f"pdf_fetched={stats.get('pdf_fetched', 0)} "
            f"skipped={stats.get('skipped', 0)} "
            f"errors={stats.get('errors', 0)}"
        )

    suffix = " (dry run — nothing written)" if dry_run else ""
    click.echo(
        f"TOTAL considered={totals['considered']} enriched={totals['enriched']} "
        f"pdf_fetched={totals['pdf_fetched']} skipped={totals['skipped']} "
        f"errors={totals['errors']}{suffix}"
    )
    if tolerated_failures:
        click.echo(
            f"tolerated failures (not failing run): {', '.join(tolerated_failures)}",
            err=True,
        )
    if failed_states:
        click.echo(f"states with errors and no progress: {', '.join(failed_states)}")
        sys.exit(1)


@main.command("download-pdfs")
@click.option("--state", default=None, help="State abbreviation (default: all PDF-bearing states)")
@click.option("--limit", type=int, default=None, help="Max PDFs to fetch per run")
@click.option(
    "--pdf-dir",
    default="/var/pdfs",
    show_default=True,
    type=click.Path(file_okay=False, path_type=Path),
    help="Root directory for PDF storage",
)
@click.option("--dry-run", is_flag=True, help="Fetch and parse but do not write to disk or DB")
@click.option(
    "--prune-non-pdf",
    is_flag=True,
    help="Instead of downloading: delete stored files that aren't PDFs and clear pdf_path",
)
@click.option(
    "--re-extract",
    is_flag=True,
    help="Instead of downloading: re-run field extraction over already-stored PDFs",
)
def download_pdfs_cmd(
    state: str | None,
    limit: int | None,
    pdf_dir: Path,
    dry_run: bool,
    prune_non_pdf: bool,
    re_extract: bool,
) -> None:
    """Download per-notice PDFs and enrich notices with extracted fields.

    Targets notices that have a raw_notice_url but no stored pdf_path.
    PDFs are saved to PDF_DIR/{state}/{notice_id}.pdf and notices are updated
    with any fields extractable from the PDF content (layoff_count, effective_date,
    address, city, zip). Then stores the reasons the letters give for evidence
    search, without anyone's name or contact details, for up to an hour.

    \b
    Examples:
      warn-v2 download-pdfs --state AK              # Alaska only
      warn-v2 download-pdfs --state CT --limit 200  # first 200 CT PDFs
      warn-v2 download-pdfs --dry-run               # preview without writing
      warn-v2 download-pdfs --prune-non-pdf         # clean up stored non-PDF files
      warn-v2 download-pdfs --re-extract            # re-read stored PDFs (no network)
    """
    if prune_non_pdf and re_extract:
        raise click.UsageError("--prune-non-pdf and --re-extract are mutually exclusive")

    if prune_non_pdf:
        from warn_v2.scripts.download_pdfs import prune_non_pdf as prune

        stats = prune(state, dry_run=dry_run, pdf_dir=pdf_dir)
        suffix = " (dry run — nothing written)" if dry_run else ""
        click.echo(
            f"checked={stats['checked']} pruned={stats['pruned']} "
            f"missing={stats['missing']} kept={stats['kept']}{suffix}"
        )
        return

    if re_extract:
        from warn_v2.scripts.download_pdfs import re_extract as reextract

        stats = reextract(state, limit=limit, dry_run=dry_run, pdf_dir=pdf_dir)
        suffix = " (dry run — nothing written)" if dry_run else ""
        click.echo(
            f"considered={stats['considered']} enriched={stats['enriched']} "
            f"missing={stats['missing']} errors={stats['errors']}{suffix}"
        )
        return

    from warn_v2.reports.writable import require_writable
    from warn_v2.scripts.download_pdfs import download_pdfs

    if not dry_run:
        # Per-file storage errors are swallowed below, so an unwritable volume
        # would otherwise "succeed" with errors=N and store nothing.
        require_writable(pdf_dir)
    stats = download_pdfs(state, limit=limit, dry_run=dry_run, pdf_dir=pdf_dir)
    suffix = " (dry run — nothing written)" if dry_run else ""
    click.echo(
        f"fetched={stats['fetched']} enriched={stats['enriched']} "
        f"skipped={stats['skipped']} errors={stats['errors']}{suffix}"
    )
    if not dry_run:
        from warn_v2.db.session import session_scope
        from warn_v2.evidence.letters import index_letters

        with session_scope() as session:
            letters = index_letters(session, pdf_dir, state=state)
        click.echo(
            f"letters_indexed={letters.indexed} no_reason={letters.no_reason} "
            f"missing={letters.missing} failed={letters.failed}"
        )
    # Individual HTTP/storage errors (404s, bad URLs, stale links) are expected
    # and retryable — the notice keeps pdf_path=NULL and will be retried next run.
    # Exiting non-zero on any error would mark the CronJob Failed every time a
    # single URL is broken, the same pattern that plagued scrape-all with GA.
    # The error count is visible in the logs; alerting belongs on the DB side.


@main.command("audit")
@click.option("--state", default=None, help="Limit to one state abbreviation, e.g. CA")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON")
@click.option("--markdown", is_flag=True, help="Emit the STATE_AUDIT.md table body")
@click.option(
    "--check-links",
    is_flag=True,
    help="Also HEAD-sample each flagged state's raw_notice_url links (network)",
)
def audit_cmd(state: str | None, as_json: bool, markdown: bool, check_links: bool) -> None:
    """Audit data quality across all jurisdictions (or one).

    Runs a single pass over the DB and scores each state against the data-quality
    rubric: field fill-rates, PDF coverage, per-year completeness, geocoding,
    company enrichment, scraper health, and sanity checks.  Each row lists the
    rubric items that failed (flags) and, in markdown mode, the remediation
    command that addresses them.

    \b
    Examples:
      warn-v2 audit                  # table for all jurisdictions
      warn-v2 audit --state CA       # one state
      warn-v2 audit --json           # full structured output
      warn-v2 audit --markdown       # STATE_AUDIT.md table body
      warn-v2 audit --check-links    # also verify PDF source links resolve
    """
    from warn_v2.db.session import session_scope
    from warn_v2.scripts.audit import (
        audit_states,
        render_json,
        render_markdown,
        render_table,
    )
    from warn_v2.scripts.audit import (
        check_links as _check_links,
    )

    with session_scope() as session:
        audits = audit_states(session, state_filter=state)
        if check_links:
            for a in audits:
                if a.active and a.pdf_state and a.pdf_eligible:
                    checked, dead = _check_links(session, a.state)
                    a.link_sample, a.link_dead = checked, dead
                    a.finalize()

    if as_json:
        click.echo(render_json(audits))
    elif markdown:
        click.echo(render_markdown(audits))
    else:
        click.echo(render_table(audits))


@main.command("cadence-report")
@click.option("--state", default=None, help="Limit to one state abbreviation, e.g. CA")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON")
@click.option("--markdown", is_flag=True, help="Emit a markdown table (with caveats)")
@click.option(
    "--since-days",
    type=int,
    default=None,
    metavar="N",
    help="Only consider runs from the last N days (default: all history)",
)
def cadence_report_cmd(
    state: str | None, as_json: bool, markdown: bool, since_days: int | None
) -> None:
    """Report how often each state's source actually publishes new notices.

    Aggregates scraper_runs history per state: how many runs found new rows,
    the median gap between new-row days, and a suggested schedule tier
    (hot/steady/slow/dormant). Sampling is once per day, so intra-day
    publication frequency is not detectable; backfill spikes inflate old
    history — prefer --since-days 90.

    \b
    Examples:
      warn-v2 cadence-report                       # table for all jurisdictions
      warn-v2 cadence-report --state CA            # one state
      warn-v2 cadence-report --json                # machine-readable
      warn-v2 cadence-report --markdown --since-days 180
    """
    from datetime import UTC, datetime, timedelta

    from warn_v2.db.session import session_scope
    from warn_v2.scripts.cadence import (
        cadence_states,
        render_json,
        render_markdown,
        render_table,
    )

    since = (
        datetime.now(UTC) - timedelta(days=since_days) if since_days else None
    )
    with session_scope() as session:
        rows = cadence_states(session, state_filter=state, since=since)

    if as_json:
        click.echo(render_json(rows))
    elif markdown:
        click.echo(render_markdown(rows))
    else:
        click.echo(render_table(rows))


@main.command("fetch-bls")
@click.option(
    "--start-year",
    type=int,
    default=None,
    metavar="YYYY",
    help="Earliest year to fetch (default: three years back, enough to catch revisions)",
)
@click.option(
    "--end-year",
    type=int,
    default=None,
    metavar="YYYY",
    help="Latest year to fetch (default: this year)",
)
def fetch_bls_cmd(start_year: int | None, end_year: int | None) -> None:
    """Refresh BLS economic indicators into the bls_series table.

    Fetches every catalogued series — CPS unemployment rates, LAUS state rates,
    CES payroll levels and JOLTS turnover — and upserts them, so revised BLS
    figures overwrite what we stored. Backs the indicator charts that sit under
    the layoff time series.

    Fails the run if too few series come back with data: a wrong series id
    returns an empty result rather than an error, so coverage is the only
    signal that the id layouts still match what BLS publishes.

    Then refreshes county employment (QCEW, the newest two years) and gives
    every notice its county's base again, so a new annual release reaches the
    notice pages without a deploy. Fails if a release is overdue.

    
    Examples:
      warn-v2 fetch-bls                    # rolling three-year refresh
      warn-v2 fetch-bls --start-year 2000  # full history backfill
    """
    from datetime import UTC, datetime

    from warn_v2.db.session import session_scope
    from warn_v2.labor.ingest import refresh_bls

    start = start_year if start_year is not None else datetime.now(UTC).year - 3
    with session_scope() as session:
        result = refresh_bls(session, start_year=start, end_year=end_year)
    click.echo(
        f"{result.with_data}/{result.requested} series "
        f"({result.coverage:.0%}), {result.rows_written} rows upserted"
    )
    if result.empty_series:
        click.echo(
            f"no data in span for {len(result.empty_series)} series: "
            f"{', '.join(result.empty_series[:10])}",
            err=True,
        )

    from warn_v2.pipeline.county_impact import assign_county_employment
    from warn_v2.scripts.fetch_county_employment import refresh

    with session_scope() as session:
        years = refresh(session)
        stats = assign_county_employment(session)
    click.echo(
        f"county employment {', '.join(map(str, years))}: {stats['matched']} of "
        f"{stats['notices']} notices matched, {stats['updated']} updated"
    )


@main.command("fetch-news")
@click.option("--limit", type=int, default=80, show_default=True,
              help="Most companies to search in one run")
@click.option("--since-days", type=int, default=90, show_default=True,
              help="Only companies with a notice this recent")
@click.option("--recheck-days", type=int, default=14, show_default=True,
              help="Search a company again after this many days")
@click.option("--company-id", type=int, default=None, help="Search this one company, due or not")
@click.option("--dry-run", is_flag=True, help="Print what would be stored, store nothing")
def fetch_news_cmd(
    limit: int, since_days: int, recheck_days: int, company_id: int | None, dry_run: bool
) -> None:
    """Find companies' own news that may explain recent notices: layoffs, closures,
    relocations, new facilities, restructuring, mergers, bankruptcies.

    Reads each company's newsroom and SEC filings and stores headlines and
    links for the notice pages. Press stories come from scan-headlines. Then
    stores the passages of new SEC reports for evidence search.
    """
    from warn_v2.db.session import session_scope
    from warn_v2.evidence.filings import index_filings
    from warn_v2.news.run import fetch_news
    from warn_v2.news.web import Web

    logging.getLogger("httpx").setLevel(logging.WARNING)  # a line per page fetched

    with session_scope() as session:
        stats = fetch_news(
            session, limit=limit, since_days=since_days, recheck_days=recheck_days,
            company_id=company_id, dry_run=dry_run, echo=click.echo,
        )
    click.echo(
        f"checked={stats.checked} failed={stats.failed} "
        f"with_news={stats.companies_with_news} new_articles={stats.articles}"
    )
    if dry_run:
        return
    with session_scope() as session:
        filings = index_filings(session, Web())
    click.echo(
        f"filings_indexed={filings.indexed} no_section={filings.no_section} "
        f"unavailable={filings.unavailable} failed={filings.failed}"
    )


@main.command("scan-headlines")
@click.option("--archive-dir", type=click.Path(file_okay=False, path_type=Path), required=True,
              help="Where one small file per day is kept")
@click.option("--since", type=click.DateTime(["%Y-%m-%d"]), default="2020-01-01",
              show_default=True, help="Go back to this day (GDELT starts 2020-01-01)")
@click.option("--max-minutes", type=float, default=180, show_default=True,
              help="Start no new download after this long")
@click.option("--dry-run", is_flag=True, help="Print what would be stored, store nothing")
def scan_headlines_cmd(
    archive_dir: Path, since: datetime, max_minutes: float, dry_run: bool
) -> None:
    """Match GDELT's daily article lists against companies that filed notices.

    Downloads the days it doesn't have, newest first, so the first runs also
    fill in the past, a few hundred days at a time.
    """
    from datetime import UTC, datetime

    from warn_v2.db.session import session_scope
    from warn_v2.news.archive import FIRST_DAY, Archive
    from warn_v2.news.scan import MAX_FAILED, scan_headlines

    logging.getLogger("httpx").setLevel(logging.WARNING)  # a line per file

    with session_scope() as session:
        stats = scan_headlines(
            session, Archive(archive_dir), since=max(since.date(), FIRST_DAY),
            today=datetime.now(UTC).date(), max_minutes=max_minutes, dry_run=dry_run,
            echo=click.echo,
        )
    click.echo(
        f"days_downloaded={stats.downloaded} days_failed={stats.failed} days_left={stats.left} "
        f"new_articles={stats.articles} companies={len(stats.companies)}"
    )
    # One late day is fetched by the next run.
    if stats.failed >= MAX_FAILED and not stats.downloaded:
        raise click.ClickException("GDELT served no day")


@main.command("vet-news")
@click.option("--ollama-url", envvar="OLLAMA_URL", show_default=True,
              default="http://ollama.ai.svc.cluster.local:11434")
@click.option("--model", default="qwen3:14b", show_default=True)
@click.option("--max-minutes", type=float, default=120, show_default=True,
              help="Stop after this long; the next run continues")
@click.option("--dry-run", is_flag=True, help="Print what would be rejected, store nothing")
def vet_news_cmd(ollama_url: str, model: str, max_minutes: float, dry_run: bool) -> None:
    """Have a language model check the press stories matched since the last run,
    and take those that are not about the employer off the notice pages."""
    from warn_v2.db.session import session_scope
    from warn_v2.news.vet import Ollama, vet_news

    logging.getLogger("httpx").setLevel(logging.WARNING)  # a line per story

    with session_scope() as session:
        stats = vet_news(session, Ollama(ollama_url, model), max_minutes=max_minutes,
                         dry_run=dry_run, echo=click.echo)
    if stats.stopped:  # paused for a game, or down: OllamaDown alerts on the second
        click.echo(f"Ollama is not available ({stats.stopped}); the next run continues")
    click.echo(f"kept={stats.kept} rejected={stats.rejected} unclear={stats.unclear} "
               f"left={stats.left}")


@main.command("embed-evidence")
@click.option("--max-minutes", type=float, default=60, show_default=True,
              help="Stop after this long; the next run continues")
def embed_evidence_cmd(max_minutes: float) -> None:
    """Give new headlines, SEC passages and letter passages their vectors, for
    search by meaning."""
    from warn_v2.db.session import session_scope
    from warn_v2.evidence.vectors import Embedder, embed_evidence

    started = time.monotonic()
    with session_scope() as session:
        stats = embed_evidence(session, Embedder(), max_minutes=max_minutes)
    click.echo(f"embedded={stats.embedded} left={stats.left} "
               f"seconds={time.monotonic() - started:.0f}")


@main.command("cross-check")
@click.option("--state", default=None, help="Limit to one state abbreviation, e.g. CA")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON")
@click.option("--no-store", is_flag=True, help="Don't persist results (read-only preview)")
@click.option(
    "--fail-on-drift",
    type=int,
    default=None,
    metavar="N",
    help=(
        "Exit non-zero if any state has more than N notices missing_from_db. "
        "Off by default: like scrape-all, per-source noise shouldn't churn the "
        "CronJob's status — alerting belongs on the cross_check_runs table."
    ),
)
def cross_check_cmd(
    state: str | None, as_json: bool, no_store: bool, fail_on_drift: int | None
) -> None:
    """Verify stored notices against each state's live WARN page.

    Re-fetches what each state currently publishes (network) and diffs it
    against the DB, recording drift in both directions to cross_check_runs:
    notices on the page we're missing (missing_from_db) and notices we hold
    that vanished from the page within its current date window (extra_in_db).
    Read-only against notices — it never writes a Notice row.

    \b
    Examples:
      warn-v2 cross-check                  # all non-blocked states
      warn-v2 cross-check --state DC       # one state
      warn-v2 cross-check --json           # machine-readable
      warn-v2 cross-check --no-store       # preview without writing
      warn-v2 cross-check --fail-on-drift 0  # exit 1 on any missing notice
    """
    from datetime import UTC, datetime

    from warn_v2.db.session import session_scope
    from warn_v2.scripts.cross_check import (
        cross_check_states,
        persist,
        render_json,
        render_table,
    )

    # cross_check_states does the network sweep, opening a short read session
    # per state — so we never hold one transaction across the whole run. Persist
    # the collected results in a single separate short transaction.
    results = cross_check_states(state_filter=state)
    if not no_store:
        with session_scope() as session:
            persist(session, results, checked_at=datetime.now(UTC))

    click.echo(render_json(results) if as_json else render_table(results))

    if fail_on_drift is not None:
        offenders = [cc for cc in results if cc.missing_count > fail_on_drift]
        if offenders:
            summary = ", ".join(f"{cc.state}({cc.missing_count})" for cc in offenders)
            click.echo(f"missing_from_db exceeds {fail_on_drift}: {summary}", err=True)
            sys.exit(1)


@main.command("reset-enrichment")
@click.option(
    "--sources",
    default="claude,edgar",
    show_default=True,
    help="Comma-separated enrichment_source values to reset (provider is refused)",
)
@click.option(
    "--include-null-source",
    is_flag=True,
    help=(
        "Also reset enriched rows with a NULL enrichment_source AND no unique id "
        "(pre-source-field EDGAR/Claude-era rows the --sources filter can't "
        "target). Scoped to unique_id IS NULL so it never touches a real provider hit."
    ),
)
@click.option("--dry-run", is_flag=True, help="Preview counts without writing")
def reset_enrichment_cmd(sources: str, include_null_source: bool, dry_run: bool) -> None:
    """Re-queue weakly-enriched companies for the full cascade.

    \b
    Metadata-only: clears enriched_at/confidence/source so find_pending picks
    the companies up again (highest layoff impact first), but KEEPS any data
    fields already gathered (website, SIC, ...) until the re-run overwrites
    them. Use after improving the provider lookup so the provider gets another shot at
    rows that previously fell through to EDGAR/Claude.

    Always run with --dry-run first and review the counts.
    """
    from sqlalchemy import and_, func, or_, select, update

    from warn_v2.db.models import Company
    from warn_v2.db.session import session_scope

    wanted = {s.strip().lower() for s in sources.split(",") if s.strip()}
    if "provider" in wanted:
        click.echo("refusing to reset provider-enriched rows (full provider data)", err=True)
        sys.exit(1)
    if not wanted and not include_null_source:
        click.echo("no sources given", err=True)
        sys.exit(1)

    cond: Any = Company.enrichment_source.in_(wanted) if wanted else None
    if include_null_source:
        # Enriched but source-less AND id-less = legacy EDGAR/Claude rows; the
        # unique_id guard keeps any old source-less provider hit out of scope.
        null_cond = and_(
            Company.enriched_at.is_not(None),
            Company.enrichment_source.is_(None),
            Company.unique_id.is_(None),
        )
        cond = null_cond if cond is None else or_(cond, null_cond)

    if cond is None:
        click.echo("no filter conditions specified", err=True)
        sys.exit(1)

    with session_scope() as session:
        rows = session.execute(
            select(Company.enrichment_source, func.count())
            .where(cond)
            .group_by(Company.enrichment_source)
        ).all()
        total = sum(r[1] for r in rows)
        for source, count in rows:
            click.echo(f"{source or 'null'}: {count}")
        if dry_run or total == 0:
            click.echo(f"total={total} (dry run — nothing written)" if dry_run else "total=0")
            return
        session.execute(
            update(Company)
            .where(cond)
            .values(
                enriched_at=None,
                enrichment_confidence=None,
                enrichment_source=None,
                enrichment_sources=None,
                provider_attempted_at=None,  # grant another provider attempt
            )
        )
    click.echo(f"reset {total} companies — re-queued for the enrichment cascade")


_ROLES = click.Choice(["admin", "enterprise", "paid", "free"])
_MIN_PASSWORD_LEN = 12


@main.command("create-user")
@click.option("--email", required=True)
@click.option("--role", type=_ROLES, default="free", show_default=True)
@click.option(
    "--password-stdin",
    is_flag=True,
    help="Read the password from stdin (for k8s Jobs); default prompts interactively",
)
def create_user_cmd(email: str, role: str, password_stdin: bool) -> None:
    """Create an account. Accounts are admin-provisioned only (no self-signup).

    \b
    Examples:
      warn-v2 create-user --email a@b.com --role paid
      printf '%s' "$PW" | warn-v2 create-user --email a@b.com --role admin --password-stdin
    """
    from datetime import UTC, datetime

    from sqlalchemy.exc import IntegrityError

    from warn_v2.auth import hash_password
    from warn_v2.db.models import User
    from warn_v2.db.session import session_scope

    if password_stdin:
        password = sys.stdin.readline().rstrip("\n")
    else:
        password = click.prompt("Password", hide_input=True, confirmation_prompt=True)
    if len(password) < _MIN_PASSWORD_LEN:
        click.echo(f"password must be at least {_MIN_PASSWORD_LEN} characters", err=True)
        sys.exit(1)

    email = email.strip().lower()
    try:
        with session_scope() as session:
            session.add(
                User(
                    email=email,
                    password_hash=hash_password(password),
                    role=role,
                    # Admin-provisioned accounts skip the signup verification flow.
                    email_verified_at=datetime.now(UTC),
                )
            )
    except IntegrityError:
        click.echo(f"user already exists: {email}", err=True)
        sys.exit(1)
    click.echo(f"created {email} role={role}")


@main.command("invite-user")
@click.option("--email", required=True)
@click.option("--role", type=_ROLES, default="free", show_default=True)
def invite_user_cmd(email: str, role: str) -> None:
    """Create an account and email a single-use link to set its password.

    Re-running for an existing account sends a fresh link (and applies --role).
    The link is valid for 30 days and is never printed. Needs SMTP_* configured,
    so run it in the api pod:

    
      kubectl -n warn-v2 exec deploy/warn-v2-warn-v2-api --
        uv run warn-v2 invite-user --email a@b.com --role admin
    """
    import secrets

    from sqlalchemy import select

    from warn_v2 import auth
    from warn_v2.api.routes.auth import _EMAIL_RE, send_link_email
    from warn_v2.api.seo import site_base_url
    from warn_v2.db.models import User
    from warn_v2.db.session import session_scope
    from warn_v2.notifications.email import EmailNotConfigured

    email = email.strip().lower()
    if not _EMAIL_RE.match(email):
        click.echo(f"invalid email address: {email}", err=True)
        sys.exit(1)

    try:
        with session_scope() as session:
            user = session.scalar(select(User).where(User.email == email))
            if user is None:
                # Unusable random password: the account can't be logged into
                # until the invitee sets one through the emailed link.
                user = User(
                    email=email,
                    password_hash=auth.hash_password(secrets.token_urlsafe(32)),
                    role=role,
                )
                session.add(user)
                session.flush()
                action = "invited"
            else:
                if user.role != role:
                    click.echo(f"role {user.role} -> {role}")
                    user.role = role
                action = "re-invited"
            token = auth.issue_token(session, user, "invite")
            # Sent before session_scope commits: a failed send rolls back the
            # new account and token instead of leaving an unreachable user.
            send_link_email(
                email,
                "You're invited to WARN Index",
                "You've been given a WARN Index account. Use the link below to "
                f"set your password (valid for {auth.INVITE_TTL.days} days):",
                f"{site_base_url()}/api/auth/reset-page?token={token}&invite=1",
                "Set your password",
                title="Welcome to WARN Index",
            )
    except EmailNotConfigured:
        click.echo("SMTP is not configured (SMTP_HOST/USERNAME/PASSWORD); nothing sent", err=True)
        sys.exit(1)
    click.echo(f"{action} {email} role={role}; link valid {auth.INVITE_TTL.days} days")


@main.command("set-password")
@click.option("--email", required=True)
@click.option(
    "--password-stdin",
    is_flag=True,
    help="Read the password from stdin (for k8s Jobs); default prompts interactively",
)
def set_password_cmd(email: str, password_stdin: bool) -> None:
    """Change a user's password and revoke all their active sessions."""
    from sqlalchemy import delete, select

    from warn_v2.auth import hash_password
    from warn_v2.db.models import User, UserSession
    from warn_v2.db.session import session_scope

    if password_stdin:
        password = sys.stdin.readline().rstrip("\n")
    else:
        password = click.prompt("Password", hide_input=True, confirmation_prompt=True)
    if len(password) < _MIN_PASSWORD_LEN:
        click.echo(f"password must be at least {_MIN_PASSWORD_LEN} characters", err=True)
        sys.exit(1)

    with session_scope() as session:
        user = session.scalar(select(User).where(User.email == email.strip().lower()))
        if user is None:
            click.echo(f"no such user: {email}", err=True)
            sys.exit(1)
        user.password_hash = hash_password(password)
        # Compromise response: invalidate every outstanding session too.
        session.execute(delete(UserSession).where(UserSession.user_id == user.id))
    click.echo(f"password updated for {email}; active sessions revoked")


@main.command("set-role")
@click.option("--email", required=True)
@click.option("--role", type=_ROLES, required=True)
def set_role_cmd(email: str, role: str) -> None:
    """Change an existing user's role (admin | enterprise | paid | free)."""
    from sqlalchemy import select

    from warn_v2.db.models import User
    from warn_v2.db.session import session_scope

    with session_scope() as session:
        user = session.scalar(select(User).where(User.email == email.strip().lower()))
        if user is None:
            click.echo(f"no such user: {email}", err=True)
            sys.exit(1)
        user.role = role
    click.echo(f"{email} role={role}")


@main.command("export-bigquery")
@click.option("--project", envvar="BQ_PROJECT", required=True,
              help="GCP project id (or BQ_PROJECT env)")
@click.option("--dataset", default="warn_notices", show_default=True)
@click.option("--snapshot/--no-snapshot", default=True, show_default=True,
              help="Also append today's point-in-time snapshot partition")
@click.option("--dry-run", is_flag=True, help="Shape rows and report counts without loading")
def export_bigquery_cmd(project: str, dataset: str, snapshot: bool, dry_run: bool) -> None:
    """Publish enriched notices to the public BigQuery dataset (daily full refresh).

    Exports only notices whose canonical company has enrichment. Credentials
    via GOOGLE_APPLICATION_CREDENTIALS (ADC). Exits non-zero on load failure
    so the k8s Job surfaces as Failed.
    """
    from warn_v2.db.session import session_scope
    from warn_v2.scripts.bq_export import fetch_export_rows, load_to_bigquery

    with session_scope() as session:
        rows = fetch_export_rows(session)
    superseded = sum(1 for r in rows if r["is_superseded"])
    click.echo(f"shaped {len(rows)} notices ({superseded} superseded) for {project}.{dataset}")
    if dry_run:
        click.echo("dry-run: not loading")
        return
    load_to_bigquery(rows, project, dataset, snapshot=snapshot)
    click.echo(f"loaded notices{' + snapshot' if snapshot else ''} to {project}.{dataset}")


@main.command("export-public-mirror")
@click.option("--out", "out_dir", type=click.Path(file_okay=False, path_type=Path),
              default="dist", show_default=True)
@click.option("--push", is_flag=True, help="Upload the folder to the Hugging Face dataset repo")
@click.option("--repo", default="warn-index/us-warn-layoffs", show_default=True,
              envvar="HF_DATASET_REPO")
@click.option("--kaggle", "kaggle_dataset", default=None, envvar="KAGGLE_DATASET",
              metavar="OWNER/SLUG", help="Also push a new version of this Kaggle dataset")
def export_public_mirror_cmd(
    out_dir: Path, push: bool, repo: str, kaggle_dataset: str | None
) -> None:
    """Write the public dataset snapshot (parquet + csv.gz + dataset card).

    Public columns only -- never provider-enriched fields. With --push,
    uploads to Hugging Face using HF_TOKEN; with --kaggle, pushes a new
    version of an existing Kaggle dataset using KAGGLE_API_TOKEN. Each
    destination is tried even if the other fails; any failure exits non-zero
    so the k8s Job surfaces as Failed.
    """
    from warn_v2.db.session import session_scope
    from warn_v2.scripts import export_public_mirror as mirror

    if push and not os.environ.get("HF_TOKEN"):
        raise click.UsageError("--push needs HF_TOKEN")
    if kaggle_dataset:
        try:
            mirror.kaggle_auth()
        except RuntimeError as e:
            raise click.UsageError(str(e)) from e

    with session_scope() as session:
        df = mirror.write_mirror(session, out_dir)
    click.echo(f"wrote {len(df)} notices to {out_dir}")
    failed = []
    if push:
        try:
            mirror.push_mirror(out_dir, repo, os.environ["HF_TOKEN"])
            click.echo(f"pushed to https://huggingface.co/datasets/{repo}")
        except Exception as e:  # still try Kaggle; fail at the end
            logging.getLogger(__name__).exception("Hugging Face push failed")
            failed.append(f"Hugging Face: {e}")
    if kaggle_dataset:
        try:
            url = mirror.push_kaggle(out_dir, kaggle_dataset)
            click.echo(f"pushed to {url}")
        except Exception as e:
            logging.getLogger(__name__).exception("Kaggle push failed")
            failed.append(f"Kaggle: {e}")
    if failed:
        raise click.ClickException("; ".join(failed))


@main.command("kaggle-metadata")
@click.option("--out", "out_dir", type=click.Path(file_okay=False, path_type=Path),
              default="dist", show_default=True)
@click.option("--kaggle", "kaggle_dataset", envvar="KAGGLE_DATASET", metavar="OWNER/SLUG",
              default="warnindex/us-warn-act-layoff-notices-1989-2026", show_default=True)
@click.option("--cover/--no-cover", default=True, show_default=True,
              help="Also upload the bundled cover image")
def kaggle_metadata_cmd(out_dir: Path, kaggle_dataset: str, cover: bool) -> None:
    """Fill in the Kaggle dataset's metadata without pushing a new version.

    Writes the snapshot to --out (for the title's year span and the card),
    then sets title, subtitle, description, keywords, license, frequency,
    sources, the docs of the files already on Kaggle and, by default, the
    cover image. Needs KAGGLE_API_TOKEN.
    """
    from warn_v2.db.session import session_scope
    from warn_v2.scripts import export_public_mirror as mirror

    try:
        mirror.kaggle_auth()
    except RuntimeError as e:
        raise click.UsageError(str(e)) from e
    with session_scope() as session:
        mirror.write_mirror(session, out_dir)
    mirror.apply_kaggle_metadata(out_dir, kaggle_dataset,
                                 mirror.KAGGLE_COVER if cover else None)
    click.echo(f"updated metadata on https://www.kaggle.com/datasets/{kaggle_dataset}")


@main.command("issue-key")
@click.option("--email", required=True)
@click.option("--name", default=None, help="Label shown in key listings")
def issue_key_cmd(email: str, name: str | None) -> None:
    """Mint an API key for a user and print the raw key (shown only once)."""
    from sqlalchemy import select

    from warn_v2 import api_keys
    from warn_v2.db.models import User
    from warn_v2.db.session import session_scope

    with session_scope() as session:
        user = session.scalar(select(User).where(User.email == email.strip().lower()))
        if user is None:
            click.echo(f"no such user: {email}", err=True)
            sys.exit(1)
        key, raw = api_keys.create_key(session, user, name)
        click.echo(f"created key {key.prefix}… for {email}")
        click.echo(raw)


@main.command("revoke-key")
@click.option("--email", required=True)
@click.option("--prefix", required=True, help="Key prefix as shown in listings")
def revoke_key_cmd(email: str, prefix: str) -> None:
    """Revoke a user's API key(s) matching a displayed prefix."""
    from sqlalchemy import select

    from warn_v2 import api_keys
    from warn_v2.db.models import ApiKey, User
    from warn_v2.db.session import session_scope

    with session_scope() as session:
        user = session.scalar(select(User).where(User.email == email.strip().lower()))
        if user is None:
            click.echo(f"no such user: {email}", err=True)
            sys.exit(1)
        matches = list(
            session.scalars(
                select(ApiKey).where(
                    ApiKey.user_id == user.id,
                    ApiKey.prefix == prefix,
                    ApiKey.revoked_at.is_(None),
                )
            )
        )
        if not matches:
            click.echo(f"no active key with prefix {prefix} for {email}", err=True)
            sys.exit(1)
        for key in matches:
            api_keys.revoke_key(session, key)
    click.echo(f"revoked {len(matches)} key(s) for {email}")


@main.command("list-users")
def list_users_cmd() -> None:
    """List accounts (email, role, created_at)."""
    from sqlalchemy import select

    from warn_v2.db.models import User
    from warn_v2.db.session import session_scope

    with session_scope() as session:
        for u in session.scalars(select(User).order_by(User.email)):
            click.echo(f"{u.email}\t{u.role}\t{u.created_at:%Y-%m-%d}")


@main.command("delete-user")
@click.option("--email", required=True)
def delete_user_cmd(email: str) -> None:
    """Delete an account and its sessions."""
    from sqlalchemy import delete, select

    from warn_v2.db.models import User, UserSession
    from warn_v2.db.session import session_scope

    with session_scope() as session:
        user = session.scalar(select(User).where(User.email == email.strip().lower()))
        if user is None:
            click.echo(f"no such user: {email}", err=True)
            sys.exit(1)
        # Explicit session delete: SQLite (tests) doesn't enforce FK CASCADE
        # without the foreign_keys pragma; explicit works on both backends.
        session.execute(delete(UserSession).where(UserSession.user_id == user.id))
        session.delete(user)
    click.echo(f"deleted {email}")


@main.command("send-alert-digest")
def send_alert_digest_cmd() -> None:
    """Email confirmed subscribers any new WARN notices matching their filters.

    Run on a schedule shortly after the daily scrape. Each subscription's
    watermark advances only on a successful send, so reruns are safe.
    """
    from datetime import UTC, datetime

    from warn_v2.db.session import session_scope
    from warn_v2.notifications.digest import run_digest

    with session_scope() as session:
        summary = run_digest(session, datetime.now(UTC))
    click.echo(
        f"subscriptions={summary['subscriptions']} emailed={summary['emailed']} "
        f"notices={summary['notices']} failed={summary['failed']} "
        f"not_due={summary['not_due']}"
    )


@main.command("post-alerts")
@click.option("--dry-run", is_flag=True, help="Log the posts that would go out; write nothing.")
@click.option("--min-layoffs", type=int, default=250, show_default=True)
@click.option("--max-posts", type=int, default=5, show_default=True,
              help="Cap per platform per run, so one big scrape can't flood a feed.")
@click.option("--platform", "platforms", default="bluesky,discord,slack", show_default=True,
              help="Comma-separated channels; unconfigured ones are skipped.")
def post_alerts_cmd(dry_run: bool, min_layoffs: int, max_posts: int, platforms: str) -> None:
    """Announce large new WARN notices on Bluesky and chat webhooks.

    Each notice is posted at most once per platform (notice_social_posts).
    """
    from datetime import UTC, datetime

    from warn_v2.db.session import session_scope
    from warn_v2.social.run import PLATFORMS, run_alerts

    chosen = [p.strip() for p in platforms.split(",") if p.strip()]
    unknown = sorted(set(chosen) - set(PLATFORMS))
    if unknown:
        raise click.BadParameter(
            f"unknown platform(s): {', '.join(unknown)}", param_hint="--platform"
        )
    with session_scope() as session:
        summary = run_alerts(
            session,
            now=datetime.now(UTC),
            platforms=chosen,
            min_layoffs=min_layoffs,
            max_posts=max_posts,
            dry_run=dry_run,
        )
    click.echo(" ".join(f"{p}={n}" for p, n in summary.items()) + (" (dry run)" if dry_run else ""))


@main.command("sentiment-report")
@click.option(
    "--reports-dir",
    default="/var/reports",
    show_default=True,
    type=click.Path(file_okay=False, path_type=Path),
    help="Directory for the JSON outputs",
)
@click.option("--dry-run", is_flag=True, help="Compute everything but write no files")
def sentiment_report_cmd(reports_dir: Path, dry_run: bool) -> None:
    """Export the weekly report figures as JSON.

    Writes payloads.json (per state, US, and NAICS sector: trailing 90 days
    vs the prior 90, the same window last year, trailing 12 months, a
    12-month series, a 6-month forecast, and BLS context), industries.json
    (the scorecard grid), forecasts.json (the forecast charts), and
    outlook.json (trend tests, the unemployment link, and claims). The
    reports themselves are written by the /layoff-sentiment Claude Code
    skill from payloads.json, served at /api/reports/payloads. The current
    reports and the last run's JSON are first copied to archive/<date>/.
    """
    import json
    from datetime import date

    from warn_v2.companies.naics import NAICS_SECTORS
    from warn_v2.db.session import session_scope
    from warn_v2.reports.bls import fetch_bls_context
    from warn_v2.reports.forecast import FORECASTS_JSON, build_forecasts
    from warn_v2.reports.generate import _atomic_write, generate_payloads
    from warn_v2.reports.history import archive_figures, archive_published
    from warn_v2.reports.writable import require_writable

    if not dry_run:
        require_writable(reports_dir)  # fail in seconds, not after the payloads
        # Keep the last figures and the current reports before they are
        # replaced. Fail-open: this week's figures matter more.
        try:
            kept = archive_figures(reports_dir) + archive_published(reports_dir)
            click.echo(f"archived={kept}")
        except OSError as exc:
            click.echo(f"archived=failed ({exc})", err=True)
    # BLS macro context rides in the national + industry payloads.
    # Fail-open: None is fine.
    bls = fetch_bls_context([sid for sid, _, _ in NAICS_SECTORS])
    click.echo(f"bls_context={'ok' if bls else 'unavailable'}")
    with session_scope() as session:
        stats = generate_payloads(
            session,
            reports_dir=reports_dir,
            as_of=date.today(),
            bls=bls,
            dry_run=dry_run,
            progress=click.echo,
        )
        # Fail-open: a forecasts.json build failure must never break the
        # weekly run.
        try:
            forecasts = build_forecasts(session)
            if not dry_run:
                _atomic_write(reports_dir, FORECASTS_JSON, json.dumps(forecasts, indent=2))
            click.echo(f"forecasts={len(forecasts['jurisdictions'])}")
        except Exception as exc:
            click.echo(f"forecasts=failed ({exc})", err=True)
        # Fail-open, same as forecasts.json.
        try:
            from warn_v2.outlook.build import OUTLOOK_JSON, build_outlook

            outlook = build_outlook(session)
            if not dry_run:
                _atomic_write(reports_dir, OUTLOOK_JSON, json.dumps(outlook, indent=2))
            click.echo(f"outlook_claims={len(outlook['claims'])}")
        except Exception as exc:
            click.echo(f"outlook=failed ({exc})", err=True)

    suffix = " (dry run — nothing written)" if dry_run else ""
    click.echo(f"payloads={stats['total']} insufficient={stats['insufficient']}{suffix}")


def _load_ml_events(from_jsonl: Path | None, as_of: object, er_keys: bool = False) -> tuple:
    """(cutoff, notices, events) for the repeat-risk backtests: one loader, so
    the classifier and survival backtests always see the same events.
    er_keys: group notices by the entity-resolution clustering instead of
    today's canonical companies (needs the database)."""
    from datetime import date, datetime

    from warn_v2.ml.events import build_events, load_notices, load_notices_jsonl

    cutoff = as_of.date() if isinstance(as_of, datetime) else date.today()
    if er_keys and from_jsonl is not None:
        raise click.UsageError("--er-keys needs the database, not --from-jsonl")
    if from_jsonl is not None:
        notices = load_notices_jsonl(from_jsonl)
    else:
        from warn_v2.db.session import session_scope

        with session_scope() as session:
            key_map = None
            if er_keys:
                from warn_v2.ml.er.remap import er_company_keys

                fitted, overrides = _er_fit(session)
                key_map = er_company_keys(fitted, overrides, _rejected_pairs(session))
            notices = load_notices(session, key_map=key_map)
    events = build_events(notices, as_of=cutoff)
    click.echo(f"notices={len(notices)} events={len(events)} "
               f"labelled={int(events['labelled'].sum())}")
    return cutoff, notices, events


@main.command("ml-backtest")
@click.option(
    "--out",
    "out_dir",
    default="/var/reports",
    show_default=True,
    type=click.Path(file_okay=False, path_type=Path),
    help="Directory for repeat_risk_backtest.{json,md}",
)
@click.option(
    "--from-jsonl",
    type=click.Path(dir_okay=False, exists=True, path_type=Path),
    default=None,
    help="Read notices from a /api/notices snapshot (one object per line) instead of the DB",
)
@click.option("--as-of", type=click.DateTime(["%Y-%m-%d"]), default=None,
              help="Data cutoff (default: today)")
@click.option("--first-year", default=2010, show_default=True, help="First test year")
@click.option("--er-keys", is_flag=True, default=False,
              help="Group notices by the entity-resolution clustering (needs the DB); "
                   "reports get an _er suffix")
def ml_backtest_cmd(
    out_dir: Path, from_jsonl: Path | None, as_of: object, first_year: int, er_keys: bool
) -> None:
    """Rolling-origin backtest of the repeat-layoff model (see docs/ml/)."""
    import json

    from warn_v2.ml.backtest import default_years, run_backtest
    from warn_v2.ml.report import build_report, render_markdown

    cutoff, notices, events = _load_ml_events(from_jsonl, as_of, er_keys)
    result = run_backtest(events, default_years(cutoff, first_year))
    report = build_report(notices, events, result, as_of=cutoff)
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = "repeat_risk_backtest" + ("_er" if er_keys else "")
    (out_dir / f"{stem}.json").write_text(json.dumps(report, indent=2, default=str))
    (out_dir / f"{stem}.md").write_text(render_markdown(report), encoding="utf-8")
    click.echo(f"folds={len(result.folds)} chosen={report['chosen']['model']} "
               f"pr_auc={report['pooled'][report['chosen']['model']]['pr_auc']:.3f}")


@main.command("ml-survival-backtest")
@click.option(
    "--out",
    "out_dir",
    default="/var/reports",
    show_default=True,
    type=click.Path(file_okay=False, path_type=Path),
    help="Directory for repeat_risk_survival.{json,md}",
)
@click.option(
    "--from-jsonl",
    type=click.Path(dir_okay=False, exists=True, path_type=Path),
    default=None,
    help="Read notices from a /api/notices snapshot (one object per line) instead of the DB",
)
@click.option("--as-of", type=click.DateTime(["%Y-%m-%d"]), default=None,
              help="Data cutoff (default: today)")
@click.option("--first-year", default=2010, show_default=True, help="First test year")
@click.option("--er-keys", is_flag=True, default=False,
              help="Group notices by the entity-resolution clustering (needs the DB); "
                   "reports get an _er suffix")
def ml_survival_backtest_cmd(
    out_dir: Path, from_jsonl: Path | None, as_of: object, first_year: int, er_keys: bool
) -> None:
    """Rolling-origin backtest of the discrete-time survival model against the
    shipped repeat-layoff classifier (see docs/ml/)."""
    from warn_v2.ml.backtest import default_years
    from warn_v2.ml.survival import run_survival_backtest
    from warn_v2.ml.survival_report import build_survival_report, render_survival_markdown
    from warn_v2.ml.train import _json

    cutoff, _, events = _load_ml_events(from_jsonl, as_of, er_keys)
    result = run_survival_backtest(events, default_years(cutoff, first_year))
    if not result.folds:
        raise click.ClickException("no fold had enough data")
    report = build_survival_report(events, result, as_of=cutoff)
    out_dir.mkdir(parents=True, exist_ok=True)
    # Strict JSON (NaN -> null): a single-class fold leaves metrics undefined.
    stem = "repeat_risk_survival" + ("_er" if er_keys else "")
    (out_dir / f"{stem}.json").write_text(_json(report), encoding="utf-8")
    (out_dir / f"{stem}.md").write_text(render_survival_markdown(report), encoding="utf-8")
    p = report["pooled"]
    click.echo(f"folds={len(result.folds)} hazard_gbm_pr_auc={p['hazard_gbm']['pr_auc']:.3f} "
               f"gbm_pr_auc={p['gbm']['pr_auc']:.3f} adopt={report['decision']['adopt']}")



def _rejected_pairs(session: Session) -> set[frozenset[int]]:
    """Admin-rejected merge suggestions, or none when this role can't read
    them (warn_ml_ro before the suggestions table's SELECT grant)."""
    from sqlalchemy.exc import DBAPIError

    from warn_v2.ml.er.suggest import decided_pairs

    try:
        return decided_pairs(session)[1]
    except DBAPIError:
        session.rollback()
        click.echo("no SELECT on company_merge_suggestions: no rejected pairs applied")
        return set()


def _er_fit(session: Session) -> tuple[Fitted, pd.DataFrame]:
    import pandas as pd
    from sqlalchemy import select

    from warn_v2.db.models import CompanyMergeOverride
    from warn_v2.ml.er.records import load_profiles
    from warn_v2.ml.er.run import fit_all

    profiles = load_profiles(session)
    overrides = pd.DataFrame(
        session.execute(
            select(CompanyMergeOverride.company_id, CompanyMergeOverride.target_company_id)
        ).all(),
        columns=["company_id", "target_company_id"],
    )
    click.echo(f"companies={len(profiles)} overrides={len(overrides)}")
    return fit_all(profiles), overrides


@main.command("ml-er-eval")
@click.option(
    "--reports-dir",
    default="/var/reports",
    show_default=True,
    type=click.Path(file_okay=False, path_type=Path),
    help="Reads er/gold.csv if present; writes er/er_eval.{json,md} (aggregates only)",
)
def ml_er_eval_cmd(reports_dir: Path) -> None:
    """Evaluate learned entity resolution against the heuristic consolidator.
    Read-only on the database (see docs/ml/entity-resolution-model-card.md)."""
    import json
    from datetime import date

    from warn_v2.db.session import session_scope
    from warn_v2.ml.er.run import evaluate, load_gold, render_markdown

    out = reports_dir / "er"
    out.mkdir(parents=True, exist_ok=True)
    from sqlalchemy.exc import DBAPIError

    from warn_v2.ml.er.suggest import load_feedback

    with session_scope() as session:
        fitted, overrides = _er_fit(session)
        try:
            feedback = load_feedback(session, fitted.profiles)
        except DBAPIError:
            # warn_ml_ro predates the suggestions table's SELECT grant.
            session.rollback()
            feedback = None
            click.echo("no SELECT on company_merge_suggestions: skipping admin feedback")
    gold_path = out / "gold.csv"
    gold = load_gold(gold_path, fitted.profiles) if gold_path.exists() else None
    report = evaluate(fitted, overrides, gold, feedback)
    (out / "er_eval.json").write_text(json.dumps(report, indent=2, default=str))
    (out / "er_eval.md").write_text(render_markdown(report, date.today()), encoding="utf-8")
    click.echo(f"pairs={report['data']['candidate_pairs']} "
               f"weak_pr_auc={report['weak_oof']['model']['pr_auc']:.3f} "
               f"gold={'yes' if gold is not None else 'no'}")


@main.command("ml-er-sample")
@click.option(
    "--reports-dir",
    default="/var/reports",
    show_default=True,
    type=click.Path(file_okay=False, path_type=Path),
    help="Writes er/gold_candidates.csv (employer names: keep it on the PVC)",
)
@click.option("--n", "n_pairs", default=400, show_default=True, help="Pairs to sample")
@click.option("--seed", default=0, show_default=True)
def ml_er_sample_cmd(reports_dir: Path, n_pairs: int, seed: int) -> None:
    """Sample candidate pairs, stratified by score band and enrichment, for
    hand-labelling the ER gold set (fill `same` with 1, 0 or ?)."""
    from warn_v2.db.session import session_scope
    from warn_v2.ml.er.run import sample_gold_candidates

    out = reports_dir / "er"
    out.mkdir(parents=True, exist_ok=True)
    with session_scope() as session:
        fitted, _ = _er_fit(session)
    sample = sample_gold_candidates(fitted, n=n_pairs, seed=seed)
    sample.to_csv(out / "gold_candidates.csv", index=False)
    click.echo(f"wrote {len(sample)} pairs to {out / 'gold_candidates.csv'}")


@main.command("ml-er-suggest")
@click.option("--min-score", default=0.8, show_default=True,
              help="Smallest average pair score between two groups worth proposing")
@click.option("--limit", default=200, show_default=True, help="Most proposals to keep")
@click.option("--dry-run", is_flag=True, default=False, help="Print, write nothing")
def ml_er_suggest_cmd(min_score: float, limit: int, dry_run: bool) -> None:
    """Propose company merges for the admin queue (company_merge_suggestions).
    Writes only that table; companies change when an admin accepts."""
    from datetime import UTC, datetime

    from warn_v2.db.session import session_scope
    from warn_v2.ml.er.suggest import decided_pairs, suggestions, write_suggestions

    with session_scope() as session:
        fitted, overrides = _er_fit(session)
        decided, rejected = decided_pairs(session)
        proposals = suggestions(fitted, overrides, decided, rejected,
                                min_score=min_score, limit=limit)
        version = "er-" + datetime.now(UTC).strftime("%Y%m%d") + (
            f"-{tag}" if (tag := os.getenv("WARN_IMAGE_TAG")) else "")
        click.echo(f"proposals={len(proposals)} min_score={min_score} version={version}")
        if dry_run:
            click.echo(proposals.to_string(index=False))
            session.rollback()
            return
        stats = write_suggestions(session, proposals, version)
        session.commit()
    click.echo(" ".join(f"{k}={v}" for k, v in stats.items()))


@main.command("ml-train")
@click.option(
    "--reports-dir",
    default="/var/reports",
    show_default=True,
    type=click.Path(file_okay=False, path_type=Path),
    help="Reports PVC: model artifacts go under models/repeat_risk/<version>/",
)
def ml_train_cmd(reports_dir: Path) -> None:
    """Weekly repeat-layoff train -> gate -> score (shadow mode; see docs/ml/)."""
    import json
    from datetime import UTC, datetime

    from warn_v2.db.session import session_scope
    from warn_v2.ml.train import train_and_score
    from warn_v2.reports.writable import require_writable

    require_writable(reports_dir)  # before the backtest, not after it
    with session_scope() as session:
        run = train_and_score(
            session,
            as_of=datetime.now(UTC).date(),
            reports_dir=reports_dir,
            code_version=os.getenv("WARN_IMAGE_TAG"),
        )
        if run is None:
            click.echo("not enough data for a backtest yet; nothing trained")
            return
        m = json.loads(run.metrics)
        click.echo(
            f"version={run.version} algorithm={run.algorithm} promoted={run.promoted} "
            f"({run.decision}) scorer={m['scorer_version']} open={m['open_events']} "
            f"written={m['scores_written']} pruned={m['scores_pruned']} psi={m['score_psi']} "
            f"realized_n={m['realized']['n']}"
        )
    # After the commit, so the run is recorded. The failed Job raises JobFailed.
    if m["champion_stuck"]:
        raise click.ClickException(
            f"champion {m['scorer_version']} can't be loaded and the challenger failed "
            "its gates: stored scores stay, new events are not scored "
            "(see docs/ml/repeat-risk-model-card.md)"
        )

if __name__ == "__main__":
    main()
