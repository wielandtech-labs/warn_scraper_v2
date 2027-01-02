"""Shared test fixtures: in-memory SQLite DB + golden CA xlsx."""
from __future__ import annotations

import io
from collections.abc import Iterator
from datetime import date

import pytest
from openpyxl import Workbook
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

import warn_v2.db.session as db_session
from warn_v2.db.models import Base


@pytest.fixture(autouse=True)
def _rate_limiting_off(monkeypatch: pytest.MonkeyPatch):
    """Disable API rate limiting for the whole suite.

    The limiter's sliding window is module-level state keyed on client IP, and
    every API test shares TestClient's single fake IP — a full-suite run would
    trip 429s in unrelated tests. tests/test_api_ratelimit.py re-enables it
    with a fresh limiter per test.
    """
    from warn_v2.api import ratelimit

    monkeypatch.setattr(ratelimit, "ENABLED", False)


@pytest.fixture(autouse=True)
def _real_centroids(monkeypatch: pytest.MonkeyPatch):
    """Start every test with the bundled centroid tables and undo whatever a
    test seeds. They are module state: a test that left one empty used to break
    later tests in the same worker, depending on which files it was given."""
    from warn_v2.geo import city_centroids, zip_centroids

    for module in (city_centroids, zip_centroids):
        monkeypatch.setattr(module, "_cache", module._load())


@pytest.fixture(autouse=True)
def _fresh_abuse_limiters():
    """The login and mail limiters are module state too, keyed on addresses
    that many tests reuse; empty them for every test. (They ignore ENABLED.)"""
    from warn_v2.api import ratelimit
    from warn_v2.api.routes import auth as auth_routes

    for limiter in (
        ratelimit.mail_ip_limiter,
        ratelimit._recipient_cooldown,
        ratelimit._recipient_daily,
        auth_routes._login_email_limiter,
        auth_routes._login_ip_limiter,
    ):
        limiter.reset()


@pytest.fixture(autouse=True)
def _fresh_timeline_cache(monkeypatch: pytest.MonkeyPatch):
    """The /timelapse caches are module-level, so a body cached by one test
    would answer the next test's identical query from a different DB. Also
    keep the app's lifespan from starting the background warmer."""
    from warn_v2.api import query_tools
    from warn_v2.api.routes import companies, map_places, stats

    # Not "from warn_v2.api import seo": the package rebinds that name to
    # routes.seo when it registers the routers.
    from warn_v2.api.seo import clear_ranking_cache
    from warn_v2.observability import reliability

    monkeypatch.setenv("TIMELINE_WARMUP", "0")
    map_places.clear_timeline_cache()
    stats.clear_industries_timeline_cache()
    # Same hazard for the company-list ranking and related-employers scopes.
    clear_ranking_cache()
    companies.clear_related_cache()
    query_tools.clear_cache()
    reliability.clear_cache()


@pytest.fixture(autouse=True)
def _no_census_county_lookup(monkeypatch: pytest.MonkeyPatch):
    """Keep the suite offline: geocode() calls the Census API twice -- the
    street-address geocoder (_census_geocode) and the reverse county lookup
    (_names_from_coords, which county_from_coords delegates to). Stub both
    network layers so no test hits the network; tests exercising either
    re-patch the name on warn_v2.geo.geocoder themselves.

    The address geocoder was once missed: test_backfill_va_ingests_all_members
    made ~157 live Census calls, ~60% of the whole suite's runtime in CI.
    """
    from warn_v2.geo import geocoder

    monkeypatch.setattr(geocoder, "_names_from_coords", lambda lat, lon, state: None)
    monkeypatch.setattr(geocoder, "_census_geocode", lambda street, city, state, zip_code: None)


@pytest.fixture
def db_engine():
    # StaticPool + check_same_thread=False lets TestClient (which runs the ASGI
    # app in a worker thread) share the same in-memory SQLite connection.
    engine = create_engine(
        "sqlite:///:memory:",
        future=True,
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    yield engine
    engine.dispose()


@pytest.fixture
def db_session_factory(db_engine, monkeypatch: pytest.MonkeyPatch) -> sessionmaker[Session]:
    factory = sessionmaker(bind=db_engine, expire_on_commit=False)
    monkeypatch.setattr(db_session, "_engine", db_engine)
    monkeypatch.setattr(db_session, "_session_factory", factory)
    return factory


@pytest.fixture
def db(db_session_factory: sessionmaker[Session]) -> Iterator[Session]:
    session = db_session_factory()
    try:
        yield session
    finally:
        session.close()


# ----- CA golden fixture -----

# Layoff/Closure values use EDD's real vocabulary ("Layoff Permanent",
# "Closure Temporary", "Layoff Not known at this time"), not bare "Layoff".
_CA_GOLDEN_ROWS = [
    ("Acme Robotics Inc", "Alameda", date(2026, 1, 15), date(2026, 3, 15),
     "Layoff Permanent", 250, "1 Main St, Oakland, CA 94607"),
    ("Beta Foods LLC", "Los Angeles", date(2026, 2, 1), date(2026, 4, 1),
     "Closure Permanent", 75, "200 Sunset Blvd, Los Angeles, CA 90028"),
    ("Cascade Logistics", "San Diego", date(2026, 2, 10), date(2026, 4, 10),
     "Layoff Temporary", 120, "500 Harbor Dr, San Diego, CA 92101"),
    ("Delta Semi Corp", "Santa Clara", date(2026, 3, 5), date(2026, 5, 4),
     "Layoff Permanent", 800, "1100 Tech Pkwy, San Jose, CA 95110"),
    ("Echo Retail Stores", "Orange", date(2026, 3, 20), date(2026, 5, 19),
     "Closure Temporary", 45, "75 Fashion Way, Anaheim, CA 92802"),
    ("Foxtrot Media", "San Francisco", date(2026, 4, 1), date(2026, 5, 31),
     "Layoff Permanent", 60, "300 Market St, San Francisco, CA 94103"),
    ("Gamma BioTech", "San Mateo", date(2026, 4, 10), date(2026, 6, 9),
     "Layoff Not known at this time", 30, "12 Genome Ct, Foster City, CA 94404"),
    ("Helios Solar Manufacturing", "Riverside", date(2026, 4, 22), date(2026, 6, 21),
     "Layoff Permanent", 410, "9000 Sunrise Rd, Riverside, CA 92501"),
    ("Indigo Apparel Co", "Sacramento", date(2026, 5, 1), date(2026, 6, 30),
     "Closure Permanent", 22, "1 Capitol Ave, Sacramento, CA 95814"),
    ("Juno Restaurants Group", "San Bernardino", date(2026, 5, 5), date(2026, 7, 4),
     "Layoff Permanent", 180, "450 Citrus St, Ontario, CA 91761"),
    ("Krypton Cloud Services", "Santa Clara", date(2026, 5, 10), date(2026, 7, 9),
     "Layoff Permanent", 95, "10 Datacenter Way, Sunnyvale, CA 94089"),
]


@pytest.fixture
def ca_golden_xlsx_bytes() -> bytes:
    """Build a CA-shaped XLSX in memory, mimicking the EDD report.

    The real file has two preamble rows before the header; we replicate that so
    the scraper's header-detection logic is exercised. Headers carry EDD's
    embedded newlines ("Layoff/\\nClosure") — the wrapped Layoff/Closure header
    is what made prod store every CA closure_type as NULL until 2026-07.
    """
    wb = Workbook()
    ws = wb.active
    ws.title = "WARN Report"
    ws.append(["State of California - EDD - WARN Report"])
    ws.append(["Generated for testing"])
    ws.append([
        "Company",
        "County/Parish",
        "Notice\nDate",
        "Effective \nDate",
        "Layoff/\nClosure",
        "No. Of\nEmployees",
        "Address",
    ])
    for r in _CA_GOLDEN_ROWS:
        ws.append(list(r))
    ws.append(["", "", "", "", "", "", ""])
    ws.append(["Total notices: 11", "", "", "", "", "", ""])

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


@pytest.fixture
def ca_golden_expected() -> dict:
    return {
        "row_count": len(_CA_GOLDEN_ROWS),
        "first_employer": "Acme Robotics Inc",
        "first_notice_date": "2026-01-15",
        "first_zip": "94607",
        "total_layoffs": sum(r[5] for r in _CA_GOLDEN_ROWS),
        "closure_types": [r[4] for r in _CA_GOLDEN_ROWS],
        "layoff_category_count": sum(
            1 for r in _CA_GOLDEN_ROWS if r[4].startswith("Layoff")
        ),
        "closure_category_count": sum(
            1 for r in _CA_GOLDEN_ROWS if r[4].startswith("Closure")
        ),
    }


# ----- TX golden fixture -----
# TX schema: JOB_SITE_NAME, COUNTY_NAME, CITY_NAME, NOTICE_DATE, LayOff_Date,
# WFDD_RECEIVED_DATE, TOTAL_LAYOFF_NUMBER, WDA_NAME

_TX_GOLDEN_ROWS = [
    ("Lone Star Refrigeration", "Harris", "Houston",
     date(2026, 1, 12), date(2026, 3, 13), date(2026, 1, 10), 145, "Gulf Coast WDA"),
    ("Bayou Marine Logistics", "Galveston", "Galveston",
     date(2026, 1, 22), date(2026, 3, 23), date(2026, 1, 20), 60, "Gulf Coast WDA"),
    ("Sundown Energy Holdings", "Midland", "Midland",
     date(2026, 2, 5), date(2026, 4, 6), date(2026, 2, 3), 220, "Permian Basin WDA"),
    ("Capitol Construction Corp", "Travis", "Austin",
     date(2026, 2, 18), date(2026, 4, 19), date(2026, 2, 17), 95, "Capital Area WDA"),
    ("Pecos Plant Foods", "Reeves", "Pecos",
     date(2026, 3, 3), date(2026, 5, 2), date(2026, 3, 1), 38, "Permian Basin WDA"),
    ("Brazos Apparel Manufacturing", "McLennan", "Waco",
     date(2026, 3, 20), date(2026, 5, 19), date(2026, 3, 18), 410, "Heart of Texas WDA"),
    ("Dallas Forklift Services", "Dallas", "Dallas",
     date(2026, 4, 4), date(2026, 6, 3), date(2026, 4, 2), 75, "Dallas WDA"),
    ("San Antonio Hospitality Group", "Bexar", "San Antonio",
     date(2026, 4, 15), date(2026, 6, 14), date(2026, 4, 13), 180, "Alamo WDA"),
    ("Tyler Manufacturing Inc", "Smith", "Tyler",
     date(2026, 4, 28), date(2026, 6, 27), date(2026, 4, 26), 64, "East Texas WDA"),
    ("Lubbock Logistics Partners", "Lubbock", "Lubbock",
     date(2026, 5, 7), date(2026, 7, 6), date(2026, 5, 5), 50, "South Plains WDA"),
    ("Houston Retail Holdings", "Harris", "Houston",
     date(2026, 5, 15), date(2026, 7, 14), date(2026, 5, 13), 290, "Gulf Coast WDA"),
    ("El Paso Distribution Center", "El Paso", "El Paso",
     date(2026, 5, 18), date(2026, 7, 17), date(2026, 5, 16), 132, "Borderplex WDA"),
]


@pytest.fixture
def tx_golden_xlsx_bytes() -> bytes:
    """A TX-shaped XLSX, with header on row 0 (TWC publishes a clean sheet)."""
    wb = Workbook()
    ws = wb.active
    ws.title = "WARN_Act_Listings"
    ws.append([
        "JOB_SITE_NAME",
        "COUNTY_NAME",
        "CITY_NAME",
        "NOTICE_DATE",
        "LayOff_Date",
        "WFDD_RECEIVED_DATE",
        "TOTAL_LAYOFF_NUMBER",
        "WDA_NAME",
    ])
    for r in _TX_GOLDEN_ROWS:
        ws.append(list(r))
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


@pytest.fixture
def tx_golden_expected() -> dict:
    return {
        "row_count": len(_TX_GOLDEN_ROWS),
        "first_employer": "Lone Star Refrigeration",
        "first_notice_date": "2026-01-12",
        "first_city": "Houston",
        "total_layoffs": sum(r[6] for r in _TX_GOLDEN_ROWS),
    }


@pytest.fixture(autouse=True)
def _reset_freshness_cache() -> Iterator[None]:
    """cached_freshness memoizes across calls; each test sees its own DB."""
    import warn_v2.observability.freshness as fr

    fr._cache = None
    yield
    fr._cache = None
