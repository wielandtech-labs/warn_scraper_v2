"""Questions answered by a language model (/api/ask), with the provider faked at
the HTTP level, so that the real client builds the requests and reads the replies."""
from __future__ import annotations

import json
import subprocess
import sys
import threading
from datetime import date

import anthropic
import httpx2
import pytest
from fastapi import HTTPException, Request
from fastapi.testclient import TestClient

from warn_v2.api import create_app, query_tools, ratelimit
from warn_v2.api.routes import ask as ask_route
from warn_v2.ask import answer, budget
from warn_v2.ask import tools as ask_tools
from warn_v2.ask.provider import CLAUDE, DEEPSEEK, Model, from_env
from warn_v2.ask.tools import Toolbox
from warn_v2.db import session as db_session
from warn_v2.db.models import AskBudget, AskQuestion, Notice
from warn_v2.evidence import search

QUESTION = "How many workers did Acme lay off?"
NOTICE = "https://warnindex.com/notices/a1"
LOOKUP = ("get_notice", {"notice_id": "a1"})


def _reply(*content, stop="end_turn", model="claude-sonnet-5-6", **usage):
    usage = {"input_tokens": 1000, "output_tokens": 100, "cache_creation_input_tokens": 0,
             "cache_read_input_tokens": 0} | usage
    return httpx2.Response(200, json={
        "id": "msg_1", "type": "message", "role": "assistant", "model": model,
        "content": list(content), "stop_reason": stop, "stop_sequence": None, "usage": usage})


def _say(text, **kw):
    return _reply({"type": "text", "text": text}, **kw)


def _call(name, arguments, **kw):
    return _reply({"type": "thinking", "thinking": "", "signature": "sig"},
                  {"type": "tool_use", "id": "t1", "name": name, "input": arguments},
                  stop="tool_use", **kw)


def _error(status, message="no"):
    return httpx2.Response(status, json={
        "type": "error", "error": {"type": "some_error", "message": message}})


class Provider:
    """Gives the replies in turn, the last one again and again."""

    def __init__(self, *replies, provider=CLAUDE):
        self.replies = list(replies)
        self.requests: list[httpx2.Request] = []
        self.model = Model(provider, provider.model, anthropic.Anthropic(
            api_key="k", base_url=provider.base_url, max_retries=0,
            http_client=httpx2.Client(transport=httpx2.MockTransport(self._serve))))

    def _serve(self, request):
        self.requests.append(request)
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, Exception):
            raise reply
        return reply

    def body(self, n):
        return json.loads(self.requests[n].content)


@pytest.fixture(autouse=True)
def _setup(db, monkeypatch):
    db.add(Notice(notice_id="a1", employer="Acme Inc", state="TX",
                  notice_date=date(2024, 3, 1), layoff_count=200))
    db.commit()
    monkeypatch.setattr(db_session, "get_session_factory", lambda: lambda: _Shared(db))
    monkeypatch.setattr(answer.time, "sleep", lambda s: None)
    monkeypatch.setenv("ASK_DAILY_USD", "2")
    ratelimit.ask_minute_limiter.reset()
    ratelimit.ask_day_limiter.reset()
    query_tools.clear_cache()
    service = answer.service
    service.cache_clear()
    yield
    service.cache_clear()


class _Shared:
    """The test's one session, left open."""

    def __init__(self, db):
        self._db = db

    def __enter__(self):
        return self._db

    def __exit__(self, *_):
        pass


def _ask(provider):
    return answer.ask(QUESTION, provider.model, Toolbox(), db_session.get_session_factory())


def _client(monkeypatch, provider):
    monkeypatch.setattr(answer, "service", lambda: (provider.model, Toolbox()))
    return TestClient(create_app())


# --- answers ----------------------------------------------------------------


def test_an_answer_keeps_only_links_that_a_lookup_returned():
    provider = Provider(
        _call(*LOOKUP),
        _say(f"Acme cut [200 workers]({NOTICE}), says [a blog](https://evil.test/x) "
             f"![pic](https://evil.test/p.png) https://evil.test/y"))
    got = _ask(provider)
    assert got.outcome == "answered"
    assert got.text == f"Acme cut [200 workers]({NOTICE}), says a blog pic"
    assert got.sources == [{"url": NOTICE, "label": "200 workers"}]
    assert got.lookups == [{"tool": "get_notice", "args": {"notice_id": "a1"}, "worked": True}]


def test_an_answer_without_a_source_is_not_shown():
    got = _ask(Provider(_say("Acme laid off 200 people, trust me.")))
    assert (got.outcome, got.text) == ("unsourced", "")


def test_a_source_address_may_contain_parentheses():
    sources: set[str] = {"https://x.test/Acme_(company)"}
    got = answer.Answer("")
    answer._finish("It [closed](https://x.test/Acme_(company)).", sources, got)
    assert (got.outcome, got.text) == (
        "answered", "It [closed](https://x.test/Acme_(company)).")


@pytest.mark.parametrize("marker", ["CANNOT ANSWER:", "**CANNOT ANSWER:**", "Cannot answer -"])
def test_it_can_say_that_the_data_has_no_answer(marker):
    got = _ask(Provider(_say(f"{marker} we have no data on pay.")))
    assert (got.outcome, got.text) == ("declined", "we have no data on pay.")


def test_the_reply_goes_back_whole_with_the_result():
    """The provider rejects a conversation whose thinking was changed or left out."""
    provider = Provider(_call(*LOOKUP), _say(f"[200]({NOTICE})"))
    _ask(provider)
    first, second = provider.body(0), provider.body(1)
    assert second["messages"][0] == first["messages"][0]
    assert [b["type"] for b in second["messages"][1]["content"]] == ["thinking", "tool_use"]
    (result,) = second["messages"][2]["content"]
    assert result["tool_use_id"] == "t1" and NOTICE in result["content"]


def test_it_must_answer_on_its_last_request():
    provider = Provider(_call(*LOOKUP))
    assert _ask(provider).outcome == "out_of_room"
    assert len(provider.requests) == answer.MAX_REQUESTS
    choices = [provider.body(n)["tool_choice"]["type"] for n in range(answer.MAX_REQUESTS)]
    assert choices == ["auto"] * (answer.MAX_REQUESTS - 1) + ["none"]


@pytest.mark.parametrize(("name", "arguments", "says"), [
    ("drop_tables", {}, "no tool"),
    ("search_notices", {"city": "Detroit"}, "city"),
    ("get_notice", {"notice_id": "nope"}, "No notice"),
    ("get_notice", {"notice_id": "a\0"}, "NUL"),
])
def test_a_bad_lookup_is_explained_to_the_model(db, name, arguments, says):
    text, worked = Toolbox().run(db, name, arguments)
    assert not worked and says in text


def test_a_question_about_reasons_searches_by_meaning(db, monkeypatch):
    seen = {}
    monkeypatch.setattr(ask_tools, "_meaning", lambda q: [1.0])
    monkeypatch.setattr(search, "search_evidence", lambda db, **kw: seen.update(kw) or [])
    text, worked = Toolbox().run(db, "search_evidence", {"query": "why did Acme close"})
    assert worked and "only the ones we hold" in text
    assert seen["meaning"] == [1.0] and seen["query"] == "why did Acme close"


# --- money ------------------------------------------------------------------


def test_the_daily_limit_stops_requests(db, monkeypatch):
    """#2929: nothing is sent once the day's limit could be passed."""
    provider = Provider(_say(f"[200]({NOTICE})"))
    client = _client(monkeypatch, provider)
    assert client.get("/api/ask").json()["available"] is True
    db.add(AskBudget(day=budget.today(), microusd=1_950_000))
    db.commit()
    assert client.get("/api/ask").json()["available"] is False
    reply = client.post("/api/ask", json={"question": QUESTION})
    assert reply.status_code == 503 and "midnight UTC" in reply.json()["detail"]
    assert provider.requests == []
    assert budget.spent(db) == 1_950_000


def test_the_limit_can_stop_a_question_halfway(db, monkeypatch):
    provider = Provider(_call(*LOOKUP, output_tokens=5000))
    monkeypatch.setenv("ASK_DAILY_USD", "0.25")
    assert _ask(provider).outcome == "budget"
    assert 0 < len(provider.requests) < answer.MAX_REQUESTS
    assert budget.spent(db) <= 250_000


def test_bookings_count_before_they_are_settled(db):
    first = budget.reserve(db, 1_200_000)
    assert first and budget.reserve(db, 1_200_000) is None
    budget.settle(db, first, 300_000)
    assert budget.spent(db) == 300_000
    assert budget.reserve(db, 1_200_000)


def test_what_a_question_used_is_recorded(db):
    _ask(Provider(
        _call(*LOOKUP, cache_creation_input_tokens=4000),
        _say(f"[200]({NOTICE})", cache_read_input_tokens=4000)))
    row = db.query(AskQuestion).one()
    assert (row.provider, row.model, row.outcome) == ("claude", "claude-sonnet-5-6", "answered")
    assert (row.requests, row.input_tokens, row.output_tokens) == (2, 2000, 200)
    # $2, $2.50, $0.10 and $10 per million tokens.
    assert row.microusd == 2000 * 2 + 4000 * 2.5 + 4000 * 0.1 + 200 * 10
    assert budget.spent(db) == row.microusd


def test_a_declined_attempt_is_counted_too(db):
    part = {"input_tokens": 1000, "output_tokens": 100, "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 0}
    _ask(Provider(_say("CANNOT ANSWER: no", model="claude-sonnet-5-5", iterations=[
        part | {"type": "message", "model": "claude-sonnet-5-6"},
        part | {"type": "fallback_message", "model": "claude-sonnet-5-5"}])))
    assert db.query(AskQuestion).one().microusd == 2 * (1000 * 2 + 100 * 10)


@pytest.mark.parametrize(("reply", "outcome", "sent"), [
    (_error(400, "Your credit balance is too low to access the Anthropic API."), "no_credit", 1),
    (_error(400, "You have reached your specified API usage limits."), "no_credit", 1),
    (_error(402, "Insufficient Balance"), "no_credit", 1),
    (_error(401), "bad_key", 1),
    (_error(400), "provider_error", 1),
    (_error(529), "provider_error", 2),  # busy, so it gets a second try
])
def test_an_error_costs_nothing_and_says_what_is_wrong(db, reply, outcome, sent):
    provider = Provider(reply)
    assert _ask(provider).outcome == outcome
    assert len(provider.requests) == sent
    assert budget.spent(db) == 0


def test_a_request_without_a_reply_stays_booked(db):
    """It may have run, and be on the bill."""
    assert _ask(Provider(httpx2.ReadTimeout("slow"))).outcome == "provider_error"
    assert budget.spent(db) > 0


# --- providers --------------------------------------------------------------


def test_claude_gets_its_own_fields():
    provider = Provider(_say("CANNOT ANSWER: no"))
    _ask(provider)
    body = provider.body(0)
    assert provider.requests[0].url.host == "api.anthropic.com"
    assert body["fallbacks"] == "default" and body["output_config"] == {"effort": "medium"}
    assert provider.requests[0].headers["anthropic-beta"] == "server-side-fallback-2026-07-01"


def test_deepseek_gets_the_same_question_without_them(db):
    provider = Provider(_call(*LOOKUP, model="deepseek-flash"),
                        _say(f"[200]({NOTICE})", model="deepseek-flash"), provider=DEEPSEEK)
    assert _ask(provider).outcome == "answered"
    request, body = provider.requests[0], provider.body(0)
    assert str(request.url) == "https://api.deepseek.com/anthropic/v1/messages"
    assert body["model"] == "deepseek-flash"
    assert not {"fallbacks", "betas", "cache_control"} & set(body)
    assert db.query(AskQuestion).one().microusd == 2 * round(1000 * 0.3 + 100 * 1.2)


def test_a_version_name_in_the_reply_keeps_the_price(db):
    _ask(Provider(_say("CANNOT ANSWER: no", model="DeepSeek-V4.1-Flash"), provider=DEEPSEEK))
    assert db.query(AskQuestion).one().microusd == round(1000 * 0.3 + 100 * 1.2)


def test_one_setting_picks_the_provider(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "the-enrichers")
    monkeypatch.delenv("ASK_PROVIDER", raising=False)
    assert from_env() is None
    monkeypatch.setenv("ASK_PROVIDER", "claude")
    assert from_env() is None  # never the enricher's key
    monkeypatch.setenv("ASK_CLAUDE_API_KEY", "a")
    monkeypatch.setenv("ASK_DEEPSEEK_API_KEY", "b")
    assert from_env().name == "claude-sonnet-5-6"
    monkeypatch.setenv("ASK_PROVIDER", "deepseek")
    assert from_env().name == "deepseek-flash"
    monkeypatch.setenv("ASK_MODEL", "deepseek-v4-pro")
    assert from_env().name == "deepseek-v4-pro"
    monkeypatch.setenv("ASK_MODEL", "no-price")
    with pytest.raises(ValueError, match="no price"):
        from_env()


# --- the endpoint -----------------------------------------------------------


def test_off_without_a_provider():
    client = TestClient(create_app())
    assert client.get("/api/ask").json()["available"] is False
    assert client.post("/api/ask", json={"question": QUESTION}).status_code == 503


def test_the_endpoint_answers_and_limits_each_visitor(monkeypatch):
    provider = Provider(_call(*LOOKUP), _say(f"[200]({NOTICE})"))
    client = _client(monkeypatch, provider)
    got = client.post("/api/ask", json={"question": QUESTION}).json()
    assert got["answered"] and got["sources"] == [{"url": NOTICE, "label": "200"}]
    codes = [client.post("/api/ask", json={"question": QUESTION}).status_code
             for _ in range(ratelimit.ASK_PER_MINUTE)]
    assert codes == [200] * (ratelimit.ASK_PER_MINUTE - 1) + [429]


def test_a_busy_reply_does_not_count_against_the_visitor(monkeypatch):
    client = _client(monkeypatch, Provider(_say("CANNOT ANSWER: no")))
    monkeypatch.setattr(ask_route, "_running", threading.BoundedSemaphore(1))
    with ask_route._running:
        for _ in range(ratelimit.ASK_PER_MINUTE + 1):
            assert client.post("/api/ask", json={"question": QUESTION}).status_code == 503
    assert client.post("/api/ask", json={"question": QUESTION}).status_code == 200


def test_an_ipv6_visitor_is_counted_by_network():
    def guard(host):
        ratelimit.guard_ask(Request({"type": "http", "client": (host, 1)}))

    for n in range(ratelimit.ASK_PER_MINUTE):
        guard(f"2001:db8::{n + 1}")
    with pytest.raises(HTTPException):
        guard("2001:db8::ffff")
    guard("2001:db8:0:1::1")


def test_a_question_has_a_length_limit(monkeypatch):
    client = _client(monkeypatch, Provider(_say("x")))
    assert client.post("/api/ask", json={"question": "x" * 501}).status_code == 422


@pytest.mark.slow
@pytest.mark.parametrize("module", [
    "warn_v2.evidence.search", "warn_v2.ask.answer", "warn_v2.ask.tools", "warn_v2.ask.budget",
    "warn_v2.api.routes.ask", "warn_v2.observability.collector",
])
def test_each_module_can_be_imported_first(module):
    """The API, the questions and the evidence search import each other (#631)."""
    subprocess.run([sys.executable, "-c", f"import {module}"], check=True, timeout=60)
