"""Ohio WARN scraper.

Source: https://jfs.ohio.gov/job-workforce-services/job-programs-and-services/
        submit-a-warn-notice/current-public-notices-of-layoffs-and-closures
Administered by the Ohio Department of Job and Family Services (JFS).

In June 2026 JFS replaced its WebSphere portal with a Next.js site, retiring the
old deep-link (it now 404s) and the JS-rendered table. The current-notices page
references a plain CSV on the Cloudinary-backed asset host (dam.assets.ohio.gov);
fetch() scrapes that ``csvUrl`` off the page and downloads the CSV directly, so
no headless browser is needed any more. The CSV's ``URL`` column links the
per-notice PDF.

Schema (CSV header row, confirmed live June 2026):
  Company | Date Received | URL | City/County | Layoff/Closure |
  Potential Number Affected | Layoff Date(s) | Phone Number | Union
The CSV leads with a column-visibility row ("s"/"h" flags) and a blank row
before this header.
"""
from __future__ import annotations

import csv
import functools
import io
import logging
import re
from bisect import bisect_right
from datetime import date, timedelta
from itertools import pairwise

import httpx
from bs4 import BeautifulSoup

from warn_v2.geo.county_centroids import lookup as county_lookup
from warn_v2.scrapers._helpers import as_date, as_int, as_str
from warn_v2.scrapers.base import NoticeRow, ParseFailed, ScrapeFailed
from warn_v2.scrapers.registry import register

log = logging.getLogger(__name__)

SOURCE_URL = (
    "https://jfs.ohio.gov/job-workforce-services/job-programs-and-services/"
    "submit-a-warn-notice/current-public-notices-of-layoffs-and-closures"
)

# Realistic Chrome UA — the JFS site and historical Wayback fetches both prefer it.
_CHROME_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

_DATE_RE = re.compile(r"\d{1,2}/\d{1,2}/\d{4}")
# JFS marks a revised filing "UPDATE Acme Inc" / "UPDATE 2 Acme Inc", or only in
# the letter's file name ("Update_Marc_Glassman_Inc..pdf").
_UPDATE_NAME_RE = re.compile(r"updated?\b", re.IGNORECASE)
_UPDATE_FILE_RE = re.compile(r"/(?:UPDATE|Updated?(?![a-z]))[^/]*$")
# The current-notices page embeds the data file as a dam.assets.ohio.gov CSV URL.
_CSV_URL_RE = re.compile(r"https://dam\.assets\.ohio\.gov/\S+?\.csv")


class OHScraper:
    state = "OH"
    source_url = SOURCE_URL
    expected_row_range = (5, 300)
    required_fields = frozenset({"employer", "notice_date"})
    raw_notice_url_is_pdf = True

    def fetch(self) -> bytes:
        """Scrape the CSV link off the current-notices page, then fetch the CSV."""
        try:
            with httpx.Client(
                headers={"User-Agent": _CHROME_UA}, timeout=60, follow_redirects=True
            ) as client:
                page = client.get(SOURCE_URL)
                page.raise_for_status()
                csv_url = _extract_csv_url(page.text)
                resp = client.get(csv_url)
                resp.raise_for_status()
                return resp.content
        except httpx.HTTPError as exc:
            raise ScrapeFailed(f"OH: {exc}") from exc

    def parse(self, raw: bytes) -> list[NoticeRow]:
        text = raw.decode("utf-8-sig", errors="replace")
        records = [r for r in csv.reader(io.StringIO(text)) if any(c.strip() for c in r)]

        # Skip the leading visibility row by locating the header via its
        # "Company" cell (the visibility row is just "s"/"h" flags).
        header_idx = next(
            (i for i, r in enumerate(records) if any(c.strip().lower() == "company" for c in r)),
            None,
        )
        if header_idx is None:
            raise ParseFailed(f"OH CSV: no header row found; first rows={records[:2]}")
        header = [c.strip().lower() for c in records[header_idx]]

        def _find(*needles: str) -> int | None:
            return next(
                (i for i, name in enumerate(header) if any(n in name for n in needles)),
                None,
            )

        i_company = _find("company")
        i_date = _find("received")
        if i_company is None or i_date is None:
            raise ParseFailed(f"OH CSV: unexpected header: {records[header_idx]}")
        i_url = _find("url")
        i_cc = _find("city", "county")
        i_type = _find("closure")
        i_count = _find("affected", "number")
        i_ldate = _find("layoff date")
        i_union = _find("union")
        i_wid = _find("notice id")

        def _cell(row: list[str], i: int | None) -> str:
            return row[i].strip() if i is not None and i < len(row) and row[i] else ""

        rows: list[NoticeRow] = []
        for row in records[header_idx + 1 :]:
            employer = as_str(_cell(row, i_company))
            notice_date = as_date(_cell(row, i_date))
            if notice_date is None:
                # Compound cells ("12/30/2024 & 12/24/2024") — take the first date.
                m = _ANY_DATE_RE.search(_cell(row, i_date))
                notice_date = as_date(m.group(0)) if m else None
            if not employer or notice_date is None:
                continue

            # City/County is "Toledo/Lucas" — split on "/"
            city = county = None
            cc = _cell(row, i_cc)
            if cc:
                parts = cc.split("/", 1)
                city = as_str(parts[0])
                county = as_str(parts[1]) if len(parts) > 1 else None

            # Year CSVs use 2-digit layoff-date years ("2/21/25") — _ANY_DATE_RE
            # accepts both widths.
            m = _ANY_DATE_RE.search(_cell(row, i_ldate))
            url = _cell(row, i_url)
            extra: dict[str, str] = {}
            if _cell(row, i_union):
                extra["union"] = _cell(row, i_union)
            if _cell(row, i_wid):
                extra["warn_id"] = _cell(row, i_wid)

            rows.append(
                NoticeRow(
                    state="OH",
                    employer=employer,
                    notice_date=notice_date,
                    effective_date=as_date(m.group(0)) if m else None,
                    layoff_count=as_int(_cell(row, i_count)),
                    closure_type=as_str(_cell(row, i_type)),
                    city=city,
                    county=county,
                    raw_notice_url=url if url.startswith("http") else None,
                    source_url=SOURCE_URL,
                    is_amendment=bool(
                        _UPDATE_NAME_RE.match(employer) or _UPDATE_FILE_RE.search(url)
                    ),
                    extra=extra,
                )
            )

        if not rows:
            raise ParseFailed("OH CSV: no data rows parsed")
        return rows


def _extract_csv_url(html: str) -> str:
    m = _CSV_URL_RE.search(html)
    if m is None:
        raise ScrapeFailed("OH: no CSV link found on current-notices page")
    return m.group(0)


def _parse_oh_html_table(raw: bytes) -> list[NoticeRow]:
    """Parse a JFS WARN HTML table (the 2020-2022 archive.stm layout).

    The live scraper moved to CSV, but the historical backfill still replays
    archived ".stm" pages whose table matches the old live schema.
    """
    soup = BeautifulSoup(raw, "html.parser")
    table = soup.find("table")
    if table is None:
        raise ParseFailed("no <table> found on OH WARN page")

    all_trs = table.find_all("tr")
    if not all_trs:
        raise ParseFailed("OH WARN table has no rows")

    header_cells = [_text(td).lower() for td in all_trs[0].find_all(["td", "th"])]
    col = {name: i for i, name in enumerate(header_cells)}

    company_col = next((c for c in col if "company" in c), None)
    date_col = next((c for c in col if "received" in c), None)
    if company_col is None or date_col is None:
        raise ParseFailed(
            f"unexpected OH header — company or date column missing: {header_cells}"
        )

    city_col = next((c for c in col if "city" in c or "county" in c), None)
    type_col = next((c for c in col if "layoff" in c and "closure" in c), None)
    count_col = next((c for c in col if "affected" in c or "number" in c), None)
    layoff_date_col = next((c for c in col if "layoff" in c and "date" in c), None)

    rows: list[NoticeRow] = []
    for tr in all_trs[1:]:
        cells = tr.find_all(["td", "th"])
        if len(cells) <= max(col[company_col], col[date_col]):
            continue
        employer = as_str(_text(cells[col[company_col]]))
        if not employer:
            continue
        notice_date = as_date(_text(cells[col[date_col]]))
        if notice_date is None:
            continue

        # City/County is "Toledo/Lucas" — split on "/"
        city = county = None
        if city_col is not None and col[city_col] < len(cells):
            cc = _text(cells[col[city_col]])
            parts = cc.split("/", 1)
            city = as_str(parts[0])
            county = as_str(parts[1]) if len(parts) > 1 else None

        effective_date = None
        if layoff_date_col is not None and col[layoff_date_col] < len(cells):
            m = _DATE_RE.search(_text(cells[col[layoff_date_col]]))
            if m:
                effective_date = as_date(m.group(0))

        rows.append(
            NoticeRow(
                state="OH",
                employer=employer,
                notice_date=notice_date,
                effective_date=effective_date,
                layoff_count=(
                    as_int(_text(cells[col[count_col]]))
                    if count_col is not None and col[count_col] < len(cells)
                    else None
                ),
                closure_type=(
                    as_str(_text(cells[col[type_col]]))
                    if type_col is not None and col[type_col] < len(cells)
                    else None
                ),
                city=city,
                county=county,
                source_url=SOURCE_URL,
            )
        )

    if not rows:
        raise ParseFailed("OH WARN page: no data rows parsed from table")
    return rows


def _text(cell) -> str:
    return " ".join(cell.get_text(" ", strip=True).split())


# ---------------------------------------------------------------------------
# Historical backfill (1996-2024) — sources probed 2026-06-12, re-probed
# 2026-07-06 after the JFS site restructure; see docs/historical-sources.md.
# Four era formats, none needing Playwright:
#
#   1996-2006  per-year PDFs (jfs.ohio.gov/warn/WARN_{y}.pdf / Warn_{y}.pdf),
#              gone from the live site -> Wayback replay
#   2007-2019  per-year ".stm" files that actually serve Excel-exported PDFs
#              -> Wayback replay pinned per year via the CDX index (the old
#              nearest-to-2020 anchor resolved 2007-09/2011/2013 to dead 302
#              captures); anchored slug variants remain as fallback
#   2020-2022  archive.stm?year=Y HTML pages (same table layout the live
#              scraper parses) -> Wayback replay
#   2021-      per-year pages on the current (June-2026) site linking a
#              dam.assets.ohio.gov CSV — same shape the live scraper parses;
#              fallback: Wayback captures of the retired portal pages with
#              the table embedded as JSON in <div id="js-placeholder-json-data">
#              (2021-2024 only)
# ---------------------------------------------------------------------------

_WAYBACK = "https://web.archive.org/web/{ts}id_/{url}"
_PORTAL_BASE = (
    "https://jfs.ohio.gov/job-services-and-unemployment/job-services/"
    "job-programs-and-services/submit-a-warn-notice"
)

_FETCH_UA = {"User-Agent": _CHROME_UA}

# Left edge of each column after the first (company, city, count, layoff date,
# phone, union, WARN ID) in each year's PDF, in points. The files are closed
# history, so the edges are written down rather than guessed: the 2005-08 and
# 2012-19 tables have ruled columns, and in the others these x positions fall in
# the blank strip between two columns on every page.
_PDF_COLUMNS: dict[int, tuple[int, ...]] = {
    1996: (65, 237, 306, 347, 404, 482, 538),
    1997: (58, 218, 310, 347, 398, 466, 523),
    1998: (62, 221, 306, 348, 404, 477, 527),
    1999: (60, 214, 308, 350, 406, 478, 520),
    2000: (54, 230, 326, 366, 411, 474, 542),
    2001: (74, 312, 415, 458, 514, 598, 665),
    2002: (68, 328, 446, 488, 550, 629, 695),
    2003: (83, 312, 405, 456, 515, 612, 673),
    2004: (105, 393, 540, 598, 671, 754, 821),
    2005: (97, 222, 285, 327, 382, 443, 505),
    2006: (133, 261, 362, 440, 517, 628, 709),
    2007: (127, 310, 391, 451, 517, 595, 664),
    2008: (127, 305, 391, 451, 517, 595, 664),
    2009: (111, 266, 349, 395, 511, 588, 671),
    2010: (104, 316, 433, 477, 546, 615, 670),
    2011: (91, 263, 392, 450, 515, 575, 639),
    2012: (108, 228, 342, 433, 505, 585, 661),
    2013: (106, 216, 306, 365, 443, 523, 639),
    2014: (124, 233, 324, 382, 460, 541, 657),
    2015: (121, 225, 350, 407, 482, 559, 670),
    2016: (121, 226, 360, 416, 491, 569, 680),
    2017: (134, 397, 550, 645, 723, 808, 940),
    2018: (99, 292, 405, 475, 532, 595, 693),
    2019: (101, 284, 381, 456, 518, 579, 685),
}
# Page titles start above this line, and every table row below it.
_PDF_TITLE_TOP = 45
# Some received dates are mistyped: "1028/02", "03/0700", "3/26/209".
_RECEIVED_RE = re.compile(r"(\d{1,2})/?(\d{2}|\d)/?(\d+)")
_EXCEL_EPOCH = date(1899, 12, 30)
# PDF-era files use 2-digit years ("2/28/01"); the live-table regex requires 4.
_ANY_DATE_RE = re.compile(r"\d{1,2}/\d{1,2}/\d{2,4}")
_MONTHS_ALT = (
    "january|february|march|april|may|june|july|august|september|october|"
    "november|december"
)
# Every way the PDF files write a full layoff date: 2/28/01, 06-03-2011,
# 17-Jun-11 and "May 26, 2009".
_LAYOFF_DATE_RE = re.compile(
    rf"\d{{1,2}}([/-])\d{{1,2}}\1(?:\d{{4}}|\d{{2}})(?!\d)|\d{{1,2}}-[a-z]{{3}}-\d{{2}}\b"
    rf"|(?:{_MONTHS_ALT})\s+\d{{1,2}},?\s+\d{{4}}",
    re.IGNORECASE,
)
_COUNT_RANGE_RE = re.compile(r"(\d+)\s*(?:-|\u2010|to)\s*(\d+)")


def _portal_url(year: int) -> str:
    """Per-year page on the portal JFS retired in June 2026 (Wayback fallback)."""
    # 2021/2022 parent slugs end "-sa"; 2023/2024 don't.
    stem = f"{year}-public-notices-of-layoffs-and-closures"
    sa = "-sa" if year <= 2022 else ""
    return f"{_PORTAL_BASE}/{stem}{sa}/{stem}"


def _year_page_url(year: int) -> str:
    """Per-year page on the current (June-2026) JFS site; links the year CSV."""
    return f"{SOURCE_URL.rsplit('/', 1)[0]}/{year}-public-notices-of-layoffs-and-closures"


_CDX_API = "https://web.archive.org/cdx/search/cdx"
# Per-year .stm filenames: WARN_2011.stm, WARN2014.stm, WARN-2012.stm,
# 2011WARNNotices.stm — anchored to the path tail so per-notice .stm files
# under /warn/pdf/ and junk variants ("WARN2018.stm:") don't match.
_STM_FILE_RE = re.compile(
    r"/warn/(?:warn[_-]?(\d{4})|(\d{4})warnnotices)\.stm$", re.IGNORECASE
)


@functools.lru_cache(maxsize=1)
def _stm_replay_urls() -> dict[int, str]:
    """Wayback replay URL of the latest good capture per .stm-era year.

    Era .stm files serve Excel-exported PDFs, so a good capture is
    statuscode 200 AND mimetype application/pdf — late captures of the same
    URLs are text/html soft pages served with 200 (seen 2025-02).

    Returns {} when the CDX query fails; callers fall back to the anchored
    slug variants in _oh_year_sources.
    """
    import time

    for attempt in (1, 2):
        time.sleep(_WAYBACK_DELAY)
        try:
            r = httpx.get(
                _CDX_API,
                params={
                    "url": "jfs.ohio.gov/warn/*",
                    "output": "json",
                    "fl": "timestamp,original",
                    "filter": [
                        "statuscode:200",
                        "mimetype:application/pdf",
                        r"urlkey:.*\.stm.*",
                    ],
                },
                headers=_FETCH_UA,
                timeout=120,
            )
            r.raise_for_status()
            captures = r.json()
            break
        except (httpx.HTTPError, ValueError):
            if attempt == 1:
                time.sleep(_WAYBACK_BACKOFF)
                continue
            return {}
    if not isinstance(captures, list):
        return {}
    best: dict[int, tuple[str, str]] = {}
    for cap in captures[1:]:
        if not (isinstance(cap, list) and len(cap) == 2):
            continue
        ts, original = cap
        m = _STM_FILE_RE.search(str(original))
        if m is None:
            continue
        year = int(m.group(1) or m.group(2))
        if year not in best or ts > best[year][0]:
            best[year] = (ts, original)
    return {y: _WAYBACK.format(ts=ts, url=orig) for y, (ts, orig) in best.items()}


def _oh_year_sources(year: int) -> list[str]:
    """Candidate URLs for one year, most preferred first."""
    if 1996 <= year <= 2003:
        return [_WAYBACK.format(ts="2005", url=f"http://jfs.ohio.gov/warn/WARN_{year}.pdf")]
    if 2004 <= year <= 2006:
        return [_WAYBACK.format(ts="2009", url=f"http://jfs.ohio.gov/warn/Warn_{year}.pdf")]
    if 2007 <= year <= 2019:
        urls = []
        pinned = _stm_replay_urls().get(year)
        if pinned:
            urls.append(pinned)
        slugs = (
            f"WARN_{year}.stm",
            f"WARN{year}.stm",
            f"WARN-{year}.stm",
            f"{year}WARNNotices.stm",
        )
        urls += [
            _WAYBACK.format(ts="2020", url=f"http://jfs.ohio.gov/warn/{slug}")
            for slug in slugs
        ]
        return urls
    if year >= 2020:
        urls = []
        if year >= 2021:
            # JFS adds a year page once a year closes (2025's was absent at the
            # 2026-07-06 probe, live by 2026-10-16). The current year has none;
            # the live scraper covers it.
            urls.append(_year_page_url(year))
        if 2021 <= year <= 2024:
            # Old-portal capture (all four year pages captured 2025-06 with
            # status 200 — verified 2026-07-06).
            urls.append(_WAYBACK.format(ts="20250601", url=_portal_url(year)))
        if year <= 2022:
            urls.append(
                _WAYBACK.format(
                    ts="2023", url=f"https://jfs.ohio.gov/warn/archive.stm?year={year}"
                )
            )
        return urls
    return []


def _looks_like_oh_data(raw: bytes) -> bool:
    if raw[:4] == b"%PDF":
        return True
    if b"js-placeholder-json-data" in raw:
        return True
    lower = raw.lower()
    return b"date received" in lower or b"date rcd" in lower


# web.archive.org throttles request bursts (connection refusals after ~30
# rapid requests — observed 2026-06-12: the .stm era's 4-variants-per-year
# loop tripped it and every Wayback fetch failed for the rest of the run).
_WAYBACK_DELAY = 3.0
_WAYBACK_BACKOFF = 30.0


def _fetch_oh_year(year: int) -> bytes | None:
    import time

    import httpx

    for url in _oh_year_sources(year):
        is_wayback = "web.archive.org" in url
        for attempt in (1, 2):
            if is_wayback:
                time.sleep(_WAYBACK_DELAY)
            try:
                r = httpx.get(url, headers=_FETCH_UA, timeout=120, follow_redirects=True)
                r.raise_for_status()
            except httpx.HTTPError:
                if is_wayback and attempt == 1:
                    time.sleep(_WAYBACK_BACKOFF)
                    continue
                break
            if _looks_like_oh_data(r.content):
                return r.content
            # June-2026 year pages don't embed the data — they link a CSV on
            # the DAM host; follow it.
            m = _CSV_URL_RE.search(r.text)
            if m:
                try:
                    csv_r = httpx.get(
                        m.group(0), headers=_FETCH_UA, timeout=120, follow_redirects=True
                    )
                    csv_r.raise_for_status()
                except httpx.HTTPError:
                    break
                if _looks_like_oh_data(csv_r.content):
                    return csv_r.content
            break  # got a response, but it's a soft-404 shell — next candidate
    return None


def _own_year_rows(rows: list[NoticeRow], year: int) -> list[NoticeRow]:
    """Keep only rows dated in the file's own year.

    Some per-year era files carry the previous year's listing appended (the
    CDX-pinned WARN_2013.stm ends with a 2012 section in a different column
    layout that line-parses into fragments — numeric employers, dates as
    cities). Each year's own file is the canonical source for its rows, so
    cross-year rows are dropped wholesale rather than cherry-picked.
    """
    kept = [r for r in rows if r.notice_date is None or r.notice_date.year == year]
    if len(kept) != len(rows):
        log.info(
            "OH %d: dropped %d cross-year rows (the adjacent year's file is "
            "canonical for them)", year, len(rows) - len(kept),
        )
    return kept


def parse_oh_year(raw: bytes, year: int) -> list[NoticeRow]:
    """Dispatch on content shape: era PDF, portal JSON, year CSV, or HTML table."""
    if raw[:4] == b"%PDF":
        return _own_year_rows(_parse_oh_pdf(raw, year), year)
    if b"js-placeholder-json-data" in raw:
        return _parse_oh_portal_json(raw, year)
    if not raw.lstrip().startswith(b"<"):
        # dam.assets year CSV (June-2026 site) — same shape the live scraper
        # parses, but sourced from the per-year page.
        rows = OHScraper().parse(raw)
        for row in rows:
            row.source_url = _year_page_url(year)
        return rows
    # archive.stm pages match the live table layout, but carry extra
    # navigation tables — hand OHScraper.parse just the notices table.
    soup = BeautifulSoup(raw, "html.parser")
    for table in soup.find_all("table"):
        first = table.find("tr")
        header = " ".join(_text(c).lower() for c in first.find_all(["td", "th"])) if first else ""
        if "company" in header and "received" in header:
            return _parse_oh_html_table(str(table).encode())
    raise ParseFailed(f"OH {year}: no WARN table found in archive HTML")


def _parse_oh_portal_json(raw: bytes, year: int) -> list[NoticeRow]:
    import json

    soup = BeautifulSoup(raw, "html.parser")
    div = soup.find(id="js-placeholder-json-data")
    if div is None:
        raise ParseFailed(f"OH {year}: js-placeholder-json-data div not found")
    try:
        data = json.loads(div.get_text())["data"]
    except (ValueError, KeyError) as e:
        raise ParseFailed(f"OH {year}: bad embedded JSON: {e}") from e
    if len(data) < 3:
        raise ParseFailed(f"OH {year}: embedded JSON has no data rows")

    # data[0] is column-type tags, data[1] the header, the rest are rows.
    header = [str(h).lower() for h in data[1]]

    def _find(*needles: str) -> int | None:
        return next(
            (i for i, name in enumerate(header) if any(n in name for n in needles)),
            None,
        )

    i_company = _find("company")
    i_date = _find("received")
    if i_company is None or i_date is None:
        raise ParseFailed(f"OH {year}: unexpected embedded-JSON header: {header}")
    i_url = _find("url")
    i_cc = _find("city")
    i_count = _find("affected", "number")
    i_ldate = _find("layoff date")
    i_union = _find("union")
    i_wid = _find("notice id")

    def _cell(row: list, i: int | None) -> str:
        return str(row[i]).strip() if i is not None and i < len(row) and row[i] else ""

    source_url = _portal_url(year)
    rows: list[NoticeRow] = []
    for row in data[2:]:
        employer = as_str(_cell(row, i_company))
        notice_date = as_date(_cell(row, i_date))
        if not employer or notice_date is None:
            continue

        city = county = None
        cc = _cell(row, i_cc)
        if cc:
            parts = cc.split("/", 1)
            city = as_str(parts[0])
            county = as_str(parts[1]) if len(parts) > 1 else None

        m = _DATE_RE.search(_cell(row, i_ldate))
        url = _cell(row, i_url)
        extra = {}
        if _cell(row, i_union):
            extra["union"] = _cell(row, i_union)
        if _cell(row, i_wid):
            extra["warn_id"] = _cell(row, i_wid)

        rows.append(
            NoticeRow(
                state="OH",
                employer=employer,
                notice_date=notice_date,
                effective_date=as_date(m.group(0)) if m else None,
                layoff_count=as_int(_cell(row, i_count)),
                city=city,
                county=county,
                raw_notice_url=url if url.startswith("http") else None,
                source_url=source_url,
                extra=extra,
            )
        )
    return rows


def _ohio_county(text: str) -> str | None:
    """The Ohio county that ``text`` starts with, or None."""
    words = re.sub(r"[,&]", " ", text).split()
    for n in (2, 1):  # "Van Wert" before "Van"
        name = " ".join(words[:n])
        if county_lookup("OH", name):
            name = re.sub(r"\s+county$", "", name, flags=re.IGNORECASE)
            return name.title() if name.isupper() else name
    return None


def _split_pdf_city(cell: str) -> tuple[str | None, str | None]:
    """(city, county) from a PDF-era city cell.

    1996-2007 files give a bare city, later ones "Toledo (Lucas)" or
    "Toledo/Lucas". A notice for several places ("Conneaut (Ashtabula),
    Grafton (Lorain)", "Columbus/Lewis Center") gets the first.
    """
    candidates = re.findall(r"\(([^)]*)", cell) + cell.split("/")[1:]
    county = next(filter(None, map(_ohio_county, candidates)), None)
    city = re.split(r"[(/,]|\s(?:and|&)\s", cell)[0].strip(" ?")
    return as_str(city.title() if cell.isupper() else city), county


def _excel_serial_date(token: str, year: int) -> date | None:
    """Decode a bare Excel date serial iff it lands near the file's year.

    Layoff dates in a year-Y file run Y..Y+1 (spillover like "01/10/04" in
    WARN_2003); anything decoding outside that window is not a serial.
    """
    d = _EXCEL_EPOCH + timedelta(days=int(token))
    return d if year <= d.year <= year + 1 else None


def _pdf_received(cell: str, year: int) -> date | None:
    # "8/15/2018 Revised 08/17/2018": the first date is when it was received.
    m = _RECEIVED_RE.search(cell.replace(" ", ""))
    if m is None:
        return None
    month, day, y = m.groups()
    # A year that is neither the file's nor the one before is a typo ("02/23/91"
    # among the notices of February 2001). The year before is real: WARN_2013
    # also lists 2012's notices.
    if y not in {f(v) for v in (year, year - 1) for f in (str, lambda v: f"{v % 100:02}")}:
        y = str(year)
    return as_date(f"{month}/{day}/{y}")


def _pdf_count(cell: str) -> int | None:
    """Workers from a count cell; a range ("55 - 63") gives its upper end."""
    cell = re.sub(r"\s*,\s*", "", cell)  # "1 ,200"
    if m := _COUNT_RANGE_RE.search(cell):
        return int(m.group(2))
    if "/" in cell:
        return None  # a date typed into the wrong column
    numbers = re.findall(r"\d+", cell)
    if re.fullmatch(r"\d( \d)+", cell):
        return int("".join(numbers))  # "2 1 3": one number, spaced out
    if re.fullmatch(r"\d+( \d+)+", cell):
        *sites, last = map(int, numbers)  # "242 80": one number per site
        return last if len(sites) > 1 and last == sum(sites) else sum(sites) + last
    return int(numbers[0]) if numbers else None


def _pdf_layoff_date(cell: str, year: int) -> date | None:
    if re.fullmatch(r"\d{5}", cell):
        # The cell lost its Excel date formatting ("37971" in WARN_2003).
        return _excel_serial_date(cell, year)
    # Text extraction can insert spaces around slashes: "2/28 /11".
    m = _LAYOFF_DATE_RE.search(re.sub(r"\s*/\s*", "/", cell))
    return as_date(m.group(0)) if m else None


def _pdf_row(cells: list[str], year: int) -> NoticeRow | None:
    """One table row (date, company, city, count, layoff date, phone, union, id)."""
    received, employer, city_cell, count, layoff_date, _, union, warn_id = cells
    notice_date = _pdf_received(received, year)
    # Titles, headers and footers have neither a date nor a WARN ID. A 1996
    # notice has an ID but no date.
    if not employer or (notice_date is None and not re.match(r"\d", warn_id)):
        return None
    city, county = _split_pdf_city(city_cell)
    extra = {"warn_id": warn_id, "union": union}
    return NoticeRow(
        state="OH",
        employer=employer,
        notice_date=notice_date,
        effective_date=_pdf_layoff_date(layoff_date, year),
        layoff_count=_pdf_count(count),
        city=city,
        county=county,
        source_url=f"http://jfs.ohio.gov/warn/ ({year} archive)",
        extra={k: v for k, v in extra.items() if v},
    )


def _pdf_page_cells(page, edges: tuple[int, ...], ruled: bool) -> list[list[str]]:
    """The page's table as rows of 8 cell texts, wrapped lines joined.

    A cell's lines are centred or bottom-aligned, so a wrapped company name has
    lines above and below its row's date. The ruled line between two rows is
    what says which row a line of text belongs to. The 1996-2004 files have no
    such lines and never wrap: there, each line of text is a row.
    """
    from pdfplumber.utils import extract_words

    columns: list[list[dict]] = [[] for _ in range(len(edges) + 1)]
    for char in page.chars:
        if char["top"] > _PDF_TITLE_TOP:
            columns[bisect_right(edges, (char["x0"] + char["x1"]) / 2)].append(char)
    words = [(i, w) for i, chars in enumerate(columns) for w in extract_words(chars, y_tolerance=1)]

    # Only a rule across both the date and the WARN ID ends a notice: some
    # have rules between their cities, or between "8/15/2018" and "Revised".
    left = {round(e["top"]) for e in page.horizontal_edges
            if min(e["x1"], edges[0]) - e["x0"] > 20}
    right = {round(e["top"]) for e in page.horizontal_edges
             if e["x1"] - max(e["x0"], edges[-1]) > 20}
    rules = sorted(left & right)

    rows: dict[int, list[list[dict]]] = {}
    line_top, line_no = -99.0, 0
    for i, w in sorted(words, key=lambda iw: iw[1]["top"]):
        if w["top"] - line_top > 4:
            line_top, line_no = w["top"], line_no + 1
        w["line"] = line_no
        row_no = bisect_right(rules, (w["top"] + w["bottom"]) / 2) if ruled else line_no
        rows.setdefault(row_no, [[] for _ in columns])[i].append(w)

    table = [rows[row_no] for row_no in sorted(rows)]
    for above, row in pairwise(table):
        # A company name too long for its row is drawn over the next row's
        # name, a point or two higher (twice in 2012).
        top = max((w["top"] for w in row[1] if w["line"] == row[1][0]["line"]), default=0)
        spill = [w for w in row[1] if 1 < top - w["top"] < 4]
        above[1] += spill
        row[1] = [w for w in row[1] if w not in spill]
    return [[_pdf_cell_text(cell) for cell in row] for row in table]


def _pdf_cell_text(words: list[dict]) -> str:
    text, line = "", None
    for w in sorted(words, key=lambda w: (w["line"], w["x0"])):
        # "Bon-" / "Ton Stores" wraps inside a word; "Inc. -" / "Magnolia" doesn't.
        inside_word = w["line"] != line and re.search(r"\w[-\u2010]$", text)
        text += w["text"] if inside_word or not text else f" {w['text']}"
        line = w["line"]
    return text


def _parse_oh_pdf(raw: bytes, year: int) -> list[NoticeRow]:
    """Parse a 1996-2019 per-year PDF."""
    import pdfplumber

    edges = _PDF_COLUMNS.get(year)
    if edges is None:
        raise ParseFailed(f"OH {year}: no column positions for this year's PDF")
    try:
        with pdfplumber.open(io.BytesIO(raw)) as pdf:
            ruled = year >= 2005
            cells = [row for page in pdf.pages for row in _pdf_page_cells(page, edges, ruled)]
    except Exception as e:
        raise ParseFailed(f"OH {year}: PDF parse error: {e}") from e
    # A notice split by a page break (WARN_2012) starts the next page with the
    # rest of its name and the same cells again, without the WARN ID.
    cells = [c for prev, c in pairwise([[], *cells])
             if c[7] or not c[0] or prev[2:7] != c[2:7]]
    return [row for c in cells if (row := _pdf_row(c, year))]


register(OHScraper())
