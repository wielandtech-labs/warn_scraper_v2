"""Kentucky WARN scraper.

Source:  https://kcc.ky.gov/employer/Pages/Business-Downsizing-Assistance---WARN.aspx
Data:    Cumulative YTD CSV files in a SharePoint document library.

The file listing page requires authentication, but the SharePoint REST API is
publicly accessible:
  https://kcc.ky.gov/_api/web/GetFolderByServerRelativeUrl(
      '/WARN notices/WARN Notices {year}')/Files

fetch() queries this API to discover the most recent CSV, then downloads it.
Each CSV is cumulative (all notices for the current year to date).

CSV columns (header quirk: first column is "Company: Company Name"):
  Company: Company Name | Notice Type | Notice: Notice Number |
  Closure or Layoff? | County | Date Received | NAICS | Notice URL |
  Number of Employees Affected | Projected Date | Trade |
  Type of Employees Affected | Workforce Board
"""
from __future__ import annotations

import csv
import io
import re
from datetime import date, datetime
from urllib.parse import quote

import httpx
from bs4 import BeautifulSoup

from warn_v2.scrapers._helpers import as_date, as_int, as_str
from warn_v2.scrapers.base import NoticeRow, ParseFailed, ScrapeFailed
from warn_v2.scrapers.bundled import DATA_DIR, load_archive
from warn_v2.scrapers.registry import register

_LANDING_URL = (
    "https://kcc.ky.gov/employer/Pages/Business-Downsizing-Assistance---WARN.aspx"
)
_SP_API = (
    "https://kcc.ky.gov/_api/web/GetFolderByServerRelativeUrl("
    "'/WARN notices/WARN Notices {year}')/Files"
)
_BASE_URL = "https://kcc.ky.gov"

_UA = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
    )
}

_DATE_YEAR_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
_LEADING_INT = re.compile(r"\d+")


def _discover_csv_url(year: int) -> str | None:
    """Query the SharePoint API to find the most recent CSV for *year*.

    Picks by TimeLastModified, not by name: the folder mixes naming schemes
    ("WARN Report-2026-10-28-09-00-05.csv", "WARN Report 12092026.csv"), so
    no name order tracks recency.
    """
    api_url = _SP_API.format(year=year) + "?$select=Name,TimeLastModified"
    try:
        r = httpx.get(api_url, headers=_UA, timeout=30, follow_redirects=True)
        r.raise_for_status()
    except httpx.HTTPError:
        return None
    latest = _latest_file(r.content, ".csv")
    if latest is None:
        return None
    path = f"/WARN notices/WARN Notices {year}/{latest}"
    return _BASE_URL + quote(path)


def _latest_file(listing: bytes, suffix: str) -> str | None:
    """Name of the most recently modified *suffix* file in a SharePoint listing.

    Ties on TimeLastModified break by name.
    """
    soup = BeautifulSoup(listing, "xml")
    candidates: list[tuple[str, str]] = []  # (last_modified, name)
    for props in soup.find_all("properties"):
        name_tag = props.find("Name")
        mod_tag = props.find("TimeLastModified")
        if name_tag is None or not name_tag.text.lower().endswith(suffix):
            continue
        candidates.append((mod_tag.text if mod_tag else "", name_tag.text))
    return max(candidates)[1] if candidates else None


# The SharePoint folders switched to cumulative CSV exports in 2025; the
# .xlsx workbooks uploaded alongside them carry one sheet per year back to
# 2017, so a single recent workbook holds the whole pre-CSV history.  Sheets
# for CSV-era years are skipped — those rows are already ingested from the
# CSVs, and the workbook renders some fields differently (county format),
# which would insert near-miss duplicates.
_CSV_ERA_START = 2025


def _discover_workbook_urls() -> list[str]:
    """Find the most recently modified .xlsx workbook for backfill-historical.

    Searches the current year's folder first, then back one year — CSV-only
    folders (no .xlsx) are skipped.  Returns at most one URL: any single
    workbook contains every historical year as its own sheet, so ingesting
    more than one would only re-insert the same rows.

    Only 2021-and-earlier folders hold .xls (pre-xml) files; those same years
    appear as sheets in the newer .xlsx workbooks, so xlrd is not needed.
    """
    year = date.today().year
    for y in (year, year - 1):
        api_url = _SP_API.format(year=y) + "?$select=Name,TimeLastModified"
        try:
            r = httpx.get(api_url, headers=_UA, timeout=30, follow_redirects=True)
            r.raise_for_status()
        except httpx.HTTPError:
            continue
        latest = _latest_file(r.content, ".xlsx")
        if latest is not None:
            path = f"/WARN notices/WARN Notices {y}/{latest}"
            return [_BASE_URL + quote(path)]
    return []


# The bundled 1998-2016 archive workbook uses older column titles than the
# 2017+ sheets of the live workbooks; map them onto the names the row loop
# reads.
_HEADER_ALIASES = {
    "closure/layoff": "closure or layoff?",
    "projected dates": "projected date",
    "workforce area": "region",
    "local area": "region",
}


def parse_ky_workbook(raw: bytes) -> list[NoticeRow]:
    """Parse the per-year sheets of a KY WARN workbook (pre-CSV-era years only).

    Sheet names are years — plain ("2017") in the live workbooks, prefixed
    ("WARN 1998") in the bundled 1998-2016 archive. Columns (2024-era; older
    sheets vary, see _HEADER_ALIASES):
      Date Received | Region | County | Company Name | NAICS Code | Employees |
      Closure or Layoff? | Projected Date | Trade | Notice URL | Notice Link
    """
    import openpyxl

    try:
        wb = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    except Exception as e:
        raise ParseFailed(f"KY workbook: could not open: {e}") from e

    rows: list[NoticeRow] = []
    for ws in wb.worksheets:
        title = str(ws.title).strip()
        if title.lower().startswith("warn "):
            title = title[5:].strip()
        try:
            sheet_year = int(title)
        except ValueError:
            continue
        if sheet_year >= _CSV_ERA_START:
            continue

        col: dict[str, int] = {}
        for values in ws.iter_rows(values_only=True):
            if not col:
                header = [_normalize_header(str(c)) if c is not None else "" for c in values]
                for i, h in enumerate(header):
                    if not h:
                        continue
                    # Old sheets title the county column "County: Local  Name"
                    # or "County/Counties".
                    if h.startswith("county"):
                        h = "county"
                    col[_HEADER_ALIASES.get(h, h)] = i
                if "company name" not in col or "date received" not in col:
                    raise ParseFailed(
                        f"KY workbook sheet {ws.title!r}: unexpected header {header}"
                    )
                continue

            def _get(key: str, _col=col, _values=values) -> object:
                i = _col.get(key)
                return _values[i] if i is not None and i < len(_values) else None

            employer = as_str(_get("company name"))
            if not employer:
                continue
            notice_date = as_date(_get("date received"))
            if notice_date is None:
                notice_date = _repair_year_typo(_get("date received"), sheet_year)
            if notice_date is None:
                continue
            rows.append(
                NoticeRow(
                    state="KY",
                    employer=employer,
                    notice_date=notice_date,
                    effective_date=as_date(_get("projected date")),
                    layoff_count=as_int(_get("employees")),
                    closure_type=as_str(_get("closure or layoff?")),
                    county=as_str(_get("county")),
                    raw_notice_url=as_str(_get("notice url")) or None,
                    source_url=_LANDING_URL,
                    extra={"wda": as_str(_get("region")) or ""},
                )
            )
    if not rows:
        raise ParseFailed("KY workbook: no pre-CSV-era rows parsed")
    return rows


def _normalize_header(h: str) -> str:
    """Lowercase, collapse whitespace, strip 'company: ' prefix quirk."""
    key = " ".join(h.lower().split())
    # First column is "company: company name" — normalise to "company name"
    if key.startswith("company:"):
        key = key[key.index(":") + 1 :].strip()
    return key


def _repair_year_typo(value: object, sheet_year: int) -> date | None:
    """Repair a date cell whose year is a digit-transposition of the sheet year.

    as_date() rejects implausible years, so the '2106-07-06' cell on the
    archive workbook's 2016 sheet ('2016' typed with its middle digits
    swapped) would silently drop its row. When the raw cell is a datetime
    whose year is spelled with exactly the sheet year's digits, the year is a
    source typo — return the date with the sheet's year instead.
    """
    if (
        isinstance(value, datetime)
        and value.year != sheet_year
        and sorted(str(value.year)) == sorted(str(sheet_year))
    ):
        return date(sheet_year, value.month, value.day)
    return None


# ---------------------------------------------------------------------------
# Historical backfill: bundled 1998-2016 archive workbook (Mode 3b)
# ---------------------------------------------------------------------------
# The live SharePoint library's workbooks carry per-year sheets back to 2017
# only; the older history lived in 'WARN Report 2016.xlsx', which is gone
# from the live library. A Wayback capture (20161222125836) of that workbook
# is committed as ky_archive.tar.gz so prod backfill Jobs never touch the
# Wayback Machine. Its sheets are titled 'WARN 1998' ... 'WARN 2016';
# parse_ky_workbook reads both title styles. The capture predates year-end,
# so the final week of Dec 2016 may be missing.


def ky_archive_files() -> list[tuple[str, bytes]]:
    """Members of the bundled KY 1998-2016 archive (backfill Mode 3b)."""
    return load_archive(DATA_DIR / "ky_archive.tar.gz")


class KYScraper:
    state = "KY"
    source_url = _LANDING_URL
    expected_row_range = (5, 5_000)
    required_fields = frozenset({"employer", "notice_date"})

    def fetch(self) -> bytes:
        for year in (date.today().year, date.today().year - 1):
            csv_url = _discover_csv_url(year)
            if csv_url:
                break
        if not csv_url:
            raise ScrapeFailed("KY: could not discover current CSV URL")
        try:
            r = httpx.get(csv_url, headers=_UA, timeout=60, follow_redirects=True)
            r.raise_for_status()
            return r.content
        except httpx.HTTPError as e:
            raise ScrapeFailed(f"GET {csv_url}: {e}") from e

    def parse(self, raw: bytes) -> list[NoticeRow]:
        try:
            text = raw.decode("utf-8-sig")  # BOM-safe
        except UnicodeDecodeError:
            try:
                text = raw.decode("latin-1")
            except Exception as e:
                raise ParseFailed(f"KY CSV: decode error: {e}") from e

        try:
            reader = csv.DictReader(io.StringIO(text))
            raw_rows = list(reader)
        except Exception as e:
            raise ParseFailed(f"KY CSV: parse error: {e}") from e

        if not raw_rows:
            raise ParseFailed("KY CSV: no data rows found")

        # Build normalised field-name map from the actual CSV header
        fieldnames = reader.fieldnames or []
        if not fieldnames:
            raise ParseFailed("KY CSV: missing header row")
        norm = {_normalize_header(f): f for f in fieldnames}

        def _get(raw_row: dict, key: str, *fallbacks: str) -> str:
            for k in (key, *fallbacks):
                orig = norm.get(k, k)
                if orig in raw_row:
                    return raw_row[orig].strip()
            return ""

        rows: list[NoticeRow] = []
        for raw_row in raw_rows:
            employer = _get(raw_row, "company name")
            if not employer:
                continue

            notice_date = as_date(_get(raw_row, "date received"))
            if notice_date is None:
                continue

            eff_raw = _get(raw_row, "projected date")
            effective_date = as_date(eff_raw) if eff_raw else None

            count_raw = _get(raw_row, "number of employees affected")
            m = _LEADING_INT.search(count_raw)
            layoff_count = as_int(m.group()) if m else None

            closure_type = as_str(_get(raw_row, "closure or layoff?"))
            county = as_str(_get(raw_row, "county"))
            raw_notice_url = as_str(_get(raw_row, "notice url")) or None
            wda = _get(raw_row, "workforce board")
            notice_num = _get(raw_row, "notice number", "notice: notice number")

            rows.append(
                NoticeRow(
                    state="KY",
                    employer=employer,
                    notice_date=notice_date,
                    effective_date=effective_date,
                    layoff_count=layoff_count,
                    closure_type=closure_type,
                    county=county,
                    raw_notice_url=raw_notice_url,
                    source_url=_LANDING_URL,
                    extra={
                        "wda": wda,
                        "notice_number": notice_num,
                    },
                )
            )
        return rows


register(KYScraper())
