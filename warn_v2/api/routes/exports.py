"""Routes: /api/notices/export and /api/companies/export.

Bulk CSV/JSON download reusing the same filters as the list endpoints
(warn_v2.api.filters). Access is role-gated via the session cookie or API key:

- anonymous / free    -> capped at FREE_EXPORT_CAP rows, public columns only
- paid                -> up to PAID_EXPORT_CAP rows, plus provider-enriched columns
                         (minus raw unique identifiers)
- enterprise / admin  -> paid columns plus raw unique identifiers

Memory discipline: exports select plain column tuples (never ORM entities) and
stream through a server-side cursor (yield_per), so peak memory is one batch
of rows regardless of export size. The previous implementation materialised
every notice as an ORM object with joined Company/Location before streaming —
a full-dataset export blew through the pod's 512Mi limit and took the API down
(OOM -> 502), seen in prod 2026-07-07.
"""
from __future__ import annotations

import csv
import io
import json
from collections.abc import Iterator, Mapping
from datetime import date
from decimal import Decimal

from fastapi import APIRouter, Depends, Query
from fastapi.responses import StreamingResponse
from sqlalchemy import Numeric, Select, cast, func, select
from sqlalchemy.orm import Session, aliased

from warn_v2.api.deps import get_current_user, get_db
from warn_v2.api.filters import apply_notice_filters
from warn_v2.companies.naics import if_industry_trusted, naics_filter
from warn_v2.db.models import Company, Location, Notice, User

router = APIRouter(tags=["export"])

FREE_EXPORT_CAP = 1_000
PAID_EXPORT_CAP = 200_000  # generous ceiling, comfortably above the full dataset
_YIELD_PER = 1_000  # rows fetched per server-side cursor batch

NOTICE_PUBLIC_COLS = [
    "notice_id", "state", "employer", "notice_date", "effective_date",
    "layoff_count", "closure_category", "company_name", "naics_code", "naics_desc",
    "city", "county", "zip", "lat", "lon", "source_url", "raw_notice_url",
    # Added later: last, so existing columns keep their positions.
    "effective_date_estimated", "is_supplemental", "notes",
]
# Event grouping (warn_v2.pipeline.events). Public, but added after the paid
# tiers' columns existed: they go after those too, so no column a paid script
# reads by position moves.
_NOTICE_EVENT_COLS = ["is_amendment", "event_id", "counted_layoffs"]
# Share of jobs in the county (warn_v2.pipeline.county_impact), last for the same reason.
_NOTICE_COUNTY_COLS = ["county_employment", "county_employment_year", "county_impact_pct"]
_NOTICE_TAIL_COLS = [*_NOTICE_EVENT_COLS, *_NOTICE_COUNTY_COLS]
NOTICE_PUBLIC_COLS = [*NOTICE_PUBLIC_COLS, *_NOTICE_TAIL_COLS]
_NOTICE_ENRICHED_COLS = [
    "parent_company_name", "global_ultimate_name", "employee_count",
]
_NOTICE_ENTERPRISE_COLS = ["company_unique_id"]

_COMPANY_PUBLIC_COLS = [
    "id", "name", "sic_code", "sic_desc", "naics_code", "naics_desc", "website",
    "enriched_at", "enrichment_confidence", "enrichment_source", "layoff_total",
]
_COMPANY_ENRICHED_COLS = [
    "parent_company_name", "global_ultimate_name", "hq_address", "employee_count",
]
_COMPANY_ENTERPRISE_COLS = ["unique_id", "parent_unique_id"]


class ExportAccess:
    """Row cap + enriched/enterprise-column visibility from the viewer's role."""

    def __init__(self, user: User | None = Depends(get_current_user)) -> None:
        role = user.role if user is not None else None
        self.enterprise = role in ("enterprise", "admin")
        self.enriched = self.enterprise or role == "paid"
        self.cap = PAID_EXPORT_CAP if self.enriched else FREE_EXPORT_CAP


def _coerce(v: object) -> object:
    """JSON/CSV-friendly scalar: dates -> ISO string, Decimal -> float."""
    if isinstance(v, date):  # datetime is a date subclass — both become ISO
        return v.isoformat()
    if isinstance(v, Decimal):
        return float(v)
    return v


_FORMULA_LEADS = ("=", "+", "-", "@", "\t", "\r")


def neutralize_cell(v: object) -> object:
    """Stop a spreadsheet evaluating scraped text: prefix `'` (OWASP, #542).

    Only text is touched; numbers (a -3 count) pass through as they are.
    """
    if isinstance(v, str) and v.startswith(_FORMULA_LEADS):
        return "'" + v
    return v


def _stream_rows(db: Session, stmt) -> Iterator[Mapping]:
    """Execute with a server-side cursor; yields one RowMapping at a time.

    The generator runs while the StreamingResponse body is being sent; FastAPI
    closes the get_db dependency (and with it this cursor) only after the
    response completes, so streaming from the request's session is safe.
    """
    for row in db.execute(stmt.execution_options(yield_per=_YIELD_PER)):
        yield row._mapping


def _respond(
    fmt: str, columns: list[str], rows: Iterator[Mapping], filename: str
) -> StreamingResponse:
    """Stream rows as CSV or a JSON array without ever holding them all."""
    if fmt == "json":

        def stream_json() -> Iterator[str]:
            yield "["
            sep = ""
            for r in rows:
                yield sep + json.dumps({c: _coerce(r.get(c)) for c in columns})
                sep = ","
            yield "]"

        return StreamingResponse(stream_json(), media_type="application/json")

    def stream_csv() -> Iterator[str]:
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(columns)
        yield buf.getvalue()
        buf.seek(0)
        buf.truncate(0)
        for r in rows:
            writer.writerow([neutralize_cell(_coerce(r.get(c))) for c in columns])
            yield buf.getvalue()
            buf.seek(0)
            buf.truncate(0)

    return StreamingResponse(
        stream_csv(),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}.csv"'},
    )


@router.get("/notices/export", response_model=None)
def export_notices(
    state: str | None = Query(None),
    employer: str | None = Query(None),
    closure_category: str | None = Query(None),
    supplemental: str | None = Query(None, pattern="^(only|exclude)$"),
    industry: str | None = Query(None),
    subsector: str | None = Query(None),
    min_layoffs: int | None = Query(None, ge=1),
    min_county_pct: float | None = Query(None, gt=0, le=100),
    after: date | None = Query(None),
    before: date | None = Query(None),
    effective_after: date | None = Query(None),
    effective_before: date | None = Query(None),
    geocoded_only: bool = Query(False),
    format: str = Query("csv", pattern="^(csv|json)$"),
    access: ExportAccess = Depends(),
    db: Session = Depends(get_db),
) -> StreamingResponse:
    stmt = apply_notice_filters(
        notice_export_stmt(),
        state=state, employer=employer, closure_category=closure_category,
        supplemental=supplemental, industry=industry, subsector=subsector, min_layoffs=min_layoffs,
        min_county_pct=min_county_pct,
        after=after, before=before,
        effective_after=effective_after, effective_before=effective_before,
        geocoded_only=geocoded_only,
        location_joined=True, company_joined=True,
    )
    columns = [c for c in NOTICE_PUBLIC_COLS if c not in _NOTICE_TAIL_COLS]
    if access.enriched:
        columns += _NOTICE_ENRICHED_COLS
    if access.enterprise:
        columns += _NOTICE_ENTERPRISE_COLS
    columns += _NOTICE_TAIL_COLS
    return _respond(
        format, columns, _stream_rows(db, stmt.limit(access.cap)), "warn-notices"
    )


def _trusted(column):
    """An industry column, empty unless the company's match is exact
    (naics.MIN_INDUSTRY_CONFIDENCE): exports carry no unverified labels."""
    return if_industry_trusted(column, Company.enrichment_confidence).label(column.key)


def notice_export_stmt() -> Select:
    """Non-superseded notices joined to company + location, newest first.

    Column tuples only — every column any tier can see is selected (unemitted
    ones never leave the process), so one statement serves all tiers. Also the
    source of the public dataset mirror (warn_v2.scripts.export_public_mirror),
    which emits NOTICE_PUBLIC_COLS only, so the free export and the mirror
    can't drift apart.

    ``company_name`` is the canonical company's, so a merged spelling variant
    doesn't show up as a second company. The other company columns stay those
    of the matched record, which the industry filters also read.
    """
    canon = aliased(Company)
    return (
        select(
            Notice.notice_id, Notice.state, Notice.employer, Notice.notice_date,
            Notice.effective_date, Notice.effective_date_estimated,
            Notice.layoff_count, Notice.closure_category,
            Notice.is_supplemental, Notice.notes,
            # A notice not grouped yet is its own event.
            Notice.is_amendment,
            func.coalesce(Notice.event_id, Notice.notice_id).label("event_id"),
            Notice.counted_layoffs,
            Notice.county_employment, Notice.county_employment_year,
            func.round(cast(Notice.county_impact_pct, Numeric), 4).label("county_impact_pct"),
            canon.name.label("company_name"),
            _trusted(Company.naics_code), _trusted(Company.naics_desc),
            Location.city, Location.county, Location.zip, Location.lat, Location.lon,
            Notice.source_url, Notice.raw_notice_url,
            Company.parent_company_name, Company.global_ultimate_name,
            Company.employee_count, Company.unique_id.label("company_unique_id"),
        )
        .select_from(Notice)
        .outerjoin(Company, Company.id == Notice.company_id)
        .outerjoin(canon, canon.id == func.coalesce(Company.canonical_company_id, Company.id))
        .outerjoin(Location, Location.id == Notice.location_id)
        .where(Notice.is_superseded.is_(False))
        .order_by(Notice.notice_date.desc().nullslast(), Notice.scraped_at.desc())
    )


@router.get("/companies/export", response_model=None)
def export_companies(
    name: str | None = Query(None),
    enriched: bool | None = Query(None),
    has_unique_id: bool | None = Query(None),
    sic_code: str | None = Query(None),
    industry: str | None = Query(None),
    subsector: str | None = Query(None),
    include_merged: bool = Query(False),
    format: str = Query("csv", pattern="^(csv|json)$"),
    access: ExportAccess = Depends(),
    db: Session = Depends(get_db),
) -> StreamingResponse:
    # Layoff rollup per canonical company (mirrors the /companies list route).
    member = aliased(Company)
    canon_id = func.coalesce(member.canonical_company_id, member.id)
    totals_sq = (
        select(
            canon_id.label("cid"),
            func.coalesce(func.sum(Notice.counted_layoffs), 0).label("layoff_total"),
        )
        .select_from(Notice)
        .join(member, member.id == Notice.company_id)
        .where(Notice.is_superseded.is_(False))
        .group_by(canon_id)
        .subquery()
    )
    stmt = (
        select(
            Company.id, Company.name,
            _trusted(Company.sic_code), _trusted(Company.sic_desc),
            _trusted(Company.naics_code), _trusted(Company.naics_desc), Company.website,
            Company.enriched_at, Company.enrichment_confidence,
            Company.enrichment_source,
            func.coalesce(totals_sq.c.layoff_total, 0).label("layoff_total"),
            Company.parent_company_name, Company.global_ultimate_name,
            Company.hq_address, Company.employee_count,
            Company.unique_id, Company.parent_unique_id,
        )
        .outerjoin(totals_sq, totals_sq.c.cid == Company.id)
        .order_by(Company.name)
    )
    if not include_merged:
        stmt = stmt.where(Company.canonical_company_id.is_(None))
    if name:
        stmt = stmt.where(Company.name.ilike(f"%{name}%"))
    if enriched is True:
        stmt = stmt.where(Company.enriched_at.is_not(None))
    elif enriched is False:
        stmt = stmt.where(Company.enriched_at.is_(None))
    if has_unique_id is True:
        stmt = stmt.where(Company.unique_id.is_not(None))
    elif has_unique_id is False:
        stmt = stmt.where(Company.unique_id.is_(None))
    if sic_code:
        stmt = stmt.where(Company.sic_code == sic_code)
    ind = naics_filter(Company.naics_code, industry, subsector)
    if ind is not None:
        stmt = stmt.where(ind)

    columns = list(_COMPANY_PUBLIC_COLS)
    if access.enriched:
        columns += _COMPANY_ENRICHED_COLS
    if access.enterprise:
        columns += _COMPANY_ENTERPRISE_COLS
    return _respond(
        format, columns, _stream_rows(db, stmt.limit(access.cap)), "warn-companies"
    )
