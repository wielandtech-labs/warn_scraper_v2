"""Routes: /notices"""
from __future__ import annotations

import os
from datetime import date
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session, joinedload, selectinload

from warn_v2.api.deps import PaginationParams, ViewerSchemas, get_db
from warn_v2.api.filters import apply_notice_filters
from warn_v2.api.schemas import (
    ArticleOut,
    EventNoticeOut,
    NoticeEventOut,
    Page,
    TimelineStepOut,
)
from warn_v2.api.security_headers import PDF_CSP
from warn_v2.db.models import CompanyArticle, Notice
from warn_v2.evidence.timeline import Step, notice_timeline
from warn_v2.news.notice import articles_for_notice

router = APIRouter(prefix="/notices", tags=["notices"])

_PDF_DIR = Path(os.getenv("PDF_DIR", "/var/pdfs"))

_SORT_COLUMNS = {
    "notice_date": Notice.notice_date,
    "state": Notice.state,
    "employer": Notice.employer,
    "layoff_count": Notice.layoff_count,
    "county_impact_pct": Notice.county_impact_pct,  # share of the county's jobs
    "effective_date": Notice.effective_date,
    "scraped_at": Notice.scraped_at,  # first seen by the pipeline
}


# response_model=None on the notice-shaped routes: the output schema depends
# on the viewer's role (ViewerSchemas), so a static response_model would strip
# the enriched company fields for paid/admin sessions.
@router.get("", response_model=None)
def list_notices(
    state: str | None = Query(None, description="Two-letter state code, e.g. CA"),
    employer: str | None = Query(None, description="Employer name (case-insensitive substring)"),
    closure_category: str | None = Query(
        None, description="Normalized closure type: Closure | Layoff | Non-WARN"
    ),
    supplemental: str | None = Query(
        None,
        pattern="^(only|exclude)$",
        description="Supplemental filings (IL notices adding workers to an earlier "
        "one): only | exclude. Absent includes them.",
    ),
    industry: str | None = Query(
        None, description="NAICS sector id (e.g. 31-33) of the linked company"
    ),
    subsector: str | None = Query(
        None, description="3-digit NAICS subsector (e.g. 311); narrows within a sector"
    ),
    min_layoffs: int | None = Query(
        None,
        ge=1,
        description="Only notices reporting at least this many affected workers "
        "(notices with no reported count are excluded)",
    ),
    min_county_pct: float | None = Query(
        None,
        gt=0,
        le=100,
        description="Only notices affecting at least this percentage of their county's "
        "jobs (county_impact_pct; notices without one are excluded)",
    ),
    after: date | None = Query(None, description="Only notices on or after this date"),
    before: date | None = Query(None, description="Only notices on or before this date"),
    effective_after: date | None = Query(
        None,
        description="Only notices taking effect on or after this date. Includes estimated "
        "dates (effective_date_estimated); notices without an effective date are excluded.",
    ),
    effective_before: date | None = Query(
        None, description="Only notices taking effect on or before this date, as above"
    ),
    geocoded_only: bool = Query(False, description="Only return notices with latitude/longitude"),
    min_lat: float | None = Query(None, description="Map box south bound (with the other 3)"),
    min_lon: float | None = Query(None, description="Map box west bound (with the other 3)"),
    max_lat: float | None = Query(None, description="Map box north bound (with the other 3)"),
    max_lon: float | None = Query(None, description="Map box east bound (with the other 3)"),
    sort_by: str | None = Query(
        None,
        description=(
            "Column: notice_date, state, employer, layoff_count, county_impact_pct, "
            "effective_date, scraped_at"
        ),
    ),
    sort_dir: str | None = Query("desc", description="asc or desc"),
    pagination: PaginationParams = Depends(),
    view: ViewerSchemas = Depends(),
    db: Session = Depends(get_db),
) -> Page:
    # scraped_at has no index, so without a state this sorts the whole table.
    if sort_by == "scraped_at" and not state:
        raise HTTPException(status_code=422, detail="sort_by=scraped_at requires a state filter")
    col = _SORT_COLUMNS.get(sort_by or "notice_date", Notice.notice_date)
    order_expr = col.asc().nullslast() if sort_dir == "asc" else col.desc().nullslast()
    # selectinload, not joinedload: a join under OFFSET is run for every
    # skipped row too (75k company and location lookups on a deep page, most of
    # that page's time), where two extra queries fetch only the 50 shown. The
    # default order is served by ix_notices_newest_first (#496).
    stmt = (
        select(Notice)
        .options(selectinload(Notice.company), selectinload(Notice.location))
        .where(Notice.is_superseded.is_(False))
        .order_by(order_expr, Notice.scraped_at.desc(), Notice.notice_id)
    )
    count_stmt = select(func.count()).select_from(Notice).where(Notice.is_superseded.is_(False))

    # Same filters applied to the page query and its count (see warn_v2.api.filters).
    filters: dict[str, Any] = dict(
        state=state,
        employer=employer,
        closure_category=closure_category,
        supplemental=supplemental,
        industry=industry,
        subsector=subsector,
        min_layoffs=min_layoffs,
        min_county_pct=min_county_pct,
        after=after,
        before=before,
        effective_after=effective_after,
        effective_before=effective_before,
        geocoded_only=geocoded_only,
        bbox=(min_lat, min_lon, max_lat, max_lon),
    )
    stmt = apply_notice_filters(stmt, **filters)
    count_stmt = apply_notice_filters(count_stmt, **filters)

    total = db.scalar(count_stmt) or 0
    items = list(db.scalars(stmt.offset(pagination.offset).limit(pagination.limit)))
    return view.notice_page(items, total, pagination.limit, pagination.offset)


@router.get("/{notice_id}", response_model=None)
def get_notice(
    notice_id: str,
    view: ViewerSchemas = Depends(),
    db: Session = Depends(get_db),
):
    notice = db.scalar(
        select(Notice)
        .options(joinedload(Notice.company), joinedload(Notice.location))
        .where(Notice.notice_id == notice_id)
    )
    if notice is None:
        raise HTTPException(status_code=404, detail="Notice not found")
    return view.notice.model_validate(notice)


def notice_event(db: Session, notice: Notice) -> NoticeEventOut:
    """Every non-superseded filing in this notice's event, oldest first."""
    event_id = notice.event_id or notice.notice_id
    members = list(db.scalars(
        select(Notice)
        .where(Notice.event_id == event_id, Notice.is_superseded.is_(False))
        .order_by(Notice.notice_date.asc().nullslast(), Notice.notice_id)
    ))
    if notice.is_superseded or notice not in members:
        # Superseded notices are out of every event; one not regrouped yet
        # (or whose stored event_id is stale) is shown alone.
        members = [notice]
    dates = [m.notice_date for m in members if m.notice_date is not None]
    return NoticeEventOut(
        event_id=event_id,
        notice_count=len(members),
        counted_layoffs=sum(m.counted_layoffs or 0 for m in members),
        first_notice=min(dates, default=None),
        last_notice=max(dates, default=None),
        notices=[EventNoticeOut.model_validate(m) for m in members],
    )


@router.get("/{notice_id}/event", response_model=NoticeEventOut)
def get_notice_event(notice_id: str, db: Session = Depends(get_db)) -> NoticeEventOut:
    """Every non-superseded filing in this notice's event, oldest first."""
    notice = db.get(Notice, notice_id)
    if notice is None:
        raise HTTPException(status_code=404, detail="Notice not found")
    return notice_event(db, notice)


@router.get("/{notice_id}/news", response_model=list[ArticleOut])
def get_notice_news(notice_id: str, db: Session = Depends(get_db)) -> list[CompanyArticle]:
    """Stories about the company up to shortly after this notice: the most
    relevant ones, then the rest, each from newest to oldest."""
    notice = db.get(Notice, notice_id)
    if notice is None:
        raise HTTPException(status_code=404, detail="Notice not found")
    return articles_for_notice(db, notice)


@router.get("/{notice_id}/timeline", response_model=list[TimelineStepOut])
def get_notice_timeline(notice_id: str, db: Session = Depends(get_db)) -> list[Step]:
    """What was reported and filed about the company up to shortly after this
    notice, oldest first. Not a statement of what caused the layoff."""
    notice = db.get(Notice, notice_id)
    if notice is None:
        raise HTTPException(status_code=404, detail="Notice not found")
    return notice_timeline(db, notice)


@router.get("/{notice_id}/pdf")
def get_notice_pdf(notice_id: str, db: Session = Depends(get_db)) -> FileResponse:
    notice = db.get(Notice, notice_id)
    if notice is None or notice.pdf_path is None:
        raise HTTPException(status_code=404, detail="PDF not available")
    full_path = (_PDF_DIR / notice.pdf_path).resolve()
    pdf_dir_resolved = _PDF_DIR.resolve()
    if not str(full_path).startswith(str(pdf_dir_resolved)):
        raise HTTPException(status_code=400, detail="Invalid path")
    if not full_path.exists():
        raise HTTPException(status_code=404, detail="PDF file missing")
    return FileResponse(
        full_path, media_type="application/pdf", headers={"Content-Security-Policy": PDF_CSP}
    )
