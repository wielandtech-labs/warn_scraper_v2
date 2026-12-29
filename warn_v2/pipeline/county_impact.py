"""Copy each notice's county employment onto the notice.

``Notice.county_impact_pct`` divides a notice's workers by the jobs in its
county the year before (warn_v2.geo.county_employment). The base lives on the
row so the notice list can sort by the share. This pass sets it: at the end of
every scrape-all, and for all notices after the weekly fetch-bls refresh. It
recomputes from scratch, so a corrected county, a corrected date or a newly
published year reaches old notices too.
"""
from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from warn_v2.db.models import Location, Notice
from warn_v2.geo import county_employment


def assign_county_employment(
    session: Session, states: Iterable[str] | None = None
) -> dict[str, int]:
    """Set county_employment(_year) on every notice, or on those of ``states``.

    Keyed on the worksite's own state: a notice filed in one state can list a
    county in another. No date, no county or an unknown county leaves NULL.
    """
    jobs = county_employment.load(session)
    stmt = select(
        Notice.notice_id, Notice.notice_date, Notice.county_employment,
        Notice.county_employment_year, Location.state, Location.county,
    ).outerjoin(Location, Notice.location_id == Location.id)
    if states is not None:
        stmt = stmt.where(Notice.state.in_([s.upper() for s in states]))

    stats = {"notices": 0, "matched": 0, "updated": 0}
    updates: list[dict] = []
    for r in session.execute(stmt):
        found = None
        if r.notice_date is not None:
            found = jobs.lookup(
                county_employment.normalize_key(r.state, r.county),
                county_employment.base_year(r.notice_date.year),
            )
        employment, year = found or (None, None)
        stats["notices"] += 1
        stats["matched"] += found is not None
        if (r.county_employment, r.county_employment_year) != (employment, year):
            updates.append({
                "notice_id": r.notice_id,
                "county_employment": employment,
                "county_employment_year": year,
            })
    if updates:
        # Same lock order as events.assign_events, so the two can't deadlock.
        updates.sort(key=lambda u: u["notice_id"])
        session.execute(update(Notice), updates)  # ORM bulk UPDATE by primary key
        session.expire_all()
    stats["updated"] = len(updates)
    return stats
