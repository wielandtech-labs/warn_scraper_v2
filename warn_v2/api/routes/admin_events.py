"""Routes: /admin/events — review and correct event grouping (admin only).

Event grouping (warn_v2.pipeline.events) is a fixed rule, and some of its
count-based matches are real repeat layoffs of the same size. Admins review
those here and store a NoticeEventOverride: split, join or confirm. Each
decision regroups the notice's state at once, and every later regroup applies
it again, so the nightly recompute can't revert it.
"""
from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, aliased

from warn_v2.api.deps import get_db, require_admin
from warn_v2.api.routes.notices import notice_event
from warn_v2.api.schemas import NoticeEventOut
from warn_v2.db.models import Location, Notice, NoticeEventOverride, User
from warn_v2.pipeline.events import assign_events

router = APIRouter(prefix="/admin/events", tags=["admin"])


class ReviewSide(BaseModel):
    notice_id: str
    notice_date: date | None
    layoff_count: int | None


class ReviewItem(BaseModel):
    """A count-rule join not yet reviewed, or a decision that no longer applies."""

    notice_id: str
    state: str
    employer: str
    city: str | None
    notice_date: date | None
    layoff_count: int | None
    counted_layoffs: int | None
    # Workers this grouping takes out of totals: layoff_count - counted_layoffs.
    restated: int
    # The first notice of the event it is in now (itself if it stands alone).
    anchor: ReviewSide
    # Set when an earlier join/confirm no longer matches: its target is gone or
    # superseded, or the notice was regrouped into another event.
    stale_action: Literal["join", "confirm"] | None = None


class OverrideRequest(BaseModel):
    action: Literal["split", "join", "confirm"]
    target_notice_id: str | None = Field(None, max_length=64)
    note: str | None = Field(None, max_length=1000)


@router.get("/review", response_model=list[ReviewItem])
def review_queue(
    state: str | None = Query(None, min_length=2, max_length=2),
    limit: int = Query(50, ge=1, le=500),
    _: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> list[ReviewItem]:
    """Count-rule joins without a decision, plus stale decisions; the most
    workers removed first. Amendments are left out: the state itself says
    they restate a notice.
    """
    anchor = aliased(Notice)
    target = aliased(Notice)
    restated = Notice.layoff_count - Notice.counted_layoffs
    base = (
        select(Notice, Location.city, anchor, NoticeEventOverride.action)
        .join(anchor, anchor.notice_id == func.coalesce(Notice.event_id, Notice.notice_id))
        .outerjoin(Location, Location.id == Notice.location_id)
        .outerjoin(NoticeEventOverride, NoticeEventOverride.notice_id == Notice.notice_id)
        .outerjoin(target, target.notice_id == NoticeEventOverride.target_notice_id)
        .where(Notice.is_superseded.is_(False))
    )
    unreviewed = and_(
        NoticeEventOverride.notice_id.is_(None),
        Notice.event_id != Notice.notice_id,
        Notice.is_amendment.is_(False),
    )
    stale = and_(
        NoticeEventOverride.action.in_(["join", "confirm"]),
        or_(
            target.notice_id.is_(None),
            target.is_superseded.is_(True),
            Notice.event_id.is_distinct_from(target.event_id),
        ),
    )
    stmt = (
        base.where(or_(unreviewed, stale))
        .order_by(restated.desc().nullslast(), Notice.notice_id)
        .limit(limit)
    )
    if state:
        stmt = stmt.where(Notice.state == state.upper())
    return [
        ReviewItem(
            notice_id=n.notice_id, state=n.state, employer=n.employer, city=city,
            notice_date=n.notice_date, layoff_count=n.layoff_count,
            counted_layoffs=n.counted_layoffs,
            restated=(n.layoff_count or 0) - (n.counted_layoffs or 0),
            anchor=ReviewSide(notice_id=a.notice_id, notice_date=a.notice_date,
                              layoff_count=a.layoff_count),
            # Only join/confirm rows reach here with an override (split never does).
            stale_action="join" if action == "join" else "confirm" if action else None,
        )
        for n, city, a, action in db.execute(stmt)
    ]


def _live_notice(db: Session, notice_id: str) -> Notice:
    n = db.get(Notice, notice_id)
    if n is None:
        raise HTTPException(status_code=404, detail=f"Unknown notice: {notice_id}")
    if n.is_superseded:
        raise HTTPException(status_code=400, detail=f"Notice {notice_id} is superseded")
    return n


@router.put("/{notice_id}/override", response_model=NoticeEventOut)
def set_override(
    notice_id: str,
    body: OverrideRequest,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> NoticeEventOut:
    """Record a decision and regroup the notice's state. Returns its new event."""
    notice = _live_notice(db, notice_id)
    target_id = None
    if body.action == "join":
        if not body.target_notice_id:
            raise HTTPException(status_code=400, detail="join needs target_notice_id")
        target = _live_notice(db, body.target_notice_id)
        if target.state != notice.state:
            raise HTTPException(status_code=400, detail="Events never cross states")
        # group_events applies a join only to an earlier notice (no cycles).
        if (notice.notice_date is None or target.notice_date is None
                or (target.notice_date, target.notice_id)
                >= (notice.notice_date, notice.notice_id)):
            raise HTTPException(
                status_code=400, detail="The target must be an earlier dated notice"
            )
        target_id = target.notice_id
    elif body.target_notice_id:
        raise HTTPException(status_code=400, detail=f"{body.action} takes no target")
    elif body.action == "confirm":
        # Record what was confirmed: the event the notice is in now. If a later
        # regroup moves it, the queue shows the confirmation as stale.
        if not notice.event_id or notice.event_id == notice.notice_id:
            raise HTTPException(status_code=400, detail="Only a grouped notice can be confirmed")
        target_id = notice.event_id

    row = db.get(NoticeEventOverride, notice_id)
    if row is None:
        row = NoticeEventOverride(notice_id=notice_id)
        db.add(row)
    row.action = body.action
    row.target_notice_id = target_id
    row.decided_by = admin.id
    row.decided_at = datetime.now(UTC)
    row.note = body.note
    try:
        db.flush()
    except IntegrityError:
        # Two decisions for one notice at once (double click, two admins).
        db.rollback()
        raise HTTPException(status_code=409, detail="Decided concurrently; reload") from None
    assign_events(db, [notice.state])
    db.commit()
    return notice_event(db, notice)


@router.delete("/{notice_id}/override", response_model=NoticeEventOut)
def clear_override(
    notice_id: str,
    _: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> NoticeEventOut:
    """Drop the decision; the rules decide again (and the queue may list it)."""
    notice = db.get(Notice, notice_id)
    row = db.get(NoticeEventOverride, notice_id)
    if notice is None or row is None:
        raise HTTPException(status_code=404, detail="No override for this notice")
    db.delete(row)
    db.flush()
    assign_events(db, [notice.state])
    db.commit()
    return notice_event(db, notice)
