"""Group notices that restate one layoff into events, so its workers count once.

Employers re-file for one layoff: amendments, extensions, and rolling closures
that send a "supplements our previous notices" letter every few months, each
restating the facility's whole headcount (Stryker Lakeland, FL: 19 letters
since 2021 that each said ~500 workers). Summing ``layoff_count`` over those
counted one 500-worker closure about a dozen times.

Each notice gets an ``event_id`` (the notice_id of the event's first notice)
and ``counted_layoffs``: the workers it adds to its event. The first notice
counts its whole ``layoff_count``; a later notice counts only what it adds
above the event's largest count so far (usually 0). Worker totals sum
``counted_layoffs``; every notice stays listed.

Deterministic rules, no models. A notice joins an earlier event when, for the
same company at the same location (``location_id``, city level):

- its notice_date is later than the event's first notice and at most
  ``MAX_GAP_DAYS`` after the event's latest notice, and
- the source marks it as an amendment (``is_amendment``), or both counts are
  at least ``MIN_COUNT`` and within ``COUNT_TOLERANCE`` of the event's largest.

Notices without a date never join. The rules leave notices without a
location, and IL supplemental filings (which add new workers by definition),
alone. A company is its canonical company (after consolidation), so name
variants group together.

Admin overrides (``NoticeEventOverride``, /admin/events) win over the rules:
``split`` keeps a notice out of earlier events, ``join`` puts it in a given
earlier notice's event (any dated notice, located or not), ``confirm`` only
marks a rule join as reviewed. A join from another site counts once but does
not move what later notices at the event's own site match against.

Tuned on all ~97k notices (2026-12): the 180-day gap keeps rolling closures
together (Stryker's letters come 1-5 months apart) while joins at 180-400 days
were mostly real later waves at large employers (Genentech, FCA Toledo,
Credit Suisse). A sample of joins within 180 days read as ~80% restatements;
the rest are same-size repeat layoffs, which the admin review queue splits.
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Hashable, Iterable
from dataclasses import dataclass
from datetime import date

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from warn_v2.db.models import Company, Notice, NoticeEventOverride

# Published: the dataset card reads these, and frontend/src/routes/content/
# methodology.tsx ("One layoff, many filings") states them. Update the page too.
MAX_GAP_DAYS = 180
MIN_COUNT = 25
COUNT_TOLERANCE = 1.15  # larger count / smaller count


@dataclass(frozen=True, slots=True)
class EventInput:
    notice_id: str
    company_key: Hashable
    facility_key: Hashable | None
    notice_date: date | None
    layoff_count: int | None
    is_amendment: bool = False
    is_supplemental: bool = False
    # Admin overrides (NoticeEventOverride): never join an earlier event /
    # join this notice's event regardless of the rules.
    split: bool = False
    join_to: str | None = None


@dataclass(frozen=True, slots=True)
class Assignment:
    event_id: str
    counted_layoffs: int | None


@dataclass(slots=True)
class _Event:
    event_id: str
    # (company, facility) bucket the rules match it in; None if they can't.
    key: tuple | None
    first_date: date
    # What the rules match against: the latest date and largest count of the
    # notices that share the event's bucket.
    last_date: date
    max_count: int | None
    # Largest count of any member (admin joins included), for counted_layoffs.
    counted_max: int | None


def _restates(count: int | None, event_max: int | None) -> bool:
    if count is None or event_max is None:
        return False
    lo, hi = sorted((count, event_max))
    return lo >= MIN_COUNT and hi <= lo * COUNT_TOLERANCE


def group_events(notices: Iterable[EventInput]) -> dict[str, Assignment]:
    """Assign every notice to an event. Pure: same input, same output."""
    out: dict[str, Assignment] = {}
    events: dict[tuple, list[_Event]] = defaultdict(list)
    # Every dated notice's event, for admin joins. A join target must sort
    # before the notice (date, then id), so joins can never form a cycle.
    event_of: dict[str, _Event] = {}

    def standalone(n: EventInput) -> None:
        out[n.notice_id] = Assignment(n.notice_id, n.layoff_count)

    dated: list[tuple[date, EventInput]] = []
    for n in notices:
        if n.notice_date is None:
            standalone(n)
        else:
            dated.append((n.notice_date, n))
    dated.sort(key=lambda dn: (dn[0], dn[1].notice_id))

    for day, n in dated:
        # The rules see only located, non-supplemental notices; an admin join
        # reaches any dated one.
        by_rule = n.facility_key is not None and not n.is_supplemental
        key = (n.company_key, n.facility_key) if by_rule else None
        bucket = events[key] if key is not None else []
        match = event_of.get(n.join_to) if n.join_to else None
        if match is None and by_rule and not n.split:
            # Newest event first: a restatement continues the latest matching run.
            for ev in sorted(bucket, key=lambda e: (e.last_date, e.event_id), reverse=True):
                if not (ev.first_date < day and (day - ev.last_date).days <= MAX_GAP_DAYS):
                    continue
                if n.is_amendment or _restates(n.layoff_count, ev.max_count):
                    match = ev
                    break
        if match is None:
            ev = _Event(n.notice_id, key, day, day, n.layoff_count, n.layoff_count)
            if key is not None:
                bucket.append(ev)
            event_of[n.notice_id] = ev
            standalone(n)
            continue
        if n.layoff_count is None:
            counted = None
        elif match.counted_max is None:
            counted = n.layoff_count
        else:
            counted = max(0, n.layoff_count - match.counted_max)
        if n.layoff_count is not None:
            match.counted_max = max(match.counted_max or 0, n.layoff_count)
            # An admin join from another site (or no site) counts once but
            # doesn't move what later notices at the event's own site match.
            if key is not None and key == match.key:
                match.max_count = max(match.max_count or 0, n.layoff_count)
        if key is not None and key == match.key:
            match.last_date = max(match.last_date, day)
        event_of[n.notice_id] = match
        out[n.notice_id] = Assignment(match.event_id, counted)
    return out


def assign_events(session: Session, states: Iterable[str] | None = None) -> dict[str, int]:
    """Regroup the given states (all when None) and write what changed.

    Full recompute per state, so it is idempotent and picks up any upstream
    change (a new notice, a corrected count, a superseded anchor, a company
    merge). Superseded notices are left out of every event and count their own
    layoff_count, which no total reads. Flushes; the caller commits.
    Returns ``{"notices": seen, "joined": in a multi-notice event, "updated": rows written}``.
    """
    company_key = func.coalesce(
        Company.canonical_company_id, Notice.company_id
    )
    stmt = (
        select(
            Notice.notice_id, Notice.state, company_key, Notice.employer,
            Notice.location_id, Notice.notice_date, Notice.layoff_count,
            Notice.is_amendment, Notice.is_supplemental, Notice.is_superseded,
            Notice.event_id, Notice.counted_layoffs,
        )
        .outerjoin(Company, Company.id == Notice.company_id)
    )
    if states is not None:
        stmt = stmt.where(Notice.state.in_([s.upper() for s in states]))

    by_state: dict[str, list] = defaultdict(list)
    for row in session.execute(stmt):
        by_state[row.state].append(row)

    ovr_stmt = select(
        NoticeEventOverride.notice_id, NoticeEventOverride.action,
        NoticeEventOverride.target_notice_id,
    )
    if states is not None:
        ovr_stmt = ovr_stmt.join(Notice, Notice.notice_id == NoticeEventOverride.notice_id).where(
            Notice.state.in_([s.upper() for s in states])
        )
    overrides = {nid: (action, target) for nid, action, target in session.execute(ovr_stmt)}

    stats = {"notices": 0, "joined": 0, "updated": 0}
    updates: list[dict] = []
    for rows in by_state.values():
        # Superseded notices are out of every event: never split, joined or
        # joined to. A join target must be a live notice of the same state.
        live = {r.notice_id for r in rows if not r.is_superseded}
        inputs = []
        for r in rows:
            action, target = (None, None) if r.is_superseded else overrides.get(
                r.notice_id, (None, None)
            )
            inputs.append(EventInput(
                notice_id=r.notice_id,
                # A notice without a company row falls back to its name.
                company_key=r[2] if r[2] is not None else r.employer.strip().lower(),
                facility_key=None if r.is_superseded else r.location_id,
                notice_date=r.notice_date,
                layoff_count=r.layoff_count,
                is_amendment=r.is_amendment,
                is_supplemental=r.is_supplemental,
                split=action == "split",
                join_to=target if action == "join" and target in live else None,
            ))
        assigned = group_events(inputs)
        for r in rows:
            a = assigned[r.notice_id]
            stats["notices"] += 1
            if a.event_id != r.notice_id:
                stats["joined"] += 1
            if (r.event_id, r.counted_layoffs) != (a.event_id, a.counted_layoffs):
                updates.append({
                    "notice_id": r.notice_id,
                    "event_id": a.event_id,
                    "counted_layoffs": a.counted_layoffs,
                })
    if updates:
        # One lock order for every writer, so concurrent regroups can't deadlock.
        updates.sort(key=lambda u: u["notice_id"])
        session.execute(update(Notice), updates)  # ORM bulk UPDATE by primary key
        # A bulk UPDATE by primary key doesn't refresh objects this session
        # already holds; expire the two columns so they reload on next access.
        for u in updates:
            obj = session.identity_map.get(session.identity_key(Notice, u["notice_id"]))
            if obj is not None:
                session.expire(obj, ["event_id", "counted_layoffs"])
        session.flush()
    stats["updated"] = len(updates)
    return stats


def restated_by_state(session: Session, state: str | None = None) -> dict[str, int]:
    """Workers on live notices that grouping counts once instead of again.

    Per row, layoff_count - counted_layoffs, so a notice not regrouped yet
    (either NULL) adds nothing. Shared by `warn-v2 group-events` and the
    warn_workers_restated gauge.
    """
    stmt = (
        select(Notice.state, func.sum(Notice.layoff_count - Notice.counted_layoffs))
        .where(Notice.is_superseded.is_(False))
        .group_by(Notice.state)
    )
    if state:
        stmt = stmt.where(Notice.state == state.upper())
    return {st: int(total or 0) for st, total in session.execute(stmt)}
