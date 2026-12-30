"""Routes: /admin/articles: correct which stories a company's notices show (admin only)."""
from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from warn_v2.api.deps import get_db, require_admin
from warn_v2.api.schemas import ArticleOut
from warn_v2.db.models import CompanyArticle, Notice, User
from warn_v2.news.notice import articles_for_notice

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
