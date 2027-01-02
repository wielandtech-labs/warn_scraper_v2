"""Ask a language model whether each press story really is about the employer.

The matching rules only compare words. They take "Stay At Home order" for the
store At Home, and a bank's forecast for news about the bank. On 331 headlines
of all topics, judged by hand and not used to write the question, qwen3:14b kept
249 of 253 good stories and rejected 59 of 78 wrong ones. Test a new wording on
every topic: one that was fine on closures and layoffs threw out all expansions.

The model gets the brand and the states, not the filed name ("Wells Fargo and Co.
- San Antonio") and the notices: with those it rejected news about other sites.

A story shows until it is rejected, so an Ollama that is off (the GPU is also
used for games) only delays the check. Rejected stories stay in the table; an
admin can bring one back.
"""
from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from warn_v2.companies.normalize import search_name
from warn_v2.db.models import Company, CompanyArticle, Notice
from warn_v2.news.notice import AFTER, in_group
from warn_v2.news.relevance import search_names
from warn_v2.observability import tracing

BATCH = 25  # stories per commit
MAX_NOTICES = 4  # whose states the model is told

QUESTION = """\
You check news headlines matched to employers that filed layoff or closure notices (WARN \
notices) in the US. The matching was automatic, by name, so some headlines are about something \
else.

Keep a headline when this employer (or its parent, or one of its sites, units or brands) is the \
one doing or suffering what the headline reports, and it is business news of one of these kinds:
- layoffs, furloughs, cost cuts, restructuring, bankruptcy, money trouble, losing a contract
- closing any site, store, branch or restaurant for good, anywhere, even a single one; closing \
all sites in the 2020 pandemic
- a merger or acquisition, finished, planned or rumoured: the employer buys another company, is \
bought, or sells a part of itself or its buildings
- expanding, building, opening or planning a factory, headquarters, campus, warehouse or other \
site
- moving its headquarters or a site
- a strike or labor dispute of its workers, tariffs affecting its business, a fire

You do not have to see how it led to job cuts: growth and purchases count too, because they \
often come before cuts. It may be years before the notice, and about another site than the \
notice. When it is about this employer and you are not sure, keep it.

Reject it when:
- it is about another company, place or person that shares words with the name ("Stay At Home \
order" is not the store At Home; "AT&T Stadium" is a venue; "Seton Hospital in Ohio" is not a \
Seton Hospital in Texas)
- the employer only comments, predicts, lends, advises, is the newspaper that printed the story, \
or is listed among others
- it is about people trading the employer's shares, a price of the shares, the stock market, a \
product, an appointment, sports, an event, opening hours, or a reopening
- a place closes only for some days or weeks, such as for weather, repairs or remodeling

Judge only by the headline and the notices given."""
# Naming the subject first makes the model look at who the headline is about.
ANSWER = {
    "type": "object",
    "properties": {"about": {"type": "string"}, "keep": {"type": "boolean"}},
    "required": ["about", "keep"],
}


@dataclass
class VetStats:
    kept: int = 0
    rejected: int = 0
    unclear: int = 0  # no usable answer; asked again on the next run
    left: int = 0
    stopped: str = ""  # why Ollama could not be used


class Ollama:
    def __init__(self, url: str, model: str, client: httpx.Client | None = None) -> None:
        self._url = url.rstrip("/") + "/api/chat"
        self._model = model
        self._client = client or httpx.Client(timeout=120)  # the first call loads the model

    def fits(self, employer: str, states: list[str], title: str, day: date) -> bool | None:
        """None when the model gives no usable answer; httpx.HTTPError when it is
        not available."""
        sites = (f"It is a US employer with sites in {', '.join(states)} and maybe elsewhere."
                 if states else "It is a US employer, maybe with sites in many places.")
        with tracing.model_call("ollama", self._model) as span:
            resp = self._client.post(self._url, json={
                "model": self._model,
                "stream": False,
                "think": False,
                "format": ANSWER,
                "options": {"temperature": 0, "num_ctx": 2048, "num_predict": 400},
                "messages": [
                    {"role": "system", "content": QUESTION},
                    {"role": "user", "content": (
                        f"Employer: {employer}\n{sites}\nHeadline ({day}): {title}\n\n"
                        'In "about", say in at most 12 words who and what the headline is about. '
                        'Then decide "keep".')},
                ],
            })
            resp.raise_for_status()
            body = resp.json()
            tracing.model_result(
                span, usd=0, outcome=str(body.get("done_reason")),  # our own GPU
                input_tokens=body.get("prompt_eval_count", 0),
                output_tokens=body.get("eval_count", 0))
        try:
            keep = json.loads(body["message"]["content"])["keep"]
        except (ValueError, KeyError, TypeError):
            return None
        return keep if isinstance(keep, bool) else None


def vet_news(
    session: Session,
    model: Ollama,
    *,
    max_minutes: float,
    dry_run: bool = False,
    echo: Callable[[str], None] = lambda _: None,
) -> VetStats:
    """Check every press story not checked yet, newest find first, until the time
    is up. Committed in batches, so a killed run loses little."""
    stop = time.monotonic() + max_minutes * 60
    stats = VetStats()
    unchecked = (CompanyArticle.source == "news", CompanyArticle.fits.is_(None),
                 CompanyArticle.hidden_at.is_(None))
    last: int | None = None
    while not stats.stopped and time.monotonic() < stop:
        query = select(CompanyArticle).where(*unchecked)
        if last is not None:
            query = query.where(CompanyArticle.id < last)
        batch = list(session.scalars(query.order_by(CompanyArticle.id.desc()).limit(BATCH)))
        if not batch:
            break
        last = batch[-1].id
        for article in batch:
            company = session.get_one(Company, article.company_id)
            try:
                fits = model.fits(_employer(company),
                                  _states(session, company, article.published_on),
                                  article.title, article.published_on)
            except httpx.HTTPError as exc:
                stats.stopped = type(exc).__name__
                break
            if fits is None:
                stats.unclear += 1
                continue
            if fits:
                stats.kept += 1
            else:
                stats.rejected += 1
                echo(f"rejected: {company.name} | {article.title}")
            if not dry_run:
                article.fits = fits
        session.commit()
    stats.left = session.scalar(
        select(func.count()).select_from(CompanyArticle).where(*unchecked)) or 0
    return stats


def _employer(company: Company) -> str:
    """The brand, without the site or store number that states add to it."""
    name, parent = search_name(company.name), company.parent_company_name
    same_brand = len(search_names(company.name, parent)) > 1
    return f"{name} (part of {parent})" if same_brand else name


def _states(session: Session, company: Company, day: date) -> list[str]:
    """Where the first notices were filed that a story from this day could be
    shown on."""
    return sorted(set(session.scalars(
        select(Notice.state)
        .join(Company, Notice.company_id == Company.id)
        .where(
            in_group(company.canonical_company_id or company.id),
            Notice.is_superseded.is_(False),
            Notice.notice_date >= day - AFTER,
        )
        .order_by(Notice.notice_date, Notice.notice_id)
        .limit(MAX_NOTICES)
    )))
