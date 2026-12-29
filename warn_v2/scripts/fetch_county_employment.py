"""County employment from the BLS Quarterly Census of Employment and Wages
(QCEW): the denominator behind every county impact percentage.

QCEW annual averages: near-census coverage of UI-covered jobs, all ownerships,
all industries, one figure per county and year since 1990 (NAICS basis).

Two consumers:

- ``main()`` builds the bundled history file
  ``warn_v2/geo/_data/county_employment.json.gz`` (every year since 1990).
  Rebuilding downloads about 1.2 GB, so it is a by-hand step.
- ``refresh()`` keeps the newest years current without a deploy: the weekly
  ``fetch-bls`` job calls it to upsert them into the ``county_employment``
  table, which overrides the bundled file (see ``geo/county_employment.py``).

BLS serves each year from one of two places:

- 2014 on: the "total, all industries" slice of the open-data API
  (``/cew/data/api/<year>/a/industry/10.csv``, ~3 MB).
- before 2014: only the zipped annual singlefile (18-77 MB, every industry),
  which is streamed and filtered.

County rows are ``agglvl_code == "70"`` (county total) with
``own_code == "0"`` (all ownerships). QCEW identifies counties by FIPS only, so
names come from the Census Gazetteer (the file ``fetch_county_centroids.py``
uses). Connecticut's rows are its nine planning regions from 2024 and its
eight old counties before; the gazetteer has only the planning regions, which
is also what our Connecticut notices carry, so Connecticut starts at 2024.

File format: ``{"source": "QCEW", "years": [1990, ...], "counties": {key:
[employment or null, one per year]}}`` where key is
``"{STATE}|{county_normalized}"`` with legal-type suffixes (" county",
" parish", " borough", etc.) removed, the same scheme as ``counties.json.gz``
(centroids), so scraper county strings match.

Usage::

    python -m warn_v2.scripts.fetch_county_employment              # 1990 to now
    python -m warn_v2.scripts.fetch_county_employment --years 2024-2025
"""
from __future__ import annotations

import argparse
import csv
import gzip
import io
import json
import logging
import sys
import tempfile
import zipfile
from collections.abc import Iterable, Iterator
from datetime import UTC, date, datetime
from pathlib import Path
from urllib.request import Request, urlopen

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from warn_v2.db.models import CountyEmployment

log = logging.getLogger(__name__)

FIRST_YEAR = 1990  # QCEW's NAICS-based county series starts here
_FIRST_API_YEAR = 2014
QCEW_API_URL = "https://data.bls.gov/cew/data/api/{year}/a/industry/10.csv"
QCEW_FILE_URL = "https://data.bls.gov/cew/data/files/{year}/csv/{year}_annual_singlefile.zip"
# A full year has ~3,200 counties. Fewer means the file or its layout changed.
MIN_COUNTIES = 3_000
# A year's annual averages come out the following June. Not there by October
# means the URL moved or the release slipped: fail loudly, don't go stale.
_OVERDUE_MONTH = 10
# QCEW row selectors: county total (agglvl 70), all ownerships (own 0),
# "total, all industries" (industry 10).
_QCEW_COUNTY_AGGLVL = "70"
_QCEW_ALL_OWNERSHIPS = "0"
# County names + USPS state codes come from the gazetteer (GEOID → NAME);
# the gazetteer year need not match the QCEW year, bar the recodes below.
GAZETTEER_URL = (
    "https://www2.census.gov/geo/docs/maps-data/data/gazetteer/"
    "{year}_Gazetteer/{year}_Gaz_counties_national.zip"
)
GAZETTEER_YEAR = 2023
# Same county, renamed and given a new FIPS code in 2015: old -> current.
_FIPS_RECODES = {
    "46113": "46102",  # Shannon -> Oglala Lakota, SD
    "02270": "02158",  # Wade Hampton -> Kusilvak, AK
}
OUT_PATH = (
    Path(__file__).resolve().parents[1] / "geo" / "_data" / "county_employment.json.gz"
)

# Same suffix list as fetch_county_centroids.py / geo/county_employment.py.
# Longer/more-specific suffixes first to prevent partial matches.
_COUNTY_SUFFIXES: tuple[str, ...] = (
    " city and borough",
    " census area",
    " municipality",
    " city and county",
    " parish",
    " borough",
    " county",
)


def _fetch(url: str) -> bytes:
    log.info("Fetching %s", url)
    req = Request(url, headers={"User-Agent": "warn_v2-county-fetcher/1.0"})
    with urlopen(req, timeout=300) as resp:
        return resp.read()


class NotPublished(Exception):
    """BLS has no file for that year (yet)."""


def _fetch_bls(url: str, dest: Path) -> None:
    """Download from bls.gov, which 403s urllib and plain curl.

    Akamai fingerprints the TLS handshake, so the request has to come from a
    client that impersonates a real browser — the same reason
    ``fetch_oews_staffing.py`` reaches for curl_cffi.
    """
    from curl_cffi import requests as curl_requests

    log.info("Fetching %s", url)
    with dest.open("wb") as fh:
        resp = curl_requests.get(
            url, impersonate="chrome", timeout=600, content_callback=fh.write
        )
    if resp.status_code == 404:
        raise NotPublished(url)
    if resp.status_code != 200:
        raise RuntimeError(f"BLS returned HTTP {resp.status_code} for {url}")


def _extract_txt(zip_bytes: bytes, encoding: str = "utf-8") -> str:
    """Extract the first .txt file from a ZIP archive."""
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        names = [n for n in zf.namelist() if n.endswith(".txt")]
        if not names:
            raise RuntimeError("No .txt file found in archive")
        with zf.open(names[0]) as fh:
            return fh.read().decode(encoding)


def _strip_county_suffix(name_lower: str) -> str:
    """Remove the trailing Census legal-type suffix from a lowercased county name."""
    for suffix in _COUNTY_SUFFIXES:
        if name_lower.endswith(suffix):
            return name_lower[: -len(suffix)].strip()
    return name_lower


def _parse_gazetteer(tsv: str) -> dict[str, tuple[str, str]]:
    """Parse the Counties Gazetteer TSV into GEOID → (USPS state, NAME)."""
    lines = tsv.splitlines()
    if not lines:
        raise RuntimeError("Empty gazetteer TSV from Census")

    header = [c.strip().upper() for c in lines[0].split("\t")]
    try:
        i_state = header.index("USPS")
        i_geoid = header.index("GEOID")
        i_name = header.index("NAME")
    except ValueError as e:
        raise RuntimeError(f"Unexpected gazetteer header columns: {header}") from e

    out: dict[str, tuple[str, str]] = {}
    for line in lines[1:]:
        cols = line.split("\t")
        if len(cols) <= max(i_state, i_geoid, i_name):
            continue
        state = cols[i_state].strip().upper()
        geoid = cols[i_geoid].strip()
        name = cols[i_name].strip()
        if state and geoid and name:
            out[geoid] = (state, name)
    return out


def _parse_qcew(lines: Iterable[str], geo: dict[str, tuple[str, str]]) -> dict[str, int]:
    """Parse a QCEW annual CSV, keeping county-total employment.

    Keeps ``agglvl_code == "70"`` / ``own_code == "0"`` rows — one per county,
    all ownerships, all industries — and reads ``annual_avg_emplvl``. The files
    also contain national, state and MSA aggregates plus "unknown or
    undefined" pseudo-counties (area_fips ending 999); the gazetteer join drops
    everything that isn't a real county.
    """
    reader = csv.DictReader(lines)
    if reader.fieldnames is None:
        raise RuntimeError("Empty QCEW CSV from BLS")
    fields = {f.strip().lower() for f in reader.fieldnames}
    missing = {"area_fips", "own_code", "agglvl_code", "annual_avg_emplvl"} - fields
    if missing:
        raise RuntimeError(f"Unexpected QCEW CSV columns; missing {sorted(missing)}")

    out: dict[str, int] = {}
    unmatched = 0

    for row in reader:
        if (row.get("agglvl_code") or "").strip() != _QCEW_COUNTY_AGGLVL:
            continue
        if (row.get("own_code") or "").strip() != _QCEW_ALL_OWNERSHIPS:
            continue
        geoid = (row.get("area_fips") or "").strip()
        entry = geo.get(_FIPS_RECODES.get(geoid, geoid))
        if entry is None:
            unmatched += 1
            continue
        try:
            emp = int(row.get("annual_avg_emplvl") or "")
        except ValueError:
            continue
        if emp <= 0:  # zero means suppressed for disclosure, not truly empty
            continue

        state, name = entry
        key = f"{state}|{_strip_county_suffix(name.lower())}"
        if key not in out:
            out[key] = emp

    if unmatched:
        log.info("%d QCEW area rows had no gazetteer match (skipped)", unmatched)
    return out


def _county_total_lines(lines: Iterable[str]) -> Iterator[str]:
    """The header and the county-total rows of a singlefile (millions of rows)."""
    for i, line in enumerate(lines):
        if i == 0 or f'"10","{_QCEW_COUNTY_AGGLVL}"' in line:
            yield line


def fetch_gazetteer() -> dict[str, tuple[str, str]]:
    return _parse_gazetteer(
        _extract_txt(_fetch(GAZETTEER_URL.format(year=GAZETTEER_YEAR)))
    )


def fetch_year(year: int, geo: dict[str, tuple[str, str]]) -> dict[str, int]:
    """One year's county employment, ``{key: jobs}``.

    Raises NotPublished when BLS has no file for the year.
    """
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "qcew"
        if year >= _FIRST_API_YEAR:
            _fetch_bls(QCEW_API_URL.format(year=year), path)
            with path.open(encoding="utf-8", newline="") as fh:
                counties = _parse_qcew(fh, geo)
        else:
            _fetch_bls(QCEW_FILE_URL.format(year=year), path)
            with zipfile.ZipFile(path) as zf, zf.open(zf.namelist()[0]) as raw:
                text = io.TextIOWrapper(raw, encoding="utf-8", newline="")
                counties = _parse_qcew(_county_total_lines(text), geo)
    if len(counties) < MIN_COUNTIES:
        raise RuntimeError(f"QCEW {year}: only {len(counties)} counties parsed")
    log.info("QCEW %d: %d counties", year, len(counties))
    return counties


def refresh(session: Session, today: date | None = None) -> list[int]:
    """Upsert the two newest years into ``county_employment``; return the years.

    Two, because BLS revises a year after its first release. Raises when last
    year's averages are still missing in ``_OVERDUE_MONTH``.
    """
    today = today or datetime.now(UTC).date()
    geo = fetch_gazetteer()
    insert = pg_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
    done: list[int] = []
    for year in (today.year - 2, today.year - 1):
        try:
            counties = fetch_year(year, geo)
        except NotPublished:
            if year < today.year - 1 or today.month >= _OVERDUE_MONTH:
                raise
            log.info("QCEW %d is not published yet", year)
            continue
        rows = [
            {"county_key": k, "year": year, "employment": v} for k, v in counties.items()
        ]
        for i in range(0, len(rows), 1_000):
            stmt = insert(CountyEmployment).values(rows[i : i + 1_000])
            session.execute(
                stmt.on_conflict_do_update(
                    index_elements=["county_key", "year"],
                    set_={"employment": stmt.excluded.employment},
                )
            )
        done.append(year)
    return done


def _year_range(value: str) -> range:
    first, _, last = value.partition("-")
    return range(int(first), int(last or first) + 1)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--years",
        type=_year_range,
        default=range(FIRST_YEAR, datetime.now(UTC).year),
        help="Year or range, e.g. 1990-2025 (default: all; a last year not published "
        "yet is skipped)",
    )
    parser.add_argument("--output", type=Path, default=OUT_PATH)
    args = parser.parse_args()

    geo = fetch_gazetteer()
    log.info("Parsed %d gazetteer counties", len(geo))

    by_year: dict[int, dict[str, int]] = {}
    for year in args.years:
        try:
            by_year[year] = fetch_year(year, geo)
        except NotPublished:
            if year != args.years[-1]:
                raise
            log.info("QCEW %d is not published yet", year)

    years = sorted(by_year)
    keys = sorted({k for counties in by_year.values() for k in counties})
    payload = {
        "source": "QCEW",
        "years": years,
        "counties": {k: [by_year[y].get(k) for y in years] for k in keys},
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(args.output, "wt", encoding="utf-8", compresslevel=9) as fh:
        json.dump(payload, fh, separators=(",", ":"))
    log.info(
        "Wrote %d counties, %d years to %s (%.1f KB)",
        len(keys),
        len(years),
        args.output,
        args.output.stat().st_size / 1024,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
