"""OpenTelemetry traces: API requests, CLI jobs, scrapes, SQL and model calls.

Off unless ``OTEL_EXPORTER_OTLP_ENDPOINT`` is set (chart: ``tracing.endpoint``).
The SDK reads the other standard ``OTEL_*`` variables itself, the sampler included.

Written by hand instead of with the FastAPI and SQLAlchemy instrumentation
packages, because of what those record: full URLs (a visitor's search text, the
tokens in confirmation links), client addresses, and exception messages, which
for a database error contain the row's values. What may go into a span here:

- a request's method, route *template* and status, never its path or query string;
- SQL with its placeholders, never the parameters;
- a model call's model, tokens, cost and outcome, never any text in or out;
- an error's class name, never its message.

For the same reason our provider is never made OpenTelemetry's global one: FastAPI,
the MCP server and the Anthropic client have tracing of their own, which starts
by itself once there is a global provider, and FastAPI's records query strings.
"""
from __future__ import annotations

import logging
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.trace import Span, SpanKind, StatusCode
from sqlalchemy import event
from sqlalchemy.engine import Engine

log = logging.getLogger(__name__)

_tracer: trace.Tracer = trace.NoOpTracer()
_provider: Any = None

# A bulk job runs thousands of statements under one span. Past this many they
# are only counted on that span, so that a trace stays small enough to store.
MAX_STATEMENTS = 100
_MAX_SQL = 2000
_PAGES = frozenset({"assets", "companies", "notices", "states"})
_UNTRACED = frozenset({"/healthz", "/metrics"})  # probes, every few seconds


def setup(service: str) -> None:
    """Start exporting, if an endpoint is set. Safe to call twice."""
    global _provider, _tracer
    if _provider is not None or not os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
        return
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    _provider = TracerProvider(resource=Resource.create({"service.name": service}))
    _provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    _tracer = _provider.get_tracer("warn_v2")


def shutdown() -> None:
    """Send what is left. A CronJob's pod ends right after its last span."""
    if _provider is not None:
        _provider.shutdown()


def failed(span: Span, why: str) -> None:
    span.set_status(StatusCode.ERROR)
    span.set_attribute("error.type", why)


@contextmanager
def span(
    name: str,
    kind: SpanKind = SpanKind.INTERNAL,
    expected: type[Exception] | tuple[type[Exception], ...] = (),
    context: Context | None = None,
    **attributes: Any,
) -> Iterator[Span]:
    """A span that marks an exception by its class name only, and one of the
    ``expected`` classes not at all."""
    with _tracer.start_as_current_span(
        name, context=context, kind=kind, attributes=attributes,
        record_exception=False, set_status_on_exception=False,
    ) as current:
        try:
            yield current
        except expected:
            raise
        except Exception as e:
            failed(current, type(e).__name__)
            raise


@contextmanager
def job(command: str) -> Iterator[None]:
    """One CLI command. Flushes at the end."""
    setup("warn-v2-job")
    try:
        with span(f"job {command}") as current:
            try:
                yield
            except SystemExit as e:  # how commands report that something failed
                if e.code not in (None, 0):
                    failed(current, "exit")
                raise
    finally:
        shutdown()


# --------------------------------------------------------------------------
# Model calls
# --------------------------------------------------------------------------


@contextmanager
def model_call(provider: str, model: str) -> Iterator[Span]:
    """Around one request to a language model. Names from OpenTelemetry's
    generative-AI conventions, where it has one."""
    with span(f"chat {model}", SpanKind.CLIENT, **{  # type: ignore[arg-type]
        "gen_ai.operation.name": "chat",
        "gen_ai.provider.name": provider,
        "gen_ai.request.model": model,
    }) as current:
        yield current


def model_result(
    current: Span, *, input_tokens: int, output_tokens: int, outcome: str, usd: float | None
) -> None:
    """``usd`` is None when we have no price for the model: then there is no cost,
    rather than a wrong one."""
    current.set_attributes({
        "gen_ai.usage.input_tokens": input_tokens,
        "gen_ai.usage.output_tokens": output_tokens,
        "warn.outcome": outcome,
    })
    if usd is not None:
        current.set_attribute("warn.cost_usd", usd)


# --------------------------------------------------------------------------
# API requests
# --------------------------------------------------------------------------


def _route(scope: Any) -> str:
    # For a router included with a prefix, FastAPI 0.170 has the whole template
    # only here; ``route.path`` lacks the prefix.
    included = scope.get("fastapi", {}).get("effective_route_context")
    if template := getattr(included or scope.get("route"), "path", None):
        return str(template)
    # The website itself has no routes. Only these names: a path can hold anything.
    section = scope["path"].split("/")[1]
    return f"/{section}/(page)" if section in _PAGES else "(page or file)"


class TracingMiddleware:
    """One root span per request. A ``traceparent`` from outside is ignored, or
    any visitor could have every request of theirs recorded."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or scope["path"] in _UNTRACED:
            await self.app(scope, receive, send)
            return
        with span("request", SpanKind.SERVER, context=Context()) as current:
            method = scope["method"]

            async def record(message: Any) -> None:
                if message["type"] == "http.response.start":
                    status = message["status"]
                    current.set_attribute("http.response.status_code", status)
                    if status >= 500:
                        failed(current, str(status))
                await send(message)

            try:
                await self.app(scope, receive, record)
            finally:
                # Known only now: the router sets it while it handles the request.
                route = _route(scope)
                current.update_name(f"{method} {route}")
                current.set_attributes({"http.request.method": method, "http.route": route})


# --------------------------------------------------------------------------
# SQL
# --------------------------------------------------------------------------


def trace_engine(engine: Engine) -> None:
    """A span per statement, but only inside a recorded one: nothing for probes,
    the metrics collector or a request that wasn't sampled."""

    @event.listens_for(engine, "before_cursor_execute")
    def before(conn: Any, cursor: Any, sql: str, params: Any, context: Any, many: bool) -> None:
        parent: Any = trace.get_current_span()
        if not parent.is_recording():
            return
        parent._warn_statements = count = getattr(parent, "_warn_statements", 0) + 1
        if count > MAX_STATEMENTS:
            parent.set_attribute("warn.db.statements", count)
            return
        context._warn_span = _tracer.start_span(
            sql.split(None, 1)[0].upper() if sql.strip() else "SQL",
            kind=SpanKind.CLIENT,
            attributes={"db.system.name": engine.dialect.name, "db.query.text": sql[:_MAX_SQL]},
            start_time=time.time_ns(),
        )

    @event.listens_for(engine, "after_cursor_execute")
    def after(conn: Any, cursor: Any, sql: str, params: Any, context: Any, many: bool) -> None:
        if current := getattr(context, "_warn_span", None):
            current.end()

    @event.listens_for(engine, "handle_error")
    def error(e: Any) -> None:
        if current := getattr(e.execution_context, "_warn_span", None):
            failed(current, type(e.original_exception).__name__)
            current.end()
