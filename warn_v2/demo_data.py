"""Made-up notices for a throwaway database (``warn-v2 seed-demo``).

Review apps start with an empty database, and an empty site can be neither
clicked through nor load-tested. This fills one with as many rows as prod had on
2027-01-01, spread the same way: states, notices per company, workers per
notice. Every employer's name starts with "Example", so nobody takes a review
app for the real site. The same seed and date always give the same rows.

It writes only to a database without notices, so it can run at every start and
can never add to real data.
"""
from __future__ import annotations

import hashlib
import math
import random
from collections.abc import Iterator
from datetime import UTC, date, datetime, time, timedelta
from itertools import accumulate
from typing import Any

from sqlalchemy import insert, select, text
from sqlalchemy.orm import Session

from warn_v2.companies.naics_subsectors import NAICS_SUBSECTORS
from warn_v2.db.models import Base, Company, CompanyArticle, Location, Notice, ScraperRun
from warn_v2.geo import city_centroids
from warn_v2.news.relevance import TOPICS
from warn_v2.states import STATE_NAMES

PROD_NOTICES = 98_000

# Notices per state in prod; the states not listed share the rest equally.
_STATE_WEIGHTS = {
    "CA": 27_004, "NY": 8_806, "TX": 5_805, "FL": 5_545, "PA": 4_643, "OH": 4_434, "IL": 4_008,
}
_CATEGORIES = (["Closure", "Layoff", "Non-WARN", None], [28.8, 32.7, 1.8, 35.9])
_YEARS = 12
_BATCH = 5_000

_PLACES = ("Harbor", "Summit", "Prairie", "Cedar", "Granite", "Lakeside", "Canyon", "Maple",
           "Riverbend", "Coastal", "Pioneer", "Redwood", "Valley", "Northern", "Sterling", "Beacon")
_TRADES = ("Foods", "Logistics", "Steel", "Health", "Software", "Apparel", "Airlines", "Plastics",
           "Retail", "Energy", "Hotels", "Printing", "Motors", "Packaging", "Staffing", "Labs")
_FORMS = ("Inc.", "LLC", "Corp.", "Co.")


def has_notices(session: Session) -> bool:
    return session.scalar(select(Notice.notice_id).limit(1)) is not None


def seed(
    session: Session, *, notices: int = PROD_NOTICES, today: date | None = None
) -> dict[str, int]:
    """Fill an empty database; returns the rows written per table."""
    if has_notices(session):
        raise ValueError("this database already has notices")
    today = today or datetime.now(UTC).date()
    rng = random.Random(2930)
    scale = notices / PROD_NOTICES
    n_companies = max(1, round(56_000 * scale))
    n_articles = round(64_000 * scale)

    states = sorted(STATE_NAMES)
    rest = (notices / scale - sum(_STATE_WEIGHTS.values())) / (len(states) - len(_STATE_WEIGHTS))
    state_weights = [_STATE_WEIGHTS.get(s, rest) for s in states]

    locations = list(_locations(rng, per_state=max(2, round(400 * scale))))
    by_state: dict[str, list[int]] = {}
    for loc in locations:
        by_state.setdefault(loc["state"], []).append(loc["id"])

    runs_days = max(1, round(250 * scale))
    written = {
        "locations": _insert(session, Location, iter(locations)),
        "companies": _insert(session, Company, _companies(rng, n_companies)),
        "notices": _insert(
            session,
            Notice,
            _notices(rng, notices, n_companies, states, state_weights, by_state, today),
        ),
        "company_articles": _insert(
            session, CompanyArticle, _articles(rng, n_articles, n_companies, today)
        ),
        "scraper_runs": _insert(session, ScraperRun, _runs(rng, states, runs_days, today)),
    }
    # Rows were given their ids, which Postgres' counters don't notice.
    if session.get_bind().dialect.name == "postgresql":
        for table in ("locations", "companies"):
            session.execute(text(
                f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), max(id)) FROM {table}"
            ))
    session.execute(text("ANALYZE"))  # or the first queries are planned for empty tables
    return written


def _insert(session: Session, model: type[Base], rows: Iterator[dict[str, Any]]) -> int:
    total = 0
    batch: list[dict[str, Any]] = []
    for row in rows:
        batch.append(row)
        if len(batch) == _BATCH:
            session.execute(insert(model), batch)
            total += len(batch)
            batch = []
    if batch:
        session.execute(insert(model), batch)
    return total + len(batch)


def _locations(rng: random.Random, per_state: int) -> Iterator[dict[str, Any]]:
    """Real towns, so the map has pins where land is."""
    towns: dict[str, list[tuple[str, tuple[float, float]]]] = {}
    for key, point in sorted(city_centroids._load().items()):
        state, city = key.split("|", 1)
        towns.setdefault(state, []).append((city.title(), point))
    next_id = 1
    for state in sorted(STATE_NAMES):
        known = towns.get(state) or [("Springfield", (39.8, -98.6))]
        for city, (lat, lon) in rng.sample(known, min(per_state, len(known))):
            yield {
                "id": next_id, "state": state, "city": city, "zip": f"{rng.randrange(100_000):05d}",
                "county": f"{city} County", "lat": lat, "lon": lon, "geocode_source": "city",
            }
            next_id += 1


def _company_name(number: int) -> str:
    place = _PLACES[number % len(_PLACES)]
    trade = _TRADES[number // len(_PLACES) % len(_TRADES)]
    return f"Example {place} {trade} {number} {_FORMS[number % len(_FORMS)]}"


def _companies(rng: random.Random, count: int) -> Iterator[dict[str, Any]]:
    subsectors = sorted(NAICS_SUBSECTORS)
    for number in range(1, count + 1):
        name = _company_name(number)
        code = rng.choice(subsectors) if rng.random() < 0.62 else None
        yield {
            "id": number, "name": name, "name_normalized": name.lower().rsplit(" ", 1)[0],
            "naics_code": f"{code}{rng.randrange(1000):03d}" if code else None,
            "naics_desc": NAICS_SUBSECTORS[code] if code else None,
            "enrichment_confidence": 1 if code else None,
            "employee_count": round(rng.lognormvariate(5, 1.5)) if code else None,
        }


def _notices(
    rng: random.Random, count: int, companies: int, states: list[str],
    state_weights: list[float], by_state: dict[str, list[int]], today: date,
) -> Iterator[dict[str, Any]]:
    # Everyone files once; the rest go to a few companies that file again and
    # again (prod: half have 1 notice, the largest has 613).
    repeat = list(accumulate(rank ** -0.75 for rank in range(1, companies + 1)))
    filers = [*range(1, companies + 1)][:count]
    filers += rng.choices(range(1, companies + 1), cum_weights=repeat, k=count - len(filers))
    rng.shuffle(filers)
    for number, company in enumerate(filers):
        state = rng.choices(states, state_weights)[0]
        # Denser towards today, like the real archive.
        notice_date = today - timedelta(days=int(_YEARS * 365 * rng.random() ** 1.5))
        workers = min(5_000, max(1, round(rng.lognormvariate(math.log(67), 1.2))))
        reported = rng.random() < 0.95
        category = rng.choices(*_CATEGORIES)[0]
        notice_id = hashlib.sha256(f"demo-{number}".encode()).hexdigest()
        yield {
            "notice_id": notice_id, "event_id": notice_id, "state": state,
            "employer": _company_name(company), "company_id": company,
            "location_id": rng.choice(by_state[state]),
            "notice_date": notice_date, "effective_date": notice_date + timedelta(days=60),
            "layoff_count": workers if reported else None,
            "counted_layoffs": workers if reported else None,
            "closure_type": category, "closure_category": category,
            "is_superseded": rng.random() < 0.029,
            "scraped_at": datetime.combine(notice_date, time(12), UTC),
        }


def _articles(
    rng: random.Random, count: int, companies: int, today: date
) -> Iterator[dict[str, Any]]:
    for number in range(count):
        company = rng.randint(1, companies)
        yield {
            "company_id": company, "url": f"https://example.com/news/{number}",
            "title": f"{_company_name(company)} to cut jobs", "topic": rng.choice(TOPICS),
            "source": "news", "source_name": "Example News", "fits": True,
            "published_on": today - timedelta(days=rng.randrange(_YEARS * 365)),
        }


def _runs(
    rng: random.Random, states: list[str], days: int, today: date
) -> Iterator[dict[str, Any]]:
    for back in range(days, -1, -1):
        for state in states:
            started = datetime.combine(today - timedelta(days=back), time(0, 5), UTC)
            ok = rng.random() < 0.98
            yield {
                "state": state, "started_at": started,
                "finished_at": started + timedelta(seconds=20),
                "status": "ok" if ok else "fetch_failed",
                "rows_scraped": 100 if ok else None, "rows_new": rng.randrange(5) if ok else None,
            }
