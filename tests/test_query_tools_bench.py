"""The query tools evaluation's own logic: reading transcripts and grading."""
from __future__ import annotations

import json

import pytest

from benchmarks.query_tools.grade import right_answer, right_args
from benchmarks.query_tools.questions import QUESTIONS, Call
from benchmarks.query_tools.run import parse
from warn_v2.api import query_tools

TX = Call("layoff_totals", {"state": "TX", "after": "2023-01-01"})


@pytest.mark.parametrize(("args", "right"), [
    ({"state": "Texas", "after": "2023-01-01", "group_by": "year", "kind": None}, True),
    ({"state": "TX", "after": "2023-01-01", "before": "2026-12-28"}, True),
    ({"state": "TX"}, False),
    ({"state": "TX", "after": "2023-01-01", "kind": "Closure"}, False),
])
def test_args_need_every_filter_and_no_other(args, right):
    assert right_args(TX, "layoff_totals", args) is right
    assert right_args(TX, "search_notices", args) is False


def _said(text, can=True):
    return {"can_answer": can, "answer": text, "source_url": ""}


@pytest.mark.parametrize(("expected", "answer", "right"), [
    (1955, _said("1,955"), True), (1955, _said("1956"), False), (1955, _said("many"), False),
    (0, _said("", can=False), False), (None, _said("", can=False), True),
    (None, _said("12"), False), ("CA", _said("California"), True), ("CA", _said(""), False),
    ("Acme, Inc.", _said("acme, inc."), True), ("Acme, Inc.", _said("Acme"), False),
    ("Acme", None, False),
])
def test_answers_match_exactly(expected, answer, right):
    assert right_answer(expected, answer) is right


def test_parse_reads_calls_answer_and_errors():
    def use(i, tool):
        return {"type": "tool_use", "id": i, "name": f"mcp__warn-index__{tool}", "input": {"a": 1}}

    events = [
        {"type": "assistant", "message": {"content": [use("1", "get_notice"), use("2", "x")]}},
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "1", "content": "ok"},
            {"type": "tool_result", "tool_use_id": "2", "is_error": True, "content": "no"}]}},
        {"type": "result", "subtype": "success", "structured_output": _said("5"),
         "total_cost_usd": 0.01},
    ]
    out = parse("\n".join(json.dumps(e) for e in events))
    assert [(c["tool"], c["error"]) for c in out["calls"]] == [("get_notice", False), ("x", True)]
    assert (out["answer"], out["failure"], out["cost_usd"]) == (_said("5"), None, 0.01)
    assert parse("")["failure"] == "no result"


def test_questions_are_well_formed():
    assert len({q.id for q in QUESTIONS}) == len(QUESTIONS) >= 50
    assert {c.tool for q in QUESTIONS for c in q.calls} == set(query_tools.TOOLS)
