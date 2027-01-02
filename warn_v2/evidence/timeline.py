"""What was reported and filed about an employer, in date order.

For the notice page's "What led to this?" and the company page. It says what was
reported and when, never that one thing caused another.

Stories belong to a company, not to one of its sites, so a headline that names
another place than the notice's is marked with that place.
"""
from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import date

from sqlalchemy import or_, select
from sqlalchemy.orm import Session, joinedload

from warn_v2.db.models import Company, CompanyArticle, EvidencePassage, Notice
from warn_v2.news.notice import (
    TOP,
    articles_for_company,
    articles_for_notice,
    in_group,
    places_of,
)
from warn_v2.news.relevance import capitalized, contains, norm, story_key
from warn_v2.states import STATE_NAMES, state_name

TOP_FILINGS = 3  # days with earlier filings shown first
MOST_FILINGS = 100
TOP_COMPANY = 6  # steps of any kind shown first on a company's page

# A state's name in them is not the place.
_NOT_A_STATE = re.compile(
    r"\b(?:kansas city|washington (?:post|times|dc|d c)|new york times|wall street journal)\b")


@dataclass(frozen=True)
class Step:
    kind: str  # 'news' | 'company' | 'sec' | 'letter' | 'notice'
    date: date
    title: str
    url: str
    text: str | None = None
    source_name: str | None = None
    topic: str | None = None
    article_id: int | None = None
    workers: int | None = None
    elsewhere: str | None = None
    top: bool = False
    current: bool = False


def notice_timeline(session: Session, notice: Notice) -> list[Step]:
    """Oldest first, with the notice itself and what came shortly after it.
    Empty when the notice has no date."""
    day = notice.notice_date or notice.effective_date
    if day is None:
        return []
    steps = [
        *_letters(session, notice, day),
        Step(kind="notice", date=day, title=_filed([notice]),
             url=f"/notices/{notice.notice_id}", workers=notice.layoff_count,
             top=True, current=True),
    ]
    if notice.company is not None:
        root = notice.company.canonical_company_id or notice.company.id
        filings = _filings(session, root)
        own_event = notice.event_id or notice.notice_id
        days = _by_day((n for n in filings
                        if n.notice_id not in (own_event, notice.notice_id)
                        and n.notice_date and n.notice_date < day), root)
        steps += [_as_top(s, i < TOP_FILINGS) for i, s in enumerate(days[:MOST_FILINGS])]
        cities = _cities(filings)
        stories = articles_for_notice(session, notice)
        texts = _sec_texts(session, stories)
        steps += [_story(a, texts, top=i < TOP, elsewhere=other_place(a.title, notice, cities))
                  for i, a in enumerate(stories)]
    return sorted(steps, key=_order)


def company_timeline(session: Session, company: Company) -> list[Step]:
    """The filings and stories of the whole merged group, oldest first."""
    root = company.canonical_company_id or company.id
    filings = [n for n in _filings(session, root) if n.notice_date]
    if not filings:
        return []
    last = max(n.notice_date for n in filings if n.notice_date)
    stories = articles_for_company(session, root, places_of(filings), last)
    texts = _sec_texts(session, stories)
    steps = [*_by_day(filings, root)[:MOST_FILINGS], *(_story(a, texts) for a in stories)]
    steps.sort(key=_order)
    first = len(steps) - TOP_COMPANY
    return [_as_top(s, i >= first) for i, s in enumerate(steps)]


def other_place(title: str, notice: Notice, cities: Iterable[str]) -> str | None:
    """The place that a headline names when it is not the notice's: a city that the
    company filed for (``cities``), or a state."""
    text = story_key(title)  # without "- Virginia Business", the paper
    own = _cities([notice])
    if any(contains(text, norm(c)) for c in own):
        return None
    # "Alaska Air Group" names no place.
    name = norm(f"{notice.company.name if notice.company else ''} {notice.employer}")
    for city in sorted(cities, key=lambda c: (-len(c), c)):
        # Capitalized, because "mobile" and "industry" are also cities.
        if (contains(text, norm(city)) and capitalized(title, norm(city))
                and not contains(name, norm(city))):
            return city
    text = _NOT_A_STATE.sub("|", text)
    named = []
    # The longest first: West Virginia is not Virginia.
    for state in sorted(STATE_NAMES.values(), key=len, reverse=True):
        if contains(text, norm(state)):
            named.append(state)
            text = f" {text} ".replace(f" {norm(state)} ", " | ")
    if state_name(notice.state) in named:
        return None
    return next((s for s in named if not contains(name, norm(s))), None)


def _cities(notices: Iterable[Notice]) -> set[str]:
    """A notice can be for several: "Seattle, Spokane, Renton"."""
    return {c.strip() for n in notices if n.location is not None and n.location.city
            for c in re.split(r"[,/;&]", n.location.city) if c.strip()}


def _filings(session: Session, root: int) -> list[Notice]:
    """The group's notices without those that restate an earlier one."""
    return list(session.scalars(
        select(Notice)
        .join(Company, Company.id == Notice.company_id)
        .options(joinedload(Notice.location))
        .where(
            in_group(root),
            Notice.is_superseded.is_(False),
            or_(Notice.event_id.is_(None), Notice.event_id == Notice.notice_id),
        )
    ))


def _by_day(filings: Iterable[Notice], root: int) -> list[Step]:
    """One step for each day with filings, newest first: a chain that closes
    files dozens at once."""
    days: dict[date, list[Notice]] = defaultdict(list)
    for n in filings:
        if n.notice_date is not None:
            days[n.notice_date].append(n)
    steps = []
    for day, notices in sorted(days.items(), reverse=True):
        counts = [n.layoff_count for n in notices if n.layoff_count is not None]
        steps.append(Step(
            kind="notice", date=day, title=_filed(notices),
            url=(f"/notices/{notices[0].notice_id}" if len(notices) == 1
                 else f"/companies/{root}"),
            workers=sum(counts) if counts else None))
    return steps


def _filed(notices: list[Notice]) -> str:
    if len(notices) == 1:
        n = notices[0]
        city = n.location.city if n.location is not None else None
        place = ", ".join(p for p in (city, state_name(n.state) or n.state) if p)
        return f"WARN notice for {place}"
    states = sorted({state_name(n.state) or n.state for n in notices})
    where = ", ".join(states) if len(states) <= 3 else f"{len(states)} states"
    return f"{len(notices)} WARN notices in {where}"


def _letters(session: Session, notice: Notice, day: date) -> list[Step]:
    """What the letters of this notice's event say about the reason."""
    rows = session.execute(
        select(Notice, EvidencePassage.text)
        .join(EvidencePassage, EvidencePassage.notice_id == Notice.notice_id)
        .where(
            or_(Notice.notice_id == notice.notice_id,
                Notice.event_id == (notice.event_id or notice.notice_id)),
            Notice.is_superseded.is_(False),
            Notice.pdf_path.is_not(None),
            EvidencePassage.text != "",
        )
        .order_by(Notice.notice_date, Notice.notice_id, EvidencePassage.position)
    ).all()
    said: dict[str, list[str]] = defaultdict(list)
    filed: dict[str, Notice] = {}
    for n, text in rows:
        filed[n.notice_id] = n
        said[n.notice_id].append(text)
    steps: dict[str, Step] = {}  # one letter is often filed again
    for notice_id, texts in said.items():
        n, text = filed[notice_id], " ".join(texts)
        steps.setdefault(text, Step(
            kind="letter", date=n.notice_date or day, title="The employer's letter",
            url=f"/api/notices/{notice_id}/pdf", text=text,
            source_name=f"WARN letter to {state_name(n.state) or n.state}", top=True))
    return list(steps.values())


def _sec_texts(session: Session, stories: list[CompanyArticle]) -> dict[int, str]:
    """How the linked section of each SEC report starts."""
    ids = [a.id for a in stories if a.source == "sec"]
    if not ids:
        return {}
    return {article_id: text for article_id, text in session.execute(
        select(EvidencePassage.article_id, EvidencePassage.text)
        .where(EvidencePassage.article_id.in_(ids), EvidencePassage.position == 0)
    ) if article_id is not None}


def _story(
    a: CompanyArticle, texts: dict[int, str], *, top: bool = False, elsewhere: str | None = None
) -> Step:
    return Step(
        kind=a.source, date=a.published_on, title=a.title, url=a.url, text=texts.get(a.id),
        source_name=a.source_name, topic=a.topic, article_id=a.id, elsewhere=elsewhere, top=top)


def _as_top(step: Step, top: bool) -> Step:
    return replace(step, top=top)


def _order(s: Step) -> tuple:
    """A letter before the notice it came with, and both after the day's news."""
    return s.date, s.current, s.kind == "letter", s.article_id or 0, s.title
