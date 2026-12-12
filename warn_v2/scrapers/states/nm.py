"""New Mexico WARN scraper.

Source: https://www.dws.state.nm.us/Rapid-Response
Data:   yearly {year}_WARN.pdf linked from the Source page (discovered, not
        templated: 2026 moved to https://www.dws.nm.gov/Portals/0/2026_WARN.pdf
        while 2016-2025 stay under /Portals/0/DM/Business/ — 2026-12).

Schema (PDF, single page, live as of May 2026):
  NOTICE DATE | JOB SITE NAME | COUNTY NAME | WDA NAME |
  TOTAL LAYOFF NUMBER | LAYOFF DATE | RECEIVED DATE | CITY NAME

Annual PDF updated throughout the year. Falls back to the prior year if the
landing page has no current-year link (early January) or that PDF has no data
rows. Never falls back to a templated URL: the old 2026 URL still returned 200
but served a frozen May 2026 edition.
"""
from __future__ import annotations

import io
import logging
import re
from datetime import date
from urllib.parse import urljoin, urlparse

import httpx
import pdfplumber
from bs4 import BeautifulSoup

from warn_v2.scrapers._helpers import as_date, as_int, as_str
from warn_v2.scrapers.base import NoticeRow, ParseFailed, ScrapeFailed
from warn_v2.scrapers.registry import register

log = logging.getLogger(__name__)

_PAGE_URL = "https://www.dws.state.nm.us/Rapid-Response"

# A realistic browser User-Agent is required: the dws.state.nm.us WAF rejects
# requests whose UA looks automated (the old "warn-v2/0.1" token returned a
# 200 "The requested URL was rejected" stub instead of the PDF — 2026-06).
_UA = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/pdf,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


def _get_landing_page() -> httpx.Response:
    try:
        r = httpx.get(_PAGE_URL, headers=_UA, timeout=60, follow_redirects=True)
        r.raise_for_status()
    except httpx.HTTPError as e:
        raise ScrapeFailed(f"GET {_PAGE_URL}: {e}") from e
    return r


def _pdf_links(html: bytes | str, base_url: str) -> list[str]:
    """Absolute WARN PDF URLs linked from the Rapid-Response page, in page order.

    Hrefs are mixed: relative (/Portals/0/DM/Business/2025_WARN.pdf) and
    absolute on the new dws.nm.gov domain (2026), so resolve with urljoin.
    """
    soup = BeautifulSoup(html, "html.parser")
    urls: list[str] = []
    for a in soup.find_all("a", href=True):
        full = urljoin(base_url, a["href"].strip())
        path = urlparse(full).path.lower()
        if "warn" not in path or not path.endswith(".pdf"):
            continue
        if full not in urls:
            urls.append(full)
    return urls


def _year_pdf_url(urls: list[str], year: int) -> str | None:
    """The first linked PDF whose filename starts with ``year`` (e.g. 2026_WARN.pdf)."""
    pat = re.compile(rf"^{year}\D")
    for u in urls:
        name = urlparse(u).path.rsplit("/", 1)[-1]
        if pat.match(name):
            return u
    return None


def _discover_archive_pdf_urls() -> list[str]:
    """Discover per-year WARN PDF links from the Rapid-Response page (backfill).

    The hub links yearly PDFs back to 2016, but filenames vary by year
    (2018_WARN10042018.pdf, 2017_WARN_October_.pdf — verified 2026-06-12), so
    we scrape the anchors rather than templating the URL. Records before 2016
    are request-only (see docs/foia/nm.md).
    """
    r = _get_landing_page()
    return _pdf_links(r.content, str(r.url))


class NMScraper:
    state = "NM"
    # Replaced by the PDF URL actually fetched (see fetch()).
    source_url = _PAGE_URL
    expected_row_range = (1, 5_000)
    required_fields = frozenset({"employer", "notice_date"})

    def fetch(self) -> bytes:
        page = _get_landing_page()
        links = _pdf_links(page.content, str(page.url))
        year = date.today().year
        tried: list[str] = []
        for y in (year, year - 1):
            url = _year_pdf_url(links, y)
            if url is None:
                log.warning("NM: no %d WARN PDF linked from %s", y, _PAGE_URL)
                tried.append(f"{y}: no link")
                continue
            try:
                r = httpx.get(url, headers=_UA, timeout=60, follow_redirects=True)
                r.raise_for_status()
                # Confirm it's a PDF with some data
                rows = parse_nm_pdf(r.content, url)
                if rows:
                    self.source_url = url
                    if y != year:
                        log.warning("NM: falling back to %d PDF %s", y, url)
                    return r.content
                tried.append(f"{url}: no rows")
            except (httpx.HTTPError, ParseFailed) as e:
                tried.append(f"{url}: {e}")
                continue
        raise ScrapeFailed(
            f"NM: could not retrieve a PDF with WARN data ({'; '.join(tried)}; "
            f"{len(links)} WARN PDF links on page)"
        )

    def parse(self, raw: bytes) -> list[NoticeRow]:
        return parse_nm_pdf(raw, self.source_url)


def parse_nm_pdf(raw: bytes, source_url: str) -> list[NoticeRow]:
    """Rows from one NM yearly WARN PDF, stamped with the PDF's own URL."""
    try:
        pdf = pdfplumber.open(io.BytesIO(raw))
    except Exception as e:
        raise ParseFailed(f"NM PDF: could not open: {e}") from e

    with pdf:
        all_table_rows: list[list] = []
        header: list[str] | None = None
        for page in pdf.pages:
            t = page.extract_table()
            if not t:
                continue
            if header is None:
                raw_hdr = [str(c).strip().lower() if c else "" for c in t[0]]
                raw_hdr = [" ".join(h.split()) for h in raw_hdr]
                header = raw_hdr
                all_table_rows.extend(t[1:])
            else:
                all_table_rows.extend(t[1:])

    if header is None:
        raise ParseFailed("NM PDF: no table found")
    if "job site name" not in header:
        raise ParseFailed(f"NM PDF: unexpected header: {header[:5]}")

    col = {name: i for i, name in enumerate(header)}
    rows: list[NoticeRow] = []
    for raw_row in all_table_rows:
        employer = as_str(raw_row[col["job site name"]])
        if not employer:
            continue
        notice_date = as_date(raw_row[col["notice date"]])
        if notice_date is None:
            continue
        rows.append(
            NoticeRow(
                state="NM",
                employer=employer,
                notice_date=notice_date,
                effective_date=as_date(raw_row[col.get("layoff date", -1)])
                if "layoff date" in col else None,
                layoff_count=as_int(raw_row[col["total layoff number"]]),
                county=as_str(raw_row[col["county name"]]),
                city=as_str(raw_row[col["city name"]]),
                source_url=source_url,
                extra={
                    "wda": as_str(raw_row[col.get("wda name", -1)]) or ""
                    if "wda name" in col else ""
                },
            )
        )
    return rows


register(NMScraper())
