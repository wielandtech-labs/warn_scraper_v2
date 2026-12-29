"""The stored articles a notice page shows (read side; see run.py for the search)."""
from __future__ import annotations

from collections.abc import Iterable
from datetime import timedelta

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from warn_v2.db.models import Company, CompanyArticle, Notice
from warn_v2.news.relevance import mentions_place, norm, story_key
from warn_v2.states import state_name

# How far from the notice a story may be and still help explain it. Longer
# before than after: causes (a lost contract, a new plant elsewhere) come first.
BEFORE = timedelta(days=180)
AFTER = timedelta(days=90)


def in_group(company_id: int):
    return or_(Company.id == company_id, Company.canonical_company_id == company_id)


def places_of(notices: Iterable[Notice]) -> set[str]:
    places = set()
    for n in notices:
        places.add(norm(state_name(n.state) or n.state))
        if n.location is not None and n.location.city:
            places.add(norm(n.location.city))
    return places - {""}


def articles_for_notice(session: Session, notice: Notice, limit: int = 6) -> list[CompanyArticle]:
    """Stored articles dated near the notice: those whose headline names its
    city or state first, then the closest in time.

    Hiding a story hides every copy of its headline, also ones found later:
    wire stories run on many sites."""
    anchor = notice.notice_date or notice.effective_date
    if notice.company is None or anchor is None:
        return []
    root = notice.company.canonical_company_id or notice.company.id
    rows = session.scalars(
        select(CompanyArticle)
        .join(Company, CompanyArticle.company_id == Company.id)
        .where(
            in_group(root),
            CompanyArticle.published_on.between(anchor - BEFORE, anchor + AFTER),
        )
    )
    articles = list(rows)
    hidden = {_key(a) for a in articles if a.hidden_at is not None}
    places = places_of([notice])
    ranked = sorted(articles, key=lambda a: (
        not mentions_place(norm(a.title), places),
        abs((a.published_on - anchor).days),
        a.id,
    ))
    picked: dict[str, CompanyArticle] = {}
    for a in ranked:
        if _key(a) not in hidden:
            picked.setdefault(_key(a), a)
    return list(picked.values())[:limit]


def _key(a: CompanyArticle) -> str:
    """What makes two rows the same story. SEC titles are ours, so two
    different filings can share one."""
    return a.url if a.source == "sec" else story_key(a.title)
