"""The targets on /status (w_homelab#2930)."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from warn_v2.api import create_app
from warn_v2.db.models import ScraperRun
from warn_v2.observability import reliability

NOW = datetime(2027, 1, 2, 12, tzinfo=UTC)


def _run(state: str, hours_ago: float, status: str = "ok") -> ScraperRun:
    return ScraperRun(state=state, started_at=NOW - timedelta(hours=hours_ago), status=status)


def _daily(state: str, until_hours_ago: int = 0) -> list[ScraperRun]:
    return [_run(state, h) for h in range(until_hours_ago, 31 * 24, 24)]


def test_a_state_checked_daily_is_always_fresh(db: Session) -> None:
    db.add_all(_daily("CA"))
    db.commit()
    assert reliability._freshness(db, NOW) == 1.0


def test_a_state_that_stopped_working_keeps_counting(db: Session) -> None:
    """Its gap has no end yet, and failed runs or backfills don't close it."""
    db.add_all(_daily("CA") + _daily("MS", until_hours_ago=14 * 24 + 26))
    db.add_all([_run("MS", 30, "fetch_failed"), _run("MS", 20, "backfill_ok")])
    db.commit()
    assert reliability._freshness(db, NOW) == pytest.approx((1 + 0.5) / 2)


def test_a_state_down_since_before_the_window_scores_zero(db: Session) -> None:
    db.add(_run("MS", 40 * 24))
    db.commit()
    assert reliability._freshness(db, NOW) == 0


def test_a_new_state_counts_from_its_first_check(db: Session) -> None:
    db.add_all([_run("WY", 52)])
    db.commit()
    assert reliability._freshness(db, NOW) == pytest.approx(0.5)


def _targets(client: TestClient) -> dict[str, Any]:
    return {t["name"]: t["value"] for t in client.get("/api/reliability").json()["targets"]}


@pytest.fixture
def prometheus(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("PROMETHEUS_URL", "http://prom.test")
    monkeypatch.setenv("TRAEFIK_SERVICE", "warn@kubernetes")
    with respx.mock:
        yield respx.get(url__startswith="http://prom.test/api/v1/query")


def _answer(value: str) -> httpx.Response:
    return httpx.Response(200, json={"data": {"result": [{"value": [0, value]}]}})


def test_values_come_from_prometheus_once(db: Session, prometheus: Any) -> None:
    prometheus.mock(side_effect=[_answer("0.9998"), _answer("0.96")])
    client = TestClient(create_app())
    for _ in range(2):
        assert _targets(client) == {"availability": 0.9998, "latency": 0.96, "freshness": None}
    assert prometheus.call_count == 2
    asked = prometheus.calls[1].request.url.params["query"]
    assert 'le="1.0"' in asked and 'service="warn@kubernetes"' in asked


def test_a_refresh_does_not_hold_up_the_others(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    last = {"availability": 0.5, "latency": 0.5, "freshness": 0.5}
    monkeypatch.setattr(reliability, "_cache", (0.0, last))  # long expired
    with reliability._lock:  # another request is asking Prometheus
        assert reliability.measure(db) == last


@pytest.mark.parametrize("answer", [
    httpx.Response(503), _answer("NaN"), httpx.Response(200, json={"data": {"result": []}}),
    httpx.Response(200, text="<html>"),
])
def test_an_unknown_is_shown_as_unknown(
    db: Session, prometheus: Any, answer: httpx.Response
) -> None:
    prometheus.mock(return_value=answer)
    assert _targets(TestClient(create_app()))["availability"] is None
