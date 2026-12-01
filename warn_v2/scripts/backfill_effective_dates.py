"""Backfill an estimated effective_date for notices whose source gives none.

The estimate is notice_date + the state's minimum notice period: 60 days
under federal WARN, more under some state mini-WARN laws (see
warn_v2.notice_period).

Historical notices ingested before the derivation was added have a NULL
effective_date; this fills them in. With ``reestimate`` it also moves rows that
still carry the old flat 60-day estimate in a state whose period is longer
(e.g. NY's 90 days). Such a row is indistinguishable from a real source date
that happens to fall exactly 60 days out, so a few real dates move too; in
prod the +60 spike in NY is ~40x its neighbours, so nearly all are estimates.

Usage::

    warn-v2 backfill-effective-dates --dry-run         # preview count
    warn-v2 backfill-effective-dates                   # commit all states
    warn-v2 backfill-effective-dates --state KY        # one state only
    warn-v2 backfill-effective-dates --reestimate      # also re-date old +60 estimates
"""
from __future__ import annotations

import logging
from datetime import timedelta

from sqlalchemy import or_, select

from warn_v2.db.models import Notice
from warn_v2.db.session import session_scope
from warn_v2.notice_period import (
    FEDERAL_NOTICE_DAYS,
    LONGER_PERIOD_STATES,
    estimated_effective_date,
)

log = logging.getLogger(__name__)


def backfill_effective_dates(
    *,
    dry_run: bool = True,
    state_filter: str | None = None,
    reestimate: bool = False,
) -> dict[str, int]:
    """Set effective_date to the notice-period estimate where it is missing.

    With *reestimate*, also replace a flat 60-day estimate that differs from
    the state's estimate. Returns ``{"updated": N}``.
    """
    stats: dict[str, int] = {"updated": 0}

    with session_scope() as session:
        missing = Notice.effective_date.is_(None)
        stmt = select(Notice).where(
            Notice.notice_date.is_not(None),
            # Only the longer-period states can hold a stale +60 estimate.
            or_(missing, Notice.state.in_(LONGER_PERIOD_STATES)) if reestimate else missing,
        )
        if state_filter:
            stmt = stmt.where(Notice.state == state_filter.upper())

        for notice in session.execute(stmt).scalars():
            estimate = estimated_effective_date(notice.state, notice.notice_date)
            flat = notice.notice_date + timedelta(days=FEDERAL_NOTICE_DAYS)
            if notice.effective_date is None or (
                notice.effective_date == flat and estimate != flat
            ):
                stats["updated"] += 1
                if not dry_run:
                    notice.effective_date = estimate

        log.info(
            "%d notice(s) %s%s",
            stats["updated"],
            "would be updated (dry run)" if dry_run else "updated",
            f" for state {state_filter.upper()}" if state_filter else "",
        )
        if not dry_run:
            session.commit()

    return stats
