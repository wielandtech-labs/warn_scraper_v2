"""The stored articles a notice page shows (read side; see run.py for the search)."""
from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import date, timedelta

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from warn_v2.db.models import Company, CompanyArticle, Notice
from warn_v2.news.relevance import mentions_place, norm, search_names, still_fits, story_key
from warn_v2.states import state_name

# A cause can come years before a notice (a merger, a new plant elsewhere), so
# there is no limit on that side. Much later news is about something else.
AFTER = timedelta(days=90)
TOP = 6  # shown first; the page keeps the rest behind a button
MOST = 200


def in_group(company_id: int):
    return or_(Company.id == company_id, Company.canonical_company_id == company_id)


def places_of(notices: Iterable[Notice]) -> set[str]:
    places = set()
    for n in notices:
        places.add(norm(state_name(n.state) or n.state))
        if n.location is not None and n.location.city:
            places.add(norm(n.location.city))
    return places - {""}


def articles_for_notice(
    session: Session, notice: Notice, *, rejected: bool = False
) -> list[CompanyArticle]:
    """The company's stories up to shortly after the notice. First the TOP ones:
    those whose headline names the notice's city or state, from the last year
    before older ones, then the closest in time. Then the rest. Both parts run
    from the newest story to the oldest.

    Hiding a story hides every copy of its headline, also ones found later:
    wire stories run on many sites.

    rejected: only the stories the vetting turned down, for an admin to check."""
    anchor = notice.notice_date or notice.effective_date
    if notice.company is None or anchor is None:
        return []
    places = places_of([notice])

    def rank(a: CompanyArticle) -> tuple:
        return (
            abs(a.published_on - anchor) > timedelta(days=365),
            not mentions_place(norm(a.title), places),
            abs((a.published_on - anchor).days),
            a.id,
        )

    root = notice.company.canonical_company_id or notice.company.id
    stories = _stories(session, root, places, anchor + AFTER, rank, rejected=rejected)
    rest = sorted(stories[TOP:], key=_by_date, reverse=True)
    return sorted(stories[:TOP], key=_by_date, reverse=True) + rest[: MOST - TOP]


def articles_for_company(
    session: Session, root: int, places: set[str], last_notice: date
) -> list[CompanyArticle]:
    """The stories that one of the company's notices can show, newest first."""
    return _stories(session, root, places, last_notice + AFTER,
                    lambda a: (-a.published_on.toordinal(), -a.id))[:MOST]


def _stories(
    session: Session, root: int, places: set[str], until: date,
    rank: Callable[[CompanyArticle], tuple], *, rejected: bool = False,
) -> list[CompanyArticle]:
    """One copy of each story that may be shown, best rank first."""
    rows = session.scalars(
        select(CompanyArticle)
        .join(Company, CompanyArticle.company_id == Company.id)
        .where(in_group(root), CompanyArticle.published_on <= until)
    )
    articles = list(rows)
    hidden = {_key(a) for a in articles if a.hidden_at is not None}
    if rejected:  # not those that another copy still shows
        hidden |= {_key(a) for a in articles if a.fits is not False}
    names = {n for name, parent in session.execute(
        select(Company.name, Company.parent_company_name).where(in_group(root))
    ) for n in search_names(name, parent)}
    picked: dict[str, CompanyArticle] = {}
    for a in sorted(articles, key=rank):
        if a.source == "news" and not still_fits(a.title, names, places):
            continue
        if (a.fits is False) != rejected:
            continue
        if _key(a) not in hidden:
            picked.setdefault(_key(a), a)
    return list(picked.values())


def _by_date(a: CompanyArticle) -> tuple[date, int]:
    return a.published_on, a.id


def _key(a: CompanyArticle) -> str:
    """What makes two rows the same story. SEC titles are ours, so two
    different filings can share one."""
    return a.url if a.source == "sec" else story_key(a.title)
