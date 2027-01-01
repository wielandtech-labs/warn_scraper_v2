"""Score recorded answers against the labelled letters.

    python -m warn_v2.letters.evaluate tests/fixtures/letters

prints the result tables of docs/ml/letter-facts.md. It needs no model, key or
letter: the recordings hold each model's raw answer and which of its passages are
not in the letter, so ``facts.check`` runs here exactly as in production. CI does
the same (tests/test_letters_eval.py).

Files: ``labels.jsonl`` (one letter per line, with its ``split``) and one
``<method>.jsonl`` per method. Lines of a model have ``answer`` and ``missing``;
lines of the regex rules, which quote nothing, have their ``values``.
"""
from __future__ import annotations

import json
import re
import statistics
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from warn_v2.letters.facts import Answer, check, counts_losses, normalize, publishable

FIELDS = ("worker_count", "letter_date", "first_separation", "last_separation",
          "reason", "union")
# The worker count again, only when its quote is about jobs lost: what the backfill
# stores (there it also compares with the employer's name).
FILLED = "worker_count that is filled"
# The job titles again, only from lists that add up to the worker count: what
# the backfill stores.
PUBLISHED = "job_titles that add up"
ALL = (*FIELDS, FILLED, "job_titles", PUBLISHED)
# US dollars per million tokens (input, output), 2026-12. Local models cost power only.
PRICES = {"claude-opus-5-6": (4.0, 20.0), "claude-haiku-5-5": (0.1, 0.5)}


@dataclass
class Score:
    """Over the letters (or, for job titles, over the title rows)."""

    stated: int = 0  # the letter has the value
    answered: int = 0
    correct: int = 0
    silent: int = 0  # the letter does not have it, and the method gave none
    total: int = 0

    @property
    def precision(self) -> float | None:
        return self.correct / self.answered if self.answered else None

    @property
    def recall(self) -> float | None:
        return self.correct / self.stated if self.stated else None

    @property
    def abstained(self) -> float | None:
        """How often no value was given."""
        return 1 - self.answered / self.total if self.total else None

    @property
    def rightly_silent(self) -> float | None:
        """Of the letters without the value, how often none was given."""
        empty = self.total - self.stated
        return self.silent / empty if empty > 0 else None


class Recorded:
    """What a letter does not have, out of what the model said of it."""

    def __init__(self, missing: list[str]) -> None:
        self._missing = {normalize(m) for m in missing}

    def has(self, quote: str) -> bool:
        return normalize(quote) not in self._missing

    def has_row(self, title: str, count: int) -> bool:
        return self.has(f"{count} | {title}")


def load(path: Path) -> dict[str, dict[str, Any]]:
    return {r["id"]: r for r in map(json.loads, path.read_text().splitlines())}


def predicted(line: dict[str, Any]) -> dict[str, Any]:
    """A recorded line as final values: what production would have stored."""
    if "values" in line:
        return line["values"]
    if line["answer"] is None:
        return {}
    facts = check(Answer.model_validate(line["answer"]), Recorded(line["missing"]))
    values: dict[str, Any] = {
        f: v.isoformat() if hasattr(v := getattr(facts, f), "isoformat") else v for f in FIELDS}
    if facts.worker_count and counts_losses(facts.quotes["worker_count"], facts.worker_count, ""):
        values[FILLED] = facts.worker_count
    values["job_titles"] = [{"title": t, "count": n} for t, n in facts.job_titles]
    return values


def _rows(titles: list[dict[str, Any]] | None) -> set[tuple[str, int | None]]:
    return {(re.sub(r"[^a-z0-9]+", " ", normalize(t["title"])).strip(), t["count"])
            for t in titles or []}


def score(labels: dict[str, dict[str, Any]], lines: dict[str, dict[str, Any]],
          split: str) -> dict[str, Score]:
    """A letter a method has no line for counts as no answer."""
    out = {f: Score() for f in ALL}
    for key, gold in labels.items():
        if gold["split"] != split:
            continue
        got = predicted(lines[key]) if key in lines else {}
        for f in (*FIELDS, FILLED):
            s, want, have = out[f], gold["worker_count" if f == FILLED else f], got.get(f)
            s.total += 1
            s.stated += want is not None
            s.answered += have is not None
            s.correct += have is not None and have == want
            s.silent += want is None and have is None
        if gold["titles_complete"]:  # else there is nothing to compare the rows with
            want_rows, have_rows = _rows(gold["job_titles"]), _rows(got.get("job_titles"))
            listed = [(t["title"], t["count"]) for t in got.get("job_titles") or []]
            for name, rows in (
                ("job_titles", have_rows),
                (PUBLISHED, have_rows if publishable(listed, got.get("worker_count")) else set()),
            ):
                s = out[name]
                s.stated += len(want_rows)
                s.answered += len(rows)
                s.correct += len(want_rows & rows)
    return out


def _pct(x: float | None) -> str:
    return "-" if x is None else f"{x:.0%}"


def tables(folder: Path, split: str) -> str:
    labels = load(folder / "labels.jsonl")
    methods = {p.stem: load(p) for p in sorted(folder.glob("*.jsonl")) if p.stem != "labels"}
    out = ["| field | method | precision | recall | no answer | rightly silent |",
           "|---|---|---|---|---|---|"]
    scores = {m: score(labels, lines, split) for m, lines in methods.items()}
    for f in ALL:
        for m in methods:
            s = scores[m][f]
            if s.answered or "regex" not in m:  # the rules don't look for every field
                out.append(f"| {f} | {m} | {_pct(s.precision)} ({s.correct}/{s.answered}) "
                           f"| {_pct(s.recall)} ({s.correct}/{s.stated}) "
                           f"| {_pct(s.abstained)} | {_pct(s.rightly_silent)} |")
    out += ["", "| method | median s per letter | tokens in / out | $ per 1,000 letters |",
            "|---|---|---|---|"]
    for m, lines in methods.items():
        mine = [x for k, x in lines.items() if labels[k]["split"] == split and "s" in x]
        if not mine:
            continue
        tin, tout = (statistics.mean(x[k] for x in mine) for k in ("in", "out"))
        price = PRICES.get(m)
        cost = f"{(tin * price[0] + tout * price[1]) / 1000:.2f}" if price else "0 (own GPU)"
        out.append(f"| {m} | {statistics.median(x['s'] for x in mine):.1f} "
                   f"| {tin:.0f} / {tout:.0f} | {cost} |")
    return "\n".join(out)


if __name__ == "__main__":
    for name in ("test", "dev"):
        print(f"### {name}\n\n{tables(Path(sys.argv[1]), name)}\n")
