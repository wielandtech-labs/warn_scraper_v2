"""Match the headline archive against companies that filed notices."""
from __future__ import annotations

import logging
import time
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from warn_v2.db.models import Company, Location, Notice
from warn_v2.news.archive import Archive, Headline, Unavailable
from warn_v2.news.article import Article
from warn_v2.news.notice import AFTER, BEFORE
from warn_v2.news.relevance import classify, is_about, mentions_place, norm, search_names, story_key
from warn_v2.news.run import store
from warn_v2.states import state_name

logger = logging.getLogger(__name__)

# Days matched again on every run: a notice filed today is explained by stories
# from before it. The margin covers notices we scrape late.
RECENT = BEFORE + timedelta(days=60)
MAX_PER_DAY = 5  # stories per company and day; a chain's bankruptcy fills hundreds
MAX_FAILED = 3  # days in a row before the run gives up on GDELT


@dataclass
class ScanStats:
    downloaded: int = 0
    failed: int = 0
    left: int = 0  # days still to download
    articles: int = 0
    companies: set[int] = field(default_factory=set)


@dataclass
class _Employer:
    id: int
    name: str
    names: list[str]
    notices: list[tuple[date, set[str]]] = field(default_factory=list)

    def places_around(self, day: date) -> set[str]:
        """Places of the notices a story from this day could be shown on."""
        return {
            p for filed, places in self.notices
            if filed - BEFORE <= day <= filed + AFTER for p in places
        }


class Matcher:
    """Every employer with a notice since `since`, by the first word of its names."""

    def __init__(self, session: Session, since: date) -> None:
        root = {
            cid: canon or cid
            for cid, canon in session.execute(select(Company.id, Company.canonical_company_id))
        }
        employers: dict[int, _Employer] = {}
        for cid, name, parent in session.execute(
            select(Company.id, Company.name, Company.parent_company_name)
        ):
            if root[cid] == cid:
                employers[cid] = _Employer(cid, name, search_names(name, parent))
        rows = session.execute(
            select(Notice.company_id, Notice.notice_date, Notice.state, Location.city)
            .outerjoin(Location, Notice.location_id == Location.id)
            .where(
                Notice.company_id.is_not(None),
                Notice.is_superseded.is_(False),
                Notice.notice_date >= since - AFTER,
            )
        )
        for company_id, filed, state, city in rows:
            employer = employers.get(root[company_id]) if company_id is not None else None
            if employer is not None and filed is not None:
                places = {norm(state_name(state) or state), norm(city or "")} - {""}
                employer.notices.append((filed, places))
        self._by_word: dict[str, list[tuple[str, _Employer]]] = defaultdict(list)
        for employer in employers.values():
            if employer.notices:
                for name in employer.names:
                    self._by_word[name.split()[0]].append((name, employer))

    def match(self, headlines: Iterable[Headline]) -> dict[int, tuple[str, list[Article]]]:
        """{company id: (company name, its stories)} for one day's headlines."""
        found: dict[int, dict[str, tuple[bool, Article]]] = defaultdict(dict)
        label: dict[int, str] = {}
        for h in headlines:
            topic = classify(h.title)
            if topic is None:  # the rules changed since the day was stored
                continue
            text = norm(h.title)
            for word in set(text.split()):
                for name, employer in self._by_word.get(word, ()):
                    if f" {name} " not in f" {text} ":
                        continue
                    places = employer.places_around(h.day)
                    if not places or not is_about(h.title, h.desc, topic, [name], places):
                        continue
                    label[employer.id] = employer.name
                    found[employer.id].setdefault(story_key(h.title), (
                        not mentions_place(text, places),
                        Article(h.url, h.title, h.domain, "news", h.day, topic),
                    ))
        return {
            cid: (label[cid], [a for _, a in sorted(
                stories.values(), key=lambda s: s[0])[:MAX_PER_DAY]])
            for cid, stories in found.items()
        }


def scan_headlines(
    session: Session,
    archive: Archive,
    *,
    since: date,
    today: date,
    max_minutes: float,
    rematch: bool = False,
    dry_run: bool = False,
    echo: Callable[[str], None] = logger.info,
) -> ScanStats:
    """Match the recent days again, then download and match days we don't have,
    newest first, until the time is up. A day is stored in the archive only
    after its stories are committed, so a killed run loses nothing."""
    stop = time.monotonic() + max_minutes * 60
    stats = ScanStats()
    matcher = Matcher(session, since)
    session.commit()  # don't sit in a transaction while downloading
    yesterday = today - timedelta(days=1)

    def save(headlines: Iterable[Headline]) -> None:
        for cid, (name, articles) in matcher.match(headlines).items():
            for a in articles:
                if dry_run:
                    echo(f"{name} | {a.topic} | {a.published_on} | {a.source_name} | {a.title}")
            new = len(articles) if dry_run else store(
                session, cid, [(a.topic or "", a) for a in articles])
            stats.articles += new
            if new:
                stats.companies.add(cid)
        session.commit()

    missing = archive.missing(since, yesterday)
    new_days = set(missing)
    first = since if rematch else max(since, yesterday - RECENT)
    for n in range((yesterday - first).days + 1):
        day = yesterday - timedelta(days=n)
        if day not in new_days:
            save(archive.read(day))

    in_a_row = 0
    for day in missing:
        if time.monotonic() > stop or in_a_row >= MAX_FAILED:
            break
        try:
            headlines = archive.download(day, today)
        except Unavailable as exc:
            logger.warning("GDELT unavailable for %s: %s", day, exc)
            stats.failed += 1
            in_a_row += 1
            continue
        in_a_row = 0
        save(headlines)
        if not dry_run:
            archive.save(day, headlines)
        stats.downloaded += 1
        echo(f"{day}: {len(headlines)} headlines, {stats.articles} stories so far")
    stats.left = len(missing) - stats.downloaded
    return stats
