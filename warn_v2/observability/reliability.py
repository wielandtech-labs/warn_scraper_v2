"""The reliability targets on /status, and how we do against them.

Measured over the last 28 days (docs/reliability.md says why these three):

- ``availability``: requests not answered with a 5xx, as Traefik saw them, so a
  pod that is down counts too;
- ``latency``: requests answered within ``LATENCY_SECONDS``, from the same place;
- ``freshness``: the share of time in which a state's source had been checked
  successfully in the last ``CHECK_HOURS``, averaged over the states. A new notice
  appears with the next such check, so this is the part of the delay that is ours.
  How late a state publishes is not.

The first two come from Prometheus and are None without ``PROMETHEUS_URL`` and
``TRAEFIK_SERVICE``, or when it doesn't answer: an unknown is shown as unknown.
"""
from __future__ import annotations

import logging
import math
import os
import threading
import time
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from warn_v2.db.models import SCRAPER_SUCCESS_STATUSES, ScraperRun

log = logging.getLogger(__name__)

WINDOW_DAYS = 28
LATENCY_SECONDS = 1.0  # must be a bucket of Traefik's duration histogram
CHECK_HOURS = 26  # scrapes are daily; two hours for a run's own length
TARGETS = {"availability": 0.999, "latency": 0.95, "freshness": 0.95}

_CACHE_SECONDS = 600
_RETRY_SECONDS = 60  # after Prometheus failed
_cache: tuple[float, dict[str, float | None]] | None = None
_lock = threading.Lock()


def measure(session: Session) -> dict[str, float | None]:
    """Each target's current value, from 0 to 1. Kept for some minutes."""
    global _cache
    # While one request refreshes, the others get the last values: a Prometheus
    # that hangs must not hold up a server thread for each of them.
    last = _cache
    if not _lock.acquire(blocking=last is None):
        assert last is not None
        return last[1]
    try:
        if _cache is None or time.monotonic() > _cache[0]:
            requests = _requests()
            keep = _RETRY_SECONDS if None in requests.values() else _CACHE_SECONDS
            values = {**requests, "freshness": _freshness(session, datetime.now(UTC))}
            _cache = (time.monotonic() + keep, values)
        return _cache[1]
    finally:
        _lock.release()


def clear_cache() -> None:
    global _cache
    _cache = None


def _requests() -> dict[str, float | None]:
    url, service = os.environ.get("PROMETHEUS_URL"), os.environ.get("TRAEFIK_SERVICE")
    if not url or not service:
        return {"availability": None, "latency": None}
    all_of_them = f'sum(increase(traefik_service_requests_total{{service="{service}"}}[28d]))'
    failed = (f'(sum(increase(traefik_service_requests_total{{service="{service}",'
              'code=~"5.."}[28d])) or vector(0))')
    timed = "traefik_service_request_duration_seconds"
    return {
        "availability": _query(url, f"1 - {failed} / {all_of_them}"),
        "latency": _query(
            url,
            f'sum(increase({timed}_bucket{{service="{service}",le="{LATENCY_SECONDS}"}}[28d]))'
            f' / sum(increase({timed}_count{{service="{service}"}}[28d]))'),
    }


def _query(url: str, query: str) -> float | None:
    try:
        r = httpx.get(f"{url.rstrip('/')}/api/v1/query", params={"query": query}, timeout=5)
        r.raise_for_status()
        result = r.json()["data"]["result"]
        value = float(result[0]["value"][1]) if result else math.nan
    except (httpx.HTTPError, KeyError, ValueError) as e:
        log.warning("reliability: Prometheus query failed: %s", e)
        return None
    return value if math.isfinite(value) else None  # NaN: no requests at all


def _freshness(session: Session, now: datetime) -> float | None:
    start = now - timedelta(days=WINDOW_DAYS)
    good = ScraperRun.status.in_(SCRAPER_SUCCESS_STATUSES)
    checks: dict[str, list[datetime]] = {}
    before = (
        select(ScraperRun.state, func.max(ScraperRun.started_at))
        .where(good, ScraperRun.started_at < start)
        .group_by(ScraperRun.state)
    )
    within = (
        select(ScraperRun.state, ScraperRun.started_at)
        .where(good, ScraperRun.started_at >= start)
        .order_by(ScraperRun.started_at)
    )
    for query in (before, within):
        for state, at in session.execute(query):
            # SQLite returns naive UTC datetimes.
            checks.setdefault(state, []).append(at if at.tzinfo else at.replace(tzinfo=UTC))
    shares = [_fresh_share(times, start, now) for times in checks.values()]
    return sum(shares) / len(shares) if shares else None


def _fresh_share(checks: Iterable[datetime], start: datetime, now: datetime) -> float:
    """Of the time from ``start`` (or the first check, if later) until ``now``, the
    part that lies within CHECK_HOURS after a check. ``checks`` is in order."""
    times = list(checks)
    begin = max(start, times[0])
    fresh = timedelta()
    for at, following in zip(times, [*times[1:], now], strict=True):
        until = min(at + timedelta(hours=CHECK_HOURS), following)
        fresh += max(until - max(at, begin), timedelta())
    return fresh / (now - begin) if now > begin else 1.0
