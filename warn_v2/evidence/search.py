"""Find the headlines and passages that bear on a question (Postgres only).

The baseline: filter on company, date and topic, then rank with Postgres
full-text search. Any word of the question can match, because a question never
has all its words in one headline; the rank sorts out which matches are good.

Without a company filter a search reads every headline, about a second for
60,000 of them.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any

from sqlalchemy import Select, Text, cast, func, literal_column, select
from sqlalchemy.dialects.postgresql import TSQUERY
from sqlalchemy.orm import Session

from warn_v2.db.models import Company, CompanyArticle, EvidencePassage
from warn_v2.news.notice import in_group
from warn_v2.news.relevance import story_key

_ENGLISH: Any = literal_column("'english'::regconfig")
_BY_LENGTH = 1  # divide the rank by 1 + log(length)
_COPIES = 20  # rows read per result wanted: one wire story runs on many sites


@dataclass(frozen=True)
class Evidence:
    kind: str  # 'news' | 'company' | 'sec'
    article_id: int
    passage_id: int | None  # None: the text is the headline itself
    company_id: int  # of the merged group
    company: str
    title: str
    text: str
    url: str
    source_name: str
    published_on: date
    topic: str
    score: float


def search_evidence(
    session: Session,
    query: str,
    *,
    company_id: int | None = None,
    topic: str | None = None,
    after: date | None = None,
    before: date | None = None,
    limit: int = 10,
) -> list[Evidence]:
    """Best first. Stories that an admin hid or the vetting rejected never appear,
    nor do other copies of a hidden one."""
    # plainto_tsquery drops stop words and any operators in the question.
    any_word = cast(
        func.replace(cast(func.plainto_tsquery(_ENGLISH, query), Text), "&", "|"), TSQUERY
    )
    root = func.coalesce(Company.canonical_company_id, Company.id)
    if company_id is not None:
        company_id = session.scalar(select(root).where(Company.id == company_id))
        if company_id is None:
            return []

    def ranked(text: Any, *columns: Any) -> Select:
        words = func.to_tsvector(_ENGLISH, text)
        score = func.ts_rank(words, any_word, _BY_LENGTH)
        stmt = (
            select(CompanyArticle, root, score, *columns)
            .join(Company, Company.id == CompanyArticle.company_id)
            .where(
                words.op("@@")(any_word),
                CompanyArticle.hidden_at.is_(None),
                CompanyArticle.fits.is_not(False),
            )
            .order_by(score.desc(), CompanyArticle.published_on.desc(), CompanyArticle.id)
            .limit(limit * _COPIES)
        )
        if company_id is not None:
            stmt = stmt.where(in_group(company_id))
        if topic is not None:
            stmt = stmt.where(CompanyArticle.topic == topic)
        if after is not None:
            stmt = stmt.where(CompanyArticle.published_on >= after)
        if before is not None:
            stmt = stmt.where(CompanyArticle.published_on <= before)
        return stmt

    # The title of an SEC report is ours, so only its passages are searched.
    headlines = ranked(CompanyArticle.title).where(CompanyArticle.source != "sec")
    filings = ranked(
        CompanyArticle.title + " " + EvidencePassage.text,
        EvidencePassage.id, EvidencePassage.text, EvidencePassage.position,
    ).join(EvidencePassage, EvidencePassage.article_id == CompanyArticle.id)

    rows = [(a, cid, score, None, a.title, 0) for a, cid, score in session.execute(headlines)]
    rows += [tuple(row) for row in session.execute(filings)]
    rows.sort(key=lambda r: (-r[2], -r[0].published_on.toordinal(), r[0].id, r[3] or 0))

    groups = {cid for _, cid, *_ in rows}
    # The name of the group, and the stories hidden for any of its records.
    names = {cid: name for cid, name in session.execute(
        select(Company.id, Company.name).where(Company.id.in_(groups))
    )}
    hidden = {
        (cid, _story(a)) for a, cid in session.execute(
            select(CompanyArticle, root)
            .join(Company, Company.id == CompanyArticle.company_id)
            .where(CompanyArticle.hidden_at.is_not(None), root.in_(groups))
        )
    }
    seen: set[tuple[int, str, int]] = set()
    found: list[Evidence] = []
    for a, cid, score, passage_id, text, position in rows:
        key = (cid, _story(a), position)
        if key in seen or key[:2] in hidden:
            continue
        seen.add(key)
        found.append(Evidence(
            kind=a.source, article_id=a.id, passage_id=passage_id, company_id=cid,
            company=names[cid], title=a.title, text=text, url=a.url,
            source_name=a.source_name, published_on=a.published_on, topic=a.topic, score=score,
        ))
        if len(found) == limit:
            break
    return found


def _story(a: CompanyArticle) -> str:
    """The same for every copy of a story. SEC titles are ours, so different
    reports can share one."""
    return a.url if a.source == "sec" else story_key(a.title)
