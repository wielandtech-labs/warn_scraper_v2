"""Batch processor: find unenriched companies, run the enrichment cascade, persist results.

Cascade (cheapest first):
  1. External provider plugin (ENRICHMENT_PROVIDER_MODULE env var) — richest data
  2. SEC EDGAR lookup — free, SIC code for public companies
  3. Claude Haiku — cheap fallback for website + any remaining gaps
"""
from __future__ import annotations

import csv
import json
import logging
import re
import signal
import threading
import time
from collections import defaultdict
from collections.abc import Collection, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import cache
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from warn_v2.companies.normalize import (
    alt_queries,
    cleaned_key,
    differs_only_in_spacing,
    is_place_only,
    is_site_tail,
    is_unsearchable,
    legal_head,
    match_is_consistent,
    search_name,
)
from warn_v2.db.models import Company, Location, Notice
from warn_v2.enrichment.agent import (
    EnrichmentContext,
    EnrichmentResult,
    LLMClient,
    result_to_confidence_decimal,
    run_enrichment,
)
from warn_v2.enrichment.provider import (
    EnrichmentProvider,
    ProviderResult,
    ProviderUnavailable,
)

log = logging.getLogger(__name__)


def find_pending(
    session: Session,
    *,
    limit: int = 50,
    state_filter: str | None = None,
    rerun_below: float | None = None,
    recent_years: int | None = None,
    provider_attempted: bool | None = None,
    order_by: str = "impact",
    exclude_ids: Collection[int] | None = None,
) -> list[Company]:
    """Return companies that need enrichment, in ``order_by`` order.

    Selects companies with ``enriched_at IS NULL``.  If ``rerun_below`` is set,
    also includes companies whose ``enrichment_confidence < rerun_below``.
    If ``state_filter`` is given, only companies that have at least one notice
    for that state are returned.
    If ``recent_years`` is set, only companies that have at least one notice
    within the last N years are returned (focuses the backlog on active companies).
    ``provider_attempted`` filters on the provider attempt stamp: ``False`` = only
    companies the provider hasn't tried yet (provider-only main flow), ``True``
    = only already-attempted ones (backup-tier runs), ``None`` = no filter.
    ``exclude_ids`` drops the given company ids — used to dedupe a second,
    differently-ordered batch against the first.

    ``order_by`` picks which end of the queue this batch works:
      - "impact" (default): total workers affected across the company's
        non-superseded notices, descending — the scarce unique-id/provider lookups
        go to the biggest layoffs first.
      - "recency": most recent non-superseded notice date, descending —
        freshly-noticed companies enrich while they still fall inside the
        sentiment reports' 90-day window.
    """
    if order_by not in ("impact", "recency"):
        raise ValueError(f"unknown order_by: {order_by!r}")

    stmt = select(Company)

    if exclude_ids:
        stmt = stmt.where(Company.id.not_in(list(exclude_ids)))

    if rerun_below is not None:
        from sqlalchemy import or_

        stmt = stmt.where(
            or_(
                Company.enriched_at.is_(None),
                Company.enrichment_confidence < Decimal(str(rerun_below)),
            )
        )
    else:
        stmt = stmt.where(Company.enriched_at.is_(None))

    if provider_attempted is True:
        stmt = stmt.where(Company.provider_attempted_at.is_not(None))
    elif provider_attempted is False:
        stmt = stmt.where(Company.provider_attempted_at.is_(None))

    if state_filter:
        state_upper = state_filter.upper()
        stmt = stmt.where(
            Company.id.in_(
                select(Notice.company_id).where(
                    Notice.state == state_upper,
                    Notice.company_id.is_not(None),
                )
            )
        )

    if recent_years is not None:
        cutoff = (datetime.now(UTC) - timedelta(days=recent_years * 365)).date()
        stmt = stmt.where(
            Company.id.in_(
                select(Notice.company_id).where(
                    Notice.company_id.is_not(None),
                    Notice.notice_date >= cutoff,
                )
            )
        )

    # Tie-break on id for a deterministic order across runs.
    if order_by == "impact":
        # Rank by total workers affected across the company's own (non-superseded)
        # notices. coalesce -> 0 sorts companies with no/blank layoff counts last.
        affected = (
            select(func.coalesce(func.sum(Notice.counted_layoffs), 0))
            .where(
                Notice.company_id == Company.id,
                Notice.is_superseded.is_(False),
            )
            .correlate(Company)
            .scalar_subquery()
        )
        stmt = stmt.order_by(affected.desc(), Company.id)
    else:
        # Rank by the company's most recent (non-superseded) notice date;
        # companies with no dated notices sort last.
        latest_notice = (
            select(func.max(Notice.notice_date))
            .where(
                Notice.company_id == Company.id,
                Notice.is_superseded.is_(False),
            )
            .correlate(Company)
            .scalar_subquery()
        )
        stmt = stmt.order_by(latest_notice.desc().nullslast(), Company.id)

    stmt = stmt.limit(limit)
    return list(session.scalars(stmt))


def _load_notice_context(session: Session, company_id: int) -> list[dict]:
    """Return up to 5 recent notices for a company, for disambiguation."""
    rows = session.execute(
        select(
            Notice.state,
            Notice.company_id,
            Notice.layoff_count,
            Notice.notice_date,
        )
        .where(Notice.company_id == company_id)
        .order_by(Notice.notice_date.desc())
        .limit(5)
    ).all()

    result = []
    for row in rows:
        entry: dict = {"state": row.state}
        if row.layoff_count is not None:
            entry["layoff_count"] = row.layoff_count
        if row.notice_date is not None:
            entry["notice_date"] = row.notice_date.isoformat()
        result.append(entry)
    return result


def _persist_result(session: Session, company: Company, result: EnrichmentResult) -> None:
    """Write Claude enrichment findings back to the Company row and commit."""
    company.website = result.website
    company.sic_code = result.sic_code
    company.sic_desc = result.sic_desc
    company.unique_id = result.unique_id
    company.enrichment_confidence = result_to_confidence_decimal(result)
    company.enrichment_sources = json.dumps(result.sources) if result.sources else None
    company.enrichment_source = "claude"
    company.enriched_at = datetime.now(UTC)
    session.add(company)
    session.commit()


def _persist_provider_result(
    session: Session, company: Company, result: ProviderResult
) -> None:
    """Write external provider findings back to the Company row and commit."""
    company.website = result.website
    company.sic_code = result.sic_code
    company.sic_desc = result.sic_desc
    company.unique_id = result.unique_id
    company.naics_code = result.naics_code
    company.naics_desc = result.naics_desc
    company.employee_count = result.employee_count
    company.parent_company_name = result.parent_company_name
    company.parent_unique_id = result.parent_unique_id
    company.global_ultimate_name = result.global_ultimate_name
    company.global_ultimate_unique_id = result.global_ultimate_unique_id
    company.global_ultimate_id = result.global_ultimate_id
    company.hq_address = result.hq_address
    company.enrichment_confidence = Decimal(str(round(result.confidence, 2)))
    company.enrichment_sources = json.dumps(result.sources) if result.sources else None
    company.enrichment_source = "provider"
    company.enriched_at = datetime.now(UTC)
    session.add(company)
    session.commit()


def _persist_lookup_result(
    session: Session, company: Company, sic_code: str | None, sic_desc: str | None,
    naics_code: str | None, naics_desc: str | None, confidence: float, sources: list[str],
) -> None:
    """Write EDGAR lookup findings back to the Company row and commit."""
    company.sic_code = sic_code
    company.sic_desc = sic_desc
    company.naics_code = naics_code
    company.naics_desc = naics_desc
    company.enrichment_confidence = Decimal(str(round(confidence, 2)))
    company.enrichment_sources = json.dumps(sources) if sources else None
    company.enrichment_source = "edgar"
    company.enriched_at = datetime.now(UTC)
    session.add(company)
    session.commit()


# Sentinel for a cleaned key whose provider-enriched donors carry >=2 distinct
# unique ids: two different legal entities (franchisees) share the key — never
# propagate under it.
_DONOR_CONFLICT = object()


# Spellings that match but are different companies: the 1926-1991 airline and
# the 2010s startup that reused its name.
_NOT_SIBLINGS = frozenset({"eastern air lines"})


def _spaceless(cleaned: str) -> str:
    """Index key that ignores spacing. The prefix keeps it apart from exact keys."""
    return "~" + cleaned.replace(" ", "")


# WARN covers US worksites, but the provider used to accept foreign namesakes:
# "Sprint" is stored as a 12-person firm in Mumbai. Never spread those.
_US_ADDRESS = re.compile(r"\b(?:United States|Puerto Rico)\s*$", re.IGNORECASE)


# (state, city, county) of a company's notices, and the same by company id.
Sites = Collection[tuple[str, str | None, str | None]]
Worksites = Mapping[int, Sites]


def _load_worksites(session: Session) -> Worksites:
    sites: dict[int, set[tuple[str, str | None, str | None]]] = defaultdict(set)
    rows = session.execute(
        select(Notice.company_id, Notice.state, Location.city, Location.county)
        .outerjoin(Location, Notice.location_id == Location.id)
        .where(Notice.company_id.is_not(None))
        .distinct()
    )
    for company_id, state, city, county in rows:
        if company_id is not None:
            sites[company_id].add((state, city, county))
    return sites


def _add_donor(donors: dict, donor: Company, worksites: Worksites) -> None:
    """Register a provider-enriched company as a propagation donor, under its
    cleaned name and under the same name without spaces."""
    if donor.hq_address and not _US_ADDRESS.search(donor.hq_address):
        return
    if is_place_only(donor.name, worksites.get(donor.id, ())):
        return  # "Portland - Production Facility", enriched as a hospital
    cleaned = cleaned_key(donor.name)
    if not cleaned or is_unsearchable(cleaned) or cleaned in _NOT_SIBLINGS:
        return
    for key in (cleaned, _spaceless(cleaned)):
        existing = donors.get(key)
        if existing is None:
            donors[key] = donor
        elif existing is not _DONOR_CONFLICT and existing.unique_id != donor.unique_id:
            donors[key] = _DONOR_CONFLICT


def _load_donor_index(session: Session, worksites: Worksites) -> dict:
    """Map name key (_add_donor) -> provider-enriched donor Company (or _DONOR_CONFLICT).

    Donors are provider hits with a unique id only — the highest-quality anchor.
    edgar/claude enrichments are guesses and never propagate; siblings never
    chain (a 'sibling' row is not source='provider', so it can't donate).
    """
    donors: dict = {}
    rows = session.scalars(
        select(Company).where(
            Company.enriched_at.is_not(None),
            Company.unique_id.is_not(None),
            Company.enrichment_source == "provider",
        )
    )
    for donor in rows:
        _add_donor(donors, donor, worksites)
    return donors


@cache
def _spelling_fixes() -> dict[str, str]:
    """Misspelled -> known cleaned name, from the hand-reviewed list of filings
    that misspell a company we already enriched ("cisco sytems"). A list, not a
    similarity threshold: Quiksilver / Quicksilver and Amylin / Amylyx are one
    letter apart and are different companies."""
    path = Path(__file__).parent / "_data" / "spelling_fixes.csv"
    with path.open(encoding="utf-8", newline="") as f:
        return {r["filed_as"]: r["known_as"] for r in csv.DictReader(f)}


@cache
def _site_brands() -> frozenset[str]:
    """Cleaned names of companies whose sites file under "<name> <place>".

    A reviewed list, because a shared first word proves little: "United Regional
    Medical" is not United. Left out on purpose: franchises and licensees
    (McDonald's, YMCA, Blue Cross), every hotel and restaurant brand (the site
    is usually someone else's business), generic words, and names whose enriched
    record is a different company ("Adventist Health" is the Florida system,
    the unmatched sites belong to the California one)."""
    path = Path(__file__).parent / "_data" / "site_brands.txt"
    return frozenset(path.read_text(encoding="utf-8").split("\n")) - {""}


def _site_donor(donors: dict, cleaned: str, states: Collection[str]) -> Company | None:
    """The brand ``cleaned`` is a site of ("cinemark 12 cypress" -> Cinemark)."""
    tokens = cleaned.split()
    for n in range(len(tokens) - 1, 0, -1):
        head = " ".join(tokens[:n])
        if head in _site_brands() and is_site_tail(tokens[n:], states):
            donor = donors.get(head)
            return None if donor is _DONOR_CONFLICT else donor
    return None


def _legal_donor(donors: dict, name: str, cleaned: str, states: Collection[str]) -> Any:
    """The legal entity a site is appended to ("BASF Corporation Orrville" -> BASF)."""
    head = cleaned_key(legal_head(name))
    if not head or not cleaned.startswith(head + " "):
        return None
    tail = cleaned[len(head) :].split()
    return donors.get(head) if is_site_tail(tail, states) else None


def _find_donor(donors: dict, name: str, sites: Sites) -> Company | None:
    """The enriched company ``name`` is another spelling or a site of, if unambiguous.

    Tries the exact cleaned name, then ignoring spaces, then the reviewed
    spellings, then the legal entity a site is appended to, then known brands.
    The first key that exists decides, so "Delta Air Lines" keeps its own donor
    even though "Delta Airlines" has another unique id.

    A longer name only matches when every extra word is a place in a state it
    filed in (``sites``), a site word or a number (#565): a division or a
    partner named there can be another business.
    """
    cleaned = cleaned_key(name)
    if not cleaned or cleaned in _NOT_SIBLINGS or is_place_only(name, sites):
        return None
    states = {state for state, _, _ in sites}
    for key in (cleaned, _spaceless(cleaned)):
        donor = donors.get(key)
        if donor is _DONOR_CONFLICT:
            return None
        if donor is not None:
            same = match_is_consistent(name, donor.name) or differs_only_in_spacing(
                name, donor.name
            )
            return donor if same else None
    donor = donors.get(_spelling_fixes().get(cleaned, ""))
    if donor is None:
        donor = _legal_donor(donors, name, cleaned, states) or _site_donor(
            donors, cleaned, states
        )
    return None if donor is _DONOR_CONFLICT else donor


def _persist_sibling_result(session: Session, company: Company, donor: Company) -> None:
    """Copy a provider-enriched twin's findings onto a site-variant row.

    The donor describes the same legal entity, so all provider fields carry
    over. Confidence is capped below the donor's so the donor always wins the
    consolidator's survivor selection, and the source/provenance make the
    indirection visible (and reversible via ``reset-enrichment --sources sibling``).
    """
    company.website = donor.website
    company.sic_code = donor.sic_code
    company.sic_desc = donor.sic_desc
    company.unique_id = donor.unique_id
    company.naics_code = donor.naics_code
    company.naics_desc = donor.naics_desc
    company.employee_count = donor.employee_count
    company.parent_company_name = donor.parent_company_name
    company.parent_unique_id = donor.parent_unique_id
    company.global_ultimate_name = donor.global_ultimate_name
    company.global_ultimate_unique_id = donor.global_ultimate_unique_id
    company.global_ultimate_id = donor.global_ultimate_id
    company.hq_address = donor.hq_address
    company.enrichment_confidence = min(
        donor.enrichment_confidence or Decimal("0"), Decimal("0.90")
    )
    company.enrichment_sources = json.dumps([f"sibling:company_id={donor.id}"])
    company.enrichment_source = "sibling"
    company.enriched_at = datetime.now(UTC)
    session.add(company)
    session.commit()


def _propagate_siblings(
    session: Session, donors: dict, worksites: Worksites, *, dry_run: bool = False
) -> int:
    """Enrich every pending site-variant twin of a provider-enriched donor.

    Runs over ALL unenriched rows, not just this batch: the backlog twins are
    already stamped ``provider_attempted_at`` and therefore invisible to
    provider-only ``find_pending`` — this pre-pass is the only thing that ever
    reaches them. Idempotent: propagated rows leave the unenriched set.
    """
    if not donors:
        return 0
    count = 0
    # Scan plain (id, name) tuples, not ORM rows: the per-twin commit below
    # expires every object in the session, and attribute access on expired
    # rows would fire a refresh SELECT per remaining row of the ~20k scan.
    pending = session.execute(
        select(Company.id, Company.name).where(Company.enriched_at.is_(None))
    ).all()
    for company_id, name in pending:
        donor = _find_donor(donors, name, worksites.get(company_id, ()))
        if donor is None:
            continue
        log.info(
            "company_id=%d name=%r: sibling enrichment from company_id=%d name=%r unique_id=%r",
            company_id, name, donor.id, donor.name, donor.unique_id,
        )
        if not dry_run:
            company = session.get(Company, company_id)
            if company is not None:
                _persist_sibling_result(session, company, donor)
        count += 1
    return count


ALL_TIERS = frozenset({"provider", "edgar", "claude"})

# How many CONSECUTIVE provider failures end the tier for the rest of the run.
# The provider cannot tell the worker whether a failure was about the company
# (a query it choked on) or about itself (session dead, cap, cooldown) — both
# arrive as ProviderUnavailable. Pausing on the first one let a single
# pathological company take down every run it appeared in (2026-09: a
# 250+-char multi-entity name timed out the provider's search box, and being
# un-stamped it stayed first in the impact-ordered queue, so ~24 consecutive
# runs enriched nothing). A streak separates the two cheaply: a genuinely
# dead provider trips its own breaker and raises instantly from then on.
_MAX_PROVIDER_FAILURES = 3

# Wall-clock ceiling on ONE provider lookup. The provider drives a headless
# browser out of process, so a crashed renderer leaves its client blocked on a
# pipe that will never answer — no exception, no timeout, forever. On
# 2026-09-17 the kernel OOM-killed the enricher's renderer (not the Python
# process), and the run sat in that state for three days; with the CronJob's
# concurrencyPolicy=Forbid that suppressed every later run too. A generous
# ceiling costs nothing on the healthy path (a lookup is ~25-60 s, ~2-3 min
# worst case with navigation retries) and converts the wedge into an ordinary
# provider failure, which the breaker below already knows how to end a run on.
_PROVIDER_CALL_TIMEOUT_S = 300

# Shutting the provider down is the OTHER place a wedged browser blocks
# forever: Playwright's context.close()/stop() wait on processes to exit and
# take no timeout of their own. Shutdown is seconds' work when it works at all,
# and an orphaned browser dies with the container, so the budget is tight.
_PROVIDER_CLOSE_TIMEOUT_S = 120


@contextmanager
def _call_deadline(seconds: int, what: str):
    """Raise TimeoutError in the main thread if the block runs past ``seconds``.

    A no-op where SIGALRM is unavailable (Windows dev boxes) or off the main
    thread; prod is Linux and single-threaded, and the CronJob's
    activeDeadlineSeconds is the backstop either way.
    """
    alarm_fn = getattr(signal, "alarm", None)
    if (
        seconds <= 0
        or not hasattr(signal, "SIGALRM")
        or alarm_fn is None
        or threading.current_thread() is not threading.main_thread()
    ):
        yield
        return

    def _fire(signum, frame):
        raise TimeoutError(f"{what} exceeded {seconds}s")

    previous = signal.signal(signal.SIGALRM, _fire)
    alarm_fn(seconds)
    try:
        yield
    finally:
        alarm_fn(0)
        signal.signal(signal.SIGALRM, previous)


def enrich_batch(
    session: Session,
    client: LLMClient,
    *,
    limit: int = 50,
    recent_limit: int = 0,
    state_filter: str | None = None,
    rerun_below: float | None = None,
    dry_run: bool = False,
    inter_delay_s: float = 30.0,
    provider: EnrichmentProvider | None = None,
    recent_years: int | None = None,
    tiers: frozenset[str] | set[str] = ALL_TIERS,
) -> dict:
    """Enrich a batch of companies. Returns summary stats.

    Before the batch, a sibling pre-pass copies provider enrichment onto ALL
    pending site-variant twins of already-enriched companies (same
    name ignoring spaces, or a reviewed spelling fix, a single distinct unique id,
    faithful match) — zero provider cost, and it reaches backlog twins whose
    ``provider_attempted_at`` stamp hides them from provider-only ``find_pending``.

    Tiers (subset of {"provider", "edgar", "claude"}):
      1. ``provider.lookup()`` if a provider is configured — unique-id linkage,
         the main value. When the primary query misses, each fallback query
         (``alt_queries``: a dba/aka trade name, the entity before a glued-on
         site or second entity) gets one retry lookup. A provider MISS stamps
         ``provider_attempted_at`` and leaves the company unenriched (still
         queued, skipped on future provider-only runs) instead of falling
         through.
      2. EDGAR free lookup (SIC + approximate NAICS)
      3. Claude Haiku fallback (website + remaining gaps)

    Tier selection drives which companies are picked: a provider-only run
    takes companies the provider hasn't attempted; a run WITHOUT the provider
    tier (backup mode) takes only already-attempted ones, so the cheap tiers
    never preempt a company's one provider shot.

    Commits after each company so partial runs are safe.
    In dry_run mode the agents still run but nothing is written to the DB.

    ``inter_delay_s`` (default 30 s) is the sleep inserted *between* companies
    to respect Anthropic token-per-minute limits.  Set to 0 in tests.

    ``recent_limit`` works the pile from the other end: in addition to the
    ``limit`` highest-impact companies, up to ``recent_limit`` companies
    ordered by most-recent notice date (deduped against the impact batch) are
    enriched in the same run. Impact first — if a provider daily cap lands
    mid-run, the biggest layoffs were already attempted and the recency
    remainder stays queued for the next run.
    """
    from warn_v2.enrichment.lookup import edgar_lookup

    tiers = frozenset(tiers)
    if tiers == {"provider"}:
        provider_attempted = False
    elif "provider" not in tiers:
        provider_attempted = True
    else:
        provider_attempted = None

    # Sibling pre-pass: enrich site-variant twins of provider-enriched
    # companies for free before spending any provider budget. Must run before
    # find_pending so propagated rows drop out of the queue this same run.
    worksites = _load_worksites(session)
    donors = _load_donor_index(session, worksites)
    stats_sibling = _propagate_siblings(session, donors, worksites, dry_run=dry_run)
    if stats_sibling:
        log.info(
            "enrich_batch: propagated enrichment to %d sibling company/companies",
            stats_sibling,
        )

    companies = find_pending(
        session,
        limit=limit,
        state_filter=state_filter,
        rerun_below=rerun_below,
        recent_years=recent_years,
        provider_attempted=provider_attempted,
    )
    n_impact = len(companies)
    if recent_limit:
        companies += find_pending(
            session,
            limit=recent_limit,
            state_filter=state_filter,
            rerun_below=rerun_below,
            recent_years=recent_years,
            provider_attempted=provider_attempted,
            order_by="recency",
            exclude_ids={c.id for c in companies},
        )
    if not companies:
        log.info("enrich_batch: no pending companies found")
        return {"total": 0, "enriched": 0, "skipped": 0, "provider": 0,
                "provider_miss": 0, "provider_rejected": 0, "provider_alt": 0,
                "provider_errors": 0, "unsearchable": 0, "edgar": 0,
                "claude": 0, "sibling": stats_sibling}

    log.info(
        "enrich_batch: found %d company/companies to enrich (%d impact + %d recency)",
        len(companies), n_impact, len(companies) - n_impact,
    )
    enriched = 0
    skipped = 0
    stats_provider = 0
    stats_provider_miss = 0
    stats_provider_errors = 0
    stats_provider_rejected = 0
    stats_provider_alt = 0
    stats_unsearchable = 0
    stats_edgar = 0
    stats_claude = 0
    # Once the provider has failed _MAX_PROVIDER_FAILURES times in a row it is
    # the provider that's broken (session trip, cap, cooldown), not the
    # companies — stop calling it. An isolated failure only costs its company.
    provider_ok = True
    provider_fails = 0

    for i, company in enumerate(companies):
        # Only apply the inter-company delay before Claude calls (free tiers are fast).
        notice_ctx = _load_notice_context(session, company.id)
        state = notice_ctx[0]["state"] if notice_ctx else None
        # Search with site designators stripped ("Google - Bordeaux" -> "Google");
        # exact-ish search tiers miss the raw WARN spelling entirely otherwise.
        query = search_name(company.name)
        if query != company.name:
            log.info("company_id=%d: search query %r (from %r)", company.id, query, company.name)
        sites = worksites.get(company.id, ())
        place_only = is_place_only(company.name, sites)
        unsearchable = place_only or is_unsearchable(query)

        # A donor may have appeared mid-run (a fresh provider hit on a twin
        # earlier in this batch) — copy it instead of burning another lookup.
        donor = _find_donor(donors, company.name, sites)
        if donor is not None and donor.id != company.id:
            log.info(
                "company_id=%d name=%r: sibling enrichment from company_id=%d "
                "name=%r unique_id=%r",
                company.id, company.name, donor.id, donor.name, donor.unique_id,
            )
            if not dry_run:
                _persist_sibling_result(session, company, donor)
            enriched += 1
            stats_sibling += 1
            continue

        # ------------------------------------------------------------------ #
        # Tier 1: external provider plugin
        # ------------------------------------------------------------------ #
        if "provider" in tiers and provider is not None and provider_ok:
            attempted = True
            if unsearchable:
                # Aggressive cleaning collapsed the name to a lone generic token
                # ("Alliance"), or it is only a place ("Portland Facility"); a
                # lookup would only match by luck — treat as a miss.
                log.info(
                    "company_id=%d name=%r: query %r too generic to search; skipping provider",
                    company.id, company.name, query,
                )
                pr = None
            else:
                try:
                    with _call_deadline(
                        _PROVIDER_CALL_TIMEOUT_S, f"provider.lookup({query!r})"
                    ):
                        pr = provider.lookup(query, state)
                except ProviderUnavailable as e:
                    # The provider could not actually search this company (session
                    # trip, cap, cooldown, transport error). Don't burn its one
                    # shot: leave it un-attempted so a healthy run retries it.
                    stats_provider_errors += 1
                    provider_fails += 1
                    provider_ok = provider_fails < _MAX_PROVIDER_FAILURES
                    log.warning(
                        "company_id=%d name=%r: provider unavailable (%s) "
                        "[%d/%d consecutive]%s",
                        company.id, company.name, e, provider_fails,
                        _MAX_PROVIDER_FAILURES,
                        "" if provider_ok else "; pausing provider tier for this run",
                    )
                    attempted = False
                    pr = None
                except Exception:
                    # An unexpected error is not evidence the company is absent —
                    # treat it like unavailability so we never burn the one shot.
                    stats_provider_errors += 1
                    provider_fails += 1
                    provider_ok = provider_fails < _MAX_PROVIDER_FAILURES
                    log.exception(
                        "provider.lookup failed for company_id=%d name=%r "
                        "[%d/%d consecutive]%s",
                        company.id, company.name, provider_fails,
                        _MAX_PROVIDER_FAILURES,
                        "" if provider_ok else "; pausing provider tier for this run",
                    )
                    attempted = False
                    pr = None
                else:
                    provider_fails = 0  # a completed search is a healthy round-trip

            if attempted:
                if not dry_run:
                    # Stamp only a real attempt (hit or genuine miss) so
                    # provider-only runs drain the queue without retrying the
                    # same misses — but an unavailable provider above never
                    # reaches here, so a trip can't poison the queue.
                    company.provider_attempted_at = datetime.now(UTC)

                # Certainty guard: a heavily-stripped query can resolve to an
                # unrelated company. Only accept a hit that shares a distinctive
                # token with the ORIGINAL WARN name; otherwise reject (no unique id).
                rejected = False
                if pr is not None and not match_is_consistent(
                    company.name, pr.entity_name
                ):
                    rejected = True
                    log.warning(
                        "company_id=%d name=%r: rejected provider match entity=%r conf=%.2f "
                        "(shares no distinctive token with original)",
                        company.id, company.name, pr.entity_name, pr.confidence,
                    )
                    pr = None

                if pr is not None:
                    log.info(
                        "company_id=%d name=%r: provider hit unique_id=%r sic=%r "
                        "naics=%r conf=%.2f",
                        company.id, company.name, pr.unique_id, pr.sic_code, pr.naics_code,
                        pr.confidence,
                    )
                    if not dry_run:
                        _persist_provider_result(session, company, pr)
                        _add_donor(donors, company, worksites)  # twins later in this batch copy it
                    enriched += 1
                    stats_provider += 1
                    continue

                # The primary query missed (or resolved inconsistently) — give
                # each fallback query (the dba trade name, the entity before a
                # glued-on site or second entity, ...) one shot before recording
                # the miss. The attempt stamp above stays either way: the
                # company got its real provider shot on the primary query.
                alt_hit = None
                # Part of a place-only name is no better ("Akron/Summit" -> "Akron").
                for alt in [] if place_only else alt_queries(company.name):
                    if not provider_ok:
                        break
                    log.info(
                        "company_id=%d name=%r: fallback retry with query %r",
                        company.id, company.name, alt,
                    )
                    try:
                        with _call_deadline(
                            _PROVIDER_CALL_TIMEOUT_S, f"provider.lookup({alt!r})"
                        ):
                            pr2 = provider.lookup(alt, state)
                    except ProviderUnavailable as e:
                        stats_provider_errors += 1
                        provider_fails += 1
                        provider_ok = provider_fails < _MAX_PROVIDER_FAILURES
                        log.warning(
                            "company_id=%d name=%r: provider unavailable on fallback "
                            "retry (%s) [%d/%d consecutive]%s",
                            company.id, company.name, e, provider_fails,
                            _MAX_PROVIDER_FAILURES,
                            "" if provider_ok else "; pausing provider tier for this run",
                        )
                        pr2 = None
                    except Exception:
                        stats_provider_errors += 1
                        provider_fails += 1
                        provider_ok = provider_fails < _MAX_PROVIDER_FAILURES
                        log.exception(
                            "provider.lookup failed on fallback retry for company_id=%d "
                            "name=%r [%d/%d consecutive]%s",
                            company.id, company.name, provider_fails,
                            _MAX_PROVIDER_FAILURES,
                            "" if provider_ok else "; pausing provider tier for this run",
                        )
                        pr2 = None
                    else:
                        provider_fails = 0

                    # Faithfulness is judged against the RETRY query — a legal
                    # entity's tokens won't (and shouldn't) match its dba.
                    if pr2 is not None and not match_is_consistent(alt, pr2.entity_name):
                        log.warning(
                            "company_id=%d name=%r: rejected fallback retry match "
                            "entity=%r conf=%.2f (shares no distinctive token with %r)",
                            company.id, company.name, pr2.entity_name, pr2.confidence, alt,
                        )
                        pr2 = None
                    if pr2 is not None:
                        alt_hit = pr2
                        break

                if alt_hit is not None:
                    log.info(
                        "company_id=%d name=%r: fallback retry hit unique_id=%r sic=%r "
                        "naics=%r conf=%.2f",
                        company.id, company.name, alt_hit.unique_id, alt_hit.sic_code,
                        alt_hit.naics_code, alt_hit.confidence,
                    )
                    if not dry_run:
                        _persist_provider_result(session, company, alt_hit)
                        _add_donor(donors, company, worksites)
                    enriched += 1
                    stats_provider_alt += 1
                    continue

                if rejected:
                    stats_provider_rejected += 1
                else:
                    stats_provider_miss += 1
                if not dry_run:
                    session.commit()  # persist the miss stamp

            if not (tiers & {"edgar", "claude"}):
                # Provider-only main flow: leave unenriched for a later
                # backup-tier run rather than degrading to thin data. (Also the
                # path for an unavailable provider — the company stays queued.)
                continue

        if unsearchable:
            # EDGAR's similarity match and Claude's web search would only ever
            # match a junk/truncated query by luck — don't burn the calls. Not
            # counted in "skipped": that stat flips the CLI exit code, and an
            # unsearchable name is an expected outcome, not an agent failure.
            log.info(
                "company_id=%d name=%r: query %r unsearchable; skipping backup tiers",
                company.id, company.name, query,
            )
            stats_unsearchable += 1
            continue

        # ------------------------------------------------------------------ #
        # Tier 2: EDGAR free lookup (SIC + approximate NAICS)
        # ------------------------------------------------------------------ #
        if "edgar" not in tiers:
            lr = None
        else:
            try:
                lr = edgar_lookup(query, state)
            except Exception:
                log.exception("edgar_lookup failed for company_id=%d name=%r",
                              company.id, company.name)
                lr = None

        if lr is not None:
            log.info(
                "company_id=%d name=%r: EDGAR hit entity=%r sic=%r naics=%r conf=%.2f",
                company.id, company.name, lr.entity_name, lr.sic_code, lr.naics_code, lr.confidence,
            )
            if not dry_run:
                _persist_lookup_result(
                    session, company,
                    sic_code=lr.sic_code,
                    sic_desc=lr.sic_desc,
                    naics_code=lr.naics_code,
                    naics_desc=lr.naics_desc,
                    confidence=lr.confidence,
                    sources=lr.sources,
                )
            enriched += 1
            stats_edgar += 1
            continue

        # ------------------------------------------------------------------ #
        # Tier 3: Claude Haiku fallback
        # ------------------------------------------------------------------ #
        if "claude" not in tiers:
            continue  # leave unenriched; claude is an explicit backup tier
        if i > 0 and inter_delay_s > 0:
            log.debug("enrich_batch: sleeping %.0fs before Claude call", inter_delay_s)
            time.sleep(inter_delay_s)

        ctx = EnrichmentContext(
            company_id=company.id,
            company_name=company.name,
            notices=notice_ctx,
        )

        try:
            result = run_enrichment(ctx, client)
        except Exception:
            log.exception("enrichment failed for company_id=%d name=%r", company.id, company.name)
            skipped += 1
            continue

        if not result.proposed:
            log.warning(
                "company_id=%d name=%r: agent did not finalize (%d turns, msg=%r)",
                company.id, company.name, result.turns, result.last_message,
            )
            skipped += 1
            continue

        log.info(
            "company_id=%d name=%r: claude conf=%.2f website=%r sic=%r",
            company.id, company.name, result.confidence, result.website, result.sic_code,
        )

        if not dry_run:
            _persist_result(session, company, result)
        enriched += 1
        stats_claude += 1

    return {
        "total": len(companies),
        "enriched": enriched,
        "skipped": skipped,
        "provider": stats_provider,
        "provider_miss": stats_provider_miss,
        "provider_rejected": stats_provider_rejected,
        "provider_alt": stats_provider_alt,
        "provider_errors": stats_provider_errors,
        "unsearchable": stats_unsearchable,
        "edgar": stats_edgar,
        "claude": stats_claude,
        "sibling": stats_sibling,
    }
