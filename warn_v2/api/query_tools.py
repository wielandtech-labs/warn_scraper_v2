"""Typed, read-only questions about the notice data.

Five functions shared by the public MCP server (``warn_v2.api.mcp_server``) and
anything else that lets a model query the data. Each takes a session and plain
typed filters and returns a pydantic model; none accepts SQL.

What they promise:

- Filters go through ``warn_v2.api.filters``, so a filter means the same thing
  here as in the API. A filter that can't be applied raises ``QueryError``: it
  is never dropped, because an unfiltered total looks like a valid answer.
- Notices and companies are read through the public ``NoticeOut`` and
  ``CompanyOut`` schemas, so provider-only company fields can't get out, whoever
  is asking.
- Every result has links, the date the data was last collected, and the caveats
  that apply to that query.

Two choices differ from the website's charts, on purpose:

- Industry uses confirmed codes only (``industry_trusted``), like the public
  exports. Codes below an exact match are mostly wrong; the charts count them.
- Searches leave out Non-WARN events by default, as totals do, so the number of
  notices found equals the number counted.
"""
from __future__ import annotations

import calendar
import re
import statistics
from datetime import UTC, date, datetime
from typing import Annotated, Any, Literal, NamedTuple
from urllib.parse import urlencode

from pydantic import BaseModel, Field
from sqlalchemy import Select, String, and_, case, cast, func, select
from sqlalchemy.orm import Session, aliased, contains_eager

from warn_v2.api.filters import apply_notice_filters, apply_stats_closure_filter
from warn_v2.api.routes.companies import company_totals, get_company_summary
from warn_v2.api.routes.notices import notice_event
from warn_v2.api.routes.runs import _coverage_start
from warn_v2.api.schemas import (
    CompanyOut,
    CompanyStateOut,
    CompanyYearOut,
    EventNoticeOut,
    NoticeOut,
)
from warn_v2.api.seo import site_base_url
from warn_v2.api.timeline import TTLCache
from warn_v2.companies.naics import (
    SECTOR_NAME,
    industry_trusted,
    industry_trusted_clause,
    sector_for_code,
    subsector_name,
)
from warn_v2.companies.normalize import canonical_name
from warn_v2.db.models import SCRAPER_SUCCESS_STATUSES, Company, Location, Notice, ScraperRun
from warn_v2.observability.freshness import cached_freshness
from warn_v2.states import STATE_NAMES


class QueryError(ValueError):
    """The question can't be answered as asked; the message says what to change."""


# --- filters ----------------------------------------------------------------

State = Annotated[
    str | None, Field(description="US state: two-letter code or full name, e.g. 'TX' or 'Texas'.")
]
Employer = Annotated[
    str | None,
    Field(
        max_length=100,
        description="Part of the employer's name, as filed or as the company is known, any "
        "case. Use the short common form ('Boeing', not 'The Boeing Company'): "
        "filings spell names differently.",
    ),
]
Industry = Annotated[
    str | None,
    Field(
        description="NAICS sector id or 3-digit subsector code (e.g. '311' food manufacturing). "
        "Sectors: " + "; ".join(f"{sid} {name}" for sid, name in SECTOR_NAME.items()) + "."
    ),
]
Kind = Annotated[
    Literal["Closure", "Layoff", "Non-WARN"] | None,
    Field(
        description="Closure or Layoff. Many states don't say which, and those notices match "
        "neither. Non-WARN is a small set of Mississippi events that are not WARN notices; they "
        "are left out unless asked for."
    ),
]
MinWorkers = Annotated[
    int | None,
    Field(
        ge=1, le=1_000_000,
        description="Only notices that report at least this many affected workers.",
    ),
]
After = Annotated[
    date | None, Field(description="Earliest notice date, inclusive (YYYY-MM-DD).")
]
Before = Annotated[
    date | None, Field(description="Latest notice date, inclusive (YYYY-MM-DD).")
]


class Filters(NamedTuple):
    """Validated filters, in the form apply_notice_filters takes."""

    state: str | None
    employer: str | None
    sector: str | None
    subsector: str | None
    kind: str | None
    min_workers: int | None
    after: date | None
    before: date | None

    @property
    def by_industry(self) -> bool:
        return bool(self.sector or self.subsector)


_EVERYTHING = Filters(*[None] * len(Filters._fields))


def _state_code(state: str | None) -> str | None:
    if state is None:
        return None
    text = state.strip()
    if text.upper() in STATE_NAMES:
        return text.upper()
    for code, name in STATE_NAMES.items():
        if name.lower() == text.lower():
            return code
    raise QueryError(f"Unknown state {state!r}. Use a two-letter code such as CA.")


def _filters(
    *,
    state: str | None,
    employer: str | None,
    industry: str | None,
    kind: str | None,
    min_workers: int | None,
    after: date | None,
    before: date | None,
) -> Filters:
    if employer is not None:
        employer = employer.strip()
        # Blank, one letter, or a bare SQL wildcard would match nearly everything.
        if len(re.sub(r"[\W_]", "", employer)) < 2:
            raise QueryError("employer needs at least two letters or digits.")
    sector = subsector = None
    if industry is not None:
        # naics_filter ignores a code it doesn't know, which would return
        # unfiltered numbers; check it here.
        code = industry.strip()
        if code in SECTOR_NAME:
            sector = code
        elif subsector_name(code):
            subsector = code
        elif len(code) == 2 and sector_for_code(code):
            sector = sector_for_code(code)  # '31' -> '31-33'
        else:
            raise QueryError(
                f"Unknown industry {industry!r}. Use a NAICS sector id such as 31-33 or a "
                "3-digit subsector code such as 311."
            )
    if after and before and after > before:
        raise QueryError("after is later than before.")
    return Filters(
        _state_code(state), employer, sector, subsector, kind, min_workers, after, before
    )


def _apply(stmt: Select, f: Filters) -> Select:
    """``stmt`` must already join Company (outer is fine)."""
    stmt = apply_notice_filters(
        stmt.where(Notice.is_superseded.is_(False)),
        state=f.state,
        employer=f.employer,
        industry=f.sector,
        subsector=f.subsector,
        min_layoffs=f.min_workers,
        after=f.after,
        before=f.before,
        company_joined=True,
    )
    if f.by_industry:
        stmt = stmt.where(industry_trusted_clause(Company.enrichment_confidence))
    return apply_stats_closure_filter(stmt, f.kind)


# --- results ----------------------------------------------------------------


class Result(BaseModel):
    url: str = Field(description="Page on warnindex.com to cite for this result.")
    data_as_of: date | None = Field(description="When the data was last collected.")
    caveats: list[str] = Field(description="Limits that apply to this result; pass them on.")


class NoticeRow(BaseModel):
    notice_id: str
    url: str
    employer: str
    company_id: int | None
    state: str
    city: str | None
    county: str | None
    notice_date: date | None
    effective_date: date | None
    effective_date_estimated: bool
    workers: int | None = Field(description="Workers affected; null when the state gave none.")
    workers_counted: int | None = Field(
        description="What this notice adds to totals. Lower than workers (often 0) when it "
        "restates an earlier notice."
    )
    kind: str | None
    industry: str | None


class NoticeSearch(Result):
    total: int = Field(description="Notices that match, of which `notices` is one page.")
    notices: list[NoticeRow]


class NoticeDetail(Result):
    notice: NoticeRow
    kind_as_filed: str | None
    address: str | None
    notes: str | None
    county_jobs: int | None
    county_jobs_year: int | None
    percent_of_county_jobs: float | None
    state_source_url: str | None
    pdf_url: str | None
    same_layoff: list[EventNoticeOut] = Field(
        description="Every filing about this same layoff, oldest first, this one included."
    )
    same_layoff_workers: int


class CompanyMatch(BaseModel):
    company_id: int
    name: str
    url: str
    notices: int
    workers: int


class CompanyHistory(Result):
    company: CompanyMatch
    industry: str | None
    website: str | None
    first_notice: date | None
    last_notice: date | None
    by_year: list[CompanyYearOut]
    by_state: list[CompanyStateOut]
    latest_notices: list[NoticeRow]
    other_matches: list[CompanyMatch] = Field(
        description="Other companies whose name matches, best match first."
    )


class Group(BaseModel):
    key: str
    name: str
    notices: int
    workers: int
    url: str | None = None


class Totals(Result):
    notices: int
    workers: int = Field(description="Workers affected, each layoff counted once.")
    notices_without_count: int
    groups: list[Group]
    more_groups: bool = Field(description="True when `groups` was cut at `limit`.")


class StateFreshness(BaseModel):
    state: str
    name: str
    url: str
    records_start: date | None
    newest_notice: date | None
    missing_years: str | None = Field(description="Years inside its records with no data.")
    may_be_behind: bool = Field(
        description="No new notice for longer than chance explains at this state's usual rate."
    )


class Freshness(Result):
    notices: int
    states: list[StateFreshness]
    states_without_data: list[str]


# --- shared parts -----------------------------------------------------------

_COUNT = func.count(Notice.notice_id)
_WORKERS = func.coalesce(func.sum(Notice.counted_layoffs), 0)


class _Coverage(NamedTuple):
    as_of: date | None
    start: dict[str, date]
    empty_years: dict[str, list[int]]


# A state that usually files this many notices a year has under a 1% chance of
# filing none (Poisson, e^-5), so an empty year is missing data.
_USUAL_MINIMUM = 5


def _empty_years(db: Session) -> dict[str, list[int]]:
    """Years inside a state's records with no notice at all, where that can't be
    chance. Georgia has none for 2007-2022: zero there is not zero layoffs."""
    year = func.substr(cast(Notice.notice_date, String), 1, 4)
    counts: dict[str, dict[int, int]] = {}
    stmt = (
        select(Notice.state, year, _COUNT)
        .where(Notice.is_superseded.is_(False), Notice.notice_date.is_not(None))
        .group_by(Notice.state, year)
    )
    for state, y, n in db.execute(apply_stats_closure_filter(stmt, None)).all():
        counts.setdefault(state, {})[int(y)] = n
    start = _coverage_start(db)
    out = {}
    for state, years in counts.items():
        empty = [y for y in range(start[state].year, max(years)) if y not in years]
        if empty and statistics.median(years.values()) >= _USUAL_MINIMUM:
            out[state] = empty
    return out


def _spans(years: list[int]) -> str:
    """[2007, 2008, 2009, 2013] -> '2007-2009, 2013'"""
    spans: list[list[int]] = []
    for y in years:
        if spans and y == spans[-1][1] + 1:
            spans[-1][1] = y
        else:
            spans.append([y, y])
    return ", ".join(f"{a}-{b}" if b > a else str(a) for a, b in spans)


_coverage_cache: TTLCache[_Coverage] = TTLCache(max_entries=1)


def clear_cache() -> None:
    _coverage_cache.clear()


def _coverage(db: Session) -> _Coverage:
    def compute() -> _Coverage:
        last_run = db.scalar(
            select(func.max(ScraperRun.finished_at)).where(
                ScraperRun.status.in_(SCRAPER_SUCCESS_STATUSES)
            )
        )
        return _Coverage(
            last_run.date() if last_run else None, _coverage_start(db), _empty_years(db)
        )

    return _coverage_cache.get_or_compute("coverage", compute)


def _today() -> date:
    return datetime.now(UTC).date()


def _names(codes: list[str]) -> str:
    return ", ".join(STATE_NAMES.get(c, c) for c in codes)


_SCOPE = (
    "WARN notices cover larger layoffs that employers had to report to a state, "
    "not every job loss."
)


def _caveats(db: Session, f: Filters) -> list[str]:
    """Coverage limits for a query's states and dates."""
    cov = _coverage(db)
    out = [_SCOPE]
    first, last = f.after or date.min, f.before or date.max
    gaps = {
        s: _spans(hit)
        for s, years in sorted(cov.empty_years.items())
        if f.state in (None, s) and (hit := [y for y in years if first.year <= y <= last.year])
    }
    if f.state:
        start = cov.start.get(f.state)
        name = STATE_NAMES[f.state]
        if start is None:
            out.append(f"WARN Index has no data for {name}; zero here means unknown, not none.")
        elif f.after is None or f.after < start:
            out.append(f"{name} records start {start}; earlier notices are missing.")
        if gaps:
            out.append(
                f"{name} records are missing for {gaps[f.state]}; zero there means unknown, "
                "not none."
            )
        if any(s.state == f.state and s.silent for s in cached_freshness(db)):
            out.append(f"{name} has had no new notice for unusually long and may be behind.")
    else:
        missing = [code for code in STATE_NAMES if code not in cov.start]
        if missing:
            out.append(f"No data for {_names(missing)}.")
        if f.after is None:
            out.append(
                "States' records start in different years, so growth over the early years is "
                "partly added coverage. data_freshness lists each start date."
            )
        else:
            late = [s for s, start in sorted(cov.start.items()) if start.year > f.after.year]
            if late:
                out.append(
                    f"{len(late)} of {len(cov.start)} states have no records for {f.after.year}, "
                    f"so national figures from then are too low: {', '.join(late)}."
                )
        if gaps:
            out.append(
                "Some states also have missing years: "
                + "; ".join(f"{s} {years}" for s, years in gaps.items())
                + "."
            )
    if f.kind in ("Closure", "Layoff"):
        unlabelled = select(
            _COUNT, func.count(case((Notice.closure_category.is_(None), 1)))
        ).outerjoin(Company, Company.id == Notice.company_id)
        both, silent = db.execute(_apply(unlabelled, f._replace(kind=None))).one()
        if silent:
            out.append(
                f"{silent} of the {both} notices these other filters match don't say whether "
                f"they are closures or layoffs, so kind={f.kind} misses any among them."
            )
    if f.employer:
        out.append(
            f"employer matches every filed or company name that contains {f.employer!r}. That "
            "can include other "
            "companies (layoff_totals with group_by=company shows which) and misses other "
            "spellings, such as one with a hyphen or a space."
        )
    if f.by_industry:
        out.append(
            "Industry counts only notices whose employer's industry is confirmed (about half), "
            "so the true figures are higher. The website's charts also count unconfirmed ones."
        )
    return out


def _search_url(f: Filters) -> str:
    """The same filters on the site's notice list."""
    params = {
        "state": f.state,
        "employer": f.employer,
        "closure_category": f.kind,
        "industry": f.sector or (sector_for_code(f.subsector) if f.subsector else None),
        "subsector": f.subsector,
        "min_layoffs": f.min_workers,
        "after": f.after,
        "before": f.before,
    }
    query = urlencode({k: v for k, v in params.items() if v is not None})
    return f"{site_base_url()}/notices" + (f"?{query}" if query else "")


def _company_url(company_id: int) -> str:
    return f"{site_base_url()}/companies/{company_id}"


def _industry_name(company: CompanyOut | None) -> str | None:
    if company is None or not industry_trusted(company.enrichment_confidence):
        return None
    code = company.naics_code or ""
    return subsector_name(code[:3]) or SECTOR_NAME.get(sector_for_code(code) or "")


def _row(public: NoticeOut) -> NoticeRow:
    company, location = public.company, public.location
    return NoticeRow(
        notice_id=public.notice_id,
        url=f"{site_base_url()}/notices/{public.notice_id}",
        employer=public.employer,
        company_id=(company.canonical_company_id or company.id) if company else None,
        state=public.state,
        city=location.city if location else None,
        county=location.county if location else None,
        notice_date=public.notice_date,
        effective_date=public.effective_date,
        effective_date_estimated=public.effective_date_estimated,
        workers=public.layoff_count,
        workers_counted=public.counted_layoffs,
        kind=public.closure_category,
        industry=_industry_name(company),
    )


def _rows(db: Session, stmt: Select) -> list[NoticeRow]:
    return [_row(NoticeOut.model_validate(n)) for n in db.scalars(stmt)]


def _notices() -> Select:
    return (
        select(Notice)
        .outerjoin(Company, Company.id == Notice.company_id)
        .outerjoin(Location, Location.id == Notice.location_id)
        .options(contains_eager(Notice.company), contains_eager(Notice.location))
    )


# --- the tools --------------------------------------------------------------

_NEWEST = (Notice.notice_date.desc().nullslast(), Notice.notice_id)
_ORDER: dict[str, tuple] = {
    "newest": _NEWEST,
    "oldest": (Notice.notice_date.asc().nullslast(), Notice.notice_id),
    "most_workers": (Notice.layoff_count.desc().nullslast(), *_NEWEST),
}


def search_notices(
    db: Session,
    *,
    employer: Employer = None,
    state: State = None,
    industry: Industry = None,
    kind: Kind = None,
    min_workers: MinWorkers = None,
    after: After = None,
    before: Before = None,
    sort: Annotated[
        Literal["newest", "oldest", "most_workers"],
        Field(description="Order of the notices: by notice date, or by workers affected."),
    ] = "newest",
    limit: Annotated[int, Field(ge=1, le=50, description="Most notices to return.")] = 10,
    offset: Annotated[
        int, Field(ge=0, le=100_000, description="Notices to skip, to read the next page.")
    ] = 0,
) -> NoticeSearch:
    f = _filters(
        state=state, employer=employer, industry=industry, kind=kind,
        min_workers=min_workers, after=after, before=before,
    )
    count = select(func.count(Notice.notice_id)).outerjoin(
        Company, Company.id == Notice.company_id
    )
    return NoticeSearch(
        url=_search_url(f),
        data_as_of=_coverage(db).as_of,
        caveats=_caveats(db, f),
        total=db.scalar(_apply(count, f)) or 0,
        notices=_rows(
            db, _apply(_notices(), f).order_by(*_ORDER[sort]).offset(offset).limit(limit)
        ),
    )


def get_notice(
    db: Session,
    *,
    notice_id: Annotated[str, Field(max_length=64, description="Id from another tool's result.")],
) -> NoticeDetail:
    notice = db.scalar(_notices().where(Notice.notice_id == notice_id.strip()))
    if notice is None:
        raise QueryError(f"No notice has the id {notice_id!r}. Find ids with search_notices.")
    public = NoticeOut.model_validate(notice)
    row = _row(public)
    event = notice_event(db, notice)
    caveats = [_SCOPE]
    if notice.is_superseded:
        caveats.append("A later version replaced this notice, so totals leave it out.")
    if row.effective_date_estimated:
        caveats.append("The state gave no effective date; this one is our estimate.")
    if event.notice_count > 1:
        caveats.append(
            f"{event.notice_count} filings describe this layoff; don't add their workers up."
        )
    return NoticeDetail(
        url=row.url,
        data_as_of=_coverage(db).as_of,
        caveats=caveats,
        notice=row,
        kind_as_filed=public.closure_type,
        address=public.address,
        notes=public.notes,
        county_jobs=public.county_employment,
        county_jobs_year=public.county_employment_year,
        percent_of_county_jobs=public.county_impact_pct,
        state_source_url=public.raw_notice_url or public.source_url,
        pdf_url=f"{site_base_url()}/api/notices/{row.notice_id}/pdf" if public.pdf_path else None,
        same_layoff=event.notices,
        same_layoff_workers=event.counted_layoffs,
    )


_MAX_MATCHES = 6
_CANDIDATES = 500


def _company_matches(db: Session, name: str) -> tuple[list[CompanyMatch], int]:
    """Companies with notices whose name (or a merged duplicate's) contains
    ``name``, best first, and how many there are.

    The same name apart from legal form ("Boeing" for "The Boeing Company")
    beats a longer one; between equals, the one with the most notices."""
    member = aliased(Company)
    ids = select(func.coalesce(member.canonical_company_id, member.id)).where(
        member.name.ilike(f"%{name}%")
    )
    rolled_up = func.coalesce(Company.canonical_company_id, Company.id)
    totals = company_totals(
        Notice.company_id.in_(select(Company.id).where(rolled_up.in_(ids)))
    )
    stmt = (
        select(Company.id, Company.name, totals.c.notices, totals.c.layoff_total)
        .join(totals, totals.c.cid == Company.id)
        # Names that start with it first, so that "UPS" isn't crowded out of the
        # candidates by every "... Groups".
        .order_by(
            case((func.lower(Company.name).startswith(name.lower(), autoescape=True), 0), else_=1),
            totals.c.notices.desc(),
            Company.id,
        )
        .limit(_CANDIDATES)
    )
    found = db.scalar(select(func.count()).select_from(totals)) or 0
    key = canonical_name(name)
    best = sorted(
        db.execute(stmt).all(), key=lambda r: (canonical_name(r[1]) != key, -r[2], r[0])
    )[:_MAX_MATCHES]
    return [
        CompanyMatch(company_id=cid, name=nm, url=_company_url(cid), notices=n, workers=int(w))
        for cid, nm, n, w in best
    ], found


def company_history(
    db: Session,
    *,
    name: Annotated[
        str | None, Field(max_length=100, description="Company name or part of it.")
    ] = None,
    company_id: Annotated[
        int | None,
        Field(ge=1, le=2**62, description="Id from another result; exact, so prefer it."),
    ] = None,
) -> CompanyHistory:
    others: list[CompanyMatch] = []
    caveats = _caveats(db, _EVERYTHING)
    if (name is None) == (company_id is None):
        raise QueryError("Give either name or company_id.")
    if name is not None:
        name = name.strip()
        if len(re.sub(r"[\W_]", "", name)) < 2:
            raise QueryError("name needs at least two letters or digits.")
        matches, found = _company_matches(db, name)
        if not matches:
            raise QueryError(
                f"No company with a notice matches {name!r}. Try a shorter or different spelling."
            )
        company_id, others = matches[0].company_id, matches[1:]
        if others:
            caveats.append(
                f"{found} companies match {name!r}; this is one of them. One employer can be "
                f"split over several records: layoff_totals with employer={name!r} adds up all."
            )
    company = db.get(Company, company_id)
    if company is not None and company.canonical_company_id is not None:
        company = db.get(Company, company.canonical_company_id)
    if company is None:
        raise QueryError(f"No company has the id {company_id}.")
    public = CompanyOut.model_validate(company)
    # The same numbers as the company's page on the site.
    summary = get_company_summary(public.id, db)
    uncounted = summary.notice_count - summary.counted_notices
    if uncounted:
        caveats.append(
            f"{uncounted} of {summary.notice_count} notices give no worker count, so workers "
            "is a minimum."
        )
    member = select(Company.id).where(
        func.coalesce(Company.canonical_company_id, Company.id) == public.id
    )
    url = _company_url(public.id)
    return CompanyHistory(
        url=url,
        data_as_of=_coverage(db).as_of,
        caveats=caveats,
        company=CompanyMatch(
            company_id=public.id, name=public.name, url=url,
            notices=summary.notice_count, workers=summary.layoff_total,
        ),
        industry=_industry_name(public),
        website=public.website,
        first_notice=summary.first_notice,
        last_notice=summary.last_notice,
        by_year=summary.by_year,
        by_state=summary.by_state,
        latest_notices=_rows(
            db,
            _notices()
            .where(Notice.company_id.in_(member), Notice.is_superseded.is_(False))
            .order_by(*_NEWEST)
            .limit(5),
        ),
        other_matches=others,
    )


GroupBy = Literal["year", "month", "state", "industry", "company"]


def _grouped(db: Session, f: Filters, group_by: GroupBy, by: str, limit: int) -> list[Group]:
    """Up to ``limit`` groups (callers pass one extra to detect a cut)."""
    base = site_base_url()
    canon = aliased(Company)
    period = func.substr(cast(Notice.notice_date, String), 1, 4 if group_by == "year" else 7)
    size = (_COUNT if by == "notices" else _WORKERS).desc()

    if group_by in ("year", "month"):
        stmt = (
            select(period, _COUNT, _WORKERS)
            .outerjoin(Company, Company.id == Notice.company_id)
            .where(Notice.notice_date.is_not(None))
            .group_by(period)
            .order_by(period.desc())
            .limit(limit)
        )
        rows = db.execute(_apply(stmt, f)).all()
        groups = []
        for key, n, w in reversed(rows):
            year, _, month = key.partition("-")
            first = date(int(year), int(month or 1), 1)
            last_month = int(month or 12)
            last = date(first.year, last_month, calendar.monthrange(first.year, last_month)[1])
            # The query's own dates still bound a partly covered period.
            scope = f._replace(
                after=max(first, f.after or first), before=min(last, f.before or last)
            )
            groups.append(
                Group(key=key, name=key, notices=n, workers=int(w), url=_search_url(scope))
            )
        return groups

    if group_by == "state":
        by_state = (
            select(Notice.state, _COUNT, _WORKERS)
            .outerjoin(Company, Company.id == Notice.company_id)
            .group_by(Notice.state)
            .order_by(size, Notice.state)
            .limit(limit)
        )
        return [
            Group(
                key=s, name=STATE_NAMES.get(s, s), notices=n, workers=int(w),
                url=_search_url(f._replace(state=s)),
            )
            for s, n, w in db.execute(_apply(by_state, f)).all()
        ]

    if group_by == "company":
        canon_id = func.coalesce(Company.canonical_company_id, Company.id)
        by_company = (
            select(canon_id, func.min(canon.name), _COUNT, _WORKERS)
            .join(Company, Company.id == Notice.company_id)
            .join(canon, canon.id == canon_id)
            .group_by(canon_id)
            .order_by(size, canon_id)
            .limit(limit)
        )
        return [
            Group(
                key=str(cid), name=name, notices=n, workers=int(w), url=f"{base}/companies/{cid}"
            )
            for cid, name, n, w in db.execute(_apply(by_company, f)).all()
        ]

    # Sectors; or, inside one sector or subsector, its subsectors.
    sub3 = func.substr(Company.naics_code, 1, 3)
    by_sub3 = (
        select(sub3, _COUNT, _WORKERS)
        .join(Company, Company.id == Notice.company_id)
        .where(
            Company.naics_code.is_not(None),
            industry_trusted_clause(Company.enrichment_confidence),
        )
        .group_by(sub3)
    )
    sums: dict[str, list[int]] = {}
    for code, n, w in db.execute(_apply(by_sub3, f)).all():
        key = code if f.by_industry else sector_for_code(code)
        if key is None:
            continue
        bucket = sums.setdefault(key, [0, 0])
        bucket[0] += n
        bucket[1] += int(w)
    order = 0 if by == "notices" else 1
    top = sorted(sums.items(), key=lambda kv: (-kv[1][order], kv[0]))[:limit]
    return [
        Group(
            key=key,
            name=SECTOR_NAME.get(key) or subsector_name(key) or key,
            notices=n,
            workers=w,
            url=None,  # the site's own filter also counts unconfirmed industries
        )
        for key, (n, w) in top
    ]


def layoff_totals(
    db: Session,
    *,
    group_by: Annotated[
        GroupBy | None,
        Field(
            description="Also break the total down. Industry gives sectors, or the subsectors "
            "of the industry filter."
        ),
    ] = None,
    rank_by: Annotated[
        Literal["workers", "notices"],
        Field(description="Order for state, industry and company groups. Periods go by date."),
    ] = "workers",
    employer: Employer = None,
    state: State = None,
    industry: Industry = None,
    kind: Kind = None,
    min_workers: MinWorkers = None,
    after: After = None,
    before: Before = None,
    limit: Annotated[
        int, Field(ge=1, le=100, description="Most groups to return: the largest, or latest.")
    ] = 60,
) -> Totals:
    f = _filters(
        state=state, employer=employer, industry=industry, kind=kind,
        min_workers=min_workers, after=after, before=before,
    )
    total = select(
        _COUNT,
        _WORKERS,
        func.coalesce(func.sum(case((Notice.layoff_count.is_(None), 1), else_=0)), 0),
        func.coalesce(
            func.sum(
                case(
                    (
                        and_(
                            Company.naics_code.is_not(None),
                            industry_trusted_clause(Company.enrichment_confidence),
                        ),
                        1,
                    ),
                    else_=0,
                )
            ),
            0,
        ),
    ).outerjoin(Company, Company.id == Notice.company_id)
    notices, workers, uncounted, with_industry = db.execute(_apply(total, f)).one()
    groups = _grouped(db, f, group_by, rank_by, limit + 1) if group_by else []
    more = len(groups) > limit
    if more:
        # Periods come back oldest first, so the extra one is at the front.
        groups = groups[1:] if group_by in ("year", "month") else groups[:limit]

    caveats = _caveats(db, f)
    if uncounted:
        caveats.append(
            f"{uncounted} of {notices} notices give no worker count, so workers is a minimum."
        )
    if group_by == "industry" and not f.by_industry:
        caveats.append(
            f"Only {with_industry} of {notices} notices have a confirmed industry; the groups "
            "leave out the rest. The website's charts also count unconfirmed ones."
        )
    if group_by == "company":
        caveats.append("One employer can be split over several company records.")
    today = _today()
    if group_by in ("year", "month") and groups and groups[-1].key == (
        today.isoformat()[: 4 if group_by == "year" else 7]
    ):
        caveats.append(f"{groups[-1].key} is not over yet; its figures will rise.")
    return Totals(
        url=_search_url(f),
        data_as_of=_coverage(db).as_of,
        caveats=caveats,
        notices=notices,
        workers=int(workers),
        notices_without_count=int(uncounted),
        groups=groups,
        more_groups=more,
    )


def data_freshness(db: Session, *, state: State = None) -> Freshness:
    code = _state_code(state)
    cov = _coverage(db)
    base = site_base_url()
    counts = select(func.count(Notice.notice_id)).where(Notice.is_superseded.is_(False))
    if code:
        counts = counts.where(Notice.state == code)
    caveats = [_SCOPE]
    if code and code not in cov.start:
        caveats.append(f"WARN Index has no data for {STATE_NAMES[code]}.")
    caveats.append("Some states post notices days or weeks after employers file them.")
    return Freshness(
        url=f"{base}/states/{code}" if code else f"{base}/status",
        data_as_of=cov.as_of,
        caveats=caveats,
        notices=db.scalar(counts) or 0,
        states=sorted(
            (
                StateFreshness(
                    state=s.state,
                    name=STATE_NAMES.get(s.state, s.state),
                    url=f"{base}/states/{s.state}",
                    records_start=cov.start.get(s.state),
                    newest_notice=s.newest_notice_date,
                    missing_years=_spans(cov.empty_years.get(s.state, [])) or None,
                    may_be_behind=s.silent,
                )
                for s in cached_freshness(db)
                if code in (None, s.state)
            ),
            key=lambda s: s.state,
        ),
        states_without_data=[c for c in STATE_NAMES if c not in cov.start],
    )


TOOLS: dict[str, Any] = {
    fn.__name__: fn
    for fn in (search_notices, get_notice, company_history, layoff_totals, data_freshness)
}
