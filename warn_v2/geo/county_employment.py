"""Jobs per county and year: the base of every county impact percentage.

BLS QCEW annual averages (all ownerships, all industries), from two places:

- the bundled file ``_data/county_employment.json.gz``: every year since 1990,
  built by ``python -m warn_v2.scripts.fetch_county_employment``;
- the ``county_employment`` table: the newest years, upserted by the weekly
  ``fetch-bls`` job, so a new release arrives without a deploy.

``load(session)`` merges them; the table wins. Counties are keyed
``"{STATE}|{county_normalized}"``, where ``county_normalized`` is the
lowercased name minus legal-type suffixes (" county", " parish", " borough",
etc.), the same scheme as ``county_centroids.py``.

Layoffs are compared with the jobs of the year *before* (``base_year``), so the
base isn't already shrunk by the layoff itself (2020 is the extreme case).
"""
from __future__ import annotations

import gzip
import json
import logging
import re
from collections import defaultdict
from functools import cache
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from warn_v2.db.models import CountyEmployment

log = logging.getLogger(__name__)

_DATA_PATH = Path(__file__).parent / "_data" / "county_employment.json.gz"

SOURCE = "QCEW"

# Legal-type suffixes that appear in scraper county names and must be
# stripped before lookup (same list as in county_centroids.py).
_COUNTY_SUFFIXES: tuple[str, ...] = (
    " city and borough",
    " census area",
    " municipality",
    " city and county",
    " parish",
    " borough",
    " county",
)


# Misspellings / abbreviations seen in scraped county columns, keyed by state
# then by the lowercased base name (suffix already stripped). Values are the
# Census spelling, case preserved, so they double as display names.
_COUNTY_ALIASES: dict[str, dict[str, str]] = {
    "IA": {"harrision": "Harrison"},
    "MD": {"balto": "Baltimore", "balto city": "Baltimore City"},
    "MS": {"lefore": "Leflore"},
    "PA": {"schuykill": "Schuylkill"},
}

# Parenthetical qualifiers that name the legal type ("St. Louis (county)")
# become a plain suffix; any other parenthetical ("(and other counties)") is
# dropped.
_PAREN_RE = re.compile(r"\s*\(([^)]*)\)")
_PAREN_TYPES = frozenset({"county", "city", "parish", "borough"})
# "Jefferson County - Louisville": the trailing qualifier names the seat/city.
_DASH_QUALIFIER_RE = re.compile(r"\s+-\s+.*$")
# "Balto Co." / "Montgomery Co"
_CO_ABBREV_RE = re.compile(r"\s+co\.?$", re.IGNORECASE)


def canonical_name(state: str | None, county: str | None) -> str | None:
    """Clean a raw county label to its suffix-less display name, or ``None``.

    Scraped counties and the Census NAMEs written by the county backfill share
    ``locations.county``, so one county arrives as "Fairfax" / "Fairfax
    County", "Balto Co." / "Baltimore County", "Cook  (and other counties)".
    This collapses those to one spelling ("Fairfax", "Baltimore", "Cook")
    while keeping genuinely different places apart: "Baltimore City" and
    "Fairfax city" (independent cities) and CT planning regions keep their
    full names because " city" / " planning region" are not stripped.
    Original casing is kept (McLean, DeKalb).
    """
    if not state or not county:
        return None
    # Typographic apostrophes (U+2019, "Prince George\u2019s") must meet plain ones.
    c = " ".join(county.replace("\u2019", "'").split())

    def _paren(m: re.Match) -> str:
        inner = m.group(1).strip().lower()
        return f" {inner}" if inner in _PAREN_TYPES else ""

    c = _PAREN_RE.sub(_paren, c)
    c = _DASH_QUALIFIER_RE.sub("", c)
    c = _CO_ABBREV_RE.sub(" County", c).strip()
    low = c.lower()
    for suffix in _COUNTY_SUFFIXES:
        if low.endswith(suffix):
            c = c[: -len(suffix)].strip()
            break
    if not c:
        return None
    return _COUNTY_ALIASES.get(state.strip().upper(), {}).get(c.lower(), c)


def normalize_key(state: str | None, county: str | None) -> str | None:
    """Return the canonical lookup key ``"{STATE}|{county_lower}"`` or ``None``.

    Built on :func:`canonical_name`, so "Madison County", "Madison" and
    "Madison Co." all map to ``"KY|madison"``. Public because the stats route
    and the report aggregation use it to merge differently-spelled county rows
    before ranking.
    """
    if not state or not state.strip():
        return None
    name = canonical_name(state, county)
    if name is None:
        return None
    return f"{state.strip().upper()}|{name.lower()}"


Series = dict[str, dict[int, int]]  # county key -> {year: jobs}


@cache
def bundled() -> Series:
    """The bundled history, or an empty one if the file is missing."""
    if not _DATA_PATH.exists():
        log.warning("County employment file not found at %s", _DATA_PATH)
        return {}
    with gzip.open(_DATA_PATH, "rt", encoding="utf-8") as fh:
        raw = json.load(fh)
    years = raw["years"]
    return {
        key: {y: v for y, v in zip(years, values, strict=True) if v}
        for key, values in raw["counties"].items()
    }


def base_year(year: int) -> int:
    """The year whose jobs a layoff in ``year`` is measured against."""
    return year - 1


class CountyJobs:
    """Employment by county and year, the newest years overriding the history."""

    def __init__(self, history: Series, newest: Series) -> None:
        self._history = history
        self._newest = newest

    def lookup(self, key: str | None, year: int) -> tuple[int, int] | None:
        """``(jobs, year)`` for the last published year up to ``year``.

        Falls back to the first year after it (a 1989 notice, or Connecticut
        before its planning regions existed). Callers show the returned year.
        """
        if key is None:
            return None
        series = {**self._history.get(key, {}), **self._newest.get(key, {})}
        if not series:
            return None
        best = max((y for y in series if y <= year), default=None)
        if best is None:
            best = min(series)
        return series[best], best


def load(session: Session) -> CountyJobs:
    newest: Series = defaultdict(dict)
    for key, year, jobs in session.execute(
        select(CountyEmployment.county_key, CountyEmployment.year, CountyEmployment.employment)
    ):
        newest[key][year] = jobs
    return CountyJobs(bundled(), newest)
