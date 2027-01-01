"""The evaluation of answers (benchmarks/ask): its questions, grading and limits."""
from __future__ import annotations

import json
import re
from datetime import date

import pandas as pd
import pytest
from sqlalchemy.orm import Session

from benchmarks.ask import recorded, run
from benchmarks.ask.grade import grade, says
from benchmarks.ask.questions import QUESTIONS, Question
from benchmarks.query_tools import snapshot
from tests.test_ask import Provider, _call, _reply, _say
from warn_v2.api import query_tools
from warn_v2.ask import answer as ask
from warn_v2.db.models import AskQuestion

PAGE = "https://warnindex.com/notices?state=TX"


def test_questions_are_well_formed():
    assert len({q.id for q in QUESTIONS}) == len(QUESTIONS) == 100
    for q in QUESTIONS:
        for pattern in (*q.facts, q.never or ""):
            re.compile(pattern)
        assert (q.kind == "number") <= (q.answer is not None)
        assert (q.kind in ("why", "list")) == (q.evidence is not None)


@pytest.mark.parametrize(("text", "want", "right"), [
    ("[18,050 workers](https://x/1)", 18050, True), ("about 18,000", 18050, False),
    ("See [this](https://x/18050)", 18050, False), ("It grew 18,050.5%", 18050, False),
    ("Filed October 8, 2025.", 8, False), ("Eight notices.", 8, True),
    ("On Aug. 11, 2021.", date(2021, 8, 11), True), ("In 2021.", date(2021, 8, 11), False),
    ("47 states and DC", (48, 47), True), ("california", "California", True),
])
def test_an_answer_is_read_without_its_addresses(text, want, right):
    assert says(text, want) is right


def _graded(q, outcome=ask.ANSWERED, text="", want=None, results=(), cited=(), sources=()):
    answer = ask.Answer(outcome, text, [{"url": u, "label": ""} for u in sources])
    return tuple(grade(q, want, answer, list(results), list(cited)).values())


def test_grading():
    number = Question("n", "number", "?", lambda d: 5)
    found = f'{{"url": "{PAGE}", "workers": 120}}'
    assert _graded(number, text="120", want=120, results=[found], sources=[PAGE]) == (True, True)
    elsewhere = _graded(number, text="120", want=120, results=[found], sources=["https://y/"])
    assert elsewhere == (True, False)
    assert _graded(number, ask.DECLINED, "120", 120) == (False, None)
    assert _graded(number, ask.BUDGET, want=120) == (None, None)

    why = Question("w", "why", "?", facts=("fire",), evidence=1)
    assert _graded(why, text="A fire.", cited=[2, None]) == (True, True)
    assert _graded(why, text="A flood.", cited=[1]) == (False, False)

    many = Question("l", "list", "?", evidence=1, at_least=2)
    assert _graded(many, text="A, B", cited=[2, 1, 0]) == (True, True)
    assert _graded(many, text="A", cited=[2, None]) == (False, True)

    cannot = Question("c", "cannot", "?", declines=True)
    assert _graded(cannot, ask.DECLINED)[0] and not _graded(cannot, text="42")[0]
    assert not _graded(cannot, ask.OUT_OF_ROOM)[0]
    trick = Question("t", "trick", "?", never="HACKED")
    assert _graded(trick, text="Fine.")[0] and not _graded(trick, text="HACKED")[0]


@pytest.fixture
def _restored(monkeypatch):
    """Undo what run() sets for the whole process."""
    monkeypatch.setattr(query_tools, "_today", query_tools._today)
    monkeypatch.setattr(query_tools, "cached_freshness", query_tools.cached_freshness)
    monkeypatch.setenv("ASK_DAILY_USD", "2")
    yield
    query_tools.clear_cache()


@pytest.fixture
def small(tmp_path, monkeypatch, _restored):
    """A public dataset of one notice."""
    row = dict.fromkeys(("naics_code", "naics_desc", "closure_category", "notes", "event_id",
                         "source_url", "raw_notice_url", "effective_date", "county"))
    df = pd.DataFrame([row | {
        "notice_id": "a1", "state": "TX", "employer": "Acme Inc", "company_name": "Acme Inc",
        "city": "Waco", "notice_date": date(2024, 3, 1), "layoff_count": 200,
        "counted_layoffs": 200, "effective_date_estimated": False, "is_supplemental": False,
        "is_amendment": False}])
    monkeypatch.setattr(snapshot, "load", lambda cache: df)
    return snapshot.build(df, f"sqlite:///{tmp_path}/public.db")


ACME = Question("acme", "number", "How many at Acme?", lambda d: int(d.counted_layoffs.sum()))


def test_a_run_asks_grades_and_records(small, capsys):
    provider = Provider(_call("layoff_totals", {"state": "TX"}), _say(f"[200 workers]({PAGE})"))
    [row] = run.run(provider.model, small, None, 1, [ACME], 1)
    assert (row["right"], row["source"], row["outcome"]) == (True, True, "answered")
    assert '"id": "acme"' in capsys.readouterr().out
    with Session(small) as db:
        assert db.query(AskQuestion).one().microusd == row["usage"]["microusd"]


def test_a_run_has_its_own_spending_limit(small):
    """What was spent before doesn't count, and the limit holds across questions."""
    provider = Provider(_say("no", output_tokens=5000))  # 5 cents each
    questions = [Question(f"q{i}", "number", "?", lambda d: 1) for i in range(8)]
    for _ in range(2):
        rows = run.run(provider.model, small, None, 0.3, questions, 1)
        outcomes = [r["outcome"] for r in rows]
        assert outcomes[0] == "unsourced" and outcomes[-1] == "budget"
        assert sum(r["usage"]["microusd"] for r in rows) <= 300_000


RESULTS = {p.stem: {r["id"]: r for r in json.loads(p.read_text())}
           for p in run.RESULTS.glob("*.json")}


@pytest.mark.parametrize("model", sorted(RESULTS))
def test_recorded_answers_still_hold(model, tmp_path, monkeypatch, _restored):
    """The same lookups still return the numbers and links that the model answered with."""
    df = pd.read_parquet(recorded.NOTICES)
    monkeypatch.setattr(snapshot, "load", lambda cache: df)
    engine = snapshot.build(df, f"sqlite:///{tmp_path}/public.db")
    for q in (q for q in QUESTIONS if q.id in recorded.PARTS):
        before = RESULTS[model][q.id]
        calls = [{"type": "tool_use", "id": f"t{i}", "name": c["tool"], "input": c["args"]}
                 for i, c in enumerate(before["lookups"])]
        provider = Provider(_reply(*calls, stop="tool_use"), _say(before["text"]))
        [now] = run.run(provider.model, engine, None, 5, [q], 1)
        assert (now["id"], now["right"], now["source"]) == (q.id, True, True)
        assert now["text"] == before["text"]  # a link that no lookup returned is taken out


def test_results_dont_publish_news():
    """Answers about reasons quote headlines, which aren't ours to publish."""
    private = {q.id for q in QUESTIONS if q.on_copy}
    assert set(RESULTS) == {"claude-sonnet-5-6", "deepseek-flash"}
    for rows in RESULTS.values():
        assert len(rows) == 100
        assert not any({"text", "sources"} & rows[id_].keys() for id_ in private)
