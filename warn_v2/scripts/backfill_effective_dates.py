"""Backfill an estimated effective_date for notices whose source gives none.

The estimate is notice_date + the state's minimum notice period: 60 days
under federal WARN, more under some state mini-WARN laws (see
warn_v2.notice_period).

Historical notices ingested before the derivation was added have a NULL
effective_date; this fills them in so the field is useful for filtering and
reporting across the full dataset.

Usage::

    warn-v2 backfill-effective-dates --dry-run         # preview count
    warn-v2 backfill-effective-dates                   # commit all states
    warn-v2 backfill-effective-dates --state KY        # one state only
"""
from __future__ import annotations

import logging

from sqlalchemy import select

from warn_v2.db.models import Notice
from warn_v2.db.session import session_scope
from warn_v2.notice_period import estimated_effective_date

log = logging.getLogger(__name__)


def backfill_effective_dates(
    *,
    dry_run: bool = True,
    state_filter: str | None = None,
) -> dict[str, int]:
    """Set effective_date to the notice-period estimate where it is NULL.

    Returns ``{"updated": N}``.
    """
    with session_scope() as session:
        stmt = select(Notice).where(
            Notice.effective_date.is_(None),
            Notice.notice_date.is_not(None),
        )
        if state_filter:
            stmt = stmt.where(Notice.state == state_filter.upper())
        notices = session.execute(stmt).scalars().all()

        log.info(
            "%d notice(s) have notice_date but no effective_date%s",
            len(notices),
            f" for state {state_filter.upper()}" if state_filter else "",
        )
        if notices and not dry_run:
            # Row by row: the period depends on state and date. Few rows are
            # ever NULL, since inserts already apply the estimate.
            for notice in notices:
                notice.effective_date = estimated_effective_date(
                    notice.state, notice.notice_date
                )
                notice.effective_date_estimated = True
            session.commit()

    return {"updated": len(notices)}
