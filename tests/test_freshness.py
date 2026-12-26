"""Stale-scraper detection: silence math, link extraction, source-change
tracking, drift timing, and its collector / API / CLI surfaces."""
from __future__ import annotations

import json
import math
from datetime import UTC, date, datetime, timedelta

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from warn_v2.db.models import Notice, SourceCheck
from warn_v2.observability import freshness as fr
from warn_v2.observability.freshness import (
    PageSnapshot,
    apply_check,
    compute_freshness,
    extract_data_links,
    is_drift,
    silence_probability,
)

NOW = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
_seq = 0


def _notice(
    db: Session,
    state: str,
    notice_date: date | None,
    scraped_at: datetime,
    superseded: bool = False,
) -> None:
    global _seq
    _seq += 1
    db.add(
        Notice(
            notice_id=f"n{_seq}",
            state=state,
            employer=f"E{_seq}",
            notice_date=notice_date,
            scraped_at=scraped_at,
            is_superseded=superseded,
        )
    )


def _by_state(db: Session, now: datetime = NOW) -> dict[str, fr.StateFreshness]:
    db.flush()
    return {r.state: r for r in compute_freshness(db, now)}


# --------------------------------------------------------------------------
# Silence math
# --------------------------------------------------------------------------


def test_silence_probability_formula() -> None:
    assert silence_probability(40, 44) == pytest.approx(math.exp(-40 / 365 * 44))
    assert silence_probability(0, 500) == 1.0
    assert silence_probability(100, -3) == 1.0  # clock skew never flags


@pytest.mark.parametrize(
    ("n", "age", "expect"),
    [(40, 44, 0.00805), (127, 36, 3.5e-5), (73, 37, 6.1e-4), (61, 36, 0.00244)],
)
def test_backtest_2026_12_12_states_flag(n: int, age: int, expect: float) -> None:
    # KY, IL, MI, WI as they stood before the 2026-12-12 fixes.
    p = silence_probability(n, age)
    assert p == pytest.approx(expect, rel=0.02)
    assert p < fr.SILENCE_THRESHOLD


def test_batched_postings_do_not_flag() -> None:
    # CA, 2026-12: ~1,480 notices a year, posted in batches 1-5 days apart, and
    # 13 days apart over Thanksgiving. It paged after a 4-day Christmas gap.
    assert silence_probability(1481, 4) > 0.1
    assert silence_probability(1481, 13) > fr.SILENCE_THRESHOLD
    # Still caught within weeks (CA's 2026 freeze ran three months).
    assert silence_probability(1481, 17) < fr.SILENCE_THRESHOLD
    assert silence_probability(1481, 25) < 0.001


def test_posting_cap_leaves_lower_volume_states_alone() -> None:
    cap = fr.MAX_POSTINGS_PER_YEAR
    assert silence_probability(cap, 10) == pytest.approx(math.exp(-cap / 365 * 10))
    assert silence_probability(cap + 1, 10) == silence_probability(cap, 10)


def test_low_volume_state_does_not_flag() -> None:
    assert silence_probability(5, 120) > fr.SILENCE_THRESHOLD


def test_baseline_window_is_the_year_before_newest_notice(db: Session) -> None:
    newest = date(2026, 10, 1)
    _notice(db, "KY", newest, NOW - timedelta(days=44))
    for d in range(40):  # 40 notices in the year before the newest
        _notice(db, "KY", newest - timedelta(days=1 + d * 9), NOW - timedelta(days=60))
    _notice(db, "KY", newest - timedelta(days=400), NOW - timedelta(days=60))  # too old
    rec = _by_state(db)["KY"]
    assert rec.newest_notice_date == newest
    assert rec.baseline_n == 40  # the newest itself and the >365d one excluded
    assert rec.age_days == pytest.approx(44)
    assert rec.p_silence == pytest.approx(math.exp(-40 / 365 * 44))
    assert rec.silent


def test_first_seen_semantics(db: Session) -> None:
    # NY-style posting lag: newest notice_date is old, but a notice landed
    # yesterday, so the state is alive.
    _notice(db, "NY", date(2026, 10, 1), NOW - timedelta(days=1))
    for d in range(200):
        _notice(db, "NY", date(2026, 9, 30) - timedelta(days=d), NOW - timedelta(days=90))
    rec = _by_state(db)["NY"]
    assert rec.last_new_seen == NOW - timedelta(days=1)
    assert not rec.silent


def test_old_backfill_does_not_reset_first_seen(db: Session) -> None:
    for d in range(100):
        _notice(db, "IL", date(2026, 10, 1) - timedelta(days=d), NOW - timedelta(days=40))
    # A backfill of 2019 rows lands today: must not count as a new notice.
    _notice(db, "IL", date(2019, 5, 1), NOW - timedelta(hours=1))
    rec = _by_state(db)["IL"]
    assert rec.last_new_seen == NOW - timedelta(days=40)
    assert rec.silent


def test_superseded_notices_excluded(db: Session) -> None:
    for d in range(100):
        _notice(db, "MI", date(2026, 10, 1) - timedelta(days=d), NOW - timedelta(days=40))
    _notice(db, "MI", date(2026, 12, 1), NOW - timedelta(hours=2), superseded=True)
    rec = _by_state(db)["MI"]
    assert rec.newest_notice_date == date(2026, 10, 1)
    assert rec.last_new_seen == NOW - timedelta(days=40)
    assert rec.silent


def test_nothing_within_a_year_falls_back_to_newest_date(db: Session) -> None:
    _notice(db, "ND", date(2025, 1, 10), NOW - timedelta(days=5))
    rec = _by_state(db)["ND"]
    assert rec.last_new_seen == datetime(2025, 1, 10, tzinfo=UTC)
    assert rec.baseline_n == 0
    assert rec.p_silence == 1.0


def test_flagged_states_sort_first(db: Session) -> None:
    _notice(db, "AK", date(2026, 12, 1), NOW - timedelta(days=1))
    for d in range(100):
        _notice(db, "ZZ", date(2026, 10, 1) - timedelta(days=d), NOW - timedelta(days=40))
    db.flush()
    assert [r.state for r in compute_freshness(db, NOW)] == ["ZZ", "AK"]


# --------------------------------------------------------------------------
# Link extraction
# --------------------------------------------------------------------------

_PAGE = """
<html><body>
  <a href="/sites/files/2026-10/Warn%20Report%20%281%29.xlsx">current</a>
  <a href="https://dws.nm.gov/Portals/0/2026_WARN.pdf">nm</a>
  <a href="files/old.CSV">relative</a>
  <a href="/download.ashx?id=7&f=report.xls">query kept</a>
  <a href="/report.pdf#page=2">fragment dropped</a>
  <a href="/_layouts/download.aspx?SourceUrl=/DL/Nov_2026_WARN.xlsx">il</a>
  <a href="/about">not data</a>
  <a href="/pdf-guide.html">not data</a>
  <a href="mailto:x@example.gov">mail</a>
  <a href="javascript:void(0)">js</a>
  <a href="/sites/files/2026-10/Warn%20Report%20%281%29.xlsx">duplicate</a>
</body></html>
"""


def test_extract_data_links() -> None:
    links = extract_data_links(_PAGE, "https://dlt.ri.gov/employers/warn/")
    assert links == sorted(
        [
            "https://dlt.ri.gov/sites/files/2026-10/Warn%20Report%20%281%29.xlsx",
            "https://dws.nm.gov/Portals/0/2026_WARN.pdf",
            "https://dlt.ri.gov/employers/warn/files/old.CSV",
            "https://dlt.ri.gov/download.ashx?id=7&f=report.xls",
            "https://dlt.ri.gov/report.pdf",
            "https://dlt.ri.gov/_layouts/download.aspx?SourceUrl=/DL/Nov_2026_WARN.xlsx",
        ]
    )


def test_extract_honours_base_tag() -> None:
    html = '<html><head><base href="https://cdn.example.gov/x/"></head>' \
           '<body><a href="a.pdf">a</a></body></html>'
    assert extract_data_links(html, "https://example.gov/") == ["https://cdn.example.gov/x/a.pdf"]


# --------------------------------------------------------------------------
# Change detection
# --------------------------------------------------------------------------

_URL = "https://dwd.wisconsin.gov/dislocatedworker/warn/"


def _snap(final: str = _URL, links: tuple[str, ...] = ("https://x/a.pdf",)) -> PageSnapshot:
    return PageSnapshot(final_url=final, links=list(links))


def test_first_check_is_a_baseline_not_a_change() -> None:
    row = apply_check(None, "WI", _URL, _snap(), None, NOW)
    assert row.changed_at is None
    assert row.added_links is None
    assert json.loads(row.links) == ["https://x/a.pdf"]
    assert row.final_url == _URL
    assert row.checked_at == NOW


def test_unchanged_page_keeps_changed_at() -> None:
    row = apply_check(None, "WI", _URL, _snap(), None, NOW)
    row = apply_check(row, "WI", _URL, _snap(), None, NOW + timedelta(days=1))
    assert row.changed_at is None
    assert row.checked_at == NOW + timedelta(days=1)


def test_link_added_is_a_change() -> None:
    row = apply_check(None, "RI", _URL, _snap(), None, NOW)
    later = NOW + timedelta(days=1)
    row = apply_check(row, "RI", _URL, _snap(links=("https://x/a.pdf", "https://x/b.xlsx")),
                      None, later)
    assert row.changed_at == later
    assert json.loads(row.added_links) == ["https://x/b.xlsx"]
    # The next, identical check keeps the change and what it added.
    row = apply_check(row, "RI", _URL, _snap(links=("https://x/a.pdf", "https://x/b.xlsx")),
                      None, later + timedelta(days=1))
    assert row.changed_at == later
    assert json.loads(row.added_links) == ["https://x/b.xlsx"]


def test_redirect_change_is_a_change() -> None:
    row = apply_check(None, "WI", _URL, _snap(), None, NOW)
    later = NOW + timedelta(days=1)
    moved = "https://dwd.wisconsin.gov/dislocatedworker/layoff-notices"
    row = apply_check(row, "WI", _URL, _snap(final=moved), None, later)
    assert row.changed_at == later
    assert row.final_url == moved
    assert json.loads(row.added_links) == []


def test_fetch_error_keeps_stored_snapshot() -> None:
    row = apply_check(None, "NM", _URL, _snap(), None, NOW)
    later = NOW + timedelta(days=1)
    row = apply_check(row, "NM", _URL, None, "ConnectTimeout: boom", later)
    assert row.last_error == "ConnectTimeout: boom"
    assert row.final_url == _URL
    assert json.loads(row.links) == ["https://x/a.pdf"]
    assert row.changed_at is None
    # A later success clears the error without registering a change.
    row = apply_check(row, "NM", _URL, _snap(), None, later + timedelta(days=1))
    assert row.last_error is None
    assert row.changed_at is None


def test_error_before_any_baseline_then_first_success_is_baseline() -> None:
    row = apply_check(None, "KY", _URL, None, "HTTP 401", NOW)
    assert row.links_hash is None and row.last_error == "HTTP 401"
    row = apply_check(row, "KY", _URL, _snap(), None, NOW + timedelta(days=1))
    assert row.changed_at is None and row.links_hash is not None


def test_links_vanishing_is_treated_as_an_error() -> None:
    # Bot-challenge pages come back 200 with no links; don't flap changed_at.
    row = apply_check(None, "MO", _URL, _snap(), None, NOW)
    row = apply_check(row, "MO", _URL, _snap(links=()), None, NOW + timedelta(days=1))
    assert row.changed_at is None
    assert "no data links" in row.last_error
    assert json.loads(row.links) == ["https://x/a.pdf"]


def test_changed_landing_url_rebaselines() -> None:
    row = apply_check(None, "TX", "https://x/2026", _snap(final="https://x/2026"), None, NOW)
    row = apply_check(row, "TX", "https://x/2027", _snap(final="https://x/2027"), None,
                      NOW + timedelta(days=1))
    assert row.changed_at is None
    assert row.landing_url == "https://x/2027"


def test_check_sources_records_each_state(db: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    class _S:
        def __init__(self, url: str, landing: str | None = None) -> None:
            self.source_url = url
            if landing:
                self.landing_url = landing

    scrapers = {"RI": _S("https://ri/page"), "ND": _S("https://nd/data.pdf", "https://nd/page")}
    monkeypatch.setattr("warn_v2.scrapers.registry.get_scraper", lambda s: scrapers[s])

    def fetch(url: str) -> PageSnapshot:
        if url == "https://nd/page":
            raise RuntimeError("HTTP 404 from https://nd/page")
        return PageSnapshot(final_url=url, links=["https://ri/a.xlsx"])

    rows = fr.check_sources(db, ["RI", "ND"], fetch=fetch, now=NOW)
    assert {r.state for r in rows} == {"RI", "ND"}
    stored = {r.state: r for r in db.query(SourceCheck)}
    assert stored["RI"].links_hash and stored["RI"].last_error is None
    assert stored["ND"].landing_url == "https://nd/page"  # landing_url wins
    assert stored["ND"].last_error.startswith("RuntimeError: HTTP 404")


# --------------------------------------------------------------------------
# Drift timing
# --------------------------------------------------------------------------


def test_drift_timing() -> None:
    seen = NOW - timedelta(days=30)
    changed = NOW - timedelta(days=10)
    assert is_drift(changed, seen, NOW)
    assert not is_drift(None, seen, NOW)
    # Changed before we last gained a notice: the scraper picked it up.
    assert not is_drift(seen - timedelta(days=1), seen, NOW)
    # Too recent: tonight's scrape hasn't had its chance yet.
    assert not is_drift(NOW - timedelta(hours=35), seen, NOW)
    assert is_drift(NOW - timedelta(hours=37), seen, NOW)
    assert is_drift(changed, None, NOW)


def test_drift_in_compute_freshness(db: Session) -> None:
    _notice(db, "RI", date(2026, 8, 1), NOW - timedelta(days=60))
    db.add(SourceCheck(
        state="RI", landing_url="https://ri/page", final_url="https://ri/page",
        links_hash="h", links="[]", checked_at=NOW,
        changed_at=NOW - timedelta(days=20),
        added_links=json.dumps(["https://ri/files/2026-10/Warn%20Report%20%281%29.xlsx"]),
    ))
    rec = _by_state(db)["RI"]
    assert not rec.silent  # one notice a year: silence can't see it
    assert rec.drift and rec.flagged
    assert rec.added_links == ["https://ri/files/2026-10/Warn%20Report%20%281%29.xlsx"]
    assert rec.source_final_url == "https://ri/page"


# --------------------------------------------------------------------------
# Surfaces: collector, API, CLI
# --------------------------------------------------------------------------


def _seed_silent_and_drift(db: Session) -> None:
    now = datetime.now(UTC)
    today = now.date()
    for d in range(100):
        _notice(db, "IL", today - timedelta(days=60 + d), now - timedelta(days=40))
    _notice(db, "TX", today - timedelta(days=1), now - timedelta(hours=3))
    db.add(SourceCheck(
        state="RI", landing_url="https://ri/page", final_url="https://ri/new",
        links_hash="h", links="[]", checked_at=now, changed_at=now - timedelta(days=3),
        last_error="x" * 1000,
    ))
    db.commit()


def test_collector_emits_freshness_gauges(db: Session) -> None:
    from warn_v2.observability.collector import WarnCollector

    _seed_silent_and_drift(db)
    fams = {f.name: f for f in WarnCollector().collect()}
    silence = {s.labels["state"]: s.value for s in fams["warn_state_silence_probability"].samples}
    assert silence["IL"] < 0.001 and silence["TX"] > 0.5
    assert "RI" not in silence  # no notices, no silence sample
    last_new = fams["warn_state_last_new_notice_timestamp_seconds"].samples
    assert {s.labels["state"] for s in last_new} == {"IL", "TX"}
    drift = {s.labels["state"]: s.value for s in fams["warn_source_drift"].samples}
    assert drift == {"IL": 0.0, "RI": 1.0, "TX": 0.0}


def test_api_freshness(db: Session) -> None:
    from warn_v2.api import app
    from warn_v2.api.deps import get_db

    _seed_silent_and_drift(db)
    app.dependency_overrides[get_db] = lambda: db
    try:
        resp = TestClient(app).get("/api/freshness")
    finally:
        app.dependency_overrides.clear()
    assert resp.status_code == 200
    body = resp.json()
    assert [r["state"] for r in body][:2] == ["IL", "RI"]  # flagged first
    assert set(body[0]) == {
        "state", "newest_notice_date", "last_new_seen", "age_days", "baseline_n",
        "p_silence", "silent", "source_changed_at", "source_final_url", "added_links",
        "last_check_error", "drift",
    }
    il, ri = body[0], body[1]
    assert il["silent"] and il["baseline_n"] > 0
    date.fromisoformat(il["newest_notice_date"])
    datetime.fromisoformat(il["last_new_seen"])
    assert ri["drift"] and ri["source_final_url"] == "https://ri/new"
    assert len(ri["last_check_error"]) <= 200


def test_cli_freshness(db: Session) -> None:
    from warn_v2 import cli

    _seed_silent_and_drift(db)
    out = CliRunner().invoke(cli.main, ["freshness"])
    assert out.exit_code == 0, out.output
    lines = out.output.splitlines()
    assert lines[0].startswith("! IL") and "SILENT" in lines[0]
    assert lines[1].startswith("! RI") and "DRIFT" in lines[1]
    assert lines[2].startswith("  TX")
    js = CliRunner().invoke(cli.main, ["freshness", "--json"])
    assert [r["state"] for r in json.loads(js.output)][:2] == ["IL", "RI"]


def test_extract_ignores_cache_busters() -> None:
    html = '<a href="/f/2026_WARN.pdf?ver=2026-12-01-abc">x</a><a href="/g.pdf?id=7&v=9">y</a>'
    assert fr.extract_data_links(html, "https://s/") == [
        "https://s/f/2026_WARN.pdf",
        "https://s/g.pdf?id=7",
    ]


def test_landing_url_ignores_source_url_reassigned_by_fetch() -> None:
    class _S:
        source_url = "https://nm/page"

    s = _S()
    s.source_url = "https://nm/2026_WARN.pdf"  # what NM's fetch() does
    assert fr.landing_url_for(s) == "https://nm/page"


def test_future_dated_notice_does_not_disable_silence(db: Session) -> None:
    old = NOW - timedelta(days=40)
    for i in range(120):
        _notice(db, "XX", date(2026, 10, 1) - timedelta(days=i * 3), old)
    _notice(db, "XX", date(2062, 3, 1), old)  # a typo'd year
    rec = _by_state(db)["XX"]
    assert rec.baseline_n >= 90 and rec.silent


def test_low_volume_gap_floor_flags() -> None:
    assert fr._past_gap_floor(5, 220)       # 3 * 73d typical gap = 219d
    assert not fr._past_gap_floor(5, 200)
    assert fr._past_gap_floor(200, 61)      # 60-day floor


def test_same_night_ingest_is_not_drift() -> None:
    changed = NOW - timedelta(days=3)
    assert not fr.is_drift(changed, changed - timedelta(minutes=20), NOW)
    assert fr.is_drift(changed, changed - timedelta(days=2), NOW)
