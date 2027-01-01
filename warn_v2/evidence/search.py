"""Find the headlines, SEC passages and filing letters that bear on a question (Postgres only).

Filter on company, date and topic, then rank in one of two ways:

- by words, with Postgres full-text search. Any word of the question can match,
  because a question never has all its words in one headline; the rank sorts out
  which matches are good.
- by meaning, with the question's vector from ``vectors.Embedder``. Better for most
  questions, above all for why one company did something; words did better where
  a date or topic filter already narrows it down (docs/evals/evidence-search.md).

Without a company filter a search reads every headline, about half a second for
50,000 of them.
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

from sqlalchemy import Select, Text, cast, func, literal_column, select, true
from sqlalchemy.dialects.postgresql import TSQUERY
from sqlalchemy.orm import Session, aliased

from warn_v2.api.seo import site_base_url
from warn_v2.db.models import Company, CompanyArticle, EvidencePassage, EvidenceVector, Notice
from warn_v2.news.notice import in_group
from warn_v2.news.relevance import story_key
from warn_v2.states import state_name

_ENGLISH: Any = literal_column("'english'::regconfig")
_BY_LENGTH = 1  # divide the rank by 1 + log(length)
_COPIES = 20  # rows read per result wanted: one wire story runs on many sites
_ROOT = func.coalesce(Company.canonical_company_id, Company.id)


@dataclass(frozen=True)
class Evidence:
    kind: str  # 'news' | 'company' | 'sec' | 'letter'
    article_id: int | None  # None: a letter
    notice_id: str | None  # only a letter has one
    passage_id: int | None  # None: the text is the headline itself
    company_id: int | None  # of the merged group; a letter's notice may have none
    company: str
    title: str
    text: str
    url: str
    source_name: str
    published_on: date | None  # a letter's notice may have no date
    topic: str | None  # None: a letter
    score: float


def search_evidence(
    session: Session,
    query: str,
    *,
    meaning: Sequence[float] | None = None,
    company_id: int | None = None,
    topic: str | None = None,
    after: date | None = None,
    before: date | None = None,
    limit: int = 10,
) -> list[Evidence]:
    """Best first: by words, or by meaning if given the question's vector. By
    meaning there is always a result, however far off.

    Stories that an admin hid or the vetting rejected never appear, nor do other
    copies of a hidden one. Letters have no topic, so a search for one leaves
    them out."""
    # plainto_tsquery drops stop words and any operators in the question.
    any_word = cast(
        func.replace(cast(func.plainto_tsquery(_ENGLISH, query), Text), "&", "|"), TSQUERY
    )
    root = _ROOT
    if company_id is not None:
        company_id = session.scalar(select(root).where(Company.id == company_id))
        if company_id is None:
            return []

    def rank(text: Any) -> tuple[Any, Any]:
        """The score, and what has to hold for a match."""
        if meaning is not None:
            return 1 - EvidenceVector.embedding.cosine_distance(meaning), true()
        words = func.to_tsvector(_ENGLISH, text)
        return func.ts_rank(words, any_word, _BY_LENGTH), words.op("@@")(any_word)

    def ranked(text: Any, *columns: Any) -> Select:
        score, match = rank(text)
        stmt = (
            select(CompanyArticle, root, score, *columns)
            .join(Company, Company.id == CompanyArticle.company_id)
            .where(
                match,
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
    if meaning is not None:
        headlines = headlines.join(EvidenceVector, EvidenceVector.article_id == CompanyArticle.id)
        filings = filings.join(EvidenceVector, EvidenceVector.passage_id == EvidencePassage.id)

    rows = [(a, cid, score, None, a.title, 0) for a, cid, score in session.execute(headlines)]
    rows += [tuple(row) for row in session.execute(filings)]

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
    # Each with what its copies share.
    candidates: list[tuple[Evidence, tuple]] = []
    for a, cid, score, passage_id, text, position in rows:
        if (cid, _story(a)) in hidden:
            continue
        candidates.append((Evidence(
            kind=a.source, article_id=a.id, notice_id=None, passage_id=passage_id, company_id=cid,
            company=names[cid], title=a.title, text=text, url=a.url,
            source_name=a.source_name, published_on=a.published_on, topic=a.topic, score=score,
        ), (cid, _story(a), position)))
    if topic is None:
        candidates += _letters(session, rank, company_id, after, before, limit, meaning is not None)
    candidates.sort(key=lambda c: (
        -c[0].score, -(c[0].published_on or date.min).toordinal(),
        c[0].article_id or 0, c[0].notice_id or "", c[0].passage_id or 0))

    seen: set[tuple] = set()
    found: list[Evidence] = []
    for evidence, key in candidates:
        if key in seen:
            continue
        seen.add(key)
        found.append(evidence)
        if len(found) == limit:
            break
    return found


def _letters(
    session: Session, rank: Callable[[Any], tuple[Any, Any]], company_id: int | None,
    after: date | None, before: date | None, limit: int, by_meaning: bool,
) -> list[tuple[Evidence, tuple]]:
    """Passages of the letters behind the notices on the site. One letter is often
    filed for several sites, so copies share the company and the text."""
    day = func.coalesce(Notice.notice_date, Notice.effective_date)
    score, match = rank(Notice.employer + " " + EvidencePassage.text)
    group = aliased(Company)  # the company that the notice's own was merged into
    stmt = (
        select(EvidencePassage, Notice, day, score, _ROOT, func.coalesce(group.name, Company.name))
        .join(Notice, Notice.notice_id == EvidencePassage.notice_id)
        .outerjoin(Company, Company.id == Notice.company_id)
        .outerjoin(group, group.id == Company.canonical_company_id)
        .where(
            match,
            EvidencePassage.text != "",
            Notice.is_superseded.is_(False),
            Notice.pdf_path.is_not(None),
        )
        .order_by(score.desc(), day.desc().nulls_last(), EvidencePassage.id)
        .limit(limit * _COPIES)
    )
    if by_meaning:
        stmt = stmt.join(EvidenceVector, EvidenceVector.passage_id == EvidencePassage.id)
    if company_id is not None:
        stmt = stmt.where(in_group(company_id))
    if after is not None:
        stmt = stmt.where(day >= after)
    if before is not None:
        stmt = stmt.where(day <= before)
    return [
        (Evidence(
            kind="letter", article_id=None, notice_id=n.notice_id, passage_id=p.id,
            company_id=cid, company=name or n.employer, title=f"{n.employer}: WARN letter",
            text=p.text, url=f"{site_base_url()}/notices/{n.notice_id}",
            source_name=f"WARN letter to {state_name(n.state) or n.state}",
            published_on=published, topic=None, score=value,
        ), (cid or n.employer, p.text))
        for p, n, published, value, cid, name in session.execute(stmt)
    ]


def _story(a: CompanyArticle) -> str:
    """The same for every copy of a story. SEC titles are ours, so different
    reports can share one."""
    return a.url if a.source == "sec" else story_key(a.title)
