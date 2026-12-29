"""Search for news about companies with recent notices."""
from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, joinedload

from warn_v2.db.models import Company, CompanyArticle, Notice
from warn_v2.news import site
from warn_v2.news.gdelt import Article, Gdelt, Throttled
from warn_v2.news.notice import BEFORE, in_group, places_of
from warn_v2.news.relevance import (
    classify,
    norm,
    page_confirms,
    search_names,
    title_is_enough,
)
from warn_v2.news.sec import Sec, SecUnavailable
from warn_v2.news.web import Web, page_text

logger = logging.getLogger(__name__)

MAX_PAGE_CHECKS = 8  # articles opened per company to confirm a match
MAX_THROTTLED = 5  # companies in a row before the run gives up on GDELT
MAX_URL = 1024


@dataclass
class Stats:
    checked: int = 0
    throttled: int = 0
    articles: int = 0
    companies_with_news: int = 0
    failed: int = 0
    stopped_early: bool = False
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
    company: Company, website: str | None, places: set[str], start: date, end: date,
    *, web: Web, gdelt: Gdelt, sec: Sec,
) -> tuple[list[tuple[str, Article]], bool, bool]:
    """([(topic, article)], whether GDELT answered, whether SEC did)."""
    names = search_names(company.name, company.parent_company_name)
    if not names:
        return [], True, True
    found = site.find_articles(web, website, names, start, end)
    answered = sec_answered = True
    try:
        found += sec.find_filings(
            web, company.name, [company.parent_company_name, company.global_ultimate_name],
            website, start, end,
        )
    except SecUnavailable as exc:
        logger.warning("sec unavailable for company_id=%d: %s", company.id, exc)
        sec_answered = False
    try:
        news = gdelt.search(names, start, end)
    except Throttled as exc:
        logger.warning("gdelt unavailable for company_id=%d: %s", company.id, exc)
        news, answered = [], False
    opened = 0
    titles: set[str] = set()
    for article in news:
        key = norm(article.title)
        # Wire stories run on dozens of sites under one headline.
        if key in titles or classify(article.title) is None:
            continue
        if not title_is_enough(article.title, names, places):
            if opened >= MAX_PAGE_CHECKS:
                continue
            opened += 1
            page = web.get(article.url)
            if page is None or not page_confirms(page_text(page[0]), names, places):
                continue
        titles.add(key)
        found.append(article)
    return [
        (topic, a) for a in found
        if a.url.startswith(("https://", "http://")) and len(a.url) <= MAX_URL
        and (topic := a.topic or classify(a.title))
    ], answered, sec_answered


def fetch_news(
    session: Session,
    *,
    limit: int,
    since_days: int = 90,
    recheck_days: int = 14,
    company_id: int | None = None,
    dry_run: bool = False,
    web: Web | None = None,
    gdelt: Gdelt | None = None,
    sec: Sec | None = None,
    today: date | None = None,
    echo: Callable[[str], None] = logger.info,
) -> Stats:
    """Search for each due company, committing after each one."""
    web, gdelt, sec = web or Web(), gdelt or Gdelt(), sec or Sec()
    today = today or datetime.now(UTC).date()
    since = today - timedelta(days=since_days)
    stats = Stats()
    if company_id is not None:
        ids = [company_id]
    else:
        recheck_before = datetime.now(UTC) - timedelta(days=recheck_days)
        ids = pending(session, since=since, recheck_before=recheck_before, limit=limit)

    in_a_row = 0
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
        start = min(n.notice_date for n in notices if n.notice_date) - BEFORE
        session.commit()  # don't sit in a transaction while waiting on the network
        try:
            found, answered, sec_answered = find_for_company(
                company, website, places_of(notices), start, today,
                web=web, gdelt=gdelt, sec=sec,
            )
        except Exception:
            # One odd page must not cost everyone else their search, nor keep
            # this company at the head of the queue: it gets stamped below.
            logger.exception("news search failed for company_id=%d", company.id)
            stats.failed += 1
            found, answered, sec_answered = [], True, True
        for topic, a in found:
            echo(f"{company.name} | {topic} | {a.published_on} | {a.source_name} | {a.title}")
            stats.found.append((company.name, topic, a))
        stats.companies_with_news += bool(found)
        if not dry_run:
            stats.articles += _store(session, company, found)
            if answered and sec_answered:
                company.news_checked_at = datetime.now(UTC)
            session.commit()
        if answered:  # an SEC outage only means this company is searched again
            stats.checked += 1
            in_a_row = 0
        else:
            stats.throttled += 1
            in_a_row += 1
            if in_a_row >= MAX_THROTTLED:
                stats.stopped_early = True
                break
    return stats


def _store(session: Session, company: Company, found: list[tuple[str, Article]]) -> int:
    known = set(session.scalars(
        select(CompanyArticle.url).where(CompanyArticle.company_id == company.id)
    ))
    new = 0
    for topic, a in found:
        if a.url in known:
            continue
        known.add(a.url)
        session.add(CompanyArticle(
            company_id=company.id, url=a.url, title=a.title.replace("\x00", "")[:512], topic=topic,
            source=a.source, source_name=a.source_name[:256], published_on=a.published_on,
        ))
        new += 1
    return new
