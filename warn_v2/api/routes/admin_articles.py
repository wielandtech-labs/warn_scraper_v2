"""Routes: /admin/articles: correct which stories a company's notices show (admin only)."""
from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from itertools import islice

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session, selectinload

from warn_v2.api.deps import get_db, require_admin
from warn_v2.api.schemas import ArticleOut
from warn_v2.db.models import Company, CompanyArticle, Notice, User
from warn_v2.news.notice import AFTER, articles_for_notice, in_group, places_of
from warn_v2.news.relevance import search_names, still_fits

router = APIRouter(prefix="/admin/articles", tags=["admin"])


class HiddenBody(BaseModel):
    hidden: bool


@router.get("/rejected", response_model=list[ArticleOut])
def rejected_articles(
    notice_id: str,
    _: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> list[CompanyArticle]:
    """The stories the vetting kept off this notice."""
    notice = db.get(Notice, notice_id)
    if notice is None:
        raise HTTPException(status_code=404, detail="Notice not found")
    return articles_for_notice(db, notice, rejected=True)


@router.put("/{article_id}/keep", response_model=ArticleOut)
def keep_article(
    article_id: int,
    _: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> CompanyArticle:
    """Show a story the vetting rejected."""
    article = db.get(CompanyArticle, article_id)
    if article is None:
        raise HTTPException(status_code=404, detail="Article not found")
    article.fits = True
    article.audited_at = datetime.now(UTC)
    db.commit()
    return article


@router.put("/{article_id}/hidden", response_model=HiddenBody)
def set_hidden(
    article_id: int,
    body: HiddenBody,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> HiddenBody:
    """Hide a story from every notice of the company, or show it again."""
    article = db.get(CompanyArticle, article_id)
    if article is None:
        raise HTTPException(status_code=404, detail="Article not found")
    article.hidden_at = datetime.now(UTC) if body.hidden else None
    article.hidden_by = admin.id if body.hidden else None
    db.commit()
    return body


# --- nightly audit (driven by the news-audit skill; see .claude/skills/news-audit) ---

# The auditor reads headlines written by strangers. A day that rejects more than
# this, and more than this share of what it read, went wrong or needs a person.
MAX_AUDIT_REJECTS = 40
MAX_AUDIT_REJECT_SHARE = 0.1


class AuditItem(BaseModel):
    id: int
    employer: str
    parent: str | None
    places: list[str]  # of the notices that can show the story
    topic: str
    published_on: date
    source_name: str
    title: str


class AuditVerdicts(BaseModel):
    checked: list[int] = Field(min_length=1, max_length=500)
    wrong: list[int] = Field(max_length=500)  # those of `checked` to take off the notices


class AuditResult(BaseModel):
    checked: int
    rejected: int


@router.get("/unaudited", response_model=list[AuditItem])
def unaudited_articles(
    limit: int = Query(200, ge=1, le=500),
    _: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> list[AuditItem]:
    """Press stories the vetting kept and nobody has confirmed, newest find first."""
    return list(islice(_unaudited(db), limit))


def _unaudited(db: Session) -> Iterator[AuditItem]:
    groups: dict[int, tuple[Company, list[str], list[Notice]]] = {}
    rows = db.execute(
        select(CompanyArticle, Company)
        .join(Company, CompanyArticle.company_id == Company.id)
        .where(
            CompanyArticle.source == "news",
            CompanyArticle.fits.is_(True),
            CompanyArticle.audited_at.is_(None),
            CompanyArticle.hidden_at.is_(None),
        )
        .order_by(CompanyArticle.id.desc())
        .execution_options(yield_per=500)
    )
    for article, company in rows:
        root = company.canonical_company_id or company.id
        if root not in groups:
            members = list(db.scalars(select(Company).where(in_group(root))))
            groups[root] = (
                next((c for c in members if c.id == root), company),
                [n for c in members for n in search_names(c.name, c.parent_company_name)],
                list(db.scalars(select(Notice).join(Company, Notice.company_id == Company.id)
                                .where(in_group(root), Notice.is_superseded.is_(False))
                                .options(selectinload(Notice.location)))),
            )
        employer, names, notices = groups[root]
        first = article.published_on - AFTER
        places = places_of(
            n for n in notices if (n.notice_date or n.effective_date or date.min) >= first)
        if still_fits(article.title, names, places):  # else no notice shows it
            yield AuditItem(
                id=article.id, employer=employer.name, parent=employer.parent_company_name,
                places=sorted(places), topic=article.topic, published_on=article.published_on,
                source_name=article.source_name, title=article.title,
            )


@router.post("/audit", response_model=AuditResult)
def audit_articles(
    body: AuditVerdicts,
    _: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> AuditResult:
    """Record an audit: the wrong stories leave the notices, and an admin can
    bring one back with /keep. Nothing is recorded above the daily limit."""
    wrong = set(body.wrong)
    if not wrong <= set(body.checked):
        raise HTTPException(status_code=422, detail="wrong must be part of checked")
    now = datetime.now(UTC)

    def record(ids: set[int], fits: bool) -> int:
        return len(db.scalars(
            update(CompanyArticle)
            .where(
                CompanyArticle.id.in_(ids),
                CompanyArticle.source == "news",
                CompanyArticle.fits.is_(True),
                CompanyArticle.audited_at.is_(None),
            )
            .values(fits=fits, audited_at=now)
            .returning(CompanyArticle.id)
            .execution_options(synchronize_session=False)
        ).all())

    rejected = record(wrong, False)
    kept = record(set(body.checked) - wrong, True)
    # Counted after recording: ids that were no open story must not raise the limit.
    read, rejected_today = db.execute(
        select(func.count(), func.count().filter(CompanyArticle.fits.is_(False)))
        .where(CompanyArticle.audited_at > now - timedelta(hours=20))
    ).one()
    most = max(MAX_AUDIT_REJECTS, int(MAX_AUDIT_REJECT_SHARE * read))
    if rejected and rejected_today > most:
        db.rollback()
        raise HTTPException(
            status_code=409, detail=f"{rejected_today} rejections in a day: over {most}")
    db.commit()
    return AuditResult(checked=rejected + kept, rejected=rejected)
