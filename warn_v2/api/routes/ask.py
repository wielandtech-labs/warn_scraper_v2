"""Ask a question in plain words. Off until ASK_PROVIDER and its key are set."""
from __future__ import annotations

import threading
from datetime import date
from typing import Annotated

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, StringConstraints

from warn_v2.api import ratelimit
from warn_v2.ask import answer as asking
from warn_v2.db import session as db_session

router = APIRouter(tags=["ask"])

# Each takes a worker thread for up to a minute and shares half a CPU.
_running = threading.BoundedSemaphore(3)

SORRY = {
    asking.UNSOURCED: "We found no answer that we can back with a source. "
    "Try asking about one company, state or year.",
    asking.REFUSED: "We can't answer this question.",
    asking.OUT_OF_ROOM: "This question took too long to answer. Try a narrower one.",
}
TODAY_IS_OVER = "Questions have used up today's budget. They open again at midnight UTC."
NOT_NOW = "Questions are not available right now. Please try again later."


class Question(BaseModel):
    question: Annotated[str, StringConstraints(
        strip_whitespace=True, min_length=5, max_length=500)]


class Source(BaseModel):
    url: str
    label: str


class AnswerOut(BaseModel):
    answered: bool
    answer: str  # Markdown links, otherwise plain text
    sources: list[Source]
    data_as_of: date | None


class Status(BaseModel):
    available: bool
    message: str | None = None


@router.get("/ask")
def status() -> Status:
    """Whether questions are open now."""
    found = asking.service()
    if found is None:
        return Status(available=False, message=NOT_NOW)
    with db_session.get_session_factory()() as db:
        if asking.has_budget(db, found[0]):
            return Status(available=True)
    return Status(available=False, message=TODAY_IS_OVER)


@router.post("/ask")
def ask(body: Question, request: Request) -> AnswerOut:
    """Answer a question from our data, with links to the sources."""
    found = asking.service()
    if found is None:
        raise HTTPException(503, NOT_NOW)
    if not _running.acquire(blocking=False):
        raise HTTPException(503, "Too many questions at once. Please try again in a minute.",
                            headers={"Retry-After": "30"})
    try:
        ratelimit.guard_ask(request)
        answer = asking.ask(body.question, *found, db_session.get_session_factory())
    finally:
        _running.release()
    if answer.outcome == asking.BUDGET:
        raise HTTPException(503, TODAY_IS_OVER)
    if answer.outcome in (asking.NO_CREDIT, asking.BAD_KEY, asking.PROVIDER_ERROR):
        raise HTTPException(503, NOT_NOW)
    return AnswerOut(
        answered=answer.outcome == asking.ANSWERED,
        answer=SORRY.get(answer.outcome, answer.text),
        sources=[Source(**s) for s in answer.sources],
        data_as_of=answer.data_as_of,
    )
