"""Read the newsrooms and SEC filings of companies with recent notices.

Headlines from the wider press come from scan.py."""
from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, joinedload

from warn_v2.db.models import Company, CompanyArticle, Notice
from warn_v2.news import site
from warn_v2.news.article import Article
from warn_v2.news.notice import in_group
from warn_v2.news.relevance import classify, search_names, story_key
from warn_v2.news.sec import Sec, SecUnavailable
from warn_v2.news.web import Web

logger = logging.getLogger(__name__)

MAX_URL = 1024
EARLIEST = date(2000, 1, 1)  # a cause can come years before the notice
# The same headline this close together is one story on two sites.
SAME_STORY = timedelta(days=30)


@dataclass
class Stats:
    checked: int = 0
    articles: int = 0
    companies_with_news: int = 0
    failed: int = 0
    found: list[tuple[str, str, Article]] = field(default_factory=list)


def _group_key():
    return func.coalesce(Company.canonical_company_id, Company.id)


def pending(
    session: Session, *, since: date, recheck_before: datetime, limit: int
) -> list[int]:
    """Canonical company ids with a notice since `since` that are due a search:
    never-searched first, then the most recent notice first."""
    latest = (
        select(_group_key().label("cid"), func.max(Notice.notice_date).label("latest"))
        .join(Company, Notice.company_id == Company.id)
        .where(Notice.is_superseded.is_(False), Notice.notice_date >= since)
        .group_by(_group_key())
        .subquery()
    )
    return list(session.scalars(
        select(Company.id)
        .join(latest, latest.c.cid == Company.id)
        .where(or_(Company.news_checked_at.is_(None), Company.news_checked_at < recheck_before))
        .order_by(Company.news_checked_at.is_not(None), latest.c.latest.desc(), Company.id)
        .limit(limit)
    ))


def find_for_company(
    company: Company, website: str | None, start: date, end: date, *, web: Web, sec: Sec,
) -> tuple[list[tuple[str, Article]], bool]:
    """([(topic, article)], whether SEC answered)."""
    names = search_names(company.name, company.parent_company_name)
    if not names:
        return [], True
    found = site.find_articles(web, website, names, start, end)
    sec_answered = True
    try:
        found += sec.find_filings(
            web, company.name, [company.parent_company_name, company.global_ultimate_name],
            website, start, end,
        )
    except SecUnavailable as exc:
        logger.warning("sec unavailable for company_id=%d: %s", company.id, exc)
        sec_answered = False
    return [
        (topic, a) for a in found
        if (topic := a.topic or classify(a.title))
    ], sec_answered


def fetch_news(
    session: Session,
    *,
    limit: int,
    since_days: int = 90,
    recheck_days: int = 14,
    company_id: int | None = None,
    dry_run: bool = False,
    web: Web | None = None,
    sec: Sec | None = None,
    today: date | None = None,
    echo: Callable[[str], None] = logger.info,
) -> Stats:
    """Search for each due company, committing after each one."""
    web, sec = web or Web(), sec or Sec()
    today = today or datetime.now(UTC).date()
    since = today - timedelta(days=since_days)
    stats = Stats()
    if company_id is not None:
        ids = [company_id]
    else:
        recheck_before = datetime.now(UTC) - timedelta(days=recheck_days)
        ids = pending(session, since=since, recheck_before=recheck_before, limit=limit)

    for cid in ids:
        company = session.get(Company, cid)
        if company is None:
            continue
        if company.canonical_company_id is not None:
            company = session.get(Company, company.canonical_company_id) or company
        group = list(session.scalars(
            select(Company).where(in_group(company.id)).order_by(Company.id)
        ))
        notices = list(session.scalars(
            select(Notice)
            .options(joinedload(Notice.location))
            .where(
                Notice.company_id.in_([c.id for c in group]),
                Notice.is_superseded.is_(False),
                Notice.notice_date >= since,
            )
        ))
        if not notices:
            continue
        website = company.website or next((c.website for c in group if c.website), None)
        session.commit()  # don't sit in a transaction while waiting on the network
        try:
            found, sec_answered = find_for_company(
                company, website, EARLIEST, today, web=web, sec=sec,
            )
        except Exception:
            # One odd page must not cost everyone else their search, nor keep
            # this company at the head of the queue: it gets stamped below.
            logger.exception("news search failed for company_id=%d", company.id)
            stats.failed += 1
            found, sec_answered = [], True
        for topic, a in found:
            echo(f"{company.name} | {topic} | {a.published_on} | {a.source_name} | {a.title}")
            stats.found.append((company.name, topic, a))
        stats.companies_with_news += bool(found)
        if not dry_run:
            stats.articles += store(session, company.id, found)
            if sec_answered:  # else it is due again tomorrow
                company.news_checked_at = datetime.now(UTC)
            session.commit()
        stats.checked += 1
    return stats


# The urls a company has, and its headlines with their dates.
Known = tuple[set[str], dict[str, list[date]]]


def known_stories(session: Session, company_id: int) -> Known:
    urls: set[str] = set()
    seen: dict[str, list[date]] = {}
    for url, title, day in session.execute(
        select(CompanyArticle.url, CompanyArticle.title, CompanyArticle.published_on)
        .where(CompanyArticle.company_id == company_id)
    ):
        urls.add(url)
        seen.setdefault(story_key(title), []).append(day)
    return urls, seen


def store(
    session: Session, company_id: int, found: list[tuple[str, Article]],
    known: Known | None = None,
) -> int:
    """Add the stories the company doesn't have yet, also to `known`; returns
    how many."""
    urls, seen = known or known_stories(session, company_id)
    new = 0
    for topic, a in found:
        if not a.url.startswith(("https://", "http://")) or len(a.url) > MAX_URL or a.url in urls:
            continue
        days = seen.setdefault(story_key(a.title), [])
        # SEC titles are ours, so different filings can share one.
        if a.source != "sec" and any(abs(a.published_on - d) <= SAME_STORY for d in days):
            continue
        urls.add(a.url)
        days.append(a.published_on)
        session.add(CompanyArticle(
            company_id=company_id, url=a.url, title=a.title.replace("\x00", "")[:512], topic=topic,
            source=a.source, source_name=a.source_name[:256], published_on=a.published_on,
        ))
        new += 1
    return new
