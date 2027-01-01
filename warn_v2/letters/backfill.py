"""Read the stored letters, then fill what the state did not publish.

Two steps, because reading takes hours of GPU time: ``read_letters`` only adds
to notice_letter_facts, and ``apply_facts`` can be previewed and repeated.
"""
from __future__ import annotations

import json
import logging
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, selectinload

from warn_v2.db.models import Notice, NoticeLetterFacts, NoticeOccupation
from warn_v2.letters.facts import VERSION, Facts, check, letter_lookup
from warn_v2.letters.models import Model
from warn_v2.pdf_extract import _extract_text
from warn_v2.pipeline.events import assign_events

log = logging.getLogger(__name__)

OCR_PAGES = 8  # job title lists come after the letter
# A separation this far from the notice is a misread year, or about another event.
_BEFORE, _AFTER = timedelta(days=365), timedelta(days=3 * 365)


def read_letters(
    session: Session,
    model: Model,
    *,
    pdf_dir: Path = Path("/var/pdfs"),
    state: str | None = None,
    limit: int | None = None,
    max_minutes: float = 120,
) -> dict[str, int | str]:
    """Read every stored letter without facts of this version, newest first.

    Commits after each letter. Stops when the time is up or the model is gone
    (the GPU is also used for games); the next run continues.
    """
    stop = time.monotonic() + max_minutes * 60
    stats: Counter[str] = Counter(read=0, no_answer=0, no_text=0, missing=0)
    stopped = ""
    todo = (
        select(Notice.notice_id, Notice.state, Notice.pdf_path)
        .outerjoin(NoticeLetterFacts, NoticeLetterFacts.notice_id == Notice.notice_id)
        .where(
            Notice.pdf_path.is_not(None),
            Notice.is_superseded.is_(False),
            or_(NoticeLetterFacts.notice_id.is_(None), NoticeLetterFacts.version != VERSION),
        )
        .order_by(Notice.notice_date.desc().nulls_last(), Notice.notice_id)
        .limit(limit)
    )
    if state is not None:
        todo = todo.where(Notice.state == state.upper())
    for notice_id, notice_state, pdf_path in session.execute(todo).tuples().all():
        if time.monotonic() > stop:
            stopped = "time"
            break
        try:
            text = _extract_text((pdf_dir / str(pdf_path)).read_bytes(), ocr_pages=OCR_PAGES)
        except OSError:
            stats["missing"] += 1
            continue
        except Exception as exc:  # a broken PDF must not end the run
            log.warning("%s %s: no text: %s", notice_state, notice_id[:8], exc)
            text = ""
        if not text.strip():
            stats["no_text"] += 1
            continue
        try:
            reading = model.read(text, notice_state)
        except httpx.HTTPError as exc:
            stopped = type(exc).__name__
            break
        if reading.answer is None:
            log.warning("%s %s: %s", notice_state, notice_id[:8], reading.problem)
            stats["no_answer"] += 1
            facts = Facts()
        else:
            facts = check(reading.answer, letter_lookup(text))
        row = session.get(NoticeLetterFacts, notice_id) or NoticeLetterFacts(notice_id=notice_id)
        # `applied` stays: the notice still holds what the earlier reading filled.
        row.model, row.version = model.name, VERSION
        row.read_at = datetime.now(UTC)
        row.facts = json.dumps(asdict(facts), default=str, ensure_ascii=False)
        session.add(row)
        session.commit()
        stats["read"] += 1
    return {**stats, "stopped": stopped or "no"}


def fillable(notice: Notice, facts: dict[str, Any]) -> dict[str, Any]:
    """The notice fields the letter can fill: only empty ones, or our own estimate."""
    fill: dict[str, Any] = {}
    count = facts["worker_count"]
    if notice.layoff_count is None and count is not None:
        fill["layoff_count"] = count
    if facts["first_separation"] and (
            notice.effective_date is None or notice.effective_date_estimated):
        day = date.fromisoformat(facts["first_separation"])
        filed = notice.notice_date
        if filed is None or filed - _BEFORE <= day <= filed + _AFTER:
            fill["effective_date"] = day
    titles = facts["job_titles"]
    workers = notice.layoff_count if notice.layoff_count is not None else count
    if (not notice.occupations and titles and workers
            and all(n is not None for _, n in titles)
            # A list that adds up to something else is another site's, the whole
            # company's, or incomplete. "Approximately 80" may list 79.
            and abs(sum(n for _, n in titles) - workers) <= max(1, workers * 0.05)):
        fill["occupations"] = titles
    return fill


def apply_facts(
    session: Session,
    *,
    state: str | None = None,
    echo: Callable[[str], None] = lambda _: None,
) -> dict[str, int]:
    """Fill empty notice fields from the stored facts and note which (``applied``).

    Flushes; the caller commits, or rolls back a dry run.
    """
    stats: Counter[str] = Counter(notices=0, layoff_count=0, effective_date=0, occupations=0)
    query = (
        select(NoticeLetterFacts, Notice)
        .join(Notice, Notice.notice_id == NoticeLetterFacts.notice_id)
        .where(Notice.is_superseded.is_(False))
        .options(selectinload(Notice.occupations))
        .order_by(Notice.state, Notice.notice_id)
    )
    if state is not None:
        query = query.where(Notice.state == state.upper())
    counted: set[str] = set()
    for row, notice in session.execute(query).all():
        fill = fillable(notice, json.loads(row.facts))
        if not fill:
            continue
        if "layoff_count" in fill:
            notice.layoff_count = fill["layoff_count"]
            counted.add(notice.state)
        if "effective_date" in fill:
            notice.effective_date = fill["effective_date"]
            notice.effective_date_estimated = False
        if "occupations" in fill:
            notice.occupations = [
                NoticeOccupation(job_title=t, count=n) for t, n in fill["occupations"]]
        row.applied = ",".join(sorted({*(row.applied or "").split(","), *fill} - {""}))
        row.applied_at = datetime.now(UTC)
        stats["notices"] += 1
        stats.update(fill.keys())
        shown = {k: len(v) if k == "occupations" else str(v) for k, v in fill.items()}
        echo(f"{notice.state} {notice.notice_id[:8]} {notice.employer[:40]}: {shown}")
    session.flush()
    if counted:  # a new count can join a notice to an event
        assign_events(session, counted)
    return dict(stats)


def coverage(session: Session) -> dict[str, int]:
    """Active notices with a stored letter, and what they still lack."""
    with_letter = (Notice.pdf_path.is_not(None), Notice.is_superseded.is_(False))

    def count(*where: Any) -> int:
        return session.scalar(
            select(func.count()).select_from(Notice).where(*with_letter, *where)) or 0

    return {
        "letters": count(),
        "no_count": count(Notice.layoff_count.is_(None)),
        "no_real_date": count(or_(Notice.effective_date.is_(None),
                                  Notice.effective_date_estimated.is_(True))),
        "with_job_titles": count(Notice.occupations.any()),
    }
