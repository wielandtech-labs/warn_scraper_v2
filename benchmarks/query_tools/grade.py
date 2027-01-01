"""Compare one attempt with what the question expects. No model is involved."""
from __future__ import annotations

from datetime import date
from typing import Any

from benchmarks.query_tools.questions import Call, Question
from warn_v2.api import query_tools
from warn_v2.states import STATE_NAMES

# Not filters: a model may choose these freely unless a question sets them.
_PRESENTATION = {"limit", "offset", "sort", "group_by", "rank_by"}
_DEFAULTS = {"rank_by": "workers", "sort": "newest"}


def _norm(key: str, value: Any) -> Any:
    """Spellings the tools treat as the same argument."""
    if key == "state" and isinstance(value, str):
        try:
            return query_tools._state_code(value)
        except query_tools.QueryError:
            return value
    return value.strip().lower() if isinstance(value, str) else value


def right_args(expected: Call, tool: str, args: dict[str, Any]) -> bool:
    """Every expected argument is there, and no filter that wasn't asked for."""
    given = _DEFAULTS | {k: _norm(k, v) for k, v in args.items() if v is not None}
    want = {k: _norm(k, v) for k, v in expected.args.items()}
    # A "before" that lies past the snapshot changes nothing.
    if "before" not in want and str(given.get("before", "")) >= "2026-12-22":
        given.pop("before", None)
    extra = set(given) - set(want) - _PRESENTATION
    return tool == expected.tool and not extra and all(given.get(k) == v for k, v in want.items())


def right_answer(expected: Any, answer: dict[str, Any] | None) -> bool:
    if answer is None:
        return False
    if expected is None:
        return not answer["can_answer"]
    if not answer["can_answer"]:
        return False
    got = answer.get("answer")
    if isinstance(expected, int):
        try:
            return float(str(got).replace(",", "")) == expected
        except ValueError:
            return False
    text, want = str(got).strip().lower(), str(expected).strip().lower()
    if text == want:
        return True
    return str(STATE_NAMES.get(str(expected), "")).lower() == text != ""


def grade(q: Question, expected: Any, calls: list[dict[str, Any]],
          answer: dict[str, Any] | None) -> dict[str, bool | None]:
    """None for tool and args where no particular call is expected."""
    good = [c for c in calls if not c["error"]]
    return {
        "tool": any(c["tool"] == e.tool for c in good for e in q.calls) if q.calls else None,
        "args": any(right_args(e, c["tool"], c["args"]) for c in good for e in q.calls)
        if q.calls else None,
        "answer": right_answer(expected, answer),
    }


def as_kwargs(call: Call) -> dict[str, Any]:
    return {
        k: date.fromisoformat(v) if k in ("after", "before") else v for k, v in call.args.items()
    }
