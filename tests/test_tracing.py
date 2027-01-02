"""What ends up in a trace, and what must never (w_homelab#2930)."""
from __future__ import annotations

import sys
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode
from sqlalchemy import text

from warn_v2.api import create_app
from warn_v2.ask.provider import CLAUDE, Model
from warn_v2.enrichment.agent import DEFAULT_MODEL, _AnthropicAdapter
from warn_v2.letters.models import Claude, Ollama
from warn_v2.observability import tracing
from warn_v2.pipeline.runner import run_state
from warn_v2.scrapers.base import NotModified, ScrapeFailed

SECRET = "zebra-secret"


@pytest.fixture
def spans(monkeypatch: pytest.MonkeyPatch) -> Iterator[InMemorySpanExporter]:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(tracing, "_tracer", provider.get_tracer("test"))
    yield exporter
    provider.shutdown()


@pytest.fixture
def client(db: Any, db_engine: Any, spans: InMemorySpanExporter) -> Iterator[TestClient]:
    tracing.trace_engine(db_engine)
    yield TestClient(create_app(), raise_server_exceptions=False)


def _named(spans: InMemorySpanExporter, name: str) -> ReadableSpan:
    (span,) = [s for s in spans.get_finished_spans() if s.name == name]
    return span


def _everything(spans: InMemorySpanExporter) -> str:
    return "".join(s.to_json() for s in spans.get_finished_spans())


def test_a_request_and_its_queries_are_one_trace(
    client: TestClient, spans: InMemorySpanExporter
) -> None:
    assert client.get(f"/api/notices?q={SECRET}").status_code == 200
    request = _named(spans, "GET /api/notices")
    assert request.parent is None
    assert request.attributes and request.attributes["http.response.status_code"] == 200
    queries = [s for s in spans.get_finished_spans() if s.name == "SELECT"]
    assert queries
    assert {q.parent.span_id for q in queries if q.parent} == {request.context.span_id}
    assert SECRET not in _everything(spans)


def test_a_path_is_recorded_as_its_template(
    client: TestClient, spans: InMemorySpanExporter
) -> None:
    client.get(f"/api/notices/{SECRET}")
    client.get(f"/{SECRET}")
    client.get(f"/companies/{SECRET}")
    assert SECRET not in _everything(spans)
    _named(spans, "GET /api/notices/{notice_id}")
    _named(spans, "GET /companies/(page)")


def test_probes_leave_no_trace(client: TestClient, spans: InMemorySpanExporter) -> None:
    client.get("/healthz")
    client.get("/metrics")
    assert not spans.get_finished_spans()


def test_a_failed_query_shows_its_class_and_no_values(
    db_engine: Any, spans: InMemorySpanExporter
) -> None:
    tracing.trace_engine(db_engine)
    with pytest.raises(Exception), tracing.span("outer"), db_engine.connect() as conn:  # noqa: B017
        conn.execute(text("SELECT * FROM missing WHERE x = :x"), {"x": SECRET})
    assert _named(spans, "SELECT").status.status_code is StatusCode.ERROR
    assert _named(spans, "outer").attributes == {"error.type": "OperationalError"}
    assert SECRET not in _everything(spans)


def test_a_bulk_job_keeps_its_trace_small(db_engine: Any, spans: InMemorySpanExporter) -> None:
    tracing.trace_engine(db_engine)
    with tracing.span("bulk"), db_engine.connect() as conn:
        for _ in range(tracing.MAX_STATEMENTS + 5):
            conn.execute(text("SELECT 1"))
    finished = spans.get_finished_spans()
    assert len([s for s in finished if s.name == "SELECT"]) == tracing.MAX_STATEMENTS
    assert _named(spans, "bulk").attributes == {
        "warn.db.statements": tracing.MAX_STATEMENTS + 5}


class _Scraper:
    state = "ca"

    def __init__(self, error: Exception) -> None:
        self._error = error

    def fetch(self) -> bytes:
        raise self._error


@pytest.mark.parametrize(("error", "outcome", "status"), [
    (NotModified("same"), "not_modified", StatusCode.UNSET),
    (ScrapeFailed("HTTP 503"), "fetch_failed", StatusCode.ERROR),
])
def test_a_scrape_is_one_trace(
    db: Any, spans: InMemorySpanExporter, error: Exception, outcome: str, status: StatusCode
) -> None:
    run_state(_Scraper(error))  # type: ignore[arg-type]
    scrape = _named(spans, "scrape CA")
    fetch = _named(spans, "fetch")
    assert scrape.attributes and scrape.attributes["warn.outcome"] == outcome
    assert fetch.parent and fetch.parent.span_id == scrape.context.span_id
    assert scrape.status.status_code is status
    assert fetch.status.status_code is status


def _usage(**extra: Any) -> SimpleNamespace:
    return SimpleNamespace(**({
        "input_tokens": 1000, "output_tokens": 100, "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 0, "server_tool_use": None} | extra))


def _anthropic(usage: SimpleNamespace, model: str) -> Any:
    def create(**_: Any) -> Any:
        return SimpleNamespace(
            usage=usage, stop_reason="end_turn", model=model,
            content=[SimpleNamespace(type="text", text=SECRET)])

    messages = SimpleNamespace(create=create)
    client = SimpleNamespace(messages=messages, beta=SimpleNamespace(messages=messages))
    client.with_options = lambda **_: client
    return client


def test_model_calls_record_tokens_cost_and_outcome_but_no_text(
    spans: InMemorySpanExporter,
) -> None:
    asking = [{"role": "user", "content": SECRET}]
    Model(CLAUDE, CLAUDE.model, _anthropic(_usage(), CLAUDE.model)).send(
        timeout=1, max_tokens=5, messages=asking)
    searched = _usage(server_tool_use=SimpleNamespace(web_search_requests=2))
    _AnthropicAdapter(_anthropic(searched, DEFAULT_MODEL)).create(
        system=SECRET, model=DEFAULT_MODEL, messages=asking)
    Claude("claude-unpriced", _anthropic(_usage(), "claude-unpriced")).read(SECRET, "CA")
    with respx.mock:
        respx.post("http://gpu/api/chat").mock(return_value=httpx.Response(200, json={
            "message": {"content": SECRET}, "done_reason": "stop",
            "prompt_eval_count": 1000, "eval_count": 100}))
        Ollama("http://gpu", "qwen").read(SECRET, "CA")

    found = [dict(s.attributes or {}) for s in spans.get_finished_spans()]
    assert [a["gen_ai.usage.input_tokens"] for a in found] == [1000] * 4
    assert [a["gen_ai.usage.output_tokens"] for a in found] == [100] * 4
    assert [a["warn.outcome"] for a in found] == ["end_turn"] * 3 + ["stop"]
    assert [a.get("warn.cost_usd") for a in found] == [0.003, pytest.approx(0.0215), None, 0]
    assert SECRET not in _everything(spans)


def test_only_our_spans_are_sent(
    db: Any, db_engine: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FastAPI 0.170 traces by itself once there is a global provider, and records
    url.query. Through the real setup(), which the ``spans`` fixture goes around."""
    from opentelemetry.exporter.otlp.proto.http import trace_exporter

    exporter = InMemorySpanExporter()
    monkeypatch.setattr(trace_exporter, "OTLPSpanExporter", lambda: exporter)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://tempo.test")
    monkeypatch.setattr(tracing, "_provider", None)
    monkeypatch.setattr(tracing, "_tracer", tracing._tracer)
    tracing.trace_engine(db_engine)
    with TestClient(create_app()) as client:
        outside = {"traceparent": "00-" + "a" * 32 + "-" + "b" * 16 + "-01"}
        client.get(f"/api/notices?employer={SECRET}", headers=outside)
        client.get("/healthz")
    names = {s.name for s in exporter.get_finished_spans()}
    assert names == {"GET /api/notices", "SELECT"}
    assert _named(exporter, "GET /api/notices").parent is None
    assert SECRET not in _everything(exporter)


def test_no_endpoint_means_no_exporter(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.setattr(tracing, "_provider", None)
    tracing.setup("x")
    assert tracing._provider is None


def test_a_job_that_exits_with_1_is_marked_and_flushed(
    monkeypatch: pytest.MonkeyPatch, spans: InMemorySpanExporter
) -> None:
    """Commands end with sys.exit(1) when a state failed."""
    from click.testing import CliRunner

    from warn_v2.cli import main

    ended: list[bool] = []
    monkeypatch.setattr(tracing, "shutdown", lambda: ended.append(True))

    @main.command("exits")
    def exits() -> None:
        sys.exit(1)

    try:
        assert CliRunner().invoke(main, ["exits"]).exit_code == 1
    finally:
        del main.commands["exits"]
    assert ended == [True]
    assert _named(spans, "job exits").status.status_code is StatusCode.ERROR
