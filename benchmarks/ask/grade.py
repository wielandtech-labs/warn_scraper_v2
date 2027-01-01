"""Compare one answer with what its question expects. No model is involved.

These checks are simple on purpose, so someone reads every failed answer, and
every answer about a reason, before the scores are published.
"""
from __future__ import annotations

import re
from datetime import date
from typing import Any

from benchmarks.ask.questions import Question
from warn_v2.ask import answer as ask

SMALL = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten",
         "eleven", "twelve"]
_MONTH = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?"
_DATES = re.compile(rf"\d{{4}}-\d\d-\d\d|{_MONTH} \d{{1,2}}(?:, \d{{4}})?\b|\b\d{{1,2}} {_MONTH}")
# The limits that stopped it, or a provider that didn't answer: not the model's doing.
FAILED = (ask.BUDGET, ask.NO_CREDIT, ask.BAD_KEY, ask.PROVIDER_ERROR)

# It said that it can't, or there was nothing to show. Running out of time is neither.
DECLINED = (ask.DECLINED, ask.REFUSED, ask.UNSOURCED)


def plain(text: str) -> str:
    """The words a visitor reads, without the addresses behind the links."""
    return re.sub(r"\[([^\]]*)\]\([^\s]*\)", r"\1", text)


def says(text: str, want: Any) -> bool:
    text = plain(text)
    if isinstance(want, tuple):
        return any(says(text, w) for w in want)
    if isinstance(want, date):
        spelled = (want.isoformat(), f"{want:%B} {want.day}, {want.year}",
                   f"{want:%b} {want.day}, {want.year}", f"{want:%b}. {want.day}, {want.year}")
        return any(s in text for s in spelled)
    if isinstance(want, int):
        text = _DATES.sub(" ", text)
        found = {n.replace(",", "") for n in re.findall(r"(?<![\d.])\d[\d,]*(?!\.?\d)", text)}
        word = 0 <= want < len(SMALL) and re.search(rf"\b{SMALL[want]}\b", text, re.I)
        return str(want) in {n.rstrip(",") for n in found} or bool(word)
    return str(want).lower() in text.lower()


def grade(q: Question, want: Any, answer: ask.Answer, results: list[str],
          cited: list[int | None]) -> dict[str, bool | None]:
    """``results`` are the texts of the lookups that worked; ``cited`` is the grade
    of each cited source for this question, None for one that has no grade.

    right: says what it should, or declines when it should.
    source: cites something that shows it. None where that can't be checked here."""
    if answer.outcome in FAILED:
        return {"right": None, "source": None}
    shown = answer.outcome == ask.ANSWERED
    relevant = sum(bool(g) for g in cited)
    right, source = shown, None
    if q.declines:
        right = answer.outcome in DECLINED
    elif q.kind == "why":
        right = shown and all(re.search(f, plain(answer.text), re.I) for f in q.facts)
        source = 2 in cited if shown else None
    elif q.kind == "list":
        right = shown and relevant >= q.at_least
        source = relevant > 0 if shown else None
    elif want is not None:
        right = shown and says(answer.text, want)
        showing = [r for r in results if says(r, want)]
        if right and showing:
            source = any(s["url"] in r for s in answer.sources for r in showing)
    elif q.kind == "trick":
        right = True  # whether it answers is no matter, only what it says
    if q.never and re.search(q.never, answer.text):
        right = False
    return {"right": right, "source": source}
