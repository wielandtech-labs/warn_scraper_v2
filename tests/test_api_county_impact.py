"""Tests for /stats/county-impact and the county employment reference data."""
from __future__ import annotations

from datetime import date

import pytest
from fastapi.testclient import TestClient

from warn_v2.db.models import CountyEmployment, Location, Notice
from warn_v2.geo import county_employment
from warn_v2.pipeline.county_impact import assign_county_employment
from warn_v2.scripts import fetch_county_employment
from warn_v2.scripts.fetch_county_employment import (
    NotPublished,
    _county_total_lines,
    _parse_gazetteer,
    _parse_qcew,
)


@pytest.fixture()
def api_client(db):
    from warn_v2.api import app
    from warn_v2.api.deps import get_db

    def _override():
        yield db

    app.dependency_overrides[get_db] = _override
    client = TestClient(app, raise_server_exceptions=True)
    yield client
    app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def _fixed_today(monkeypatch):
    """Pin the default 12-month window so tests don't depend on the wall clock."""
    from warn_v2.api.routes import stats

    monkeypatch.setattr(stats, "_today", lambda: date(2026, 7, 1))


@pytest.fixture()
def jobs(monkeypatch):
    """Replace the bundled history with a small fake one."""
    history = {
        "KS|sedgwick": {2008: 160_000, 2025: 200_000},
        "KS|riley": {2025: 30_000},
        "TX|loving": {2025: 500},
    }
    monkeypatch.setattr(county_employment, "bundled", lambda: history)


def _notice(
    db,
    *,
    state: str,
    county: str | None,
    layoff_count: int | None,
    employer: str = "Acme",
    notice_date: date = date(2026, 3, 1),
    is_superseded: bool = False,
) -> Notice:
    loc = Location(state=state, county=county)
    db.add(loc)
    db.flush()
    nid = f"test_{state}_{county}_{notice_date}_{employer}_{layoff_count}"
    n = Notice(
        notice_id=nid,
        state=state,
        employer=employer,
        notice_date=notice_date,
        layoff_count=layoff_count,
        location_id=loc.id,
        is_superseded=is_superseded,
    )
    db.add(n)
    db.flush()
    return n


# ---------------------------------------------------------------------------
# /stats/county-impact
# ---------------------------------------------------------------------------

def test_empty(api_client, db, jobs):
    db.commit()
    resp = api_client.get("/api/stats/county-impact")
    assert resp.status_code == 200
    assert resp.json() == []


def test_ratio_math_and_ordering(api_client, db, jobs):
    # Riley: 300 / 30 000 = 1% — smaller absolute count, bigger local impact.
    # Sedgwick: 1 000 / 200 000 = 0.5%.
    _notice(db, state="KS", county="Sedgwick", layoff_count=600)
    _notice(db, state="KS", county="Sedgwick", layoff_count=400, employer="Beta")
    _notice(db, state="KS", county="Riley", layoff_count=300)
    db.commit()

    body = api_client.get("/api/stats/county-impact").json()
    assert [r["county"] for r in body] == ["Riley", "Sedgwick"]
    riley, sedgwick = body
    assert riley["impact_pct"] == 1.0
    assert riley["employment_base"] == 30_000
    assert riley["notice_count"] == 1
    assert sedgwick["impact_pct"] == 0.5
    assert sedgwick["layoff_total"] == 1000
    assert sedgwick["notice_count"] == 2
    assert sedgwick["employment_year"] == 2025
    assert sedgwick["employment_source"] == "QCEW"


def test_suffix_variants_merge(api_client, db, jobs):
    # Scrapers report the same county with and without the legal-type suffix.
    _notice(db, state="KS", county="Sedgwick", layoff_count=600)
    _notice(db, state="KS", county="Sedgwick County", layoff_count=400, employer="Beta")
    db.commit()

    body = api_client.get("/api/stats/county-impact").json()
    assert len(body) == 1
    assert body[0]["county"] == "Sedgwick"
    assert body[0]["layoff_total"] == 1000
    assert body[0]["notice_count"] == 2


def test_superseded_and_null_county_excluded(api_client, db, jobs):
    _notice(db, state="KS", county="Sedgwick", layoff_count=500)
    _notice(
        db, state="KS", county="Sedgwick", layoff_count=900,
        employer="Beta", is_superseded=True,
    )
    _notice(db, state="KS", county=None, layoff_count=800, employer="Gamma")
    db.commit()

    body = api_client.get("/api/stats/county-impact").json()
    assert len(body) == 1
    assert body[0]["layoff_total"] == 500
    assert body[0]["notice_count"] == 1


def test_county_without_employment_match_omitted(api_client, db, jobs):
    _notice(db, state="KS", county="Sedgwick", layoff_count=100)
    _notice(db, state="KS", county="Atlantis", layoff_count=9999, employer="Beta")
    db.commit()

    body = api_client.get("/api/stats/county-impact").json()
    assert [r["county"] for r in body] == ["Sedgwick"]


def test_min_layoffs_floor(api_client, db, jobs):
    # 5 reported layoffs in tiny Loving TX is a 1% share, but below the
    # default floor of 10 — visible only when the floor is lowered.
    _notice(db, state="TX", county="Loving", layoff_count=5)
    _notice(db, state="KS", county="Sedgwick", layoff_count=100, employer="Beta")
    db.commit()

    body = api_client.get("/api/stats/county-impact").json()
    assert [r["county"] for r in body] == ["Sedgwick"]

    body = api_client.get("/api/stats/county-impact?min_layoffs=0").json()
    assert [r["county"] for r in body] == ["Loving", "Sedgwick"]


def test_state_and_date_filters_and_limit(api_client, db, jobs):
    _notice(db, state="KS", county="Sedgwick", layoff_count=100, notice_date=date(2026, 3, 1))
    _notice(db, state="KS", county="Riley", layoff_count=100, notice_date=date(2025, 1, 1))
    _notice(db, state="TX", county="Loving", layoff_count=100)
    db.commit()

    body = api_client.get("/api/stats/county-impact?state=ks&after=2020-01-01").json()
    assert {r["state"] for r in body} == {"KS"}
    assert len(body) == 2

    body = api_client.get("/api/stats/county-impact?state=KS&after=2026-01-01").json()
    assert [r["county"] for r in body] == ["Sedgwick"]

    body = api_client.get("/api/stats/county-impact?limit=1").json()
    assert len(body) == 1
    assert body[0]["county"] == "Loving"  # 100/500 = 20%, the top impact


def test_default_window_is_trailing_year(api_client, db, jobs):
    # Layoffs are a flow against a point-in-time employment stock: without a
    # window, decades of notices accumulate into >100% shares. The default
    # window is the 12 months before _today() (pinned to 2026-07-01 here).
    _notice(db, state="KS", county="Sedgwick", layoff_count=100, notice_date=date(2026, 3, 1))
    _notice(db, state="KS", county="Riley", layoff_count=100, notice_date=date(2025, 1, 1))
    db.commit()

    body = api_client.get("/api/stats/county-impact").json()
    assert [r["county"] for r in body] == ["Sedgwick"]

    body = api_client.get("/api/stats/county-impact?after=2024-01-01").json()
    assert len(body) == 2


def test_null_layoff_counts_do_not_crash(api_client, db, jobs):
    # Counties where every notice lacks a layoff count sum to 0 and fall
    # under the min_layoffs floor rather than erroring.
    _notice(db, state="KS", county="Sedgwick", layoff_count=None)
    db.commit()

    body = api_client.get("/api/stats/county-impact").json()
    assert body == []


# ---------------------------------------------------------------------------
# geo/county_employment helpers
# ---------------------------------------------------------------------------

def test_normalize_key_and_display_name():
    assert county_employment.normalize_key("ks", " Sedgwick County ") == "KS|sedgwick"
    assert county_employment.normalize_key("LA", "Orleans Parish") == "LA|orleans"
    assert county_employment.normalize_key("KS", None) is None
    assert county_employment.normalize_key(None, "Sedgwick") is None
    assert county_employment.canonical_name("IL", "McLean County") == "McLean"
    assert county_employment.canonical_name("GA", "DeKalb") == "DeKalb"


@pytest.mark.parametrize(
    ("state", "raw", "key", "name"),
    [
        ("VA", "Fairfax", "VA|fairfax", "Fairfax"),
        ("VA", "Fairfax County", "VA|fairfax", "Fairfax"),
        ("VA", "Fairfax city", "VA|fairfax city", "Fairfax city"),
        ("AZ", "Maricopa County", "AZ|maricopa", "Maricopa"),
        ("KY", "Jefferson County - Louisville", "KY|jefferson", "Jefferson"),
        ("LA", "Jefferson Parish", "LA|jefferson", "Jefferson"),
        ("MD", "Balto Co.", "MD|baltimore", "Baltimore"),
        ("MD", "Montgomery Co.", "MD|montgomery", "Montgomery"),
        ("MD", "Baltimore City", "MD|baltimore city", "Baltimore City"),
        # MD's listing mixes typographic and straight apostrophes
        ("MD", "Prince George\u2019s", "MD|prince george's", "Prince George's"),
        ("MD", "Prince George\u2019s County", "MD|prince george's", "Prince George's"),
        ("MD", "Prince George's Co.", "MD|prince george's", "Prince George's"),
        ("MO", "St. Louis (county)", "MO|st. louis", "St. Louis"),
        ("MO", "St. Louis city", "MO|st. louis city", "St. Louis city"),
        ("UT", "Utah County", "UT|utah", "Utah"),
        ("IL", "Cook                         (and other counties)", "IL|cook", "Cook"),
        ("PA", "Schuykill", "PA|schuylkill", "Schuylkill"),
        ("IA", "Harrision", "IA|harrison", "Harrison"),
        ("MS", "Lefore", "MS|leflore", "Leflore"),
        ("CT", "Capitol Planning Region", "CT|capitol planning region",
         "Capitol Planning Region"),
        ("FL", "Miami-Dade", "FL|miami-dade", "Miami-Dade"),
        ("CO", "   ", None, None),
    ],
)
def test_label_variants_normalize(state, raw, key, name):
    assert county_employment.normalize_key(state, raw) == key
    assert county_employment.canonical_name(state, raw) == name


def test_lookup_takes_the_last_published_year():
    table = county_employment.CountyJobs({"KS|riley": {2000: 10, 2001: 11, 2005: 15}}, {})
    assert table.lookup("KS|riley", 2001) == (11, 2001)
    assert table.lookup("KS|riley", 2004) == (11, 2001)  # never a later year if avoidable
    assert table.lookup("KS|riley", 2030) == (15, 2005)
    assert table.lookup("KS|riley", 1989) == (10, 2000)  # before the series starts
    assert table.lookup("KS|nowhere", 2001) is None
    assert table.lookup(None, 2001) is None


def test_table_rows_override_the_bundled_history(db, jobs):
    db.add_all([
        CountyEmployment(county_key="KS|sedgwick", year=2025, employment=201_000),  # revised
        CountyEmployment(county_key="KS|sedgwick", year=2026, employment=205_000),  # new
    ])
    db.commit()
    table = county_employment.load(db)
    assert table.lookup("KS|sedgwick", 2008) == (160_000, 2008)
    assert table.lookup("KS|sedgwick", 2025) == (201_000, 2025)
    assert table.lookup("KS|sedgwick", 2026) == (205_000, 2026)


def test_bundled_file_covers_1990_on():
    table = county_employment.CountyJobs(county_employment.bundled(), {})
    for key in ("TX|harris", "SD|oglala lakota", "NM|do\u00f1a ana", "FL|miami-dade"):
        assert table.lookup(key, 1990)[1] == 1990, key
        assert table.lookup(key, 2025)[1] == 2025, key
    # BLS switched Connecticut from counties to planning regions in 2024.
    assert table.lookup("CT|capitol planning region", 1998)[1] == 2024


def test_past_window_uses_the_jobs_of_its_time(api_client, db, jobs):
    _notice(db, state="KS", county="Sedgwick", layoff_count=1600, notice_date=date(2009, 2, 1))
    db.commit()
    body = api_client.get(
        "/api/stats/county-impact?after=2009-01-01&before=2009-12-31"
    ).json()
    assert (body[0]["employment_year"], body[0]["impact_pct"]) == (2008, 1.0)


# ---------------------------------------------------------------------------
# Per-notice share
# ---------------------------------------------------------------------------

def test_notice_share_uses_the_year_before(api_client, db, jobs):
    old = _notice(db, state="KS", county="Sedgwick County", layoff_count=1600,
                  notice_date=date(2009, 2, 1))
    new = _notice(db, state="KS", county="Riley", layoff_count=300)
    unmatched = _notice(db, state="KS", county="Atlantis", layoff_count=50)
    uncounted = _notice(db, state="KS", county="Riley", layoff_count=None)
    ids = [n.notice_id for n in (old, new, unmatched, uncounted)]
    stats = assign_county_employment(db)
    db.commit()

    assert stats == {"notices": 4, "matched": 3, "updated": 3}
    got = [api_client.get(f"/api/notices/{i}").json() for i in ids]
    assert [
        (n["county_employment"], n["county_employment_year"], n["county_impact_pct"]) for n in got
    ] == [(160_000, 2008, 1.0), (30_000, 2025, 1.0), (None, None, None), (30_000, 2025, None)]


def test_assign_follows_changes_and_is_idempotent(db, jobs):
    n = _notice(db, state="KS", county="Riley", layoff_count=300)
    db.commit()
    assert assign_county_employment(db, ["TX"])["notices"] == 0
    assert assign_county_employment(db, ["ks"])["updated"] == 1
    assert assign_county_employment(db)["updated"] == 0

    n.location.county = "Sedgwick"  # a corrected location
    db.flush()
    assign_county_employment(db)
    assert n.county_employment == 200_000

    n.location.county = "Atlantis"
    db.flush()
    assign_county_employment(db)
    assert (n.county_employment, n.county_impact_pct) == (None, None)


def test_notices_sort_by_county_share(api_client, db, jobs):
    _notice(db, state="KS", county="Sedgwick", layoff_count=600)  # 0.3%
    _notice(db, state="KS", county="Riley", layoff_count=300)  # 1%
    _notice(db, state="KS", county="Atlantis", layoff_count=9_000)  # unknown: always last
    _notice(db, state="KS", county="Riley", layoff_count=-3)  # a source typo: no share
    assign_county_employment(db)
    db.commit()

    def counts(direction: str) -> list[int]:
        body = api_client.get(
            f"/api/notices?sort_by=county_impact_pct&sort_dir={direction}"
        ).json()
        assert {n["county_impact_pct"] for n in body["items"][2:]} == {None}
        return [n["layoff_count"] for n in body["items"][:2]]

    assert counts("desc") == [300, 600]
    assert counts("asc") == [600, 300]


# ---------------------------------------------------------------------------
# scripts/fetch_county_employment parsing (no network)
# ---------------------------------------------------------------------------

_GAZ_TSV = (
    "USPS\tGEOID\tANSICODE\tNAME\tALAND\tAWATER\tALAND_SQMI\tAWATER_SQMI\tINTPTLAT\tINTPTLONG\n"
    "KS\t20173\t00485011\tSedgwick County\t2603719624\t29360221\t1005.3\t11.3\t37.68\t-97.46\n"
    "LA\t22071\t00558118\tOrleans Parish\t438804517\t468060911\t169.4\t180.7\t30.03\t-89.93\n"
)


# A QCEW annual industry slice carries far more than counties. Only
# agglvl_code 70 with own_code 0 is a county total across all ownerships;
# the rest here are decoys the parser must drop, in order: a single-ownership
# county row (agglvl 71), a sector row (agglvl 74), the national aggregate,
# a statewide aggregate, an "unknown or undefined" pseudo-county (FIPS ending
# 999, which has no gazetteer match), and a disclosure-suppressed county
# reporting zero employment.
_QCEW_CSV = """area_fips,own_code,industry_code,agglvl_code,disclosure_code,annual_avg_emplvl
20173,0,10,70,,260000
20173,5,10,71,,200000
20173,0,31-33,74,,30000
22071,0,10,70,,180000
US000,0,10,10,,150000000
20,0,10,50,,1400000
20999,0,10,70,,100
20174,0,10,70,N,0
"""


def test_parse_qcew_keeps_county_totals_only():
    geo = _parse_gazetteer(_GAZ_TSV)
    counties = _parse_qcew(_QCEW_CSV.splitlines(), geo)
    assert counties == {"KS|sedgwick": 260000, "LA|orleans": 180000}


_BAD_QCEW_CSV = """area_fips,own_code
20173,0
"""


def test_parse_qcew_rejects_unexpected_columns():
    with pytest.raises(RuntimeError, match="missing"):
        _parse_qcew(_BAD_QCEW_CSV.splitlines(), {})


def test_parse_qcew_follows_renamed_counties():
    # Shannon County, SD (46113) became Oglala Lakota (46102) in 2015.
    header = _QCEW_CSV.splitlines()[0]
    geo = {"46102": ("SD", "Oglala Lakota County")}
    assert _parse_qcew([header, "46113,0,10,70,,3165"], geo) == {"SD|oglala lakota": 3165}


def test_singlefile_filter_keeps_header_and_county_totals():
    lines = [
        '"area_fips","own_code","industry_code","agglvl_code"\n',
        '"20173","0","10","70"\n',
        '"20173","5","10","71"\n',
        '"20173","5","1011","73"\n',
    ]
    assert list(_county_total_lines(lines)) == lines[:2]


def _publish(monkeypatch, published: dict[int, dict[str, int]]) -> None:
    def fetch_year(year, geo):
        if year not in published:
            raise NotPublished(str(year))
        return published[year]

    monkeypatch.setattr(fetch_county_employment, "fetch_gazetteer", dict)
    monkeypatch.setattr(fetch_county_employment, "fetch_year", fetch_year)


def test_refresh_adds_new_years_and_revisions(db, monkeypatch):
    refresh = fetch_county_employment.refresh
    _publish(monkeypatch, {2025: {"KS|riley": 30_000}})
    assert refresh(db, today=date(2027, 3, 1)) == [2025]  # 2026 comes out in June

    _publish(monkeypatch, {2025: {"KS|riley": 30_500}, 2026: {"KS|riley": 31_000}})
    assert refresh(db, today=date(2027, 7, 1)) == [2025, 2026]
    rows = db.query(CountyEmployment).order_by(CountyEmployment.year).all()
    assert [(r.year, r.employment) for r in rows] == [(2025, 30_500), (2026, 31_000)]


def test_refresh_fails_when_a_release_is_overdue(db, monkeypatch):
    """The job must go red rather than let the data go stale unnoticed."""
    _publish(monkeypatch, {2025: {"KS|riley": 30_000}})
    with pytest.raises(NotPublished):
        fetch_county_employment.refresh(db, today=date(2027, 10, 1))
