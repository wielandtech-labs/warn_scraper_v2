"""Missouri WARN scraper.

Source: https://jobs.mo.gov/warn/YYYY - one page per year (2019-current).
Administered by the Missouri Department of Economic Development (DED).
The site is Incapsula-protected, so httpx returns a JS-challenge page;
Playwright (headless Chromium) is used to bypass it.

Schema (confirmed from live site, May 2026):
  Received | Title | Industry | Location(s) | County | Region |
  Type | Layoff date(s) | # affected | Notes

When the current year's listing does not load, recent notices come from the
single /warn-notice/ pages listed in sitemap.xml (see "Sitemap fallback").

Historical backfill (Jul 2001 - Dec 2018): jobs.mo.gov purged its pre-2019
program-year pages (MO publishes by Program Year, July-June), but the Wayback
Machine holds a consolidated Jul-2012→Jun-2015 log PDF, the PY2015 log PDF,
and the PY2016-PY2018 HTML pages. The older rapidresponse.ded.mo.gov site
holds one log PDF per program year PY2001-PY2011 (same 8-column layout).
Static pinned captures, bundled in ``mo_wayback.tar.gz`` (Wayback
rate-limits the cluster).
See ``mo_archive_files`` / ``parse_mo_log_pdf`` /
``parse_mo_archive_html``.
"""
from __future__ import annotations

import io
import json
import logging
import re
import time
from datetime import date, timedelta

import pdfplumber
from bs4 import BeautifulSoup

from warn_v2.scrapers._helpers import as_date, as_int, as_str
from warn_v2.scrapers.base import NoticeRow, ParseFailed, ScrapeFailed
from warn_v2.scrapers.bundled import DATA_DIR, load_pinned
from warn_v2.scrapers.playwright_base import PlaywrightScraper
from warn_v2.scrapers.registry import register

log = logging.getLogger(__name__)

_DATE_RE = re.compile(r"\d{1,2}/\d{1,2}/\d{4}")

SOURCE_BASE = "https://jobs.mo.gov/warn/"
_FIRST_YEAR = 2019


class MOScraper(PlaywrightScraper):
    state = "MO"
    source_url = SOURCE_BASE + str(date.today().year)
    expected_row_range = (10, 5_000)
    required_fields = frozenset({"employer", "notice_date"})

    def _navigate(self, page) -> None:  # type: ignore[override]
        """Navigate all year pages in a single browser session, return combined JSON."""
        pages: list[dict[str, str]] = []
        errors: list[str] = []
        current_year = date.today().year
        for year in range(_FIRST_YEAR, current_year + 1):
            url = f"{SOURCE_BASE}{year}"
            try:
                # Use 'load' not 'networkidle' — MO site has background XHR that never idles
                resp = page.goto(url, wait_until="load", timeout=60_000)
            except Exception as exc:
                errors.append(f"{year}: {type(exc).__name__}: {str(exc)[:120]}")
                continue
            # Record what the site served: an outage page (Dec 2026: Incapsula
            # 503 "Technical Difficulties") is not data, even if it happens to
            # match the selector below.
            if resp is not None and resp.status >= 400:
                errors.append(f"{year}: {resp.status} {page.title()}")
                continue
            try:
                page.wait_for_selector("table, .no-results, main", timeout=15_000)
            except Exception:
                errors.append(f"{year}: {page.title()!r} has no table/main")
                continue
            pages.append({"url": url, "html": page.content()})
        # Without the current year's listing, new notices come from the sitemap
        # (also covers early January, before /warn/<new year> exists).
        loaded = {p["url"] for p in pages}
        notices = (
            [] if f"{SOURCE_BASE}{current_year}" in loaded
            else _fetch_recent_notices(page, errors)
        )
        # Stash collected pages in a JS global so fetch() can retrieve them
        payload = json.dumps({"pages": pages, "notices": notices, "errors": errors})
        page.evaluate(f"window.__mo_pages__ = {json.dumps(payload)}")

    def fetch(self) -> bytes:
        """Override to extract multi-page JSON stashed by _navigate()."""
        try:
            from playwright.sync_api import sync_playwright

            from warn_v2.scrapers.playwright_base import _LAUNCH_ARGS

            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True, args=_LAUNCH_ARGS)
                try:
                    context = browser.new_context()
                    page = context.new_page()
                    self._navigate(page)
                    payload = page.evaluate("window.__mo_pages__")
                finally:
                    browser.close()
            if not payload:
                raise ScrapeFailed("MO: _navigate stash missing")
            return _envelope(json.loads(payload))
        except ScrapeFailed:
            raise
        except Exception as exc:
            raise ScrapeFailed(f"MO: Playwright fetch failed: {exc}") from exc

    def parse(self, raw: bytes) -> list[NoticeRow]:
        try:
            data = json.loads(raw)
        except Exception as exc:
            raise ParseFailed(f"MO: raw bytes are not valid JSON: {exc}") from exc

        pages = data.get("pages", [])
        notices = data.get("notices", [])
        if not pages and not notices:
            raise ParseFailed("MO: JSON payload contains no pages")

        rows: list[NoticeRow] = []
        listed_years: set[int] = set()
        for page in pages:
            html = page.get("html", "")
            url = page.get("url", SOURCE_BASE)
            rows.extend(_parse_page(html, url))
            if url[-4:].isdigit():
                listed_years.add(int(url[-4:]))
        # Notice pages only fill years whose listing did not load; a loaded
        # year's table stays authoritative (and avoids duplicate rows).
        rows.extend(
            r for r in _parse_notice_pages(notices)
            if r.notice_date.year not in listed_years
        )

        if not rows:
            raise ParseFailed("MO: no data rows parsed from any year or notice page")
        return rows


def _envelope(stash: dict) -> bytes:
    """The raw bytes parse() reads, or ScrapeFailed when nothing loaded.

    Year pages are used as loaded; the sitemap fallback's notice pages are
    added when the current year's listing failed. With neither, the source is
    down (not a layout change), so it is reported as fetch_failed with what
    each URL served, not parse_failed.
    """
    pages, notices = stash["pages"], stash.get("notices", [])
    if not pages and not notices:
        raise ScrapeFailed(
            "MO: no year page loaded: " + "; ".join(stash["errors"][-3:])
        )
    if notices:
        log.warning(
            "MO: current-year listing down (%s); using %d notice pages from the sitemap",
            "; ".join(stash["errors"][-3:]),
            len(notices),
        )
    out: dict[str, list] = {"pages": pages}
    if notices:
        out["notices"] = notices
    return json.dumps(out).encode()


# ---------------------------------------------------------------------------
# Sitemap fallback. Since 2026-12-11 every jobs.mo.gov/warn/YYYY listing
# returns Incapsula's 503 "Technical Difficulties", while the single
# /warn-notice/<slug> pages and sitemap.xml still load. A notice page carries
# the same Drupal fields the year table renders, and rows built from them
# reproduce the stored notice_ids (verified 345/345 against prod, 2026-12-20).
#
# The listing hides some notices that still have a page (42 of 387, all
# received 2019-2024, none ever stored), so the fallback only takes notices
# the sitemap shows as recently modified, and drops any whose received date
# is far older than that modification (an old hidden notice re-edited).
# ---------------------------------------------------------------------------

_INDEX_URL = "https://jobs.mo.gov/employer/warn"
_SITEMAP_URL = "https://jobs.mo.gov/sitemap.xml"
_NOTICE_WINDOW_DAYS = 365
_SITEMAP_ATTEMPTS = 4
# Bound the fallback so a tarpitting outage cannot eat the shared scrape Job's
# deadline: stop after this many seconds, or this many failures in a row.
_NOTICE_BUDGET_SECONDS = 600
_NOTICE_MAX_CONSECUTIVE_FAILURES = 5
_SITEMAP_ENTRY_RE = re.compile(
    r"<loc>\s*(https://jobs\.mo\.gov/warn-notice/[^<\s]+)\s*</loc>\s*"
    r"<lastmod>\s*([^<\s]+)\s*</lastmod>"
)


def _recent_notice_urls(sitemap_xml: str, *, since: date) -> list[tuple[str, str]]:
    """(url, lastmod) for /warn-notice/ entries modified on or after ``since``.

    An entry whose lastmod is not an ISO date is skipped, not fatal.
    """
    out: list[tuple[str, str]] = []
    for m in _SITEMAP_ENTRY_RE.finditer(sitemap_xml):
        try:
            if date.fromisoformat(m.group(2)[:10]) >= since:
                out.append((m.group(1), m.group(2)))
        except ValueError:
            continue
    return out


def _fetch_recent_notices(page, errors: list[str]) -> list[dict[str, str]]:
    """Load the recently modified notice pages listed in sitemap.xml."""
    since = date.today() - timedelta(days=_NOTICE_WINDOW_DAYS)
    try:
        page.goto(_INDEX_URL, wait_until="load", timeout=60_000)
        # Incapsula sets its cookie from JS after the page loads, so an early
        # request can still get the HTML challenge (with a 200). Retry until
        # the body is the real sitemap.
        xml = ""
        for _ in range(_SITEMAP_ATTEMPTS):
            page.wait_for_timeout(2_000)
            resp = page.request.get(_SITEMAP_URL, timeout=60_000)
            xml = resp.text() if resp.ok else ""
            if "<urlset" in xml:
                break
        else:
            errors.append(f"sitemap: no <urlset> after {_SITEMAP_ATTEMPTS} tries")
            return []
        entries = _recent_notice_urls(xml, since=since)
        if not entries:
            errors.append(f"sitemap: no /warn-notice/ entries modified since {since}")
            return []
    except Exception as exc:
        errors.append(f"sitemap: {type(exc).__name__}: {str(exc)[:120]}")
        return []
    notices: list[dict[str, str]] = []
    deadline = time.monotonic() + _NOTICE_BUDGET_SECONDS
    failures_in_row = 0
    for url, lastmod in entries:
        if time.monotonic() > deadline:
            errors.append(f"notices: time budget spent after {len(notices)} pages")
            break
        if failures_in_row >= _NOTICE_MAX_CONSECUTIVE_FAILURES:
            errors.append(f"notices: stopped after {failures_in_row} failures in a row")
            break
        html = _load_notice(page, url, errors)
        if html is None:
            failures_in_row += 1
            continue
        failures_in_row = 0
        notices.append({"url": url, "lastmod": lastmod, "html": html})
    if not notices:
        errors.append(f"notices: 0 of {len(entries)} notice pages loaded")
    return notices


def _load_notice(page, url: str, errors: list[str]) -> str | None:
    """The page's title + notice article HTML, or None (reason in ``errors``).

    A 200 that is not a notice (an Incapsula challenge, an error page) is a
    failure, not data. Keeping only the two elements parse reads keeps the
    stash and the parse-failure snapshot small.
    """
    try:
        r = page.goto(url, wait_until="domcontentloaded", timeout=45_000)
    except Exception as exc:
        errors.append(f"{url}: {type(exc).__name__}")
        return None
    if r is not None and r.status >= 400:
        errors.append(f"{url}: {r.status}")
        return None
    soup = BeautifulSoup(page.content(), "html.parser")
    h1 = soup.find("h1", class_="page-title")
    art = soup.find("article", class_="node--type-warn-notice")
    if h1 is None or art is None:
        errors.append(f"{url}: not a notice page ({page.title()!r})")
        return None
    return f"{h1}{art}"


def _notice_field(art, name: str) -> list:
    fld = art.find("div", class_=f"field--name-{name}")
    return fld.find_all("div", class_="field__item") if fld else []


def _notice_dates(art, name: str) -> list[date]:
    fld = art.find("div", class_=f"field--name-{name}")
    if fld is None:
        return []
    out: list[date] = []
    for t in fld.find_all("time"):
        try:
            out.append(date.fromisoformat(str(t.get("datetime", ""))[:10]))
        except ValueError:
            continue  # one malformed <time> must not fail the whole parse
    return out


def _parse_notice_pages(notices: list[dict]) -> list[NoticeRow]:
    """Rows from /warn-notice/ pages, matching the year-table parser field by field.

    Year table -> notice page: Title -> h1.page-title; Received -> Date
    received; Location(s) (cell text, space-joined) -> Locations items joined
    with spaces; # affected -> Affected employees (not the free-text "Number
    affected"); Layoff date(s) -> first Layoff date; Type, County -> same.
    """
    rows: list[NoticeRow] = []
    for n in notices:
        soup = BeautifulSoup(n.get("html", ""), "html.parser")
        h1 = soup.find("h1", class_="page-title")
        art = soup.find("article", class_="node--type-warn-notice")
        if h1 is None or art is None:
            continue
        employer = as_str(_text(h1))
        received = _notice_dates(art, "field-date-received")
        if not employer or not received:
            continue
        notice_date = received[0]
        lastmod = date.fromisoformat(n["lastmod"][:10])
        if (lastmod - notice_date).days > _NOTICE_WINDOW_DAYS:
            continue  # an old notice re-edited: possibly one the listing hides
        layoff = _notice_dates(art, "field-dates")
        locations = [_text(i) for i in _notice_field(art, "field-locations")]
        county = [_text(i) for i in _notice_field(art, "field-county")]
        kind = [_text(i) for i in _notice_field(art, "field-type")]
        affected = [_text(i) for i in _notice_field(art, "field-affected-employees")]
        rows.append(
            NoticeRow(
                state="MO",
                employer=employer,
                notice_date=notice_date,
                effective_date=layoff[0] if layoff else None,
                layoff_count=as_int(affected[0]) if affected else None,
                closure_type=as_str(kind[0]) if kind else None,
                city=as_str(" ".join(locations)),
                county=as_str(county[0]) if county else None,
                source_url=n["url"],
            )
        )
    return rows


def _cell_str(cells: list, col: dict, c_key: str | None) -> str | None:
    """Return as_str of a table cell, or None if column absent or out of range."""
    if c_key is None:
        return None
    idx = col.get(c_key)
    if idx is None or idx >= len(cells):
        return None
    return as_str(_text(cells[idx]))


def _cell_int(cells: list, col: dict, c_key: str | None) -> int | None:
    """Return as_int of a table cell, or None if column absent or out of range."""
    if c_key is None:
        return None
    idx = col.get(c_key)
    if idx is None or idx >= len(cells):
        return None
    return as_int(_text(cells[idx]))


def _parse_page(html: str, url: str) -> list[NoticeRow]:
    soup = BeautifulSoup(html, "html.parser")
    table = soup.find("table")
    if table is None:
        return []

    all_trs = table.find_all("tr")
    if not all_trs:
        return []

    header_cells = [_text(td).lower() for td in all_trs[0].find_all(["td", "th"])]
    col = {name: i for i, name in enumerate(header_cells)}

    # Require at minimum company (Title) + received date columns.
    company_col = next((c for c in col if "title" in c), None)
    date_col = next((c for c in col if "received" in c), None)
    if company_col is None or date_col is None:
        return []

    count_col = next((c for c in col if "affected" in c), None)
    city_col = next((c for c in col if "location" in c), None)
    county_col = next((c for c in col if "county" in c), None)
    type_col = next((c for c in col if c.strip() == "type"), None)
    layoff_date_col = next((c for c in col if "layoff" in c and "date" in c), None)

    rows: list[NoticeRow] = []
    for tr in all_trs[1:]:
        cells = tr.find_all(["td", "th"])
        min_needed = max(col[company_col], col[date_col]) + 1
        if len(cells) < min_needed:
            continue
        employer = as_str(_text(cells[col[company_col]]))
        if not employer:
            continue
        notice_date = as_date(_text(cells[col[date_col]]))
        if notice_date is None:
            continue

        effective_date = None
        if layoff_date_col is not None and col[layoff_date_col] < len(cells):
            raw_ld = _text(cells[col[layoff_date_col]])
            # Handle ranges like "03/21/2025-09/30/2025" - extract first date with regex
            m = _DATE_RE.search(raw_ld)
            if m:
                effective_date = as_date(m.group(0))

        rows.append(
            NoticeRow(
                state="MO",
                employer=employer,
                notice_date=notice_date,
                effective_date=effective_date,
                layoff_count=_cell_int(cells, col, count_col),
                closure_type=_cell_str(cells, col, type_col),
                city=_cell_str(cells, col, city_col),
                county=_cell_str(cells, col, county_col),
                source_url=url,
            )
        )
    return rows


def _text(cell) -> str:
    return " ".join(cell.get_text(" ", strip=True).split())


register(MOScraper())


# ---------------------------------------------------------------------------
# Historical backfill (jobs.mo.gov via Wayback, Jul 2012 - Dec 2018) — see
# module docstring.
# ---------------------------------------------------------------------------

# Pinned Wayback captures (ts, original URL). The 2015-09-12 capture of
# warn-log-2016.pdf is deliberately absent: its 4 rows are a strict subset of
# the warn-log-py2015.pdf capture below (verified offline 2026-07-10).
# Mid-program-year captures leave gaps with no known Wayback coverage:
# Sep 2015-Jun 2016 (the PY2015 log stopped updating), May-Jun 2017 (PY2016
# page captured 2017-04) and Jan-Jun 2018 (PY2017 page captured 2017-12).
_ARCHIVE_CAPTURES: tuple[tuple[str, str], ...] = (
    # rapidresponse.ded.mo.gov per-program-year logs, PY2001-PY2011. PY2006-PY2009
    # use the 2012-03 re-issues, not the 2010-05 captures, because the re-issues
    # carry revised counts (May Department Stores PY2006: 6 -> 1,254). PY2011
    # (WARNcurrent.pdf, captured 2012-05-22) runs to 2012-05-17, so it meets
    # the consolidated log below; nothing is captured for 2012-05-18..06-30.
    ("20060929172727", "http://rapidresponse.ded.mo.gov/upload/warnnotices2001.pdf"),
    ("20060929172810", "http://rapidresponse.ded.mo.gov/upload/warnnotices2002.pdf"),
    ("20060929172716", "http://rapidresponse.ded.mo.gov/upload/warnnotices2003.pdf"),
    ("20060929172720", "http://rapidresponse.ded.mo.gov/upload/warnnotices2004.pdf"),
    (
        "20060929172658",
        "http://rapidresponse.ded.mo.gov/upload/warn_notices_2005_pdf_format.pdf",
    ),
    ("20120316160326", "http://rapidresponse.ded.mo.gov:80/documents/06WARN+NOTICES.pdf"),
    ("20120316160332", "http://rapidresponse.ded.mo.gov:80/documents/07WARN+NOTICES.pdf"),
    ("20120316160337", "http://rapidresponse.ded.mo.gov:80/documents/08WARN+NOTICES.pdf"),
    ("20120316160341", "http://rapidresponse.ded.mo.gov:80/documents/09WARN+NOTICES.pdf"),
    ("20120316160355", "http://rapidresponse.ded.mo.gov:80/documents/WARN2010.pdf"),
    ("20120522203548", "http://rapidresponse.ded.mo.gov:80/documents/WARNcurrent.pdf"),
    # Consolidated log, Jul 2012 - Jun 2015 (PY2012-PY2014), 17-page PDF.
    (
        "20151018024542",
        "https://jobs.mo.gov/sites/jobs/files/warn_log_jul2012_to_present_2015-07-01.pdf",
    ),
    # PY2015 log PDF — rows Jul-Sep 2015 only (the file went stale; later
    # captures carry the same six rows).
    ("20161223014721", "https://jobs.mo.gov/sites/jobs/files/warn-log-py2015.pdf"),
    # PY2016-PY2018 pages. The PY2016 capture is the Spanish-path URL, but the
    # table content is the English original.
    ("20170409074237", "https://jobs.mo.gov/es/warn2016"),
    ("20171204110254", "https://jobs.mo.gov/content/missouri-warn-notices-py-2017"),
    ("20190211194351", "https://jobs.mo.gov/content/missouri-warn-notices-py-2018"),
)

# The regular scraper crawls 2019-present every run and that data is complete
# in prod; the PY2018 capture runs into early 2019, so archive parsers drop
# rows received on/after this date.
_BACKFILL_CUTOFF = date(2019, 1, 1)

# Received/layoff dates in the archives use 2- or 4-digit years, and amended
# notices stack several received dates in one cell — take the first.
_ARCHIVE_DATE_RE = re.compile(r"\d{1,2}/\d{1,2}/\d{2,4}")


def mo_archive_files() -> list[tuple[str, bytes]]:
    """The pinned captures from ``mo_wayback.tar.gz``, keyed by replay URL."""
    return load_pinned(DATA_DIR / "mo_wayback.tar.gz", list(_ARCHIVE_CAPTURES))


_TYPE_WORDS = {"layoff", "closing", "closure"}


def _type_word(cell: str) -> str:
    """Undo a stray glyph space in a one-word type cell ("L ayoff" -> "Layoff")."""
    joined = cell.replace(" ", "")
    return joined if joined.lower() in _TYPE_WORDS else cell


def _mo_archive_row(
    date_raw: str,
    employer_raw: str,
    location: str | None,
    county: str | None,
    closure_type: str | None,
    layoff_raw: str | None,
    count_raw: str | None,
    source_url: str,
) -> NoticeRow | None:
    m = _ARCHIVE_DATE_RE.search(date_raw or "")
    notice_date = as_date(m.group(0)) if m else None
    employer = as_str(employer_raw)
    if not employer or notice_date is None or notice_date >= _BACKFILL_CUTOFF:
        return None
    effective_date = None
    if layoff_raw:
        m = _ARCHIVE_DATE_RE.search(layoff_raw)
        if m:
            effective_date = as_date(m.group(0))
    return NoticeRow(
        state="MO",
        employer=employer,
        notice_date=notice_date,
        effective_date=effective_date,
        layoff_count=as_int(count_raw),
        closure_type=as_str(_type_word(closure_type or "")),
        city=as_str(location or ""),
        county=as_str(county or ""),
        source_url=source_url,
    )


def _despace(text: str) -> str:
    """Rejoin letter-spaced words ("S t . L o u is CO" -> "St. Louis CO").

    Some PY2009/PY2010 cells were typeset with a space after every glyph. A
    token joins the previous one when either is a single character, and while
    a join chain is running a following single character continues it. A
    cell with fewer than three single-character tokens is left alone, so a
    real "Homes A Division" survives.
    """
    tokens = text.split()

    def glyph(t: str) -> bool:  # "&" in "St. Louis & Kirkwood" is a real word
        return len(t) == 1 and t != "&"

    if sum(glyph(t) for t in tokens) < 3:
        return text
    words: list[str] = []
    prev = ""
    chaining = False
    for tok in tokens:
        if words and tok != "&" and (glyph(prev) or (chaining and glyph(tok))):
            words[-1] += tok
            chaining = True
        else:
            words.append(tok)
            chaining = False
        prev = tok
    return re.sub(r"\bSt\.(?=[A-Z])", "St. ", " ".join(words))


def _clean_cell(cell) -> str:
    """Collapse a pdfplumber cell (may be None / hold wrap newlines) to one line."""
    return _despace(" ".join(str(cell).split())) if cell else ""


def parse_mo_log_pdf(raw: bytes, source_url: str) -> list[NoticeRow]:
    """Parse a WARN-log PDF (the consolidated Jul2012-2015 log or the PY2015 log).

    Both are lattice tables with the same 8 logical columns
    (Date Rec'd | Company Name | Location(s) | County | Region | Type |
    Layoff or Closing Date | # Affected), but the consolidated log's merged
    cells make pdfplumber report most pages as 24 physical columns with the
    values at every third index — read cell ``i * (ncols // 8)``. Data rows
    are keyed by a date in the first column (amended notices stack several;
    the first is the original filing); dateless rows are headers, PY totals,
    or the location-list overflow of a row split across a page break (its
    filing is already captured on the previous page).

    Some pages draw their first row's cell boxes without a top rule, which
    hides that row from lattice extraction (PY2011: Ford Claycomo, 1,222), so
    each page also gets an explicit horizontal line at its topmost rect edge.
    """
    rows: list[NoticeRow] = []
    try:
        pdf = pdfplumber.open(io.BytesIO(raw))
    except Exception as exc:
        raise ParseFailed(f"MO log PDF: not a readable PDF: {exc}") from exc
    with pdf:
        for page in pdf.pages:
            settings = (
                {"explicit_horizontal_lines": [min(r["top"] for r in page.rects)]}
                if page.rects
                else {}
            )
            tables = page.extract_tables(settings)
            page.close()  # free parsed objects per page (17-page logs)
            for tbl in tables:
                for r in tbl:
                    if not r or len(r) % 8:
                        continue
                    stride = len(r) // 8
                    cells = [_clean_cell(r[i * stride]) for i in range(8)]
                    row = _mo_archive_row(
                        cells[0],  # Date Rec'd
                        cells[1],  # Company Name
                        cells[2],  # Location(s)
                        cells[3],  # County
                        cells[5],  # Type of Notice (4 is WIA/WIOA Region)
                        cells[6],  # Layoff or Closing Date
                        cells[7],  # # Affected
                        source_url,
                    )
                    if row is not None:
                        rows.append(row)
    if not rows:
        raise ParseFailed("MO log PDF: no notice rows parsed")
    return rows


def parse_mo_archive_html(raw: bytes, source_url: str) -> list[NoticeRow]:
    """Parse an archived PY-page capture (PY2016-PY2018).

    These are raw HTML documents, not the Playwright-stashed JSON envelope
    ``MOScraper.parse`` expects, and the headers differ from the live table
    (DATE RECEIVED / COMPANY NAME vs Received / Title). The TOTAL footer row
    has no received date and is dropped by ``_mo_archive_row``.
    """
    soup = BeautifulSoup(raw, "html.parser")
    rows: list[NoticeRow] = []
    for table in soup.find_all("table"):
        trs = table.find_all("tr")
        if not trs:
            continue
        hdr = [_text(c).lower() for c in trs[0].find_all(["td", "th"])]
        col = {name: i for i, name in enumerate(hdr)}
        date_i = next((col[c] for c in col if "date received" in c), None)
        comp_i = next((col[c] for c in col if "company name" in c), None)
        if date_i is None or comp_i is None:
            continue
        loc_i = next((col[c] for c in col if "location" in c), None)
        county_i = next((col[c] for c in col if "county" in c), None)
        type_i = next((col[c] for c in col if c.strip() == "type"), None)
        layoff_i = next((col[c] for c in col if "layoff date" in c), None)
        count_i = next((col[c] for c in col if "affected" in c), None)

        def _cell(tds: list[str], i: int | None) -> str | None:
            return tds[i] if i is not None and i < len(tds) else None

        for tr in trs[1:]:
            tds = [_text(c) for c in tr.find_all(["td", "th"])]
            if len(tds) <= max(date_i, comp_i):
                continue
            row = _mo_archive_row(
                tds[date_i],
                tds[comp_i],
                _cell(tds, loc_i),
                _cell(tds, county_i),
                _cell(tds, type_i),
                _cell(tds, layoff_i),
                _cell(tds, count_i),
                source_url,
            )
            if row is not None:
                rows.append(row)
    if not rows:
        raise ParseFailed("MO archive page: no notice rows parsed")
    return rows
