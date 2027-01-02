"""Shared notice query filters.

The same set of notice filters (state, employer, closure category, industry,
date range, geocoded-only) is applied by several endpoints — the notices list
and its count query, the map-pins projection, CSV/JSON export, and the RSS
feeds. Centralising them here keeps the semantics (and the eventual switch from
substring to trigram employer search) in one place.

Each helper takes a SQLAlchemy ``Select`` over ``Notice`` and returns the
modified statement, so it composes with whatever projection/ordering the caller
has already built.
"""
from __future__ import annotations

from datetime import date

from sqlalchemy import ColumnElement, Select, select, union, union_all
from sqlalchemy.orm import aliased

from warn_v2.companies.naics import naics_filter
from warn_v2.db.models import Company, Location, Notice


def apply_stats_closure_filter(stmt: Select, closure_category: str | None) -> Select:
    """The closure filter aggregate charts use: the requested category, or by
    default everything but Non-WARN. Non-WARN Rapid Response events (MS) are
    not statutory WARN notices — keep them out of aggregate stats unless
    explicitly requested."""
    if closure_category:
        return stmt.where(Notice.closure_category == closure_category)
    return stmt.where(Notice.closure_category.is_distinct_from("Non-WARN"))


def employer_matches(text: str) -> ColumnElement[bool]:
    """Notices filed under a name containing ``text``, or linked to such a company.

    Some states file a site instead of the employer (Intel's Oregon notices say
    "Aloha Facility"), so the name we show for the company counts too. Separate
    sub-selects instead of an OR, so each one can use its trigram index.
    """
    pattern = f"%{text}%"
    filed, linked = aliased(Notice), aliased(Notice)
    known, duplicate, canonical = aliased(Company), aliased(Company), aliased(Company)
    companies = union_all(
        select(known.id).where(
            known.canonical_company_id.is_(None), known.name.ilike(pattern)
        ),
        select(duplicate.id)
        .join(canonical, canonical.id == duplicate.canonical_company_id)
        .where(canonical.name.ilike(pattern)),
    )
    return Notice.notice_id.in_(union(
        select(filed.notice_id).where(filed.employer.ilike(pattern)),
        select(linked.notice_id).where(linked.company_id.in_(companies)),
    ))


def apply_notice_filters(
    stmt: Select,
    *,
    state: str | None = None,
    employer: str | None = None,
    closure_category: str | None = None,
    supplemental: str | None = None,
    industry: str | None = None,
    subsector: str | None = None,
    min_layoffs: int | None = None,
    min_county_pct: float | None = None,
    after: date | None = None,
    before: date | None = None,
    effective_after: date | None = None,
    effective_before: date | None = None,
    geocoded_only: bool = False,
    bbox: tuple[float | None, float | None, float | None, float | None] | None = None,
    location_joined: bool = False,
    company_joined: bool = False,
) -> Select:
    """Apply the standard notice filters to a SELECT over ``Notice``.

    ``location_joined``/``company_joined`` should be True when the caller has
    already joined that table (e.g. the map-pins and export queries), so the
    filter adds only its predicate instead of a duplicate join. An
    ``industry``/``subsector`` filter inner-joins ``Company`` and so excludes
    notices with no linked company — matching the long-standing behaviour of
    the notices endpoint. (With a caller-supplied OUTER join the predicate
    still excludes company-less notices: NULL fails the NAICS match.)

    ``employer`` matches the name as filed or the linked company's name; see
    ``employer_matches``.

    ``min_layoffs`` likewise excludes notices with **no reported headcount** —
    ``layoff_count IS NULL`` fails ``>=``, and many states file notices without
    a number. Callers that surface this filter should say so.

    ``min_county_pct`` (percent of the county's jobs) excludes notices with no
    share in the same way: no headcount, or no known county.

    ``effective_after``/``effective_before`` are inclusive bounds on the date the
    layoff takes effect, our estimates included (``effective_date_estimated``);
    notices with no effective date are excluded.

    ``supplemental`` is ``"only"`` (just supplemental filings) or
    ``"exclude"`` (none of them); anything else, including None, keeps all.

    ``bbox`` is ``(min_lat, min_lon, max_lat, max_lon)`` and applies only when
    all four bounds are set — a partial box is ignored, not half-applied. It
    implies ``geocoded_only`` (NULL coordinates fail the comparisons).
    Antimeridian-crossing boxes aren't handled — irrelevant for the US.
    """
    if state:
        stmt = stmt.where(Notice.state == state.upper())
    if employer:
        stmt = stmt.where(employer_matches(employer))
    if closure_category:
        stmt = stmt.where(Notice.closure_category == closure_category)
    if supplemental == "only":
        stmt = stmt.where(Notice.is_supplemental.is_(True))
    elif supplemental == "exclude":
        stmt = stmt.where(Notice.is_supplemental.is_(False))
    industry_filter = naics_filter(Company.naics_code, industry, subsector)
    if industry_filter is not None:
        if not company_joined:
            stmt = stmt.join(Company, Notice.company_id == Company.id)
        stmt = stmt.where(industry_filter)
    if min_layoffs:
        stmt = stmt.where(Notice.layoff_count >= min_layoffs)
    if min_county_pct:
        stmt = stmt.where(Notice.county_impact_pct >= min_county_pct)
    if after:
        stmt = stmt.where(Notice.notice_date >= after)
    if before:
        stmt = stmt.where(Notice.notice_date <= before)
    if effective_after:
        stmt = stmt.where(Notice.effective_date >= effective_after)
    if effective_before:
        stmt = stmt.where(Notice.effective_date <= effective_before)
    box = bbox if bbox is not None and None not in bbox else None
    if (geocoded_only or box) and not location_joined:
        stmt = stmt.join(Location, Notice.location_id == Location.id)
    if geocoded_only:
        stmt = stmt.where(Location.lat.is_not(None), Location.lon.is_not(None))
    if box:
        min_lat, min_lon, max_lat, max_lon = box
        stmt = stmt.where(
            Location.lat >= min_lat,
            Location.lat <= max_lat,
            Location.lon >= min_lon,
            Location.lon <= max_lon,
        )
    return stmt
