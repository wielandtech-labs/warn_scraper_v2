"""Retire the old copy of a notice when a state rewrites it in its own list.

``notice_id`` hashes the employer, so when a state fixes a typo ("Elevnce
Health"), restyles a name ("DBA" -> "d/b/a") or adds a site to it, the next
scrape stores a second notice and the workers count twice (#632).

The state's list gives the proof: when the new spelling first appears, the old
one is no longer listed, and the notice or layoff date, the city and the worker
count match. Two sites of one
employer don't look like this, because both stay listed.
"""
from __future__ import annotations

import logging
import re
from collections import defaultdict
from collections.abc import Collection
from datetime import date
from difflib import SequenceMatcher

from sqlalchemy import or_, select
from sqlalchemy.orm import Session, joinedload

from warn_v2.db.models import Notice
from warn_v2.pipeline.events import assign_events

log = logging.getLogger(__name__)

_DBA = re.compile(r"\b(?:d\W?b\W?a|a\W?k\W?a|f\W?k\W?a)\b")
# Dropped before comparing: legal forms, and the word OH puts on a revision.
_FILLER = frozenset(
    "inc incorporated llc corp corporation co company ltd limited lp llp pa the update".split()
)
_TYPO_RATIO = 0.85


def _tokens(name: str) -> list[str]:
    s = _DBA.sub(" ", name.lower().replace("&", " and "))
    s = re.sub(r"[.,'’`]", "", s)  # noqa: RUF001
    return [t for t in re.findall(r"[a-z0-9]+", s) if t not in _FILLER]


def same_employer(a: str, b: str) -> bool:
    """True when two spellings differ by a typo, a legal form or added words."""
    ta, tb = _tokens(a), _tokens(b)
    if not ta or not tb:
        return False
    if set(ta) <= set(tb) or set(tb) <= set(ta):
        return True
    # "Store 3528" and "Store 3356" are two sites, however alike they look.
    if [t for t in ta if t.isdigit()] != [t for t in tb if t.isdigit()]:
        return False
    return SequenceMatcher(None, " ".join(ta), " ".join(tb)).ratio() >= _TYPO_RATIO


def _address(n: Notice) -> str:
    return re.sub(r"[^a-z0-9]", "", (n.address or "").lower())


def _other_building(a: Notice, b: Notice) -> bool:
    """True when both addresses start with a street number and it differs."""
    na, nb = (re.match(r"\s*(\d+)", n.address or "") for n in (a, b))
    return bool(na and nb and na.group(1) != nb.group(1))


def _city(n: Notice) -> str:
    return ((n.location.city if n.location else None) or "").strip().lower()


def _notice_date(n: Notice) -> date | None:
    return n.notice_date


def _layoff_date(n: Notice) -> date | None:
    return None if n.effective_date_estimated else n.effective_date


def _total(notices: Collection[Notice]) -> int | None:
    """Workers of the group, or None when any notice has no count."""
    counts = [n.layoff_count for n in notices]
    return None if None in counts else sum(c for c in counts if c is not None)


def _pairs(gone: list[Notice], new: list[Notice]) -> list[tuple[list[Notice], list[Notice]]]:
    """Match the vanished notices of one date and city to their replacements."""
    out: list[tuple[list[Notice], list[Notice]]] = []
    left_gone, left_new = list(gone), list(new)
    # One for one, same count. Same street address first, so the sites of one
    # employer pair up with themselves.
    for same_address in (True, False):
        for n in list(left_new):
            hits = [
                g for g in left_gone
                if g.layoff_count is not None
                and g.layoff_count == n.layoff_count
                and same_employer(g.employer, n.employer)
                and not _other_building(g, n)
                and (_address(g) == _address(n) if same_address else True)
            ]
            if hits:
                out.append(([hits[0]], [n]))
                left_gone.remove(hits[0])
                left_new.remove(n)
    # A site added to or dropped from the name also splits or joins the
    # notice's worksites: several rows replace one, with the same total.
    for n in list(left_new):
        if n not in left_new:
            continue
        olds = [g for g in left_gone if same_employer(g.employer, n.employer)]
        news = [m for m in left_new if any(same_employer(g.employer, m.employer) for g in olds)]
        if len(olds) == len(news) == 1:
            continue  # refused above
        total = _total(olds)
        if olds and total is not None and total == _total(news):
            out.append((olds, news))
            left_gone = [g for g in left_gone if g not in olds]
            left_new = [m for m in left_new if m not in news]
    return out


def supersede_respelled(
    session: Session, state: str, listed: Collection[str], added: Collection[str]
) -> int:
    """Supersede notices that this run's rows replaced under another spelling.

    ``listed``: notice ids of every row the state lists now. ``added``: those
    this run stored for the first time. Returns how many were superseded.

    The replacement takes over the earlier ``scraped_at`` and ``notice_date``
    (when we first saw the notice), so alerts and feeds don't announce it again.
    """
    if not added:
        return 0
    state = state.upper()
    new = [
        n for n in session.scalars(
            select(Notice).options(joinedload(Notice.location)).where(
                Notice.state == state, Notice.is_superseded.is_(False),
                Notice.notice_id.in_(list(added)),
            )
        )
        if n.notice_date is not None
    ]
    if not new:
        return 0
    layoff_dates = {
        n.effective_date for n in new if n.effective_date and not n.effective_date_estimated
    }
    gone = [
        n for n in session.scalars(
            select(Notice).options(joinedload(Notice.location)).where(
                Notice.state == state, Notice.is_superseded.is_(False),
                or_(
                    Notice.notice_date.in_({n.notice_date for n in new}),
                    Notice.effective_date.in_(layoff_dates),
                ),
            )
        )
        if n.notice_id not in listed
    ]

    count = 0
    # The layoff date second: where a state publishes no notice date (MI), we
    # store the day we first saw the row, which differs between the copies.
    for date_of in (_notice_date, _layoff_date):
        groups: dict[tuple[date, str], tuple[list[Notice], list[Notice]]] = defaultdict(
            lambda: ([], [])
        )
        for side, notices in enumerate((gone, new)):
            for n in sorted(notices, key=lambda n: n.notice_id):
                day = date_of(n)
                if day is not None:
                    groups[day, _city(n)][side].append(n)
        for g, a in groups.values():
            for olds, news in _pairs(g, a):
                first_seen = min(o.scraped_at for o in olds)
                first_dated = min((o.notice_date for o in olds if o.notice_date), default=None)
                for n in news:
                    n.scraped_at = first_seen
                    if first_dated and n.notice_date and first_dated < n.notice_date:
                        n.notice_date = first_dated
                    new.remove(n)
                for o in olds:
                    o.is_superseded = True
                    gone.remove(o)
                    count += 1
                log.warning(
                    "%s: %s replaced by %s (%s)", state,
                    [o.notice_id for o in olds], [n.notice_id for n in news], news[0].notice_date,
                )
    if count:
        session.flush()
        assign_events(session, [state])
    return count
