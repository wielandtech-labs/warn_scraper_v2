"""Routes: /companies"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select
from sqlalchemy.orm import Session, aliased

from warn_v2.api.deps import PaginationParams, ViewerSchemas, get_db
from warn_v2.api.schemas import (
    CompanyRelatedOut,
    CompanyStateOut,
    CompanySummaryOut,
    CompanyYearOut,
    FamilyMemberOut,
    MergedMemberOut,
    Page,
    RelatedCompanyOut,
    TimelineStepOut,
)
from warn_v2.api.timeline import TTLCache
from warn_v2.companies.naics import (
    SECTOR_NAME,
    industry_trusted,
    industry_trusted_clause,
    naics_filter,
    sector_for_code,
    subsector_for_code,
    subsector_name,
)
from warn_v2.db.models import Company, Location, Notice
from warn_v2.evidence.timeline import Step, company_timeline
from warn_v2.ml.serve import RepeatRiskOut, company_risk, public_enabled

router = APIRouter(prefix="/companies", tags=["companies"])

def company_totals(where=None):
    """Subquery: visible notices (``notices``) and workers (``layoff_total``)
    per logical company ``cid``, merged duplicates rolled up to their canonical
    via coalesce(canonical_company_id, id). Shared with the server-rendered
    list pages (warn_v2.api.seo) so both rank companies the same way."""
    member = aliased(Company)
    canon_id = func.coalesce(member.canonical_company_id, member.id)
    stmt = (
        select(
            canon_id.label("cid"),
            func.count(Notice.notice_id).label("notices"),
            func.coalesce(func.sum(Notice.counted_layoffs), 0).label("layoff_total"),
        )
        .select_from(Notice)
        .join(member, member.id == Notice.company_id)
        .where(Notice.is_superseded.is_(False))
        .group_by(canon_id)
    )
    if where is not None:
        stmt = stmt.where(where)
    return stmt.subquery()


_SORT_COLUMNS = {
    "name": Company.name,
    "enriched_at": Company.enriched_at,
    "enrichment_confidence": Company.enrichment_confidence,
}


# response_model=None on the company/notice-shaped routes: the output schema
# depends on the viewer's role (ViewerSchemas), so a static response_model
# would strip the enriched fields for paid/admin sessions.
@router.get("", response_model=None)
def list_companies(
    name: str | None = Query(None, description="Company name (case-insensitive substring)"),
    enriched: bool | None = Query(None, description="Filter by enrichment status"),
    has_unique_id: bool | None = Query(
        None, description="Filter companies that have (or lack) a unique id"
    ),
    sic_code: str | None = Query(None, description="Exact SIC code match"),
    industry: str | None = Query(None, description="NAICS sector id (e.g. 31-33)"),
    subsector: str | None = Query(
        None, description="3-digit NAICS subsector (e.g. 311); narrows within a sector"
    ),
    include_merged: bool = Query(
        False, description="Include rows consolidated into another company"
    ),
    sort_by: str | None = Query(
        None, description="Column: name, enriched_at, enrichment_confidence, layoff_total"
    ),
    sort_dir: str | None = Query("asc", description="asc or desc"),
    pagination: PaginationParams = Depends(),
    view: ViewerSchemas = Depends(),
    db: Session = Depends(get_db),
) -> Page:
    # Workers affected per logical company: sum counted_layoffs over non-superseded
    # notices, rolled up to the canonical via coalesce(canonical_company_id, id)
    # (same semantics as the family endpoint and top-employers). One grouped
    # subquery joined in — merged dupes therefore show 0 under include_merged
    # (their notices roll to the canonical).
    totals_sq = company_totals()
    layoff_total = func.coalesce(totals_sq.c.layoff_total, 0)

    col = (
        layoff_total
        if sort_by == "layoff_total"
        else _SORT_COLUMNS.get(sort_by or "name", Company.name)
    )
    order_expr = col.desc().nullslast() if sort_dir == "desc" else col.asc().nullslast()
    # Secondary name sort keeps pagination stable when the column has ties/NULLs.
    stmt = (
        select(Company, layoff_total)
        .outerjoin(totals_sq, totals_sq.c.cid == Company.id)
        .order_by(order_expr, Company.name, Company.id)
    )
    count_stmt = select(func.count()).select_from(Company)

    if not include_merged:
        # Hide duplicates that were consolidated into a canonical company.
        stmt = stmt.where(Company.canonical_company_id.is_(None))
        count_stmt = count_stmt.where(Company.canonical_company_id.is_(None))

    if name:
        pattern = f"%{name}%"
        stmt = stmt.where(Company.name.ilike(pattern))
        count_stmt = count_stmt.where(Company.name.ilike(pattern))

    if enriched is True:
        stmt = stmt.where(Company.enriched_at.is_not(None))
        count_stmt = count_stmt.where(Company.enriched_at.is_not(None))
    elif enriched is False:
        stmt = stmt.where(Company.enriched_at.is_(None))
        count_stmt = count_stmt.where(Company.enriched_at.is_(None))

    if has_unique_id is True:
        stmt = stmt.where(Company.unique_id.is_not(None))
        count_stmt = count_stmt.where(Company.unique_id.is_not(None))
    elif has_unique_id is False:
        stmt = stmt.where(Company.unique_id.is_(None))
        count_stmt = count_stmt.where(Company.unique_id.is_(None))

    if sic_code:
        stmt = stmt.where(Company.sic_code == sic_code)
        count_stmt = count_stmt.where(Company.sic_code == sic_code)

    industry_filter = naics_filter(Company.naics_code, industry, subsector)
    if industry_filter is not None:
        stmt = stmt.where(industry_filter)
        count_stmt = count_stmt.where(industry_filter)

    total = db.scalar(count_stmt) or 0
    rows = db.execute(stmt.offset(pagination.offset).limit(pagination.limit)).all()
    items = []
    for company, company_layoffs in rows:
        # CompanyOut picks this up via from_attributes; only the list route
        # computes it (None elsewhere = "not computed", not zero).
        company.layoff_total = int(company_layoffs)  # type: ignore[attr-defined]
        items.append(company)
    return view.company_page(items, total, pagination.limit, pagination.offset)


@router.get("/{company_id}", response_model=None)
def get_company(
    company_id: int,
    view: ViewerSchemas = Depends(),
    db: Session = Depends(get_db),
):
    company = db.get(Company, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail="Company not found")
    return view.company.model_validate(company)


def _company_notice_filter(company_id: int):
    # Roll up notices from companies consolidated into this one, and exclude
    # superseded notices (so totals match the rest of the API).
    merged_ids = select(Company.id).where(Company.canonical_company_id == company_id)
    return (
        Notice.company_id.in_(merged_ids) | (Notice.company_id == company_id)
    ) & Notice.is_superseded.is_(False)


@router.get("/{company_id}/summary", response_model=CompanySummaryOut)
def get_company_summary(
    company_id: int,
    db: Session = Depends(get_db),
) -> CompanySummaryOut:
    """Totals plus per-year and per-state rollups over the company's notices."""
    if db.get(Company, company_id) is None:
        raise HTTPException(status_code=404, detail="Company not found")
    rows = db.execute(
        select(Notice.notice_date, Notice.state, Notice.counted_layoffs,
               Notice.layoff_count).where(
            _company_notice_filter(company_id)
        )
    ).all()
    # Grouped in Python: even the largest employers file a few thousand
    # notices at most, and it keeps the year bucketing dialect-free.
    years: dict[int, list[int]] = {}
    states: dict[str, list[int]] = {}
    dates = [r[0] for r in rows if r[0] is not None]
    for notice_date, state, count, _ in rows:
        buckets = [states.setdefault(state, [0, 0])]
        if notice_date is not None:
            buckets.append(years.setdefault(notice_date.year, [0, 0]))
        for bucket in buckets:
            bucket[0] += 1
            bucket[1] += count or 0
    return CompanySummaryOut(
        notice_count=len(rows),
        layoff_total=sum(r[2] or 0 for r in rows),
        counted_notices=sum(1 for r in rows if r[3] is not None),
        first_notice=min(dates, default=None),
        last_notice=max(dates, default=None),
        by_year=[
            CompanyYearOut(year=y, notice_count=n, layoff_total=w)
            for y, (n, w) in sorted(years.items())
        ],
        by_state=sorted(
            (CompanyStateOut(state=st, notice_count=n, layoff_total=w)
             for st, (n, w) in states.items()),
            key=lambda x: (-x.layoff_total, -x.notice_count, x.state),
        ),
    )


@router.get("/{company_id}/timeline", response_model=list[TimelineStepOut])
def get_company_timeline(company_id: int, db: Session = Depends(get_db)) -> list[Step]:
    """Filings and stories of the company, oldest first."""
    company = db.get(Company, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail="Company not found")
    return company_timeline(db, company)


@router.get("/{company_id}/notices", response_model=None)
def list_company_notices(
    company_id: int,
    pagination: PaginationParams = Depends(),
    view: ViewerSchemas = Depends(),
    db: Session = Depends(get_db),
) -> Page:
    if db.get(Company, company_id) is None:
        raise HTTPException(status_code=404, detail="Company not found")

    notice_filter = _company_notice_filter(company_id)
    stmt = (
        select(Notice)
        .where(notice_filter)
        .order_by(Notice.notice_date.desc().nullslast(), Notice.notice_id)
    )
    count_stmt = select(func.count()).select_from(Notice).where(notice_filter)
    total = db.scalar(count_stmt) or 0
    items = list(db.scalars(stmt.offset(pagination.offset).limit(pagination.limit)))
    return view.notice_page(items, total, pagination.limit, pagination.offset)


_RELATED_LIMIT = 8
# Every employer in one city, or one state-industry: (cid, notices, workers,
# latest notice). The same rows serve every company in that scope, and a
# company page asks twice (server HTML, then the React fetch), so a crawl of
# a big city would otherwise repeat one aggregate thousands of times.
# Measured on prod (#494): ~40 ms of a ~95 ms request for New York, NY.
_scope_cache: TTLCache[list[tuple]] = TTLCache(max_entries=512)


def clear_related_cache() -> None:
    _scope_cache.clear()


def _closest_in_time(
    db: Session, canonical_id: int, ref, scope: tuple, stmt_filter
) -> list[RelatedCompanyOut]:
    """Other logical companies with notices matching ``stmt_filter`` (a
    callable that narrows the grouped SELECT), the ones whose latest matching
    filing is nearest ``ref`` first. ``scope`` names the filter, as the cache
    key. Ranked in Python: the candidate set is one city or one
    state-industry, and date arithmetic stays dialect-free."""

    def candidates() -> list[tuple]:
        member = aliased(Company)
        canon_id = func.coalesce(member.canonical_company_id, member.id)
        stmt = stmt_filter(
            select(
                canon_id.label("cid"),
                func.count(Notice.notice_id),
                func.coalesce(func.sum(Notice.counted_layoffs), 0),
                func.max(Notice.notice_date),
            )
            .select_from(Notice)
            .join(member, member.id == Notice.company_id)
            .where(Notice.is_superseded.is_(False))
            .group_by(canon_id),
            canon_id,
        )
        return [tuple(row) for row in db.execute(stmt).all()]

    def distance(row) -> tuple:
        gap = abs((row[3] - ref).days) if row[3] is not None and ref is not None else 10**6
        return (gap, -int(row[2]), row[0])

    rows = _scope_cache.get_or_compute(scope, candidates)
    top = sorted((r for r in rows if r[0] != canonical_id), key=distance)[:_RELATED_LIMIT]
    names = dict(
        db.execute(select(Company.id, Company.name).where(Company.id.in_([r[0] for r in top])))
        .tuples()
        .all()
    )
    return [
        RelatedCompanyOut(
            company_id=cid, name=names[cid], notice_count=int(n),
            layoff_total=int(workers), last_notice=last,
        )
        for cid, n, workers, last in top
        if cid in names
    ]


def company_related(db: Session, company: Company) -> CompanyRelatedOut:
    """See CompanyRelatedOut. Shared by the endpoint below and the
    server-rendered company page (warn_v2.api.seo)."""
    canonical_id = company.canonical_company_id or company.id
    canonical = company if canonical_id == company.id else db.get(Company, canonical_id)
    own = _company_notice_filter(canonical_id)
    ref = db.scalar(select(func.max(Notice.notice_date)).where(own))

    # Home base: the city it filed for most often (latest filing breaks ties).
    home = db.execute(
        select(Location.state, Location.city)
        .select_from(Notice)
        .join(Location, Notice.location_id == Location.id)
        .where(own, Location.city.is_not(None), Location.city != "")
        .group_by(Location.state, Location.city)
        .order_by(
            func.count().desc(),
            func.max(Notice.notice_date).desc().nullslast(),
            Location.state,
            Location.city,
        )
        .limit(1)
    ).first()
    nearby: list[RelatedCompanyOut] = []
    if home is not None:
        nearby = _closest_in_time(
            db, canonical_id, ref, ("city", home.state, home.city),
            # Notice.state repeats the location's state so the planner can use
            # the (state, notice_date) index; notices.location_id has none.
            lambda stmt, _canon: stmt.join(Location, Notice.location_id == Location.id).where(
                Notice.state == home.state,
                Location.state == home.state,
                Location.city == home.city,
            ),
        )

    state = home.state if home is not None else db.scalar(
        select(Notice.state).where(own).group_by(Notice.state)
        .order_by(func.count().desc(), Notice.state).limit(1)
    )
    industry = None
    same_industry: list[RelatedCompanyOut] = []
    code = canonical.naics_code if canonical is not None else None
    if (
        canonical is not None
        and state
        and code
        and industry_trusted(canonical.enrichment_confidence)
    ):
        subsector = subsector_for_code(code)
        if not subsector_name(subsector):
            subsector = None
        sector = sector_for_code(code)
        industry = subsector_name(subsector) or SECTOR_NAME.get(sector or "")
        if industry:
            peer = aliased(Company)
            same_industry = _closest_in_time(
                db, canonical_id, ref, ("industry", state, sector, subsector),
                lambda stmt, canon: stmt.join(peer, peer.id == canon).where(
                    Notice.state == state,
                    naics_filter(peer.naics_code, sector, subsector),
                    industry_trusted_clause(peer.enrichment_confidence),
                ),
            )
    return CompanyRelatedOut(
        place=f"{home.city}, {home.state}" if home is not None else None,
        nearby=nearby,
        state=state,
        industry=industry,
        same_industry=same_industry,
    )


@router.get("/{company_id}/related", response_model=CompanyRelatedOut)
def get_company_related(
    company_id: int,
    db: Session = Depends(get_db),
) -> CompanyRelatedOut:
    """Other employers with layoffs in the same city and the same industry."""
    company = db.get(Company, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail="Company not found")
    return company_related(db, company)


@router.get("/{company_id}/repeat-risk", response_model=RepeatRiskOut)
def get_company_repeat_risk(
    company_id: int,
    db: Session = Depends(get_db),
) -> RepeatRiskOut:
    """Historical-pattern risk that this employer files another WARN notice
    within 12 months of its latest filing (see docs/ml/repeat-risk-model-card.md).
    404 while the feature is dark (REPEAT_RISK_PUBLIC unset)."""
    if not public_enabled():
        raise HTTPException(status_code=404, detail="Not found")
    company = db.get(Company, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail="Company not found")
    return company_risk(db, company)


@router.get("/{company_id}/members", response_model=list[MergedMemberOut])
def list_company_members(
    company_id: int,
    db: Session = Depends(get_db),
) -> list[MergedMemberOut]:
    """Company rows consolidated into this one (its duplicates / store variants)."""
    if db.get(Company, company_id) is None:
        raise HTTPException(status_code=404, detail="Company not found")
    rows = db.execute(
        select(
            Company.id,
            Company.name,
            func.count(Notice.notice_id),
            func.coalesce(func.sum(Notice.counted_layoffs), 0),
        )
        .select_from(Company)
        .outerjoin(
            Notice,
            (Notice.company_id == Company.id) & Notice.is_superseded.is_(False),
        )
        .where(Company.canonical_company_id == company_id)
        .group_by(Company.id, Company.name)
    ).all()
    out = [
        MergedMemberOut(company_id=r[0], name=r[1], notice_count=int(r[2]), layoff_total=int(r[3]))
        for r in rows
    ]
    out.sort(key=lambda m: (-m.layoff_total, m.name))
    return out


@router.get("/{company_id}/family", response_model=list[FamilyMemberOut])
def list_company_family(
    company_id: int,
    db: Session = Depends(get_db),
) -> list[FamilyMemberOut]:
    """Sibling companies sharing this company's corporate family.

    parent_group_key lives only on canonical rows, so resolve a merged dupe to its
    canonical first. A "self:" / NULL key means no known family -> empty list (the
    frontend hides the section). Each member's notice/layoff totals roll up its own
    merged dupes and exclude superseded notices, matching the rest of the API.
    """
    company = db.get(Company, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail="Company not found")

    canonical_id = company.canonical_company_id or company.id
    canonical = (
        company if canonical_id == company.id else db.get(Company, canonical_id)
    )
    key = canonical.parent_group_key if canonical is not None else None
    if not key or key.startswith("self:"):
        return []

    members = list(
        db.scalars(
            select(Company).where(
                Company.canonical_company_id.is_(None),
                Company.parent_group_key == key,
            )
        )
    )
    if not members:
        return []

    # Roll each member's own merged dupes up via coalesce(canonical_company_id,
    # company_id), then count/sum notices per logical (canonical) company.
    canon_id = func.coalesce(Company.canonical_company_id, Notice.company_id)
    member_ids = [m.id for m in members]
    rows = db.execute(
        select(
            canon_id.label("cid"),
            func.count(Notice.notice_id),
            func.coalesce(func.sum(Notice.counted_layoffs), 0),
        )
        .select_from(Notice)
        .join(Company, Notice.company_id == Company.id, isouter=True)
        .where(canon_id.in_(member_ids))
        .where(Notice.is_superseded.is_(False))
        .group_by(canon_id)
    ).all()
    stats = {r[0]: (int(r[1]), int(r[2])) for r in rows}

    out = [
        FamilyMemberOut(
            company_id=m.id,
            name=m.name,
            notice_count=stats.get(m.id, (0, 0))[0],
            layoff_total=stats.get(m.id, (0, 0))[1],
            is_self=(m.id == canonical_id),
        )
        for m in members
    ]
    out.sort(key=lambda x: x.layoff_total, reverse=True)
    return out
