"""Tests for backfill_historical — per-state fetch helpers and ingest loop."""
from __future__ import annotations

import io
import json
import logging
from contextlib import nullcontext
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import openpyxl
import pytest
import respx

from warn_v2.db.models import Notice
from warn_v2.scrapers.base import NoticeRow
from warn_v2.scrapers.registry import get_scraper
from warn_v2.scripts.backfill_historical import backfill_historical

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _minimal_ca_xlsx(employer: str = "Acme Corp", notice_date=date(2022, 3, 1)) -> bytes:
    """Build a minimal CA-format XLSX (matches CAScraper.parse expectations)."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["State of California EDD WARN"])
    ws.append([""])
    ws.append([
        "Company", "County/Parish", "Notice Date", "Effective Date",
        "Layoff/Closure", "No. Of Employees", "Address",
    ])
    ws.append([employer, "Los Angeles", notice_date, date(2022, 5, 1),
               "Layoff", 100, "100 Main St, Los Angeles, CA 90001"])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _minimal_dc_html(employer: str = "DC Agency", notice_date: str = "January 15, 2020") -> bytes:
    return (
        b"<table>"
        b"<tr><th>Notice Date</th><th>Organization Name</th>"
        b"<th>Number toEmployees Affected</th><th>Effective Layoff Date</th>"
        b"<th>Code Type</th></tr>"
        b"<tr><td>" + notice_date.encode() + b"</td>"
        b"<td>" + employer.encode() + b"</td>"
        b"<td>50</td><td>March 15, 2020</td><td>1</td></tr>"
        b"</table>"
    )


def _minimal_joblink_bundle(employer: str = "AZ Corp", city: str = "Phoenix") -> bytes:
    search_html = (
        f"<table><tbody>"
        f"<tr><td><a href='/warn_lookups/1'>{employer}</a></td>"
        f"<td>{city}</td><td>85001</td><td>Area</td>"
        f"<td>2022-03-01</td><td>Layoff</td></tr>"
        f"</tbody></table>"
    )
    return json.dumps({"search_html": search_html, "details": {}}).encode()


# ---------------------------------------------------------------------------
# CA — _discover_archive_xlsx_urls
# ---------------------------------------------------------------------------

@respx.mock
def test_ca_discover_urls_finds_pdf_and_xlsx_hrefs():
    """Archive page with PDF and XLSX historical links; current-year XLSX excluded."""
    from warn_v2.scrapers.states.ca import _ARCHIVE_PAGE, _discover_archive_urls

    html = (
        b"<html><body>"
        b"<a href='/Jobs_and_Training/warn/WARN_Report_FY23-24.pdf'>FY23-24 (PDF)</a>"
        b"<a href='/Jobs_and_Training/warn/WARN_Report_FY22-23.pdf'>FY22-23 (PDF)</a>"
        b"<a href='/Jobs_and_Training/warn/WARN_Report_FY21-22.xlsx'>FY21-22</a>"
        b"<a href='/Jobs_and_Training/warn/WARN_Report.xlsx'>Latest WARN report (XLSX)</a>"
        b"<a href='/some/other-doc.pdf'>unrelated</a>"
        b"</body></html>"
    )
    respx.get(_ARCHIVE_PAGE).mock(return_value=httpx.Response(200, content=html))

    urls = _discover_archive_urls()
    assert len(urls) == 3
    assert all("warn" in u.lower() for u in urls)
    assert not any(u.endswith("WARN_Report.xlsx") for u in urls)


@respx.mock
def test_ca_discover_urls_empty_when_no_files():
    from warn_v2.scrapers.states.ca import _ARCHIVE_PAGE, _discover_archive_urls

    respx.get(_ARCHIVE_PAGE).mock(return_value=httpx.Response(200, content=b"<html></html>"))
    assert _discover_archive_urls() == []


# ---------------------------------------------------------------------------
# CA — pre-FY2014 Wayback historical route (detailed PDFs)
# ---------------------------------------------------------------------------

def _ca_fixture(name: str) -> bytes:
    return (
        Path(__file__).resolve().parents[1]
        / "warn_v2" / "scrapers" / "fixtures" / "ca" / name
    ).read_bytes()


@respx.mock
def test_ca_discover_historical_urls_keeps_detailed_latest_capture():
    """Only the detailed cnd* variants survive; latest capture per file wins;
    the simple cn/cnal/cnmz consolidations are ignored."""
    from warn_v2.scrapers.states.ca import _CDX_API, _discover_ca_historical_urls

    pdf = "application/pdf"
    cdx = [
        ["timestamp", "original", "mimetype"],
        # same detailed file, two captures -> keep the later timestamp
        ["20130407160403", "http://www.edd.ca.gov/Jobs_and_Training/warn/eddwarncndtz13.pdf", pdf],
        ["20161221021806", "http://edd.ca.gov/jobs_and_training/warn/eddwarncndtz13.pdf", pdf],
        # a detailed file for another year
        ["20140611173541", "http://www.edd.ca.gov/Jobs_and_Training/warn/eddwarncnda14.pdf", pdf],
        # simple/consolidated variants -> ignored (no notice date / address)
        ["20130407160543", "http://www.edd.ca.gov/Jobs_and_Training/warn/eddwarncn13.pdf", pdf],
        ["20130407165151", "http://www.edd.ca.gov/Jobs_and_Training/warn/eddwarncnal13.pdf", pdf],
    ]
    respx.get(_CDX_API).mock(return_value=httpx.Response(200, json=cdx))

    assert _discover_ca_historical_urls() == [
        "https://web.archive.org/web/20140611173541id_/"
        "http://www.edd.ca.gov/Jobs_and_Training/warn/eddwarncnda14.pdf",
        "https://web.archive.org/web/20161221021806id_/"
        "http://edd.ca.gov/jobs_and_training/warn/eddwarncndtz13.pdf",
    ]


@respx.mock
def test_ca_discover_historical_urls_latest_pdf_not_earliest_capture():
    """Regression (2026-10 sweep): collapse=urlkey returned each file's EARLIEST
    capture, a partial year-to-date snapshot (prod CA 2010 held 96 notices vs
    ~879 in the latest capture). Discovery must ask for every capture and keep
    the latest real PDF, never a later soft-404 archived as 200 text/html."""
    from warn_v2.scrapers.states.ca import _CDX_API, _discover_ca_historical_urls

    url = "http://www.edd.ca.gov/Jobs_and_Training/warn/eddwarncndel09.pdf"
    cdx = [
        ["timestamp", "original", "mimetype"],
        ["20090411011938", url, "application/pdf"],  # early, 545 KB YTD
        ["20130407160455", url, "application/pdf"],  # later, 1.5 MB full year
        ["20190101000000", url, "text/html"],  # later, 6 KB soft-404
    ]
    route = respx.get(_CDX_API).mock(return_value=httpx.Response(200, json=cdx))

    assert _discover_ca_historical_urls() == [
        f"https://web.archive.org/web/20130407160455id_/{url}"
    ]
    params = route.calls.last.request.url.params
    assert "collapse" not in params
    assert "mimetype:application/pdf" in params.get_list("filter")


@respx.mock
def test_ca_discover_historical_urls_raises_on_truncated_cdx():
    from warn_v2.scrapers.base import ScrapeFailed
    from warn_v2.scrapers.states.ca import _CDX_API, _CDX_LIMIT, _discover_ca_historical_urls

    row = ["20130407160455", "http://edd.ca.gov/jobs_and_training/warn/eddwarncndel09.pdf",
           "application/pdf"]
    cdx = [["timestamp", "original", "mimetype"], *([row] * _CDX_LIMIT)]
    respx.get(_CDX_API).mock(return_value=httpx.Response(200, json=cdx))
    with pytest.raises(ScrapeFailed, match="row limit"):
        _discover_ca_historical_urls()


@respx.mock
def test_ca_discover_historical_urls_empty_on_cdx_error(monkeypatch):
    from warn_v2.scrapers.base import ScrapeFailed
    from warn_v2.scrapers.states.ca import _CDX_API, _discover_ca_historical_urls

    monkeypatch.setattr("time.sleep", lambda *a: None)  # skip the retry backoffs
    respx.get(_CDX_API).mock(return_value=httpx.Response(503))
    with pytest.raises(ScrapeFailed):
        _discover_ca_historical_urls()


@respx.mock
def test_ca_discover_historical_urls_retries_through_flap(monkeypatch):
    """A transient Wayback refusal is ridden out: later attempts still succeed."""
    from warn_v2.scrapers.states.ca import _CDX_API, _discover_ca_historical_urls

    monkeypatch.setattr("time.sleep", lambda *a: None)
    good = [
        ["timestamp", "original", "mimetype"],
        [
            "20140611173541",
            "http://www.edd.ca.gov/Jobs_and_Training/warn/eddwarncnda14.pdf",
            "application/pdf",
        ],
    ]
    responses = [
        httpx.Response(503),
        httpx.ConnectError("connection refused"),
        httpx.Response(200, json=good),
    ]
    respx.get(_CDX_API).mock(side_effect=responses)

    assert _discover_ca_historical_urls() == [
        "https://web.archive.org/web/20140611173541id_/"
        "http://www.edd.ca.gov/Jobs_and_Training/warn/eddwarncnda14.pdf"
    ]


def test_parse_ca_detail_pdf_2013_clean_format():
    """FY2013 detailed slice: full fields, multi-worksite records, url passthrough."""
    from warn_v2.scrapers.states.ca import parse_ca_detail_pdf

    src = "https://web.archive.org/web/20140830010000id_/eddwarncnda13.pdf"
    rows = parse_ca_detail_pdf(_ca_fixture("detail_2013.pdf"), src)

    assert len(rows) == 4
    first = rows[0]
    assert first.state == "CA"
    assert first.employer == "ABBOTT VASCULAR"
    assert first.notice_date == date(2013, 2, 25)
    assert first.effective_date == date(2013, 2, 21)
    assert first.layoff_count == 395
    assert first.city == "TEMECULA"
    assert first.zip == "92591"  # not the 5-digit street number "26531"
    assert first.closure_type == "Layoff"
    assert first.source_url == src
    # distinct worksites of one filing keep their own address/count
    assert [r.layoff_count for r in rows] == [395, 30, 15, 10]


def test_parse_ca_detail_pdf_2009_strips_cid_and_wraps_employer():
    """FY2009 slice: (cid:NN) glyphs stripped; a wrapped employer name rejoined;
    two same-employer notices kept as separate rows."""
    from warn_v2.scrapers.states.ca import parse_ca_detail_pdf

    rows = parse_ca_detail_pdf(_ca_fixture("detail_2009.pdf"), "wb://cnda09")

    assert len(rows) == 4
    assert not any("(cid" in r.employer for r in rows)

    m3, first_transit, abx1, abx2 = rows
    assert m3.employer == "3M COMPANY"
    assert m3.notice_date == date(2008, 12, 10)
    assert m3.effective_date == date(2009, 2, 1)
    assert m3.closure_type == "Closure"

    # header line wrapped: "...DBA-FIRST" + continuation "TRANSIT"
    assert first_transit.employer == "A FIRSTGROUP AMERICA CO DBA-FIRST TRANSIT"
    assert first_transit.notice_date == date(2009, 1, 5)
    assert first_transit.city == "LOS ANGELES"
    assert first_transit.zip == "90032"
    assert first_transit.layoff_count == 177

    # same employer, two distinct notices (different received + effective dates)
    assert abx1.employer == abx2.employer == "ABX AIR, INC"
    assert abx1.effective_date == date(2009, 1, 13)
    assert abx2.effective_date == date(2009, 2, 13)


def test_ca_backfill_spec_dispatches_by_url():
    """The CA spec routes detailed Wayback URLs to parse_ca_detail_pdf (url-aware)
    and live-archive PDFs to parse_ca_pdf; xlsx falls through to scraper.parse."""
    from warn_v2.scripts.backfill_historical import _BACKFILL, parse_ca_pdf

    spec = _BACKFILL["CA"]
    detail_url = (
        "https://web.archive.org/web/20140830010000id_/"
        "http://www.edd.ca.gov/Jobs_and_Training/warn/eddwarncnda13.pdf"
    )
    live_pdf = "https://edd.ca.gov/Jobs_and_Training/warn/WARN_Report_FY21-22.pdf"

    detail_fn = spec.parse_for_url(detail_url)
    rows = detail_fn(_ca_fixture("detail_2013.pdf"))
    assert rows[0].employer == "ABBOTT VASCULAR"
    assert rows[0].source_url == detail_url  # url passed through to the parser

    assert spec.parse_for_url(live_pdf) is parse_ca_pdf
    assert spec.parse_for_url("https://edd.ca.gov/.../WARN_Report.xlsx") is None


# ---------------------------------------------------------------------------
# DC — _fetch_dc_year
# ---------------------------------------------------------------------------

@respx.mock
def test_dc_fetch_year_returns_bytes_when_table_present():
    from warn_v2.scrapers.states.dc import _fetch_dc_year

    url = "https://does.dc.gov/page/industry-closings-and-layoffs-warn-notifications-2020"
    respx.get(url).mock(return_value=httpx.Response(200, content=_minimal_dc_html()))

    result = _fetch_dc_year(2020)
    assert result is not None
    assert b"Organization Name" in result


@respx.mock
def test_dc_fetch_year_returns_none_when_no_table():
    from warn_v2.scrapers.states.dc import _fetch_dc_year

    url = "https://does.dc.gov/page/industry-closings-and-layoffs-warn-notifications-2050"
    respx.get(url).mock(return_value=httpx.Response(200, content=b"<html>No data</html>"))

    assert _fetch_dc_year(2050) is None


@respx.mock
def test_dc_fetch_year_returns_none_on_http_error():
    from warn_v2.scrapers.states.dc import _fetch_dc_year

    url = "https://does.dc.gov/page/industry-closings-and-layoffs-warn-notifications-2099"
    respx.get(url).mock(return_value=httpx.Response(404))

    assert _fetch_dc_year(2099) is None


# ---------------------------------------------------------------------------
# JobLink — fetch(year=Y)
# ---------------------------------------------------------------------------

@respx.mock
def test_joblink_fetch_uses_year_param():
    """Calling fetch(year=2020) must request the 2020 date range."""
    from warn_v2.scrapers.states.az import AZScraper

    scraper = AZScraper()
    search_url = (
        "https://www.azjobconnection.gov/search/warn_lookups"
        "?utf8=%E2%9C%93&q%5Bnotice_eq%5D=true"
        "&q%5Bnotice_on_gteq%5D=2020-01-01"
        "&q%5Bnotice_on_lteq%5D=2020-12-31"
        "&q%5Bs%5D=notice_on+desc&commit=Search"
    )
    respx.get(search_url).mock(
        return_value=httpx.Response(200, content=b"<html><table></table></html>")
    )

    raw = scraper.fetch(year=2020)
    bundle = json.loads(raw)
    assert "search_html" in bundle
    assert "details" in bundle


# ---------------------------------------------------------------------------
# backfill_historical — DC end-to-end (mocked fetch)
# ---------------------------------------------------------------------------

@pytest.fixture
def dc_year_loop():
    """The DC live-year-page loop (the spec before the 2002-2012 log route).

    These tests exercise the generic year loop with DC's simple HTML."""
    from warn_v2.scripts import backfill_historical as bf

    spec = bf.BackfillSpec(year_start=2013, fetch_year=lambda s, y: bf._fetch_dc_year(y))
    with patch.dict(bf._BACKFILL, {"DC": spec}):
        yield


@pytest.mark.usefixtures("dc_year_loop")
def test_backfill_historical_dc_loops_years_and_upserts(db) -> None:
    html_2020 = _minimal_dc_html("Agency Alpha", "January 15, 2020")
    html_2021 = _minimal_dc_html("Agency Beta", "March 10, 2021")

    with patch("warn_v2.scripts.backfill_historical._fetch_dc_year") as mock_fetch:
        mock_fetch.side_effect = lambda y: {2020: html_2020, 2021: html_2021}.get(y)

        with patch("warn_v2.scripts.backfill_historical.session_scope") as mock_scope:
            # Wire the mock session_scope to use the test DB
            mock_scope.return_value.__enter__ = lambda _: db
            mock_scope.return_value.__exit__ = MagicMock(return_value=False)

            stats = backfill_historical("DC", year_start=2020, year_end=2021)

    assert stats["years_attempted"] == 2
    assert stats["years_ok"] == 2
    assert stats["rows_seen"] == 2
    # Chunk runs are recorded with the backfill_ prefix so they never shadow
    # the live scraper's latest run in health checks.
    from warn_v2.db.models import ScraperRun

    assert {r.status for r in db.query(ScraperRun).filter_by(state="DC")} == {"backfill_ok"}


@pytest.mark.usefixtures("dc_year_loop")
def test_backfill_historical_dc_dry_run_no_writes(db) -> None:
    html = _minimal_dc_html()

    with patch("warn_v2.scripts.backfill_historical._fetch_dc_year", return_value=html):
        stats = backfill_historical("DC", year_start=2020, year_end=2020, dry_run=True)

    assert stats["years_ok"] == 1
    assert stats["rows_seen"] == 1
    assert db.query(Notice).count() == 0


@pytest.mark.usefixtures("dc_year_loop")
def test_backfill_historical_dc_skips_missing_year() -> None:
    with patch("warn_v2.scripts.backfill_historical._fetch_dc_year", return_value=None):
        stats = backfill_historical("DC", year_start=2050, year_end=2050, dry_run=True)

    assert stats["years_attempted"] == 1
    assert stats["years_ok"] == 0


def test_backfill_historical_unsupported_state() -> None:
    with pytest.raises(ValueError, match="does not support"):
        backfill_historical("WY")


# ---------------------------------------------------------------------------
# backfill_historical — CA end-to-end (mocked discovery + fetch)
# ---------------------------------------------------------------------------

@respx.mock
def test_backfill_historical_ca_upserts_rows_xlsx(db) -> None:
    archive_url = "https://edd.ca.gov/Jobs_and_Training/warn/WARN_Report_FY22-23.xlsx"
    xlsx_bytes = _minimal_ca_xlsx()

    respx.get(archive_url).mock(return_value=httpx.Response(200, content=xlsx_bytes))

    with patch("warn_v2.scripts.backfill_historical._discover_archive_urls") as mock_disc, \
         patch(
             "warn_v2.scripts.backfill_historical._discover_ca_historical_urls",
             return_value=[],
         ), \
         patch(
             "warn_v2.scripts.backfill_historical.ca_html_slice_urls",
             return_value=[],
         ):
        mock_disc.return_value = [archive_url]

        with patch("warn_v2.scripts.backfill_historical.session_scope") as mock_scope:
            mock_scope.return_value.__enter__ = lambda _: db
            mock_scope.return_value.__exit__ = MagicMock(return_value=False)

            stats = backfill_historical("CA")

    assert stats["years_attempted"] == 1
    assert stats["years_ok"] == 1
    assert stats["rows_seen"] >= 1


# ---------------------------------------------------------------------------
# Registry — JobLink states (KS/ME/VT) and supported set
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "state",
    [
        "CA", "DC", "AZ", "DE", "KS", "ME", "VT", "TX", "FL", "HI", "NM",
        "MD", "WI", "MN", "MS", "IL", "OH", "LA", "NV",
    ],
)
def test_supported_states_in_registry(state) -> None:
    from warn_v2.scripts.backfill_historical import _BACKFILL, _SUPPORTED

    assert state in _SUPPORTED
    spec = _BACKFILL[state]
    modes = [spec.fetch_year, spec.discover_urls or spec.bundled_files, spec.bundled_bytes]
    assert sum(m is not None for m in modes) == 1


# ---------------------------------------------------------------------------
# Wave 1 fetch helpers — TX / FL / HI / KY / NM
# ---------------------------------------------------------------------------

@respx.mock
def test_tx_fetch_year_returns_bytes_and_updates_source_url():
    from warn_v2.scrapers.states.tx import TXScraper, _fetch_tx_year

    scraper = TXScraper()
    url = "https://www.twc.texas.gov/sites/default/files/oei/docs/warn-act-listings-2021-twc.xlsx"
    respx.get(url).mock(return_value=httpx.Response(200, content=b"xlsx-bytes"))

    assert _fetch_tx_year(scraper, 2021) == b"xlsx-bytes"
    assert scraper.source_url == url


@respx.mock
def test_tx_fetch_year_returns_none_on_404():
    from warn_v2.scrapers.states.tx import TXScraper, _fetch_tx_year

    # A live-era year (2020+): pre-2020 years now route to pinned Wayback
    # captures / Socrata instead (see tests/test_tx_backfill.py).
    url = "https://www.twc.texas.gov/sites/default/files/oei/docs/warn-act-listings-2020-twc.xlsx"
    respx.get(url).mock(return_value=httpx.Response(404))

    assert _fetch_tx_year(TXScraper(), 2020) is None


@respx.mock
def test_fl_fetch_year_follows_pagination():
    from warn_v2.scrapers.states.fl import FLScraper, _fetch_fl_year

    base = "https://reactwarn.floridajobs.org/WarnList/Records?year=2020"
    page1 = (
        b"<html><table id='DataTable'><tbody><tr><td>row</td></tr></tbody></table>"
        b"<a href='/WarnList/Records?year=2020&page=2'>2</a></html>"
    )
    page2 = b"<html><table id='DataTable'><tbody></tbody></table>1 2</html>"
    respx.get(base).mock(return_value=httpx.Response(200, content=page1))
    respx.get(f"{base}&page=2").mock(return_value=httpx.Response(200, content=page2))

    chunks = _fetch_fl_year(FLScraper(), 2020)
    assert chunks == [page1, page2]


@respx.mock
def test_fl_fetch_year_single_page_does_not_confuse_page_numbers():
    """A link to page=20 of another context must not be read as page=2."""
    from warn_v2.scrapers.states.fl import FLScraper, _fetch_fl_year

    base = "https://reactwarn.floridajobs.org/WarnList/Records?year=2021"
    page1 = (
        b"<html><table></table>"
        b"<a href='/WarnList/Records?year=2021&page=20'>20</a></html>"
    )
    respx.get(base).mock(return_value=httpx.Response(200, content=page1))

    assert _fetch_fl_year(FLScraper(), 2021) == [page1]


@respx.mock
def test_fl_fetch_year_returns_none_on_404():
    # A live-era year (2020+): 1998-2019 now route to pinned Wayback captures
    # instead of the reactwarn site (see tests/test_fl_backfill.py).
    from warn_v2.scrapers.states.fl import FLScraper, _fetch_fl_year

    base = "https://reactwarn.floridajobs.org/WarnList/Records?year=2022"
    respx.get(base).mock(return_value=httpx.Response(404))

    assert _fetch_fl_year(FLScraper(), 2022) is None


@respx.mock
def test_hi_fetch_year_200_and_404():
    from warn_v2.scrapers.states.hi import _fetch_hi_year

    respx.get("https://labor.hawaii.gov/wdc/2019-warn-notices/").mock(
        return_value=httpx.Response(200, content=b"<html>hi</html>")
    )
    respx.get("https://labor.hawaii.gov/wdc/2015-warn-notices/").mock(
        return_value=httpx.Response(404)
    )

    assert _fetch_hi_year(2019) == b"<html>hi</html>"
    assert _fetch_hi_year(2015) is None


@respx.mock
def test_ky_discover_workbook_picks_most_recently_modified_xlsx():
    """The workbook route ignores CSVs and picks the newest .xlsx by
    TimeLastModified (file names are too inconsistent to sort)."""
    from warn_v2.scrapers.states.ky import _discover_workbook_urls

    year = date.today().year
    api = (
        "https://kcc.ky.gov/_api/web/GetFolderByServerRelativeUrl("
        f"'/WARN notices/WARN Notices {year}')/Files?$select=Name,TimeLastModified"
    )
    feed = (
        b"<?xml version='1.0'?><feed xmlns:d='http://schemas.microsoft.com/ado/"
        b"2007/08/dataservices' xmlns:m='http://schemas.microsoft.com/ado/2007/"
        b"08/dataservices/metadata'>"
        b"<entry><content><m:properties><d:Name>WARN Report latest.csv</d:Name>"
        b"<d:TimeLastModified>2026-07-01T15:54:53Z</d:TimeLastModified>"
        b"</m:properties></content></entry>"
        b"<entry><content><m:properties><d:Name>WARN  Notice newest.xlsx</d:Name>"
        b"<d:TimeLastModified>2026-04-24T19:59:03Z</d:TimeLastModified>"
        b"</m:properties></content></entry>"
        b"<entry><content><m:properties><d:Name>WARN Notice older.xlsx</d:Name>"
        b"<d:TimeLastModified>2026-01-20T09:06:05Z</d:TimeLastModified>"
        b"</m:properties></content></entry>"
        b"</feed>"
    )
    respx.get(api).mock(return_value=httpx.Response(200, content=feed))

    urls = _discover_workbook_urls()
    assert urls == [
        f"https://kcc.ky.gov/WARN%20notices/WARN%20Notices%20{year}/"
        "WARN%20%20Notice%20newest.xlsx"
    ]


def test_ky_workbook_parses_per_year_sheets_pre_csv_era_only():
    """Real workbook fixture: one sheet per year 2017-2026; sheets for the
    CSV era (2025+) are skipped so backfill cannot duplicate CSV rows."""
    from warn_v2.scrapers.states.ky import parse_ky_workbook

    fixture = (
        Path(__file__).resolve().parent.parent
        / "warn_v2" / "scrapers" / "fixtures" / "ky" / "workbook.xlsx"
    )
    rows = parse_ky_workbook(fixture.read_bytes())

    years = {r.notice_date.year for r in rows}
    assert min(years) == 2017
    assert max(years) <= 2024
    assert len(rows) > 300  # 2017-2024 sheets hold ~356 rows
    assert all(r.state == "KY" for r in rows)
    sample = next(r for r in rows if r.employer == "Bel USA, Inc")
    assert sample.notice_date == date(2024, 12, 11)
    assert sample.layoff_count == 270
    assert sample.county == "Hardin"
    assert sample.closure_type == "Closure"


@respx.mock
def test_nm_discover_archive_pdf_urls():
    from warn_v2.scrapers.states.nm import _PAGE_URL, _discover_archive_pdf_urls

    html = (
        b"<html>"
        b"<a href='/Portals/0/DM/Business/2023_WARN.pdf'>2023</a>"
        b"<a href='/Portals/0/DM/Business/2018_WARN10042018.pdf'>2018</a>"
        b"<a href='/Portals/0/DM/Business/other-report.pdf'>not warn</a>"
        b"<a href='/Rapid-Response'>page</a>"
        b"</html>"
    )
    respx.get(_PAGE_URL).mock(return_value=httpx.Response(200, content=html))

    urls = _discover_archive_pdf_urls()
    assert urls == [
        "https://www.dws.state.nm.us/Portals/0/DM/Business/2023_WARN.pdf",
        "https://www.dws.state.nm.us/Portals/0/DM/Business/2018_WARN10042018.pdf",
    ]


@respx.mock
def test_backfill_historical_vt_joblink_year(db) -> None:
    """VT (JobLink platform) backfills via fetch(year=Y) like AZ/DE."""
    search_url = (
        "https://www.vermontjoblink.com/search/warn_lookups"
        "?utf8=%E2%9C%93&q%5Bnotice_eq%5D=true"
        "&q%5Bnotice_on_gteq%5D=2003-01-01"
        "&q%5Bnotice_on_lteq%5D=2003-12-31"
        "&q%5Bs%5D=notice_on+desc&commit=Search"
    )
    # No anchor in the row → no detail-page fetches.
    html = (
        b"<html><table><tbody>"
        b"<tr><td>Vermont Tubbs Inc</td><td>Rutland</td><td>05701</td>"
        b"<td>Area</td><td>2003-07-31</td><td>Closure</td></tr>"
        b"</tbody></table></html>"
    )
    respx.get(search_url).mock(return_value=httpx.Response(200, content=html))

    stats = backfill_historical("VT", year_start=2003, year_end=2003, dry_run=True)

    assert stats["years_attempted"] == 1
    assert stats["years_ok"] == 1
    assert stats["rows_seen"] == 1
    assert db.query(Notice).count() == 0


# ---------------------------------------------------------------------------
# Year loop — paginated sources (list[bytes] from fetch_year)
# ---------------------------------------------------------------------------

@pytest.mark.usefixtures("dc_year_loop")
def test_backfill_historical_paginated_year_ingests_all_chunks(db) -> None:
    html_p1 = _minimal_dc_html("Agency Alpha", "January 15, 2020")
    html_p2 = _minimal_dc_html("Agency Beta", "February 20, 2020")

    with patch(
        "warn_v2.scripts.backfill_historical._fetch_dc_year",
        return_value=[html_p1, html_p2],
    ):
        with patch("warn_v2.scripts.backfill_historical.session_scope") as mock_scope:
            mock_scope.return_value.__enter__ = lambda _: db
            mock_scope.return_value.__exit__ = MagicMock(return_value=False)

            stats = backfill_historical("DC", year_start=2020, year_end=2020)

    assert stats["years_attempted"] == 2  # one per chunk
    assert stats["years_ok"] == 2
    assert stats["rows_seen"] == 2


# ---------------------------------------------------------------------------
# Dry run — duplicate preview (near misses)
# ---------------------------------------------------------------------------

@pytest.mark.usefixtures("dc_year_loop")
def test_dry_run_reports_near_miss(db, caplog) -> None:
    """A row matching an existing notice on (state, employer, date) but hashing
    differently (city drift) is flagged as a near miss, and nothing is written."""
    from warn_v2.pipeline.storage import upsert_notices

    seeded = NoticeRow(
        state="DC", employer="DC Agency", notice_date=date(2020, 1, 15),
        city="Anacostia",
    )
    upsert_notices(db, [seeded])
    db.commit()

    html = _minimal_dc_html("DC Agency", "January 15, 2020")  # no city column
    caplog.set_level(logging.INFO, logger="warn_v2.scripts.backfill_historical")

    with patch("warn_v2.scripts.backfill_historical._fetch_dc_year", return_value=html):
        stats = backfill_historical("DC", year_start=2020, year_end=2020, dry_run=True)

    assert stats["rows_seen"] == 1
    assert "near_miss=1" in caplog.text
    assert db.query(Notice).count() == 1  # only the seeded row


# ---------------------------------------------------------------------------
# Wave 2A fetch/parse helpers — MD / WI / MN / MS / IL
# ---------------------------------------------------------------------------

_MD_ARCHIVE_HTML = (
    b"<table>"
    b"<tr><td><strong>Notice Date</strong></td><td><strong>NAICS Code</strong></td>"
    b"<td><strong>Company</strong></td><td><strong>Location</strong></td>"
    b"<td><strong>WIA Code</strong></td><td><strong>Total Employees</strong></td>"
    b"<td><strong>Effective Date</strong></td><td><strong>Type Code</strong></td></tr>"
    b"<tr><td>3/15/2010</td><td>336399</td><td>Marada Industries</td>"
    b"<td>100 Main St Westminster, MD 21157</td><td>9</td><td>84</td>"
    b"<td>5/14/2010</td><td>CL</td></tr>"
    b"</table>"
)


@respx.mock
def test_md_fetch_year_200_and_404():
    from warn_v2.scrapers.states.md import _fetch_md_year

    respx.get("https://www.dllr.state.md.us/employment/warn2010.shtml").mock(
        return_value=httpx.Response(200, content=_MD_ARCHIVE_HTML)
    )
    # 2011 stands in for a live-era year whose page is gone; 2000-2009 route
    # to Wayback instead (see tests/test_md_backfill.py).
    respx.get("https://www.dllr.state.md.us/employment/warn2011.shtml").mock(
        return_value=httpx.Response(404)
    )

    assert _fetch_md_year(2010) == _MD_ARCHIVE_HTML
    assert _fetch_md_year(2011) is None


def test_md_parse_handles_archive_header_aliases():
    """2010-era pages use 'WIA Code'/'Type Code' instead of 'Local Area'/'Type'."""
    from warn_v2.scrapers.states.md import MDScraper

    rows = MDScraper().parse(_MD_ARCHIVE_HTML)
    assert len(rows) == 1
    row = rows[0]
    assert row.employer == "Marada Industries"
    assert row.notice_date == date(2010, 3, 15)
    assert row.closure_type == "CL"
    assert row.city == "Westminster"
    assert row.zip == "21157"


_WI_ARCHIVE_HTML = (
    b"<html><table><tr>"
    b"<th>Company</th><th>City</th><th>Affected Workers</th>"
    b"<th>Notice Received</th><th>Original Notice Type / Update Type</th>"
    b"<th>Layoff Begin Date</th><th>County</th>"
    b"<th>Workforce Development Area</th></tr>"
    b"<tr><td>Prinsco</td><td>Appleton</td><td>33</td><td>12/5/2018</td>"
    b"<td>CL</td><td>02/04/2019 Plastics Pipe Mfg</td><td>Outagamie</td>"
    b"<td>Bay Area</td></tr></table>"
    b"<table><tr><td>nav junk</td></tr></table></html>"
)


@respx.mock
def test_wi_fetch_archive_year_bounds_and_http():
    from warn_v2.scrapers.states.wi import _fetch_wi_archive_year

    respx.get("https://dwd.wisconsin.gov/dislocatedworker/warn/2018/default.htm").mock(
        return_value=httpx.Response(200, content=_WI_ARCHIVE_HTML)
    )

    assert _fetch_wi_archive_year(2018) == _WI_ARCHIVE_HTML
    # Outside the static-page era: no HTTP call, just None.
    assert _fetch_wi_archive_year(2015) is None
    assert _fetch_wi_archive_year(2020) is None


def test_parse_wi_archive_html_extracts_rows():
    from warn_v2.scrapers.states.wi import parse_wi_archive_html

    rows = parse_wi_archive_html(_WI_ARCHIVE_HTML, 2018)
    assert len(rows) == 1
    row = rows[0]
    assert row.employer == "Prinsco"
    assert row.notice_date == date(2018, 12, 5)
    # Leading date is split off the glued "date + industry" cell.
    assert row.effective_date == date(2019, 2, 4)
    assert row.layoff_count == 33
    assert row.city == "Appleton"
    assert row.county == "Outagamie"
    assert row.closure_type == "CL"
    assert "2018" in row.source_url


@respx.mock
def test_backfill_historical_wi_routes_pcml_parser(db) -> None:
    """WI registry entry wires _discover_wi_pcml_urls + parse_wi_pcml_xls.

    (The previous year-loop entry — _fetch_wi_archive_year +
    parse_wi_archive_html, 2016-2019 static pages — already ran in prod and
    was replaced by the 1996-2015 PCML Wayback route on 2026-07-10.)
    """
    from pathlib import Path

    fixture = (
        Path(__file__).resolve().parent.parent
        / "warn_v2" / "scrapers" / "fixtures" / "wi" / "1997pcml_log.xls"
    )
    respx.get(
        "https://web.archive.org/web/20170125232617id_/"
        "http://worknet.wisconsin.gov/worknet_info/downloads/PCML/1996pcml_log.xls"
    ).mock(return_value=httpx.Response(200, content=fixture.read_bytes()))

    stats = backfill_historical("WI", dry_run=True, limit=1)

    assert stats["years_ok"] == 1
    assert stats["rows_seen"] == 86
    assert db.query(Notice).count() == 0


@respx.mock
def test_mn_discover_archive_pdf_urls_filters_and_sorts():
    """Report PDFs (monthly and annual) become Wayback replay URLs."""
    from warn_v2.scrapers.states.mn import _CDX_API, _discover_archive_pdf_urls

    base = "https://mn.gov/deed/assets"
    cdx = [
        ["original", "timestamp"],
        [f"{base}/plant-closing-mass-layoff-warn-2026-january_x.pdf", "20260201000000"],
        [f"{base}/mass-layoff-summary-2018_y.pdf", "20190101000000"],
        [f"{base}/unrelated-budget-report.pdf", "20240101000000"],
        [f"{base}/plant-closing-april-2022_z.pdf", "20220501000000"],
        [f"{base}/plant-closing-april-2022_z.pdf", "20220601000000"],
        [f"{base}/some-page.html", "20240101000000"],
    ]
    respx.get(_CDX_API).mock(return_value=httpx.Response(200, json=cdx))

    urls = _discover_archive_pdf_urls()
    assert urls == [
        "https://web.archive.org/web/20190101000000id_/"
        "https://mn.gov/deed/assets/mass-layoff-summary-2018_y.pdf",
        "https://web.archive.org/web/20220501000000id_/"
        "https://mn.gov/deed/assets/plant-closing-april-2022_z.pdf",
        "https://web.archive.org/web/20260201000000id_/"
        "https://mn.gov/deed/assets/plant-closing-mass-layoff-warn-2026-january_x.pdf",
    ]


@respx.mock
def test_mn_discover_retries_through_cdx_503(monkeypatch):
    """A transient Wayback 503 is ridden out — a single failure otherwise
    aborts discovery to 0 rows (seen in the 2026-07-08 real run)."""
    from warn_v2.scrapers.states.mn import _CDX_API, _discover_archive_pdf_urls

    monkeypatch.setattr("time.sleep", lambda *a: None)
    good = [
        ["original", "timestamp"],
        ["https://mn.gov/deed/assets/plant-closing-april-2022_z.pdf", "20220501000000"],
    ]
    respx.get(_CDX_API).mock(
        side_effect=[
            httpx.Response(503),
            httpx.ConnectError("refused"),
            httpx.Response(200, json=good),
        ]
    )
    assert _discover_archive_pdf_urls() == [
        "https://web.archive.org/web/20220501000000id_/"
        "https://mn.gov/deed/assets/plant-closing-april-2022_z.pdf"
    ]


def test_mn_archive_file_year():
    """Filename year detection ignores the _tcm asset token; MMYY handled."""
    from warn_v2.scrapers.states.mn import _archive_file_year

    assert _archive_file_year("https://x/plant-closing-mass-layoff-2021_tcm1045-515051.pdf") == 2021
    assert _archive_file_year("https://x/mass-layoff-summary0815_tcm1045-133763.pdf") == 2015
    assert _archive_file_year("https://x/mass-layoff-summary-mar2016_tcm1045-226970.pdf") == 2016
    assert (
        _archive_file_year("https://x/plant-closing-mass-layoff-warn-2026-january_tcm1045-722872.pdf")
        == 2026
    )
    assert _archive_file_year("https://x/dwp-mass-layoff-english_tcm1045-259927.pdf") is None


def test_mn_parse_archive_pdf_routes_2025_plus_to_live_chain():
    """2025+ files delegate to the live parser chain (_parse_pdf), which now
    owns the trailing-year strip — so _parse_archive_pdf passes rows through."""
    from warn_v2.scrapers.states import mn

    fake = [
        NoticeRow(state="MN", employer="National Recoveries", notice_date=date(2025, 10, 15)),
        NoticeRow(state="MN", employer="Coleman", notice_date=date(2025, 8, 31)),
    ]
    with patch.object(mn, "_parse_pdf", return_value=fake) as parse_pdf:
        rows = mn._parse_archive_pdf(b"%PDF-1.4", "https://mn.gov/plant-closing-warn-march-2025.pdf")

    parse_pdf.assert_called_once()
    assert [r.employer for r in rows] == ["National Recoveries", "Coleman"]


@respx.mock
def test_mn_discover_drops_cumulative_roll_ups():
    """2022-2024 year-end roll-ups (bare-YYYY, no month) are dropped when the
    year also has monthlies; standalone 2018-2021 annual summaries are kept."""
    from warn_v2.scrapers.states.mn import _CDX_API, _discover_archive_pdf_urls

    base = "https://mn.gov/deed/assets"
    cdx = [
        ["original", "timestamp"],
        [f"{base}/plant-closing-mass-layoff-warn-september-2024_a.pdf", "20241001000000"],
        [f"{base}/plant-closing-mass-layoff-warn-report-2024_b.pdf", "20250101000000"],  # roll-up
        [f"{base}/plant-closing-april-2022_c.pdf", "20220501000000"],
        [f"{base}/plant-closing-mass-layoff-2022_d.pdf", "20230101000000"],  # roll-up
        [f"{base}/plant-closing-mass-layoff-2021_e.pdf", "20220101000000"],  # annual, no monthly
        [f"{base}/mass-layoff-summary-2018_f.pdf", "20190101000000"],  # annual, no monthly
        [f"{base}/mass-layoff-summary0416_g.pdf", "20160501000000"],  # MMYY monthly
    ]
    respx.get(_CDX_API).mock(return_value=httpx.Response(200, json=cdx))

    kept = {u.rsplit("/", 1)[-1] for u in _discover_archive_pdf_urls()}
    assert kept == {
        "plant-closing-mass-layoff-warn-september-2024_a.pdf",
        "plant-closing-april-2022_c.pdf",
        "plant-closing-mass-layoff-2021_e.pdf",
        "mass-layoff-summary-2018_f.pdf",
        "mass-layoff-summary0416_g.pdf",
    }


def test_mn_parse_pdf_strips_trailing_report_year():
    """The live chain strips DEED's trailing report year ("Zeco Systems Inc
    2025") so live-scraped rows hash identically to backfilled ones."""
    from warn_v2.scrapers.states import mn

    fake = [
        NoticeRow(
            state="MN", employer="Zeco Systems Inc 2025",
            notice_date=date(2025, 8, 21), city="Los Angeles",
        )
    ]
    with patch.object(mn.pdfplumber, "open"), \
            patch.object(mn, "_parse_clean_table", return_value=fake):
        rows = mn._parse_pdf(b"%PDF-1.4", "https://mn.gov/x-august-2025.pdf")
    assert [r.employer for r in rows] == ["Zeco Systems Inc"]


def test_mn_recover_count_from_adjacent_column():
    """A right-aligned count that bucketed into the TAA column is recovered."""
    from warn_v2.scrapers.states.mn import _recover_count

    rec = {0: ["Yelloh!"], 8: ["NO", "30"], 9: []}
    _recover_count(rec, {"name": 0, "count": 9})
    assert rec[9] == ["30"] and rec[8] == ["NO"]


def test_mn_recover_count_noop_when_present_or_non_integer():
    """Recovery leaves an already-parsed count alone and pulls no non-integer."""
    from warn_v2.scrapers.states.mn import _recover_count

    present = {8: ["NO"], 9: ["56"]}
    _recover_count(present, {"count": 9})
    assert present[9] == ["56"]

    non_int = {8: ["Services"], 9: []}
    _recover_count(non_int, {"count": 9})
    assert not non_int.get(9)


_MN_FIXTURES = Path(__file__).resolve().parents[1] / "warn_v2" / "scrapers" / "fixtures" / "mn"


def test_mn_parse_archive_2015_monthly():
    """2015-16 era: Name|City|Start|Industry|Count|WARN|Provider|Status|TAA."""
    from warn_v2.scrapers.states import mn

    rows = mn._parse_archive_pdf(
        (_MN_FIXTURES / "archive_monthly_2015_08.pdf").read_bytes(),
        "https://web.archive.org/web/x/mass-layoff-summary0815_tcm1045-133763.pdf",
    )
    assert [r.employer for r in rows] == ["Sivantos", "Univita Health"]  # WARN=YES only
    sivantos = rows[0]
    assert sivantos.city == "Plymouth"
    assert sivantos.layoff_count == 96
    assert sivantos.notice_date == date(2015, 8, 17)  # no WARN Received column
    assert sivantos.extra["industry"] == "Manufacturing"
    # "Univita Health 2015" wraps its city onto a second line ("Eden"/"Prairie").
    assert rows[1].city == "Eden Prairie"


def test_mn_parse_archive_2016_cumulative():
    """Dec-2016 era reorders columns (Industry before Start) and runs 24 pages
    of month sections cumulatively back through 2014."""
    from warn_v2.scrapers.states import mn

    rows = mn._parse_archive_pdf(
        (_MN_FIXTURES / "archive_cumulative_2016_12.pdf").read_bytes(),
        "https://web.archive.org/web/x/mass-layoff-summary-december-2016_tcm1045-270006.pdf",
    )
    assert len(rows) == 112
    assert all(r.notice_date is not None for r in rows)
    years = {r.notice_date.year for r in rows}
    assert 2014 in years and 2016 in years
    elite = next(r for r in rows if r.employer.startswith("Elite Line Services"))
    assert elite.city == "St Paul"
    assert elite.layoff_count == 86
    assert elite.notice_date == date(2017, 1, 31)
    assert elite.extra["industry"] == "Accommodation"


def test_mn_parse_archive_2021_annual():
    """2021+ era adds WARN Received; its value can print left of its own
    header label (into the WARN Act column) and must be reassigned."""
    from warn_v2.scrapers.states import mn

    rows = mn._parse_archive_pdf(
        (_MN_FIXTURES / "archive_annual_2021.pdf").read_bytes(),
        "https://web.archive.org/web/x/plant-closing-mass-layoff-2021_tcm1045-515051.pdf",
    )
    assert len(rows) == 11
    nr = next(r for r in rows if r.employer == "National Recoveries")  # year stripped
    assert nr.notice_date == date(2021, 10, 15)  # WARN Received
    assert nr.effective_date == date(2021, 10, 1)  # Layoff Start
    assert nr.city == "Arden Hills"
    assert nr.layoff_count == 60
    assert nr.closure_type == "Workforce Reduction"


def test_mn_parse_archive_2024_monthly():
    """2023-24 era prints the whole header on one dense line (vocabulary split)
    and no lines-strategy table exists at all."""
    from warn_v2.scrapers.states import mn

    rows = mn._parse_archive_pdf(
        (_MN_FIXTURES / "archive_monthly_2024_04.pdf").read_bytes(),
        "https://web.archive.org/web/x/plant-closing-mass-layoff-warn-april-2024_tcm1045-623664.pdf",
    )
    assert [r.employer for r in rows] == ["Aramark at General Mills"]
    aramark = rows[0]
    assert aramark.city == "Golden Valley"
    assert aramark.notice_date == date(2024, 4, 4)
    assert aramark.effective_date == date(2024, 5, 31)
    assert aramark.layoff_count == 56


def test_ms_parse_old_quarterly_merged_company_city():
    """PY2020-PY2022 quarterlies merge 'Company Name, City' into one column whose
    cell ends with a 'City (County)' line — split into employer/city/county."""
    from pathlib import Path

    from warn_v2.scrapers.states.ms import _parse_pdf

    pdf_bytes = (
        Path(__file__).resolve().parents[1]
        / "warn_v2" / "scrapers" / "fixtures" / "ms" / "sample_merged_city.pdf"
    ).read_bytes()

    rows = _parse_pdf(pdf_bytes)
    assert len(rows) == 1
    row = rows[0]
    assert row.employer == "Anthem, Inc./ Beacon Health Options"
    assert row.notice_date == date(2021, 9, 21)
    assert row.city == "Hernando"
    assert row.county == "Desoto"
    assert row.layoff_count == 4
    assert row.closure_type == "Layoff"


def test_nj_parse_archive_xlsx():
    """The cumulative NJ workbook (one sheet per year, 2004+) parses with the
    live PDF parser's semantics; footnote/blank/spillover rows are dropped."""
    from warn_v2.scrapers.states.nj import ARCHIVE_XLSX_URL, parse_nj_archive_xlsx

    rows = parse_nj_archive_xlsx(
        (
            Path(__file__).resolve().parents[1]
            / "warn_v2" / "scrapers" / "fixtures" / "nj" / "archive_sample.xlsx"
        ).read_bytes()
    )

    assert {r.notice_date.year for r in rows} == {2004, 2007, 2009, 2021, 2023}
    assert all(r.state == "NJ" and r.source_url == ARCHIVE_XLSX_URL for r in rows)

    pnc = next(r for r in rows if r.employer == "PNC FINANCIAL")
    assert pnc.notice_date == date(2004, 1, 1)  # Month Posted + sheet year
    assert pnc.effective_date == date(2004, 3, 19)  # datetime cell
    assert (pnc.layoff_count, pnc.city) == (131, "BRIDGEWATER")

    jc = next(r for r in rows if r.employer == "JOHNSON CONTROLS")
    assert jc.effective_date == date(2007, 3, 4)  # nbsp-padded string date

    dash = next(r for r in rows if r.employer == "UNIVERSAL FOLDING BOX")
    assert dash.layoff_count is None  # workforce cell is '-'

    # 2009 footnote row ('* Most employees...') and blank rows are skipped.
    assert [r.employer for r in rows if r.notice_date.year == 2009] == ["Alcan Baltek"]
    # The 2023 sheet ends with a January row duplicated from the 2024 sheet;
    # dating it 2023-01 would mint a mis-dated near-duplicate — dropped.
    assert not any("ACME" in r.employer for r in rows)


def test_nj_parse_archive_xlsx_raises_on_bad_bytes():
    from warn_v2.scrapers.base import ParseFailed
    from warn_v2.scrapers.states.nj import parse_nj_archive_xlsx

    with pytest.raises(ParseFailed):
        parse_nj_archive_xlsx(b"this is not a workbook")


def test_ms_parse_stacked_header_quarterly():
    """PY2023-PY2024 quarterlies stack header labels across rows ('Date of' /
    'WARN' / 'Notice') and pad the grid with ghost columns; the '(County)'
    line can wrap below its city inside the merged company cell."""
    from pathlib import Path

    from warn_v2.scrapers.states.ms import _parse_pdf

    pdf_bytes = (
        Path(__file__).resolve().parents[1]
        / "warn_v2" / "scrapers" / "fixtures" / "ms" / "sample_stacked_header.pdf"
    ).read_bytes()

    rows = _parse_pdf(pdf_bytes)
    assert len(rows) == 3
    first = rows[0]
    assert first.employer == "View Operating Corporation"
    assert first.notice_date == date(2024, 10, 3)
    assert first.city == "Olive Branch"
    assert first.county == "DeSoto"
    assert first.layoff_count == 147
    assert first.closure_type == "Layoff"
    levi = next(r for r in rows if "Levi Strauss" in r.employer)
    assert (levi.city, levi.county) == ("Canton", "Madison")


def test_ms_parse_stacked_wide_quarterly():
    """The PY2024 Q4 variant pads the same stacked layout out to 25 grid
    columns and appends a summary page, which must not be ingested as data."""
    from pathlib import Path

    from warn_v2.scrapers.states.ms import _parse_pdf

    pdf_bytes = (
        Path(__file__).resolve().parents[1]
        / "warn_v2" / "scrapers" / "fixtures" / "ms" / "sample_stacked_wide.pdf"
    ).read_bytes()

    rows = _parse_pdf(pdf_bytes)
    assert len(rows) == 7  # matches the PDF's own summary total
    first = rows[0]
    assert first.employer == "NauticStar Boats"
    assert first.notice_date == date(2025, 3, 18)
    assert first.effective_date == date(2025, 4, 17)
    assert (first.city, first.county) == ("Amory", "Monroe")
    assert first.layoff_count == 47
    assert all("notices" not in r.employer.lower() for r in rows)  # no summary rows


@respx.mock
def test_backfill_historical_ms_ingests_all_discovered_pdfs(db) -> None:
    """MS ingests every discovered quarterly PDF (the live scraper takes only [0])."""
    from pathlib import Path

    pdf_bytes = (
        Path(__file__).resolve().parents[1]
        / "warn_v2" / "scrapers" / "fixtures" / "ms" / "sample.pdf"
    ).read_bytes()

    urls = [
        "https://mdes.ms.gov/media/1/warn-py2021-qtr-1.pdf",
        "https://mdes.ms.gov/media/2/warn-py2021-qtr-2.pdf",
    ]
    for u in urls:
        respx.get(u).mock(return_value=httpx.Response(200, content=pdf_bytes))

    with patch(
        "warn_v2.scripts.backfill_historical._discover_ms_pdf_urls", return_value=urls
    ), patch(
        "warn_v2.scripts.backfill_historical._discover_ms_archive_urls",
        return_value=[],
    ):
        stats = backfill_historical("MS", dry_run=True)

    assert stats["years_attempted"] == 2
    assert stats["years_ok"] == 2
    assert stats["rows_seen"] > 0
    assert db.query(Notice).count() == 0


@respx.mock
def test_il_discover_archive_xlsx_urls_unwraps_and_excludes_pdfs():
    from warn_v2.scrapers.states.il import _ARCHIVE_URL, _discover_archive_xlsx_urls

    html = (
        b"<html>"
        b"<a href='/_layouts/15/download.aspx?SourceUrl=https://www.illinoisworknet.com"
        b"/DownloadPrint/Jan2026MonthlyWARNReport.xlsx'>Jan 2026</a>"
        b"<a href='/_layouts/download.aspx?SourceUrl=https://www.illinoisworknet.com"
        b"/DownloadPrint/April%202020%20Monthly%20WARN%20Report.xlsx'>Apr 2020</a>"
        b"<a href='/_layouts/download.aspx?SourceUrl=https://www.illinoisworknet.com"
        b"/DownloadPrint/April%202005%20WARN.pdf'>Apr 2005 (PDF)</a>"
        b"<a href='/DownloadPrint/Direct.xls'>direct</a>"
        b"<a href='/_layouts/15/download.aspx?SourceUrl=https://www.illinoisworknet.com"
        b"/DownloadPrint/Jan2026MonthlyWARNReport.xlsx'>dup</a>"
        b"</html>"
    )
    respx.get(_ARCHIVE_URL).mock(return_value=httpx.Response(200, content=html))

    urls = _discover_archive_xlsx_urls()
    assert urls == [
        "https://www.illinoisworknet.com/DownloadPrint/Jan2026MonthlyWARNReport.xlsx",
        # Percent-encoding preserved (filename contains spaces).
        "https://www.illinoisworknet.com/DownloadPrint/April%202020%20Monthly%20WARN%20Report.xlsx",
        "https://www.illinoisworknet.com/DownloadPrint/Direct.xls",
    ]


@respx.mock
def test_il_discover_archive_pdf_urls_filters_year_statute_and_format():
    from warn_v2.scrapers.states.il import _ARCHIVE_URL, _discover_archive_pdf_urls

    html = (
        b"<html>"
        # WARN report PDFs 1999-2019 → kept (percent-encoding preserved)
        b"<a href='/_layouts/download.aspx?SourceUrl=https://www.illinoisworknet.com"
        b"/DownloadPrint/April%202005%20WARN.pdf'>Apr 2005</a>"
        b"<a href='/DownloadPrint/December%201999%20WARN.PDF'>Dec 1999</a>"
        # 2020 PDF overlaps the XLSX era → dropped by the year filter
        b"<a href='/DownloadPrint/January%202020%20Monthly%20WARN%20Report.pdf'>Jan 2020</a>"
        # WARN Act statute PDF (no month/year) → dropped
        b"<a href='/DownloadPrint/IllinoisWARNSB2665.pdf'>statute</a>"
        # non-WARN PDF and an XLSX → not monthly reports
        b"<a href='/DownloadPrint/AnnualReport2010.pdf'>annual</a>"
        b"<a href='/DownloadPrint/March%202019%20WARN.xlsx'>xlsx</a>"
        # duplicate of Apr 2005 → deduped
        b"<a href='/_layouts/15/download.aspx?SourceUrl=https://www.illinoisworknet.com"
        b"/DownloadPrint/April%202005%20WARN.pdf'>dup</a>"
        b"</html>"
    )
    respx.get(_ARCHIVE_URL).mock(return_value=httpx.Response(200, content=html))

    urls = _discover_archive_pdf_urls()
    assert urls == [
        "https://www.illinoisworknet.com/DownloadPrint/April%202005%20WARN.pdf",
        "https://www.illinoisworknet.com/DownloadPrint/December%201999%20WARN.PDF",
    ]


@respx.mock
def test_backfill_historical_il_routes_pdfs_to_parse_il_pdf(db) -> None:
    """PDF-era URLs dispatch to parse_il_pdf, not the XLSX scraper.parse."""
    pdf_bytes = (
        Path(__file__).resolve().parents[1]
        / "warn_v2" / "scrapers" / "fixtures" / "il" / "sample_pdf_2019.pdf"
    ).read_bytes()

    urls = [
        "https://www.illinoisworknet.com/DownloadPrint/December%202019%20WARN.pdf",
        "https://www.illinoisworknet.com/DownloadPrint/November%202019%20WARN.pdf",
    ]
    for u in urls:
        respx.get(u).mock(return_value=httpx.Response(200, content=pdf_bytes))

    with patch(
        "warn_v2.scripts.backfill_historical._discover_il_xlsx_urls", return_value=[]
    ), patch(
        "warn_v2.scripts.backfill_historical._discover_il_pdf_urls", return_value=urls
    ):
        stats = backfill_historical("IL", dry_run=True)

    # rows_seen > 0 proves the PDF parser ran (XLSX parse on PDF bytes would fail).
    assert stats["years_attempted"] == 2
    assert stats["years_ok"] == 2
    assert stats["rows_seen"] > 0
    assert db.query(Notice).count() == 0


@respx.mock
def test_backfill_historical_ca_upserts_rows_pdf(db) -> None:
    """PDF archive URLs are dispatched to parse_ca_pdf instead of scraper.parse."""
    archive_url = "https://edd.ca.gov/Jobs_and_Training/warn/WARN_Report_FY21-22.pdf"
    fake_rows = [
        NoticeRow(state="CA", employer="PDF Corp", notice_date=date(2022, 1, 5), layoff_count=50)
    ]

    respx.get(archive_url).mock(return_value=httpx.Response(200, content=b"%PDF-1.4 fake"))

    with patch("warn_v2.scripts.backfill_historical._discover_archive_urls") as mock_disc, \
         patch(
             "warn_v2.scripts.backfill_historical._discover_ca_historical_urls",
             return_value=[],
         ), \
         patch(
             "warn_v2.scripts.backfill_historical.ca_html_slice_urls",
             return_value=[],
         ):
        mock_disc.return_value = [archive_url]
        with patch("warn_v2.scripts.backfill_historical.parse_ca_pdf", return_value=fake_rows):
            with patch("warn_v2.scripts.backfill_historical.session_scope") as mock_scope:
                mock_scope.return_value.__enter__ = lambda _: db
                mock_scope.return_value.__exit__ = MagicMock(return_value=False)

                stats = backfill_historical("CA")

    assert stats["years_attempted"] == 1
    assert stats["years_ok"] == 1
    assert stats["rows_seen"] == 1


# ---------------------------------------------------------------------------
# Wave 2B — OH (four era formats, see docs/historical-sources.md)
# ---------------------------------------------------------------------------

def _oh_fixture(name: str) -> bytes:
    from pathlib import Path

    return (
        Path(__file__).resolve().parents[1]
        / "warn_v2" / "scrapers" / "fixtures" / "oh" / name
    ).read_bytes()


@pytest.fixture
def _no_stm_cdx(monkeypatch):
    """Stub the .stm-era CDX discovery so source-list tests stay offline."""
    from warn_v2.scrapers.states import oh

    monkeypatch.setattr(oh, "_stm_replay_urls", lambda: {})


def test_oh_year_sources_cover_all_eras(_no_stm_cdx):
    from warn_v2.scrapers.states.oh import _oh_year_sources

    assert _oh_year_sources(1996) == [
        "https://web.archive.org/web/2005id_/http://jfs.ohio.gov/warn/WARN_1996.pdf"
    ]
    assert _oh_year_sources(2005) == [
        "https://web.archive.org/web/2009id_/http://jfs.ohio.gov/warn/Warn_2005.pdf"
    ]
    # .stm era tries slug variants, all via Wayback (no CDX pin here — stubbed)
    urls_2010 = _oh_year_sources(2010)
    assert len(urls_2010) == 4
    assert all("web.archive.org" in u for u in urls_2010)
    # 2020: Wayback archive.stm only (live portal page is an empty shell)
    urls_2020 = _oh_year_sources(2020)
    assert urls_2020 == [
        "https://web.archive.org/web/2023id_/https://jfs.ohio.gov/warn/archive.stm?year=2020"
    ]
    # 2021: live year page first, then old-portal capture, then archive.stm
    urls_2021 = _oh_year_sources(2021)
    assert urls_2021[0] == (
        "https://jfs.ohio.gov/job-workforce-services/job-programs-and-services/"
        "submit-a-warn-notice/2021-public-notices-of-layoffs-and-closures"
    )
    assert "jfs.ohio.gov/job-services-and-unemployment" in urls_2021[1]
    assert urls_2021[1].endswith(
        "2021-public-notices-of-layoffs-and-closures-sa/"
        "2021-public-notices-of-layoffs-and-closures"
    )
    assert "archive.stm" in urls_2021[2]
    # 2023/2024: live year page + old-portal capture (parent slug has no -sa)
    urls_2023 = _oh_year_sources(2023)
    assert urls_2023[0].endswith("/2023-public-notices-of-layoffs-and-closures")
    assert "web.archive.org/web/20250601id_/" in urls_2023[1]
    assert "-sa/" not in urls_2023[1]
    # 2025+: live year page only (the retired portal never had one)
    assert _oh_year_sources(2025) == [
        "https://jfs.ohio.gov/job-workforce-services/job-programs-and-services/"
        "submit-a-warn-notice/2025-public-notices-of-layoffs-and-closures"
    ]


@respx.mock
def test_oh_fetch_and_parse_2025_year_csv(_no_wayback_delays):
    """Regression: 2025 had no source, so prod held zero OH notices that year.

    The 2025 year page links its CSV on the DAM host; the trimmed fixture is
    the live file (2026-10-16), including the duplicated hidden Company column
    and two "UPDATE" amendments dated 2026 that exist only in this file.
    """
    from warn_v2.scrapers.states.oh import _fetch_oh_year, _year_page_url, parse_oh_year

    csv_url = (
        "https://dam.assets.ohio.gov/raw/upload/f_auto/q_auto/v1776198587/"
        "jfs.ohio.gov/2026/2025_warn_notice.csv"
    )
    page = f'<html><script>{{"csvUrl":"{csv_url}"}}</script></html>'.encode()
    respx.get(_year_page_url(2025)).mock(return_value=httpx.Response(200, content=page))
    respx.get(csv_url).mock(
        return_value=httpx.Response(200, content=_oh_fixture("year_2025.csv"))
    )

    rows = parse_oh_year(_fetch_oh_year(2025), 2025)

    assert len(rows) == 9
    assert sum(r.notice_date.year == 2025 for r in rows) == 7
    by_emp = {r.employer: r for r in rows}
    cooper = by_emp["Cooper Standard"]
    assert cooper.notice_date == date(2025, 12, 15)
    assert cooper.layoff_count == 228
    assert (cooper.city, cooper.county) == ("New Lexington", "Perry")
    assert cooper.closure_type == "Closure"
    assert cooper.effective_date == date(2027, 7, 1)
    assert cooper.source_url == _year_page_url(2025)
    assert cooper.raw_notice_url.endswith("/CooperStandard.pdf")
    assert by_emp["Nordstrom Credit Operations"].layoff_count is None
    assert by_emp["Jack Cooper Transport Company"].extra["union"] == "Local 964"


def test_parse_oh_year_era_a_pdf():
    """1996-2003 per-year PDFs: text lines, bare city, 2-digit years."""
    from warn_v2.scrapers.states.oh import parse_oh_year

    rows = parse_oh_year(_oh_fixture("warn_2000.pdf"), 2000)
    assert len(rows) > 50
    first = rows[0]
    assert first.employer == "York International"
    assert first.notice_date == date(2000, 12, 26)
    assert first.city == "Elyria"
    assert first.layoff_count == 175
    assert first.effective_date == date(2001, 2, 28)


def test_parse_oh_year_era_b_pdf():
    """2007-2019 Excel-exported PDFs: 'City (County)' in the company blob."""
    from warn_v2.scrapers.states.oh import parse_oh_year

    rows = parse_oh_year(_oh_fixture("warn_2010.pdf"), 2010)
    assert len(rows) > 50
    first = rows[0]
    assert first.employer == "Magna Steyr"
    assert first.city == "Toledo"
    assert first.county == "Lucas"
    assert first.layoff_count == 213
    assert first.effective_date == date(2011, 2, 28)


def _oh_page_rows(name: str, year: int) -> dict[str, NoticeRow]:
    """WARN ID -> notice, from one page of a year's PDF."""
    from warn_v2.scrapers.states.oh import parse_oh_year

    rows = parse_oh_year(_oh_fixture(name), year)
    return {r.extra["warn_id"].replace("\u2010", "-"): r for r in rows}


def _oh_trimmed_rows(monkeypatch, year: int) -> dict[str, NoticeRow]:
    """WARN ID -> notice, from a few rows cut out of a year's PDF.

    WARN_2012 and WARN_2018 weigh up to 430 KB a page, so their fixtures hold
    only the characters and ruled lines of the rows under test, one entry a page.
    """
    import pdfplumber

    from warn_v2.scrapers.states.oh import parse_oh_year

    pages = [
        SimpleNamespace(
            chars=[
                {"text": text, "x0": x0, "x1": x1, "top": top, "doctop": top,
                 "bottom": bottom, "upright": True}
                for text, x0, x1, top, bottom in page["chars"]
            ],
            horizontal_edges=[
                {"x0": x0, "x1": x1, "top": top} for x0, x1, top in page["rules"]
            ],
        )
        for page in json.loads(_oh_fixture(f"warn_{year}_rows.json"))
    ]
    pdf = nullcontext(SimpleNamespace(pages=pages))
    monkeypatch.setattr(pdfplumber, "open", lambda _: pdf)
    rows = parse_oh_year(b"%PDF", year)
    assert len({r.extra["warn_id"] for r in rows}) == len(rows)
    return {r.extra["warn_id"]: r for r in rows}


def _place(row: NoticeRow) -> tuple[str, str | None, str | None]:
    return row.employer, row.city, row.county


def test_oh_pdf_multi_word_city():
    """#563: a city's first word stayed on the company ("Woody's Market W." in
    "Carrollton", Carroll county)."""
    rows = _oh_page_rows("warn_1998_page.pdf", 1998)
    assert len(rows) == 54  # 21-8-036 is two Harley hotels
    assert _place(rows["04-8-011"]) == ("Woody's Market", "W. Carrollton", None)
    assert _place(rows["25-8-037"]) == ("Harley Hotels, Inc.", "Willoughby Hills", None)


def test_oh_pdf_excel_serial_layoff_date():
    """A layoff-date cell rendered as a bare Excel serial must not be
    concatenated into the count (WARN_2003's AD-EX line: '110 37971' became
    layoff_count=11037971)."""
    from warn_v2.scrapers.states.oh import _excel_serial_date

    row = _oh_page_rows("warn_2003_page.pdf", 2003)["724-03-024"]
    assert row.employer == "Affinity Displays & Expositions Inc. dba AD-EX"
    assert row.city == "Cincinnati"
    assert row.layoff_count == 110
    assert row.effective_date == date(2003, 12, 16)  # serial 37971

    # Only serials landing in the file's year window (Y..Y+1) decode; anything
    # else is not treated as a date.
    assert _excel_serial_date("37971", 2003) == date(2003, 12, 16)
    assert _excel_serial_date("38200", 2003) == date(2004, 8, 1)  # spillover ok
    assert _excel_serial_date("12345", 2003) is None  # 1933 — not a layoff date
    assert _excel_serial_date("37971", 2010) is None  # wrong file year


def test_oh_pdf_wrapped_company_name():
    """#563: a wrapped company name kept only the line beside the date
    ("Plant", "Inc.)")."""
    rows = _oh_page_rows("warn_2008_page.pdf", 2008)
    assert len(rows) == 16
    assert _place(rows["007-08-053"]) == (
        "Kautex Textron (A Division of Textron, Inc.)", "Wilmington", "Clinton"
    )
    assert _place(rows["007-08-044"]) == (
        "General Motors - Moraine Assembly Plant", "Moraine", "Montgomery"
    )
    # "Begins 12/22/08 until 12/27/08", over two lines
    assert rows["006-08-050"].effective_date == date(2008, 12, 22)


def test_oh_pdf_wrapped_layoff_date():
    """A wrapped layoff date must not merge into the count (prod saw 394 and
    June 18, 2009 -> 182009) or lose its first line."""
    rows = _oh_page_rows("warn_2009_page.pdf", 2009)
    assert len(rows) == 16
    alliance = rows["006-08-171"]
    assert _place(alliance) == ("Alliance Castings Company, LLC", "Alliance", "Stark")
    assert alliance.layoff_count == 394
    assert alliance.effective_date == date(2009, 6, 5)


def test_oh_pdf_centred_cells(monkeypatch):
    """WARN_2012 centres each cell, draws an overlong name over the next row's,
    and splits one notice over two pages."""
    rows = _oh_trimmed_rows(monkeypatch, 2012)
    assert len(rows) == 5
    assert _place(rows["006-12-035"]) == (
        "Zhongding Sealing Parts USA", "Strasburg", "Tuscarawas"
    )
    # Drawn over each other: "KencoU LSoAgistics"
    assert _place(rows["011-12-034"]) == ("Kenco Logistics", "Lockbourne", "Franklin")
    assert rows["002-11-053"].employer == (
        "Graphic Packaging Int'l. and Graphic Flexible Packaging, LLC"
    )
    assert _place(rows["007-11-052"]) == (
        "Union City Non-Ferrous, Inc.", "Union City", "Darke"
    )
    # "Marble and Granite Works,LLC" is on both pages: 35 workers, once
    assert _place(rows["003-11-051"]) == (
        "Marble and Granite Works,LLC", "Cleveland", "Cuyahoga"
    )
    assert rows["003-11-051"].layoff_count == 35


def test_oh_pdf_slash_county():
    """From 2014 a cell holds "City/County"; it was stored whole as the city."""
    rows = _oh_page_rows("warn_2014_page.pdf", 2014)
    assert len(rows) == 10
    assert _place(rows["007-14-006"]) == (
        "Video Products Distributors", "Perrysburg", "Wood"
    )
    assert _place(rows["011-14-001"]) == (
        "Walmart Distribution Center", "Grove City", "Franklin"
    )
    assert rows["001-14-005"].layoff_count == 505


def test_oh_pdf_revised_notice_is_one_row(monkeypatch):
    """A "Revised" date line inside a 2018 cell is the same notice, and its
    union's number ("1199") is not a worker count."""
    (row,) = _oh_trimmed_rows(monkeypatch, 2018).values()
    assert _place(row) == ("Northside Regional Medical Center", "Youngstown", "Mahoning")
    assert row.notice_date == date(2018, 8, 15)
    assert row.layoff_count == 468


@pytest.mark.parametrize(("cell", "count"), [
    ("1 ,200", 1200),
    ("2 1 3", 213),
    ("55 - 63", 63),
    ("242 80", 322),  # two sites
    ("55 46 46 147", 147),  # three sites and their total
    ("3/15/2009", None),
    ("Unknown", None),
])
def test_oh_pdf_count(cell, count):
    from warn_v2.scrapers.states.oh import _pdf_count

    assert _pdf_count(cell) == count


@pytest.mark.parametrize(("cell", "received"), [
    ("8/15/2018 Revised 08/17/2018", date(2018, 8, 15)),
    ("0815/18", date(2018, 8, 15)),
    ("8/15/1998", date(2018, 8, 15)),  # a typo: the file lists 2018
    ("12/20/17", date(2017, 12, 20)),
    ("Date Rec'd", None),
])
def test_oh_pdf_received_date(cell, received):
    from warn_v2.scrapers.states.oh import _pdf_received

    assert _pdf_received(cell, 2018) == received


_OH_PORTAL_HTML = (
    b'<html><div id="js-placeholder-json-data" class="hidden">'
    b'{"data":[["s","h","s","s","s","s","s","s","s"],'
    b'["Company","URL","Date Received","City/County","Potential Number Affected",'
    b'"Layoff Date(s)","Phone Number","Union","Notice ID"],'
    b'["OneTouchPoint","https://jfs.ohio.gov/static/warn/pdf/OneTouchPoint.pdf",'
    b'"12/1/21","Cincinnati/Hamilton","65","12/01/2021 to 01/31/2022",'
    b'"(414) 902-2655","None","013-21-025"]]}'
    b"</div></html>"
)


def test_parse_oh_year_portal_json():
    from warn_v2.scrapers.states.oh import parse_oh_year

    rows = parse_oh_year(_OH_PORTAL_HTML, 2021)
    assert len(rows) == 1
    row = rows[0]
    assert row.employer == "OneTouchPoint"
    assert row.notice_date == date(2021, 12, 1)
    assert row.city == "Cincinnati"
    assert row.county == "Hamilton"
    assert row.layoff_count == 65
    assert row.effective_date == date(2021, 12, 1)
    assert row.raw_notice_url.endswith("OneTouchPoint.pdf")
    assert row.extra["warn_id"] == "013-21-025"


_OH_ARCHIVE_HTML = (
    b"<html>"
    b"<table><tr><td>A-Z index of services</td></tr></table>"
    b"<table><tr><th>Date Received</th><th>Company</th><th>City/County</th>"
    b"<th>Potential Number Affected</th><th>Layoff Date(s)</th>"
    b"<th>Phone Number</th><th>Union</th><th>Notice ID</th></tr>"
    b"<tr><td>12/01/2021</td><td>OneTouchPoint</td><td>Cincinnati/Hamilton</td>"
    b"<td>65</td><td>12/01/2021 to 01/31/2022</td><td>(414) 902-2655</td>"
    b"<td>None</td><td>013-21-025</td></tr></table></html>"
)


def test_parse_oh_year_archive_html_skips_nav_table():
    from warn_v2.scrapers.states.oh import parse_oh_year

    rows = parse_oh_year(_OH_ARCHIVE_HTML, 2021)
    assert len(rows) == 1
    assert rows[0].employer == "OneTouchPoint"
    assert rows[0].city == "Cincinnati"


@pytest.fixture
def _no_wayback_delays(monkeypatch):
    """Zero the Wayback politeness delays so fetch tests don't sleep."""
    from warn_v2.scrapers.states import oh

    monkeypatch.setattr(oh, "_WAYBACK_DELAY", 0.0)
    monkeypatch.setattr(oh, "_WAYBACK_BACKOFF", 0.0)


@respx.mock
def test_oh_fetch_year_falls_through_candidates(_no_wayback_delays):
    """First candidate 404s; the Wayback fallback with valid content wins."""
    from warn_v2.scrapers.states.oh import _fetch_oh_year, _oh_year_sources

    urls = _oh_year_sources(2021)
    respx.get(urls[0]).mock(return_value=httpx.Response(404))
    respx.get(urls[1]).mock(return_value=httpx.Response(200, content=_OH_ARCHIVE_HTML))

    assert _fetch_oh_year(2021) == _OH_ARCHIVE_HTML


@respx.mock
def test_oh_fetch_year_rejects_shell_pages(_no_wayback_delays):
    """A 200 page without table/JSON markers (soft-404 shell) is not data."""
    from warn_v2.scrapers.states.oh import _fetch_oh_year, _oh_year_sources

    for u in _oh_year_sources(2020):
        respx.get(u).mock(return_value=httpx.Response(200, content=b"<html>shell</html>"))

    assert _fetch_oh_year(2020) is None


@respx.mock
def test_oh_fetch_year_retries_throttled_wayback(_no_wayback_delays, _no_stm_cdx):
    """A throttled Wayback response (429) is retried once after a backoff."""
    from warn_v2.scrapers.states.oh import _fetch_oh_year, _oh_year_sources

    url = _oh_year_sources(2010)[0]
    respx.get(url).mock(
        side_effect=[
            httpx.Response(429),
            httpx.Response(200, content=b"%PDF-1.4 era pdf"),
        ]
    )

    raw = _fetch_oh_year(2010)
    assert raw == b"%PDF-1.4 era pdf"


@pytest.fixture
def _fresh_stm_cdx_cache():
    """Clear the lru_cache around tests that exercise the real CDX discovery."""
    from warn_v2.scrapers.states.oh import _stm_replay_urls

    _stm_replay_urls.cache_clear()
    yield
    _stm_replay_urls.cache_clear()


@respx.mock
def test_oh_stm_replay_urls_pins_latest_200_capture(_no_wayback_delays, _fresh_stm_cdx_cache):
    """CDX discovery picks the latest 200 capture per year and skips junk URLs."""
    from warn_v2.scrapers.states.oh import _CDX_API, _oh_year_sources, _stm_replay_urls

    cdx = [
        ["timestamp", "original"],
        ["20150311163358", "http://jfs.ohio.gov:80/warn/WARN_2011.stm"],
        ["20221108012742", "https://jfs.ohio.gov/warn/WARN_2011.stm"],
        ["20180102022009", "http://jfs.ohio.gov:80/warn/WARN2014.stm"],
        # Junk that must not match: trailing colon, per-notice .stm under /pdf/
        ["20250825013911", "https://jfs.ohio.gov/warn/WARN2018.stm:"],
        ["20230609235443", "https://jfs.ohio.gov/warn/pdf/2023-01-13-Energy-Harbor.stm"],
    ]
    respx.get(_CDX_API).mock(return_value=httpx.Response(200, json=cdx))

    urls = _stm_replay_urls()
    assert urls[2011] == (
        "https://web.archive.org/web/20221108012742id_/"
        "https://jfs.ohio.gov/warn/WARN_2011.stm"
    )
    assert urls[2014].endswith("WARN2014.stm")
    assert 2018 not in urls
    assert 2023 not in urls
    # The pinned snapshot leads the candidate list; anchored variants follow.
    sources = _oh_year_sources(2011)
    assert sources[0] == urls[2011]
    assert len(sources) == 5


@respx.mock
def test_oh_stm_replay_urls_empty_on_cdx_error(_no_wayback_delays, _fresh_stm_cdx_cache):
    """CDX failure degrades to the anchored slug variants, not a crash."""
    from warn_v2.scrapers.states.oh import _CDX_API, _oh_year_sources, _stm_replay_urls

    respx.get(_CDX_API).mock(return_value=httpx.Response(503))

    assert _stm_replay_urls() == {}
    assert len(_oh_year_sources(2010)) == 4


_OH_YEAR_CSV = (
    b"s,h,s,h,s,s,s,s,s,s\n"
    b",,,,,,,,,\n"
    b"Company,Company,Date Received,URL,City/County,Potential Number Affected,"
    b"Layoff Date(s),Phone Number,Union,Notice ID\n"
    b"Acme Logistics,Acme Logistics,12/23/24,"
    b"https://dam.assets.ohio.gov/image/upload/x.pdf,"
    b"Delaware/Delaware,151,2/21/25,(614) 555-0101,N,000-24-094\n"
    b"Compound Dates LLC,Compound Dates LLC,12/30/2024 & 12/24/2024,"
    b"https://dam.assets.ohio.gov/image/upload/y.pdf,"
    b"Columbus/Franklin,13,2/19/25,(614) 555-0102,N,000-24-095\n"
)


@respx.mock
def test_oh_fetch_year_follows_year_page_csv_link(_no_wayback_delays):
    """June-2026 year pages link a dam.assets CSV instead of embedding data."""
    from warn_v2.scrapers.states.oh import _fetch_oh_year, _oh_year_sources

    csv_url = "https://dam.assets.ohio.gov/raw/upload/v1/jfs.ohio.gov/2026/2024_warn_notice.csv"
    page = f'<html><a href="{csv_url}">2024 WARN CSV</a></html>'.encode()
    respx.get(_oh_year_sources(2024)[0]).mock(return_value=httpx.Response(200, content=page))
    respx.get(csv_url).mock(return_value=httpx.Response(200, content=_OH_YEAR_CSV))

    assert _fetch_oh_year(2024) == _OH_YEAR_CSV


def test_parse_oh_year_csv():
    """Year CSVs reuse the live CSV parser, re-sourced to the per-year page."""
    from warn_v2.scrapers.states.oh import parse_oh_year

    rows = parse_oh_year(_OH_YEAR_CSV, 2024)
    assert len(rows) == 2
    row = rows[0]
    assert row.employer == "Acme Logistics"
    assert row.notice_date == date(2024, 12, 23)
    assert row.city == "Delaware"
    assert row.county == "Delaware"
    assert row.layoff_count == 151
    # 2-digit layoff-date years ("2/21/25") are accepted.
    assert row.effective_date == date(2025, 2, 21)
    assert row.raw_notice_url.endswith("x.pdf")
    assert row.extra["warn_id"] == "000-24-094"
    assert row.source_url.endswith("/2024-public-notices-of-layoffs-and-closures")
    # Compound "Date Received" cells fall back to the first date.
    assert rows[1].notice_date == date(2024, 12, 30)


# ---------------------------------------------------------------------------
# Wave 2B — PA (archived month pages, portal + SharePoint eras)
# ---------------------------------------------------------------------------

def _pa_month_envelope(fixture: str, month: int) -> bytes:
    from pathlib import Path

    html = (
        Path(__file__).resolve().parents[1]
        / "warn_v2" / "scrapers" / "fixtures" / "pa" / fixture
    ).read_text(encoding="utf-8", errors="replace")
    return json.dumps({"month": month, "html": html}).encode()


def test_parse_pa_month_portal_era():
    """2001-2015 portal.state.pa.us pages: bold employer, standalone closure line."""
    from warn_v2.scrapers.states.pa import parse_pa_month

    rows = parse_pa_month(_pa_month_envelope("archive_portal_2001_04.html", 4), 2001)
    assert len(rows) == 23
    first = rows[0]
    assert first.employer == "C-COR.net"
    assert first.notice_date == date(2001, 4, 1)  # month page -> first-of-month
    assert first.city == "Tipton"
    assert first.county == "Blair"
    assert first.zip == "16684"
    assert first.layoff_count == 418
    assert first.effective_date == date(2001, 5, 29)  # "05/29/01" 2-digit year
    assert first.closure_type == "PLANT CLOSING"
    # ZIP-less "Dunmore, PA" address still yields the city.
    assert rows[1].city == "Dunmore"
    assert rows[1].zip is None
    # No label/closure text ever leaks into employer names.
    assert not any(
        w in r.employer.upper()
        for r in rows
        for w in ("CLOSING", "CLOSURE", "LAYOFF", "AFFECTED", "COUNTY")
    )


def test_parse_pa_month_portal_multiword_closure_line():
    """'PLANT CLOSURE AND MASS LAYOFF' is a closure line, not a new employer."""
    from warn_v2.scrapers.states.pa import parse_pa_month

    rows = parse_pa_month(_pa_month_envelope("archive_portal_2010_12.html", 12), 2010)
    assert len(rows) == 8
    ch = next(r for r in rows if "Hochman" in r.employer)
    assert ch.closure_type == "PLANT CLOSURE AND MASS LAYOFF"
    assert ch.layoff_count == 116
    assert ch.effective_date == date(2011, 2, 2)
    # Out-of-state HQ address ("New York, NY") must not produce a PA city.
    assert ch.city is None


def test_parse_pa_month_sharepoint_late_era():
    """~2021+ SharePoint pages label the type inline: 'CLOSING OR LAYOFF: X'."""
    from warn_v2.scrapers.states.pa import parse_pa_month

    rows = parse_pa_month(_pa_month_envelope("archive_sp_2022_08.html", 8), 2022)
    assert len(rows) == 5
    first = rows[0]
    assert first.employer == "Conduit Global Inc."
    assert first.city == "Bethlehem"
    assert first.layoff_count == 175
    assert first.closure_type == "Closure"
    # Wave ranges take the first date: "1st Wave - 8/3/2022, 2nd Wave - ..."
    assert first.effective_date == date(2022, 8, 3)


def test_pa_fetch_year_hard_caps_at_live_era():
    """Post-cutover months (Oct-2024+) are the AEM live scraper's territory —
    never backfilled. 2023 - Sep-2024: see test_pa_backfill.py."""
    from warn_v2.scrapers.states.pa import _fetch_pa_year

    assert _fetch_pa_year(2025) is None


def test_oh_own_year_rows_drops_cross_year():
    """Per-year era files sometimes carry the previous year's listing appended
    (CDX-pinned WARN_2013.stm); those rows are junk or duplicates of the
    canonical year file and must be dropped."""
    from warn_v2.scrapers.states.oh import _own_year_rows

    mk = lambda y, m, d, emp: NoticeRow(  # noqa: E731
        state="OH", employer=emp, notice_date=date(y, m, d)
    )
    rows = [
        mk(2013, 8, 9, "Real Co"),
        mk(2012, 2, 28, "63"),        # wrapped-line fragment from the 2012 section
        mk(2012, 2, 21, "Kodak"),     # real notice, but 2012's file is canonical
        NoticeRow(state="OH", employer="Undated Co", notice_date=None),  # one in 1996
    ]
    kept = _own_year_rows(rows, 2013)
    assert [r.employer for r in kept] == ["Real Co", "Undated Co"]


def test_parse_pa_month_label_variants_2017_2020():
    """2017-2020 pages use 'LAYOFF EFFECTIVE DATE(S):' labels and '*UPDATE*'
    marker lines; neither may leak into employer names (they produced ~200
    bogus locationless rows in the first backfill run)."""
    from warn_v2.scrapers.states.pa import parse_pa_month

    rows = parse_pa_month(_pa_month_envelope("archive_sp_2018_08.html", 8), 2018)
    assert not any(
        w in r.employer.upper()
        for r in rows
        for w in ("EFFECTIVE", "AFFECTED", "COUNTY:", "*UPDATE", "LAYOF")
    )
    hw = next(r for r in rows if "Harbison" in r.employer)
    # The '*UPDATE to January 29, 2018 WARN*' marker precedes the name in the
    # same bold block and must be skipped, not taken as the employer.
    assert hw.employer == "Harbison Walker International"
    assert hw.layoff_count == 88
    assert hw.effective_date == date(2018, 7, 27)  # LAYOFF EFFECTIVE DATE:
    assert hw.closure_type == "Closure"
    assert hw.city == "Claysburg"


def test_parse_pa_month_unstarred_update_and_contract_cancelled():
    """Sept 2014 has annotation lines without asterisks: a bare 'UPDATE' before
    an employer name and 'CONTRACT CANCELLED' between the label lines of a
    completed block. Neither may become an employer row (prod grew 'UPDATE' /
    'CONTRACT CANCELLED' rows from this month), and the annotation must not
    split its block's remaining labels into a bogus second notice."""
    from warn_v2.scrapers.states.pa import parse_pa_month

    rows = parse_pa_month(_pa_month_envelope("archive_sp_2014_09.html", 9), 2014)
    assert len(rows) == 14
    assert not any(
        w in r.employer.upper() for r in rows for w in ("UPDATE", "CANCEL")
    )
    # The bare 'UPDATE' marker preceded Bank of America's name in its cell.
    boa = next(r for r in rows if r.employer == "Bank of America")
    assert boa.layoff_count == 2
    assert boa.effective_date == date(2014, 10, 26)
    assert boa.city == "Pittsburgh"
    # 'CONTRACT CANCELLED' sat between '# AFFECTED: 77' and 'EFFECTIVE DATE:';
    # the block must survive intact with both values.
    npb = next(r for r in rows if r.employer == "National Penn Bank")
    assert npb.layoff_count == 77
    assert npb.effective_date == date(2014, 10, 24)


def test_parse_pa_month_paren_update_markers():
    """Oct 2010 (portal era) uses parenthesized '(Updated WARN)' annotations;
    they must be skipped, not taken as employers."""
    from warn_v2.scrapers.states.pa import parse_pa_month

    rows = parse_pa_month(_pa_month_envelope("archive_portal_2010_10.html", 10), 2010)
    assert len(rows) == 10
    assert not any("UPDAT" in r.employer.upper() for r in rows)
    sm = next(r for r in rows if r.employer == "St. Michaels School")
    assert sm.layoff_count == 136
    assert sm.effective_date == date(2010, 10, 29)
    assert sm.city == "Tunkhannock"


def test_parse_pa_month_not_specified_closure_slot():
    """Sept 2001: 'NOT SPECIFIED' stands in for the closure-type line between
    labels; it must not become an employer row, and the block it interrupts
    keeps its remaining labels (prod grew 3 'NOT SPECIFIED' rows from this)."""
    from warn_v2.scrapers.states.pa import parse_pa_month

    rows = parse_pa_month(_pa_month_envelope("archive_portal_2001_09.html", 9), 2001)
    assert not any("SPECIFIED" in r.employer.upper() for r in rows)
    mw = next(r for r in rows if r.employer == "Mail-Well Envelope")
    assert mw.layoff_count == 112
    assert mw.effective_date == date(2001, 10, 29)
    assert mw.county == "Lehigh"


def test_parse_pa_month_bare_permanent_closure_line():
    """June 2013 writes just 'PERMANENT' where the closure line goes; it must
    be read as the closure type, not the next employer (prod grew 2
    'PERMANENT' rows). Full-line match only — an employer named 'X Temporary
    Services' must never be eaten as a closure line."""
    from warn_v2.scrapers.states.pa import _CLOSURE_LINE_RE, parse_pa_month

    rows = parse_pa_month(_pa_month_envelope("archive_sp_2013_06.html", 6), 2013)
    assert not any(r.employer.upper() == "PERMANENT" for r in rows)
    ab = next(r for r in rows if "Abraxas" in r.employer)
    assert ab.closure_type == "PERMANENT"
    assert ab.layoff_count == 63
    assert ab.effective_date == date(2013, 7, 19)
    assert not _CLOSURE_LINE_RE.match("Kelly Temporary Services")


def test_parse_pa_month_split_affected_label():
    """July 2004 wraps the '# AFFECTED:' label across lines ('#' then
    'AFFECTED: 101'). The lone '#' must not start a bogus employer row, and
    the count must land on the real employer (prod grew '#' rows with the
    real rows' counts lost)."""
    from warn_v2.scrapers.states.pa import parse_pa_month

    rows = parse_pa_month(_pa_month_envelope("archive_portal_2004_07.html", 7), 2004)
    assert not any(r.employer == "#" for r in rows)
    bh = next(r for r in rows if r.employer == "Breuners Home")
    assert bh.layoff_count == 101
    assert bh.effective_date == date(2004, 7, 12)
    assert bh.closure_type == "PLANT CLOSING"


def test_parse_pa_month_monthname_effective_dates():
    """'LAYOFF EFFECTIVE DATES: May 30, 2019' — month-name dates parse."""
    from warn_v2.scrapers.states.pa import parse_pa_month

    rows = parse_pa_month(_pa_month_envelope("archive_sp_2019_02.html", 2), 2019)
    cm = next(r for r in rows if "Conemaugh" in r.employer)
    assert cm.effective_date == date(2019, 5, 30)
    assert cm.layoff_count == 100
    # Every row in this month resolves an effective date (source has none TBD).
    assert all(r.effective_date is not None for r in rows)


# ---------------------------------------------------------------------------
# NC — archive-hub discovery + three-era parse_nc_pdf
# ---------------------------------------------------------------------------

def _nc_fixture(name: str) -> bytes:
    return (
        Path(__file__).resolve().parents[1]
        / "warn_v2" / "scrapers" / "fixtures" / "nc" / name
    ).read_bytes()


@respx.mock
def test_nc_discover_pdf_urls_dedupes_years_and_absolutizes():
    """Hub lists three slug families back to 2014, newest first; one URL/year."""
    from warn_v2.scrapers.states.nc import _ARCHIVE_HUB, _discover_nc_pdf_urls

    html = (
        b"<html><body>"
        b"<a href='/.../report-workforce-warn-listings-2025/open'>2025</a>"
        b"<a href='/worker-adjustment-and-retraining-notification-warn-report-2021/open'>2021</a>"
        b"<a href='/warn-report-2019/open'>2019</a>"
        b"<a href='/warn-report-2014-0/open'>2014</a>"
        b"<a href='/warn-report-2014-0/open'>2014 dup</a>"
        b"<a href='/data-tools-reports/some-other-report-2023/open'>not warn</a>"
        b"<a href='/warn-summary-report-archives'>hub self-link</a>"
        b"</body></html>"
    )
    respx.get(_ARCHIVE_HUB).mock(return_value=httpx.Response(200, content=html))


    urls = _discover_nc_pdf_urls()
    assert urls == [
        "https://www.commerce.nc.gov/.../report-workforce-warn-listings-2025/open",
        "https://www.commerce.nc.gov/worker-adjustment-and-retraining-notification-warn-report-2021/open",
        "https://www.commerce.nc.gov/warn-report-2019/open",
        "https://www.commerce.nc.gov/warn-report-2014-0/open",
    ]  # the pinned 2013 / pre-2013 captures come from nc_pinned_files


@respx.mock
def test_nc_discover_pdf_urls_empty_on_http_error():
    from warn_v2.scrapers.states.nc import _ARCHIVE_HUB, _discover_nc_pdf_urls

    respx.get(_ARCHIVE_HUB).mock(return_value=httpx.Response(500))
    assert _discover_nc_pdf_urls() == []


def test_nc_pinned_files_are_bundled():
    from warn_v2.scrapers.states.nc import (
        _INTRANET_WINDOWS,
        _WARN_2013_PDF_URL,
        nc_pinned_files,
    )

    # Served from nc_wayback.tar.gz, so a hub outage or Wayback 429 can't drop them.
    assert [u for u, _raw in nc_pinned_files()] == [_WARN_2013_PDF_URL, *_INTRANET_WINDOWS]


def test_nc_parse_pdf_summary_count_era():
    """2014-~2017 'WARN Notice - Summary Count' flowing text: word-position
    columns, monthly subtotal lines skipped, wrapped company names rejoined."""
    from warn_v2.scrapers.states.nc import parse_nc_pdf

    rows = parse_nc_pdf(_nc_fixture("archive_summary_2016.pdf"), "http://x/2016")
    assert len(rows) >= 15
    assert all(r.state == "NC" and r.source_url == "http://x/2016" for r in rows)

    first = rows[0]
    assert first.employer == "Daimler Trucks North America LLC"
    assert first.notice_date == date(2016, 1, 4)
    assert first.effective_date == date(2016, 3, 5)
    assert first.layoff_count == 936
    assert first.city == "Cleveland"
    assert first.closure_type == "Layoff/Temporary"

    # Company name wrapped across two lines is reassembled.
    morrison = next(r for r in rows if "Morrison" in r.employer)
    assert morrison.employer == "(Morrison Healthcare) Carolina Medical Center"
    assert (morrison.city, morrison.layoff_count) == ("Charlotte", 47)

    # Monthly subtotal / header lines never become notices.
    assert not any("Sum of" in r.employer or "Total" in r.employer for r in rows)


def test_nc_parse_pdf_ssrs_era():
    """~2018-2021 SSRS grid: city+zip pulled from the glued Address cell; a WARN
    number spanning multiple address lines collapses to one row (no double count)."""
    from warn_v2.scrapers.states.nc import parse_nc_pdf

    rows = parse_nc_pdf(_nc_fixture("archive_ssrs_2018.pdf"), "http://x/2018")
    assert all(r.state == "NC" for r in rows)

    aon = next(r for r in rows if r.employer == "Aon Hewitt (Aon)")
    assert aon.notice_date == date(2018, 1, 4)
    assert aon.effective_date == date(2018, 3, 9)
    assert aon.layoff_count == 76
    assert aon.city == "Charlotte"
    assert aon.zip == "28262"
    assert aon.county == "Mecklenburg County"
    assert aon.extra["warn_number"] == "20180001"

    # WARN 20180002 (Flextronics) appears on two address lines, same total (69);
    # it must collapse to a single row rather than sum to 138.
    flex = [r for r in rows if r.extra.get("warn_number") == "20180002"]
    assert len(flex) == 1
    assert flex[0].layoff_count == 69


def test_nc_ssrs_city_zip_anchors_on_state_not_first_digits():
    """ZIP + city come from the trailing 'NC <zip>', never the first 5-digit run
    (a 5-digit street number) or an out-of-state HQ ZIP glued into the cell."""
    from warn_v2.scrapers.states.nc import _ssrs_city_zip

    # 5-digit street number must NOT be taken as the ZIP.
    assert _ssrs_city_zip("10815 Quality Dr Charlotte NC 28278") == ("Charlotte", "28278")
    assert _ssrs_city_zip(
        "10101 David Taylor Drive Suite 200 Charlotte NC 28262"
    ) == ("Charlotte", "28262")
    # Out-of-state HQ ZIP glued in front of the real NC worksite ZIP.
    assert _ssrs_city_zip(
        "2701 N. Rocky Point Drive Tampa Fl 33607 Fayetteville NC 28314"
    ) == ("Fayetteville", "28314")
    # Normal 4-digit street number and a two-word city.
    assert _ssrs_city_zip("7201 Hewitt Associates Drive Charlotte NC 28262") == (
        "Charlotte",
        "28262",
    )
    assert _ssrs_city_zip("123 Main St Rocky Mount NC 27801") == ("Rocky Mount", "27801")
    # No NC anchor -> nothing.
    assert _ssrs_city_zip("somewhere with no state") == (None, None)


def test_nc_ssrs_city_strips_unit_letters_and_directions():
    """A street's trailing unit letter ('Ste A') or compass direction ('Hwy 87 W')
    must not be read as the first city word; a city ending in a suffix-like word
    ('Indian Trail') must not be truncated."""
    from warn_v2.scrapers.states.nc import _ssrs_city_zip

    cases = {
        "1150 Pleasant Ridge Rd Ste A Greensboro NC 27409": "Greensboro",
        "2800 Perimeter Park Drive Suite C Morrisville NC 27560": "Morrisville",
        "220 Dominion Dr # A Morrisville NC 27560": "Morrisville",
        "22824 NC Hwy 87 W Fayetteville NC 28306": "Fayetteville",
        "2004 US Highway 74 W Wadesboro NC 28170": "Wadesboro",
        "2301 Wilco Blvd S Wilson NC 27893": "Wilson",
        "2116 New Bern Ave # D Raleigh NC 27610": "Raleigh",
        "600 Radiator Rd. Indian Trail NC 28079": "Indian Trail",
        "15159 Andrew Jackson Hwy 76 W Fair Bluff NC 28439": "Fair Bluff",
        "3990 US 311 Hwy N Pine Hall NC 27042": "Pine Hall",
        # Spelled-out direction words in a real city name stay intact.
        "1 Main St West Jefferson NC 28694": "West Jefferson",
    }
    for addr, want in cases.items():
        assert _ssrs_city_zip(addr)[0] == want, addr


def test_nc_summary_join_city_collapses_letter_spacing():
    """Some 2013/2014 summary cells render the city letter-spaced (pdfplumber
    returns one word per glyph run, fragments touching); those collapse, real
    multi-word cities (gap >=2.4pt) keep their space. Gap-based joining lives
    in _join_city; the 2013-specific cases are in test_nc_backfill.py."""
    from warn_v2.scrapers.states.nc import _join_city

    def spaced(*texts: str, x: float = 335.0, gap: float = 0.0) -> list:
        parts = []
        for t in texts:
            parts.append((x, x + 5.0 * len(t), t))
            x = parts[-1][1] + gap
        return parts

    assert _join_city(spaced("S", "a", "l", "i", "s", "b", "u", "r", "y")) == "Salisbury"
    assert _join_city(spaced("G", "o", "l", "d", "sboro")) == "Goldsboro"
    assert _join_city(spaced("Rocky", "Mount", gap=2.5)) == "Rocky Mount"
    assert _join_city(spaced("Charlotte")) == "Charlotte"


def test_nc_parse_pdf_current_grid_era():
    """2022+ grid shares the live HTML schema and _row_from_nc_grid."""
    from warn_v2.scrapers.states.nc import parse_nc_pdf

    rows = parse_nc_pdf(_nc_fixture("archive_grid_2025.pdf"), "http://x/2025")
    assert len(rows) >= 15

    first = rows[0]
    assert first.employer == "Resilience US, Inc."
    assert first.notice_date == date(2025, 1, 6)
    assert first.effective_date == date(2025, 12, 15)
    assert first.layoff_count == 120
    assert first.city == "Durham"
    assert first.county == "Durham County"
    assert first.closure_type == "Layoff Permanent"
    assert first.extra["warn_number"] == "202500001"


def test_nc_parse_pdf_raises_on_bad_bytes():
    from warn_v2.scrapers.base import ParseFailed
    from warn_v2.scrapers.states.nc import parse_nc_pdf

    with pytest.raises(ParseFailed):
        parse_nc_pdf(b"not a pdf", "http://x/bad")


@respx.mock
def test_backfill_historical_nc_dispatches_per_url(db) -> None:
    """NC runs in url-list mode; each discovered PDF is parsed by parse_nc_pdf."""
    summary_url = "https://www.commerce.nc.gov/warn-report-2016-0/open"
    grid_url = "https://www.commerce.nc.gov/.../report-workforce-warn-listings-2025/open"
    respx.get(summary_url).mock(
        return_value=httpx.Response(200, content=_nc_fixture("archive_summary_2016.pdf"))
    )
    respx.get(grid_url).mock(
        return_value=httpx.Response(200, content=_nc_fixture("archive_grid_2025.pdf"))
    )

    with (
        patch(
            "warn_v2.scripts.backfill_historical._discover_nc_pdf_urls",
            return_value=[grid_url, summary_url],
        ),
        patch("warn_v2.scripts.backfill_historical.nc_pinned_files", return_value=[]),
    ):
        stats = backfill_historical("NC", dry_run=True)

    assert stats["years_attempted"] == 2
    assert stats["years_ok"] == 2
    assert stats["rows_seen"] > 0
    assert db.query(Notice).count() == 0  # dry run writes nothing


# ---------------------------------------------------------------------------
# NY — bundled Tableau crosstab snapshot (2006-2026 full history)
# ---------------------------------------------------------------------------

def test_ny_history_snapshot_valid():
    """Fast integrity check on the committed gzip snapshot: it decompresses to
    a well-formed CSV covering the full year span. (Row-level parse behaviour
    is covered by test_ny.py — no need to re-parse ~9k rows every pipeline.)"""
    import csv as _csv
    import io as _io

    from warn_v2.scrapers.states.ny import ny_history_csv

    rows = list(_csv.reader(_io.StringIO(ny_history_csv().decode("utf-8"))))
    hdr = rows[0]
    assert {"Business Legal Name", "Date of WARN Notice"} <= set(hdr)
    assert len(rows) - 1 > 8000
    di = hdr.index("Date of WARN Notice")
    years = {r[di][:4] for r in rows[1:] if len(r) > di and r[di][:4].isdigit()}
    assert min(years) <= "2006" and max(years) >= "2026"


# A tiny synthetic snapshot exercises the bundled-mode dispatch without paying
# to parse+upsert the real ~9k-row artifact on every run.
_MINI_NY_CSV = (
    b"Business Legal Name,Date of WARN Notice,Number of Affected Workers,"
    b"Impacted Site Address,Impacted Site County,Layoff or Closure?\n"
    b'Acme Corp,3/1/2015,50,"1 Main St  Albany, NY, 12207",Albany,Closure\n'
)


def test_backfill_historical_bundled_mode(db, monkeypatch) -> None:
    """Bundled-snapshot mode: one 'attempt', rows ingested via the state's
    own parser; dry-run writes nothing."""
    from warn_v2.scripts import backfill_historical as bh

    monkeypatch.setitem(
        bh._BACKFILL, "NY", bh.BackfillSpec(bundled_bytes=lambda: _MINI_NY_CSV)
    )

    with patch.object(bh, "session_scope") as mock_scope:
        mock_scope.return_value.__enter__ = lambda _: db
        mock_scope.return_value.__exit__ = MagicMock(return_value=False)
        stats = bh.backfill_historical("NY")
    assert stats["years_attempted"] == 1
    assert stats["rows_seen"] == 1
    row = db.query(Notice).filter(Notice.state == "NY").one()
    assert row.layoff_count == 50 and row.notice_date == date(2015, 3, 1)

    # dry-run short-circuits before any write.
    stats = bh.backfill_historical("NY", dry_run=True)
    assert stats["rows_seen"] == 1
    assert db.query(Notice).filter(Notice.state == "NY").count() == 1


def test_backfill_historical_bundled_files_mode(db, monkeypatch) -> None:
    """Mode 3b: every member counts as an attempt and dispatches through
    parse_for_url(member_name), falling back to scraper.parse."""
    from warn_v2.scripts import backfill_historical as bh

    csv_b = _MINI_NY_CSV
    csv_a = csv_b.replace(b"Acme Corp", b"Beta Corp").replace(b"3/1/2015", b"4/1/2016")
    custom_calls: list[str] = []

    def _custom_parser(raw: bytes):
        custom_calls.append("hit")
        from warn_v2.scrapers.states.ny import NYScraper

        return NYScraper().parse(raw)

    monkeypatch.setitem(
        bh._BACKFILL,
        "NY",
        bh.BackfillSpec(
            bundled_files=lambda: [("a.csv", csv_a), ("custom/b.csv", csv_b)],
            parse_for_url=lambda name: _custom_parser if name.startswith("custom/") else None,
        ),
    )

    with patch.object(bh, "session_scope") as mock_scope:
        mock_scope.return_value.__enter__ = lambda _: db
        mock_scope.return_value.__exit__ = MagicMock(return_value=False)
        stats = bh.backfill_historical("NY")
    assert stats["years_attempted"] == 2
    assert stats["rows_seen"] == 2
    assert custom_calls == ["hit"]
    assert db.query(Notice).filter(Notice.state == "NY").count() == 2

    # --limit applies to bundled members too.
    stats = bh.backfill_historical("NY", dry_run=True, limit=1)
    assert stats["years_attempted"] == 1


def test_load_archive_roundtrip(tmp_path) -> None:
    import io
    import tarfile

    from warn_v2.scrapers.bundled import load_archive

    path = tmp_path / "xx_archive.tar.gz"
    with tarfile.open(path, "w:gz") as tar:
        for name, payload in (("z_last.pdf", b"pdf-bytes"), ("a_first.html", b"<html>")):
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            tar.addfile(info, io.BytesIO(payload))

    members = load_archive(path)
    # sorted by name, full bytes round-tripped
    assert members == [("a_first.html", b"<html>"), ("z_last.pdf", b"pdf-bytes")]


def test_wayback_helpers(monkeypatch) -> None:
    from warn_v2.scrapers import wayback

    monkeypatch.setattr(wayback, "_DELAY", 0)
    monkeypatch.setattr(wayback, "_BACKOFFS", ())

    assert wayback.replay_url("20160825213318", "http://x.test/a.pdf") == (
        "https://web.archive.org/web/20160825213318id_/http://x.test/a.pdf"
    )

    with respx.mock:
        respx.get("https://web.archive.org/web/20200101000000id_/http://x.test/gone").mock(
            return_value=httpx.Response(404)
        )
        assert wayback.fetch(wayback.replay_url("20200101000000", "http://x.test/gone")) is None

        respx.get(wayback.CDX_API).mock(
            return_value=httpx.Response(
                200,
                json=[
                    ["timestamp", "original"],
                    ["20100101000000", "http://x.test/1.pdf"],
                ],
            )
        )
        rows = wayback.cdx_query({"url": "x.test/", "matchType": "prefix"})
    assert rows == [["20100101000000", "http://x.test/1.pdf"]]


# --- file downloads: Wayback refuses bursts (#194), live hosts refuse bots (#122)


def _url_list_run(monkeypatch, url: str, statuses: list[int]):
    """Run _backfill_url_list on one URL; returns (requests, sleeps, ingested)."""
    from warn_v2.scripts import backfill_historical as bh

    requests: list[dict] = []
    sleeps: list[float] = []
    ingested: list[bytes] = []

    def get(u, headers=None, **_):
        requests.append(headers or {})
        return httpx.Response(
            statuses[len(requests) - 1], content=b"file", request=httpx.Request("GET", u)
        )

    monkeypatch.setattr(bh.httpx, "get", get)
    monkeypatch.setattr(bh.time, "sleep", sleeps.append)
    monkeypatch.setattr(bh, "_record_run", lambda *a, **k: None)
    monkeypatch.setattr(bh, "_ingest_raw", lambda _s, raw, **_: ingested.append(raw))
    spec = bh.BackfillSpec(discover_urls=lambda: [url])
    bh._backfill_url_list(get_scraper("NM"), spec, {"years_attempted": 0}, dry_run=True)
    return requests, sleeps, ingested


def test_url_list_backfill_outlasts_two_wayback_refusals(monkeypatch):
    url = "https://web.archive.org/web/2020id_/https://x.test/a.pdf"
    requests, sleeps, ingested = _url_list_run(monkeypatch, url, [503, 429, 200])
    assert ingested == [b"file"]
    assert len(requests) == 3
    backoffs = [s for s in sleeps if s >= 30]
    assert len(backoffs) == 2 and backoffs[0] < backoffs[1]


def test_url_list_backfill_sends_a_browser_user_agent(monkeypatch):
    requests, _, ingested = _url_list_run(monkeypatch, "https://x.test/a.pdf", [200])
    assert ingested == [b"file"]
    assert "Chrome/" in requests[0].get("User-Agent", "")
