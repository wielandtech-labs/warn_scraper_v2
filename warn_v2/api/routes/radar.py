"""Routes: /radar, /radar/calendar + /notices/{id}/occupation-mix — the forward-looking view.

WARN notices must be filed at least 60 days before the separation date, so
``effective_date`` is a forward signal: it says when an affected cohort
actually hits the labor market. Every other view is retrospective on
``notice_date``; the radar lists notices whose effective date is still
ahead, soonest first. ``/radar/calendar`` serves one month of them by day,
which is what the /radar page shows.

Withdrawn layoffs are left out of both: sources keep a rescinded notice listed
with "Rescinded" in the employer name (VA) or a count of 0 (MI).

The occupation mix has two sources, flagged per response by ``source``:

- ``employer_filing`` — actual (job title, count) rows parsed from the
  notice's WARN letter PDF ("Position Titles / Number Impacted" table, see
  ``warn_v2.pdf_extract.extract_occupations``), stored in
  ``notice_occupations``. Real data about the affected roles.
- ``oews_estimate`` — the national BLS OEWS staffing pattern for the
  company's NAICS industry applied to the notice's ``layoff_count`` (see
  ``warn_v2.labor.oews``). A statistical prior from the industry's
  employment mix — not information about the actual affected roles — and
  consumers must present it as such.

Filed rows win whenever they exist; the OEWS prior is the fallback.
"""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import Select, func, select
from sqlalchemy.orm import Session, joinedload, selectinload

from warn_v2.api.deps import PaginationParams, get_db
from warn_v2.api.filters import apply_notice_filters
from warn_v2.api.schemas import Page
from warn_v2.companies.naics import SECTOR_NAME, sector_for_code
from warn_v2.db.models import Notice, NoticeOccupation
from warn_v2.labor import oews

router = APIRouter(tags=["radar"])

# Occupations shown inline per radar row; the full pattern (≤12) stays on the
# per-notice occupation-mix endpoint to keep list payloads small.
_PREVIEW_OCCUPATIONS = 3
# How far ahead the calendar's month list and upcoming totals look. Effective
# dates beyond this are mostly typos at the source.
_CALENDAR_MONTHS = 24


class OccupationEstimate(BaseModel):
    soc_code: str | None  # None for employer_filing rows (titles are free text)
    title: str
    # oews_estimate: percent of the industry's employment (OEWS PCT_TOTAL);
    # employer_filing: the row's share of the filing's summed counts.
    pct: float
    # oews_estimate: round(layoff_count * pct / 100), None when the notice has
    # no count; employer_filing: the actual filed count.
    estimate: int | None


class RadarNoticeOut(BaseModel):
    notice_id: str
    employer: str
    company_id: int | None
    state: str
    city: str | None
    county: str | None
    notice_date: date | None
    effective_date: date  # non-null by construction (the radar keys on it)
    effective_date_estimated: bool
    days_until: int
    layoff_count: int | None
    closure_category: str | None
    naics_code: str | None  # None → "industry unknown" in the UI
    sector: str | None
    sector_name: str | None
    occupation_preview: list[OccupationEstimate] | None  # None when no data
    # "employer_filing" | "oews_estimate"; None when occupation_preview is None.
    occupation_source: str | None
    oews_vintage: str | None


class CalendarNoticeOut(BaseModel):
    notice_id: str
    employer: str
    company_id: int | None
    has_logo: bool
    state: str
    city: str | None
    county: str | None
    notice_date: date | None
    effective_date_estimated: bool
    layoff_count: int | None
    closure_category: str | None


class CalendarDayOut(BaseModel):
    date: date
    workers: int  # a layoff filed more than once counts once (see _Tally)
    notices: list[CalendarNoticeOut]  # largest first


class CalendarMonthOut(BaseModel):
    month: str  # YYYY-MM
    notices: int
    workers: int


class RadarCalendarOut(BaseModel):
    month: str  # YYYY-MM
    today: date
    upcoming_notices: int  # from today on
    upcoming_workers: int
    # This month, then each later month with a notice.
    months: list[CalendarMonthOut]
    days: list[CalendarDayOut]  # days of `month` with a notice, in order


class OccupationMixOut(BaseModel):
    notice_id: str
    available: bool
    reason: str | None  # "no_naics" | "no_pattern" when unavailable
    source: str | None  # "employer_filing" | "oews_estimate"; None if unavailable
    naics_code: str | None
    matched_naics: str | None  # the OEWS key that matched, e.g. "3119"
    match_level: str | None  # "4-digit" | "3-digit" | "sector"
    industry_title: str | None
    coverage_pct: float | None  # share of industry employment the list covers
    layoff_count: int | None
    oews_vintage: str | None
    occupations: list[OccupationEstimate]


def _today() -> date:
    """Current UTC date. Module-level so tests can monkeypatch it."""
    return datetime.now(UTC).date()


def _month_start(month: date, offset: int = 0) -> date:
    """First day of the month ``offset`` months after ``month``'s."""
    index = month.year * 12 + month.month - 1 + offset
    return date(index // 12, index % 12 + 1, 1)


class _Tally:
    """Notices, and their workers with each event (re-filed layoff) counted once.

    Takes an event's largest count among the notices added, not the sum of
    counted_layoffs: that sits on the event's first notice, so a layoff
    re-filed with a later date would show 0 workers on its new date.
    """

    def __init__(self) -> None:
        self.notices = 0
        self._by_event: dict[str, int] = {}

    def add(self, notice_id: str, event_id: str | None, layoff_count: int | None) -> None:
        self.notices += 1
        key = event_id or notice_id
        # A few sources publish negative counts (typos): those add nothing.
        self._by_event[key] = max(self._by_event.get(key, 0), layoff_count or 0)

    @property
    def workers(self) -> int:
        return sum(self._by_event.values())


def _still_planned(stmt: Select) -> Select:
    """Live notices only: not superseded, not withdrawn by the employer."""
    return stmt.where(
        Notice.is_superseded.is_(False),
        Notice.employer.not_ilike("%rescinded%"),
        Notice.layoff_count.is_distinct_from(0),
    )


def _estimates(
    occupations: list[tuple[str, str, float]], layoff_count: int | None
) -> list[OccupationEstimate]:
    return [
        OccupationEstimate(
            soc_code=soc,
            title=title,
            pct=pct,
            estimate=round(layoff_count * pct / 100) if layoff_count else None,
        )
        for soc, title, pct in occupations
    ]


def _filing_estimates(rows: list[NoticeOccupation]) -> list[OccupationEstimate]:
    """Employer-filed rows as estimates; pct is each row's share of the filing."""
    total = sum(r.count for r in rows)
    return [
        OccupationEstimate(
            soc_code=None,
            title=r.job_title,
            pct=round(100 * r.count / total, 1),
            estimate=r.count,
        )
        for r in rows
    ]


def _radar_row(notice: Notice, today: date) -> RadarNoticeOut:
    naics = notice.company.naics_code if notice.company else None
    sector = sector_for_code(naics)
    preview: list[OccupationEstimate] | None = None
    source: str | None = None
    if notice.occupations:
        preview = _filing_estimates(notice.occupations)[:_PREVIEW_OCCUPATIONS]
        source = "employer_filing"
    else:
        pattern = oews.lookup(naics)
        if pattern:
            preview = _estimates(
                pattern.occupations[:_PREVIEW_OCCUPATIONS], notice.layoff_count
            )
            source = "oews_estimate"
    assert notice.effective_date is not None
    return RadarNoticeOut(
        notice_id=notice.notice_id,
        employer=notice.employer,
        company_id=notice.company_id,
        state=notice.state,
        city=notice.location.city if notice.location else None,
        county=notice.location.county if notice.location else None,
        notice_date=notice.notice_date,
        effective_date=notice.effective_date,
        effective_date_estimated=notice.effective_date_estimated,
        days_until=(notice.effective_date - today).days,
        layoff_count=notice.layoff_count,
        closure_category=notice.closure_category,
        naics_code=naics,
        sector=sector,
        sector_name=SECTOR_NAME.get(sector) if sector else None,
        occupation_preview=preview,
        occupation_source=source,
        oews_vintage=oews.data_vintage() if source == "oews_estimate" else None,
    )


@router.get("/radar", response_model=Page[RadarNoticeOut])
def radar(
    state: str | None = Query(None, description="Two-letter state code, e.g. CA"),
    closure_category: str | None = Query(
        None, description="Normalized closure type: Closure | Layoff | Non-WARN"
    ),
    industry: str | None = Query(
        None, description="NAICS sector id (e.g. 31-33) of the linked company"
    ),
    subsector: str | None = Query(
        None, description="3-digit NAICS subsector (e.g. 311); narrows within a sector"
    ),
    min_layoffs: int = Query(
        0, ge=0, description="Only cohorts of at least this many workers (drops unknown counts)"
    ),
    days: int | None = Query(
        None, ge=1, le=730, description="Horizon: only effective dates within this many days"
    ),
    pagination: PaginationParams = Depends(),
    db: Session = Depends(get_db),
) -> Page[RadarNoticeOut]:
    """Upcoming layoff cohorts: notices whose effective date is today or later,
    soonest first. Notices without a dated separation stay on /notices."""
    today = _today()
    stmt = (
        select(Notice)
        .options(
            joinedload(Notice.company),
            joinedload(Notice.location),
            selectinload(Notice.occupations),
        )
        .order_by(
            Notice.effective_date.asc(),
            Notice.layoff_count.desc().nullslast(),
            Notice.scraped_at.desc(),
            Notice.notice_id,
        )
    )
    count_stmt = select(func.count()).select_from(Notice)

    def _conditions(s):
        s = _still_planned(s).where(Notice.effective_date >= today)
        # No industry filter ⇒ no Company join ⇒ notices with no linked
        # company (NAICS unknown) are included, per the graceful-degradation
        # requirement; an industry filter correctly excludes them.
        s = apply_notice_filters(
            s,
            state=state,
            closure_category=closure_category,
            industry=industry,
            subsector=subsector,
        )
        if min_layoffs > 0:
            s = s.where(Notice.layoff_count >= min_layoffs)
        if days is not None:
            s = s.where(Notice.effective_date <= today + timedelta(days=days))
        return s

    stmt = _conditions(stmt)
    count_stmt = _conditions(count_stmt)

    total = db.scalar(count_stmt) or 0
    notices = list(db.scalars(stmt.offset(pagination.offset).limit(pagination.limit)))
    return Page(
        items=[_radar_row(n, today) for n in notices],
        total=total,
        limit=pagination.limit,
        offset=pagination.offset,
    )


@router.get("/radar/calendar", response_model=RadarCalendarOut)
def radar_calendar(
    month: str | None = Query(
        None,
        pattern=r"^(19|20)\d{2}-(0[1-9]|1[0-2])$",
        description="Month to list, YYYY-MM; default the current one",
    ),
    state: str | None = Query(None, description="Two-letter state code, e.g. CA"),
    closure_category: str | None = Query(
        None, description="Normalized closure type: Closure | Layoff | Non-WARN"
    ),
    industry: str | None = Query(
        None, description="NAICS sector id (e.g. 31-33) of the linked company"
    ),
    subsector: str | None = Query(
        None, description="3-digit NAICS subsector (e.g. 311); narrows within a sector"
    ),
    min_layoffs: int = Query(
        0, ge=0, description="Only notices of at least this many workers (drops unknown counts)"
    ),
    db: Session = Depends(get_db),
) -> RadarCalendarOut:
    """One month of layoffs by the day they take effect, with every notice.

    The current month includes its days already past. ``months`` and the
    upcoming totals look 24 months ahead, whichever ``month`` is asked for.
    """
    today = _today()
    first = date.fromisoformat(f"{month}-01") if month else _month_start(today)

    def _between(stmt: Select, start: date, end: date) -> Select:
        """Filtered notices with start <= effective_date < end."""
        return apply_notice_filters(
            _still_planned(stmt).where(
                Notice.effective_date >= start, Notice.effective_date < end
            ),
            state=state,
            closure_category=closure_category,
            industry=industry,
            subsector=subsector,
            min_layoffs=min_layoffs,
        )

    this_month = _month_start(today)
    ahead = db.execute(
        _between(
            select(
                Notice.effective_date, Notice.notice_id, Notice.event_id, Notice.layoff_count
            ),
            this_month,
            _month_start(today, _CALENDAR_MONTHS),
        ).order_by(Notice.effective_date)
    )
    months = {f"{this_month:%Y-%m}": _Tally()}
    upcoming = _Tally()
    for day, *counted in ahead:
        months.setdefault(f"{day:%Y-%m}", _Tally()).add(*counted)
        if day >= today:
            upcoming.add(*counted)

    rows = db.scalars(
        _between(
            select(Notice).options(joinedload(Notice.company), joinedload(Notice.location)),
            first,
            _month_start(first, 1),
        ).order_by(
            Notice.effective_date,
            Notice.layoff_count.desc().nullslast(),
            Notice.employer,
            Notice.notice_id,
        )
    )
    days: list[CalendarDayOut] = []
    tally = _Tally()
    for n in rows:
        assert n.effective_date is not None
        if not days or days[-1].date != n.effective_date:
            days.append(CalendarDayOut(date=n.effective_date, workers=0, notices=[]))
            tally = _Tally()
        tally.add(n.notice_id, n.event_id, n.layoff_count)
        days[-1].workers = tally.workers
        days[-1].notices.append(
            CalendarNoticeOut(
                notice_id=n.notice_id,
                employer=n.employer,
                company_id=n.company_id,
                has_logo=bool(n.company and n.company.has_logo),
                state=n.state,
                city=n.location.city if n.location else None,
                county=n.location.county if n.location else None,
                notice_date=n.notice_date,
                effective_date_estimated=n.effective_date_estimated,
                layoff_count=n.layoff_count,
                closure_category=n.closure_category,
            )
        )
    return RadarCalendarOut(
        month=f"{first:%Y-%m}",
        today=today,
        upcoming_notices=upcoming.notices,
        upcoming_workers=upcoming.workers,
        months=[
            CalendarMonthOut(month=m, notices=t.notices, workers=t.workers)
            for m, t in months.items()
        ],
        days=days,
    )


@router.get("/notices/{notice_id}/occupation-mix", response_model=OccupationMixOut)
def occupation_mix(notice_id: str, db: Session = Depends(get_db)) -> OccupationMixOut:
    """The full occupation mix for one notice (radar preview = top 3).

    Employer-filed rows (``source="employer_filing"``) whenever the letter's
    positions table was parsed; the OEWS industry prior otherwise.
    """
    notice = db.scalar(
        select(Notice)
        .options(joinedload(Notice.company), selectinload(Notice.occupations))
        .where(Notice.notice_id == notice_id)
    )
    if notice is None:
        raise HTTPException(status_code=404, detail="Notice not found")

    naics = notice.company.naics_code if notice.company else None
    if notice.occupations:
        return OccupationMixOut(
            notice_id=notice.notice_id,
            available=True,
            reason=None,
            source="employer_filing",
            naics_code=naics,
            matched_naics=None,
            match_level=None,
            industry_title=None,
            coverage_pct=None,
            layoff_count=notice.layoff_count,
            oews_vintage=None,
            occupations=_filing_estimates(notice.occupations),
        )
    pattern = oews.lookup(naics)
    if pattern is None:
        # A malformed code (non-digit junk) or a 99* pseudo-code (provider
        # "unclassified establishments") counts as "no usable NAICS", not as
        # an OEWS coverage gap.
        usable = bool(
            naics and naics.strip().isdigit() and not naics.strip().startswith("99")
        )
        return OccupationMixOut(
            notice_id=notice.notice_id,
            available=False,
            reason="no_pattern" if usable else "no_naics",
            source=None,
            naics_code=naics,
            matched_naics=None,
            match_level=None,
            industry_title=None,
            coverage_pct=None,
            layoff_count=notice.layoff_count,
            oews_vintage=None,
            occupations=[],
        )
    return OccupationMixOut(
        notice_id=notice.notice_id,
        available=True,
        reason=None,
        source="oews_estimate",
        naics_code=naics,
        matched_naics=pattern.naics_key,
        match_level=pattern.level,
        industry_title=pattern.industry_title,
        coverage_pct=pattern.coverage_pct,
        layoff_count=notice.layoff_count,
        oews_vintage=oews.data_vintage(),
        occupations=_estimates(pattern.occupations, notice.layoff_count),
    )
