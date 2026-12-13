"""Illinois WARN scraper tests."""
from __future__ import annotations

import io
from datetime import date
from pathlib import Path

import httpx
import openpyxl
import pytest
import respx

from warn_v2.db.models import Company
from warn_v2.pipeline.dedup import notice_id
from warn_v2.pipeline.storage import upsert_notices
from warn_v2.scrapers.base import NoticeRow, ParseFailed, ScrapeFailed
from warn_v2.scrapers.registry import get_scraper
from warn_v2.scrapers.states.il import (
    _ARCHIVE_URL,
    _discover_archive_xlsx_urls,
    _discover_latest_url,
    _file_month,
    _supp_header,
    parse_il_pdf,
)

_FIXTURES = Path(__file__).resolve().parents[1] / "warn_v2" / "scrapers" / "fixtures" / "il"


def _pdf(name: str) -> bytes:
    return (_FIXTURES / name).read_bytes()

# ---------------------------------------------------------------------------
# Fixture builder
# ---------------------------------------------------------------------------

_COLS = [
    "COMPANY NAME", "DBA", "COMPANY ADDRESS", "CITY, STATE, ZIP",
    "UNION", "BUMPING RIGHTS", "LOCAL WORKFORCE AREA", "REGION NUMBER",
    "TYPE OF COMPANY", "TYPE OF EVENT", "WARN RECEIVED DATE", "FIRST LAYOFF DATE",
    "ENDING LAYOFF DATE", "LAYOFF SCHEDULE", "WORKERS AFFECTED", "TYPE OF LAYOFF",
    "EVENT CAUSES", "CEJA RELATED", "COUNTY", "COMPANY NAICS",
]

# Columns:  NAME, DBA, ADDRESS, CITY_ST_ZIP, UNION, BUMPING, WFA, REGION,
#           TYPE_CO, TYPE_EVENT, WARN_DATE, FIRST_LAYOFF, END_LAYOFF, SCHEDULE,
#           WORKERS, TYPE_LAYOFF, CAUSES, CEJA, COUNTY, NAICS
_ROWS = [
    # 0: full row — closure, NAICS as integer
    ("Acme Steel Works", None, "1 Industrial Blvd", "Chicago, IL 60601",
     "Yes", "No", "Cook County", "1", "Manufacturing", "Plant Closing",
     date(2026, 1, 10), date(2026, 3, 11), date(2026, 4, 30), None,
     280, "Permanent", "Lack of orders", "No", "Cook", 331110),
    # 1: layoff, NAICS as text string
    ("Prairie Logistics LLC", None, "200 Corn Rd", "Peoria, IL 61602",
     "No", "No", "North Central", "2", "Transportation", "Layoff",
     date(2026, 2, 5), date(2026, 4, 6), None, None,
     65, "Permanent", "Restructuring", "No", "Peoria", "484110"),
    # 2: no NAICS
    ("Midway Retail Inc", "MRI", "500 State St", "Springfield, IL 62701",
     "No", "No", "Central", "3", "Retail", "Plant Closing",
     date(2026, 3, 1), date(2026, 4, 30), None, None,
     42, "Permanent", None, "No", "Sangamon", None),
    # 3: amendment (same employer/date/city as row 0, updated worker count)
    ("Acme Steel Works", None, "1 Industrial Blvd", "Chicago, IL 60601",
     "Yes", "No", "Cook County", "1", "Manufacturing", "Plant Closing",
     date(2026, 1, 10), date(2026, 3, 11), date(2026, 4, 30), None,
     310, "Permanent", "Lack of orders", "No", "Cook", 331110),
]


def _build_xlsx(rows: list[tuple] = _ROWS) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(_COLS)
    for r in rows:
        ws.append(list(r))
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


@pytest.fixture
def il_sample_xlsx() -> bytes:
    return _build_xlsx()


# ---------------------------------------------------------------------------
# Core parsing
# ---------------------------------------------------------------------------


def test_il_parses_all_rows(il_sample_xlsx: bytes) -> None:
    scraper = get_scraper("IL")
    rows = scraper.parse(il_sample_xlsx)
    assert len(rows) == 4


def test_il_first_row_fields(il_sample_xlsx: bytes) -> None:
    scraper = get_scraper("IL")
    rows = scraper.parse(il_sample_xlsx)
    r = rows[0]

    assert r.state == "IL"
    assert r.employer == "Acme Steel Works"
    assert r.notice_date == date(2026, 1, 10)
    assert r.effective_date == date(2026, 3, 11)
    assert r.layoff_count == 280
    assert r.city == "Chicago"
    assert r.zip == "60601"
    assert r.address == "1 Industrial Blvd, Chicago, IL 60601"
    assert r.closure_type == "Plant Closing"
    assert r.county == "Cook"
    assert r.naics_code == "331110"


def test_il_naics_integer_converted_to_string(il_sample_xlsx: bytes) -> None:
    """NAICS stored as an integer in Excel is returned as a string."""
    scraper = get_scraper("IL")
    rows = scraper.parse(il_sample_xlsx)
    assert rows[0].naics_code == "331110"


def test_il_naics_text_passthrough(il_sample_xlsx: bytes) -> None:
    scraper = get_scraper("IL")
    rows = scraper.parse(il_sample_xlsx)
    assert rows[1].naics_code == "484110"


def test_il_null_naics_is_none(il_sample_xlsx: bytes) -> None:
    scraper = get_scraper("IL")
    rows = scraper.parse(il_sample_xlsx)
    assert rows[2].naics_code is None


def test_il_naics_not_in_extra(il_sample_xlsx: bytes) -> None:
    """NAICS must live on naics_code, not duplicated in extra."""
    scraper = get_scraper("IL")
    rows = scraper.parse(il_sample_xlsx)
    for r in rows:
        assert "naics" not in r.extra


def test_il_extra_fields_present(il_sample_xlsx: bytes) -> None:
    scraper = get_scraper("IL")
    rows = scraper.parse(il_sample_xlsx)
    r = rows[0]
    assert r.extra.get("layoff_type") == "Permanent"
    assert r.extra.get("event_causes") == "Lack of orders"
    assert r.extra.get("workforce_area") == "Cook County"


def test_il_raises_on_empty() -> None:
    scraper = get_scraper("IL")
    with pytest.raises(ParseFailed, match="no data rows"):
        scraper.parse(_build_xlsx([]))


# ---------------------------------------------------------------------------
# Archive-format files (2020 through mid-2025)
# ---------------------------------------------------------------------------

# Real archive header layout (e.g. "September 2024 Monthly WARN Report.xlsx"):
# colon-suffixed, extra COMPANY CONTACT / PHONE columns, and the workers
# column titled "# WORKERS AFFECTED:".
_ARCHIVE_COLS = [
    "COMPANY NAME:", "DBA:", "COMPANY ADDRESS:", "CITY, STATE, ZIP:",
    "COMPANY CONTACT:", "PHONE:", "UNION:", "BUMPING RIGHTS:",
    "LOCAL WORKFORCE AREA:", "REGION NUMBER:", "TYPE OF COMPANY:",
    "TYPE OF EVENT:", "WARN RECEIVED DATE:", "FIRST LAYOFF DATE:",
    "ENDING LAYOFF DATE:", "LAYOFF SCHEDULE:", "# WORKERS AFFECTED:",
    "TYPE OF LAYOFF:", "EVENT CAUSES:       ", "COUNTY:", "COMPANY NAICS:",
]

_ARCHIVE_ROWS = [
    ("Amazon", None, "1111 N Cherry Ave.", "Chicago, IL 60642",
     "Jane Doe", "202-555-0100", "No", "No", 7, "Northeast 4",
     "Warehousing and Storage", "Closing",
     date(2024, 9, 16), date(2024, 11, 13), None, None,
     211, "Permanent", "Relocation", "Cook", "493110"),
    # Multi-worksite filing: one whitespace-padded number per site in the
    # workers cell (mirrors the address cell), as in "Sep 2025" for
    # Carolina Therapeutic Services.
    ("Carolina Therapeutic Services", "CTS Health, Inc.",
     "2715 N. Central Ave.                   56 E. 47th",
     "Chicago, IL 60639", "T. McKeiver", "704-555-0147", "No", "No",
     7, "Northeast 4", "Health Care and Social Assistance", "Temp. layoff",
     date(2025, 9, 26), date(2025, 9, 26), None, None,
     "27                                      4                                        2",
     "Temporary", "Financial", "Cook", 621330),
    # Blank workers cell stays None.
    ("No Count Co", None, "1 Main St", "Springfield, IL 62701",
     None, None, "No", "No", 3, "Central", "Retail", "Layoff",
     date(2024, 9, 3), date(2024, 10, 31), None, None,
     None, "Permanent", None, "Sangamon", None),
    # Shifted row (as in "February 2021"): an extra layoff date sits in the
    # workers cell and the true count in TYPE OF LAYOFF. Digit-summing the
    # date fabricated counts (4/14/2021 -> 2039, prod's "Gallatin IL 379%").
    ("Flying Food Group, LLC", None, "4330 N. Transworld Road",
     "Schiller Park, IL 60176", "Roger Keirn", "847-555-0726", "Yes", "Yes",
     7, 4, "Caterers", "Mass Layoff",
     date(2020, 8, 3), date(2021, 2, 16), date(2021, 4, 1), None,
     "4/14/2021", 80, "COVID-19", "Cook", "722320"),
    # Shifted row where the next column holds no numeric count either.
    ("Peabody Midwest Management Services, LLC", None, "420 Long Lane Road",
     "Equality, Illinois 62934", None, None, "Yes", "No", 25, 5,
     "Mining", "Layoff",
     date(2019, 10, 14), date(2020, 5, 1), None, None,
     date(2020, 5, 14), "Permanent", None, "Gallatin", None),
    # Month-name date in the workers cell.
    ("Month Name Co", None, "2 Main St", "Springfield, IL 62701",
     None, None, "No", "No", 3, "Central", "Retail", "Layoff",
     date(2021, 1, 5), date(2021, 3, 1), None, None,
     "Feb 16, 2021", "Permanent", None, "Sangamon", None),
]


def _build_archive_xlsx(rows: list[tuple] = _ARCHIVE_ROWS) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(_ARCHIVE_COLS)
    for r in rows:
        ws.append(list(r))
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_il_archive_hash_workers_header_parsed() -> None:
    """'# WORKERS AFFECTED:' header variant must yield counts (was dropped)."""
    scraper = get_scraper("IL")
    rows = scraper.parse(_build_archive_xlsx())
    assert rows[0].layoff_count == 211
    assert rows[0].employer == "Amazon"
    assert rows[0].notice_date == date(2024, 9, 16)


def test_il_multi_worksite_workers_cell_summed() -> None:
    """Whitespace-packed per-site numbers ('27   4   2') sum to one count."""
    scraper = get_scraper("IL")
    rows = scraper.parse(_build_archive_xlsx())
    assert rows[1].layoff_count == 27 + 4 + 2


def test_il_archive_blank_workers_cell_is_none() -> None:
    scraper = get_scraper("IL")
    rows = scraper.parse(_build_archive_xlsx())
    assert rows[2].layoff_count is None


def test_il_shifted_row_recovers_count_from_type_of_layoff() -> None:
    """Date in the workers cell + count in TYPE OF LAYOFF -> count recovered."""
    scraper = get_scraper("IL")
    rows = scraper.parse(_build_archive_xlsx())
    assert rows[3].layoff_count == 80
    # TYPE OF LAYOFF held the count, not a real layoff type.
    assert rows[3].extra.get("layoff_type") is None


def test_il_date_workers_cell_without_shifted_count_is_none() -> None:
    """A datetime workers cell must never be digit-summed into a count."""
    scraper = get_scraper("IL")
    rows = scraper.parse(_build_archive_xlsx())
    assert rows[4].layoff_count is None  # was 2+16+2021-style garbage before
    assert rows[4].extra.get("layoff_type") == "Permanent"


def test_il_month_name_workers_cell_is_none() -> None:
    scraper = get_scraper("IL")
    rows = scraper.parse(_build_archive_xlsx())
    assert rows[5].layoff_count is None


# ---------------------------------------------------------------------------
# NAICS storage — Company.naics_code
# ---------------------------------------------------------------------------


def _il_row(**kw) -> NoticeRow:
    base = dict(
        state="IL",
        employer="Acme Steel Works",
        notice_date=date(2026, 1, 10),
        city="Chicago",
        zip="60601",
        naics_code="331110",
    )
    base.update(kw)
    return NoticeRow(**base)


def test_naics_written_to_company_on_insert(db) -> None:
    """NAICS from the WARN row is stored on Company when it is first created."""
    upsert_notices(db, [_il_row()])
    db.commit()
    assert db.query(Company).one().naics_code == "331110"


def test_naics_fills_in_null_on_existing_company(db) -> None:
    """A company created without NAICS gets it filled on the next upsert."""
    upsert_notices(db, [_il_row(naics_code=None)])
    db.commit()
    assert db.query(Company).one().naics_code is None

    upsert_notices(db, [_il_row(naics_code="331110")])
    db.commit()
    assert db.query(Company).one().naics_code == "331110"


def test_naics_does_not_overwrite_existing_code(db) -> None:
    """Existing naics_code on Company is preserved (first-non-null wins)."""
    upsert_notices(db, [_il_row(naics_code="331110")])
    db.commit()

    upsert_notices(db, [_il_row(naics_code="999999")])
    db.commit()
    assert db.query(Company).one().naics_code == "331110"


def test_naics_none_does_not_clear_existing(db) -> None:
    """naics_code=None on re-upsert must not clear an existing value."""
    upsert_notices(db, [_il_row(naics_code="331110")])
    db.commit()

    upsert_notices(db, [_il_row(naics_code=None)])
    db.commit()
    assert db.query(Company).one().naics_code == "331110"


# ---------------------------------------------------------------------------
# Historical PDF era (1999-2019) — parse_il_pdf
# ---------------------------------------------------------------------------
#
# Fixtures are real monthly archive PDFs, one per format era:
#   1999 — COMPANY SIC, PRIMARY EVENT COUNTY section headers, no ENDING date
#   2005 — CITY, STATE (no ZIP), SIC, per-notice COUNTY
#   2010 — COMPANY NAICS, UNION/BUMPING/Permanent-or-Temporary
#   2019 — NAICS, "Monthly WARN Report" naming, wrapped company name


def _first(rows: list[NoticeRow], employer: str) -> NoticeRow:
    return next(r for r in rows if r.employer == employer)


def test_il_pdf_2019_first_row_fields() -> None:
    rows = parse_il_pdf(_pdf("sample_pdf_2019.pdf"), "http://x/dec2019.pdf")
    r = rows[0]
    assert r.state == "IL"
    # wrapped company name is joined across the two form lines
    assert r.employer == "The GSI Group (Grain Systems, Inc.)"
    assert r.notice_date == date(2019, 12, 2)
    assert r.effective_date == date(2020, 1, 31)
    assert r.layoff_count == 89
    assert r.city == "Flora"
    assert r.zip == "62839"
    assert r.county == "Clay"
    assert r.closure_type == "Closing"
    assert r.naics_code == "332311"
    assert r.address == "1051 W. North Ave., Flora, IL 62839"
    assert r.source_url == "http://x/dec2019.pdf"
    assert r.extra["layoff_type"] == "Permanent"
    assert r.extra["event_causes"] == "Consolidation"
    assert "sic_code" not in r.extra


def test_il_pdf_1999_sic_kept_out_of_naics() -> None:
    """1999 reports carry SIC (not NAICS): naics_code stays None, SIC → extra."""
    rows = parse_il_pdf(_pdf("sample_pdf_1999.pdf"))
    r = _first(rows, "Newark Electronics Distribution Cntr")
    assert r.notice_date == date(1999, 12, 3)
    assert r.effective_date == date(2000, 1, 31)
    assert r.layoff_count == 60
    assert r.city == "Chicago"
    assert r.zip == "60624"
    assert r.naics_code is None
    assert r.extra["sic_code"] == "5065"
    # 1999 has no per-notice county — it comes from the PRIMARY EVENT COUNTY header
    assert r.county == "Cook"


def test_il_pdf_1999_legend_block_dropped() -> None:
    """The 1999 field-legend block parses as a dateless pseudo-notice → dropped."""
    rows = parse_il_pdf(_pdf("sample_pdf_1999.pdf"))
    assert all(r.notice_date is not None for r in rows)
    assert not any("event company" in r.employer.lower() for r in rows)


def test_il_pdf_2005_city_state_without_zip() -> None:
    """2005 uses 'CITY, STATE' (no ZIP): city parses, zip is None."""
    rows = parse_il_pdf(_pdf("sample_pdf_2005.pdf"))
    r = _first(rows, "Delta Air Lines")
    assert r.notice_date == date(2005, 12, 12)
    assert r.city == "Chicago"
    assert r.zip is None
    assert r.county == "Cook"
    assert r.extra["sic_code"] == "4512"


def test_il_pdf_2010_naics_and_layoff_type() -> None:
    rows = parse_il_pdf(_pdf("sample_pdf_2010.pdf"))
    r = _first(rows, "Kaplan University")
    assert r.notice_date == date(2010, 12, 10)
    assert r.effective_date == date(2011, 2, 6)
    assert r.layoff_count == 192
    assert r.naics_code == "611699"
    assert "sic_code" not in r.extra
    assert r.extra["layoff_type"] == "Permanent"


def test_il_pdf_shifted_columns_still_parse() -> None:
    """Some files (e.g. July 2003) compress the layout so the right-label column
    starts ~8px further left. A fixed x-split bisected those labels and dropped
    every row; the label-text split handles it."""
    rows = parse_il_pdf(_pdf("sample_pdf_2003_shifted.pdf"))
    assert len(rows) >= 10
    r = rows[0]
    assert r.employer == "Dura Automotive Systems"
    assert r.notice_date == date(2003, 7, 29)
    assert r.city == "Mt. Carroll"
    assert r.county == "Carroll"
    assert r.extra["sic_code"] == "7538"
    # every row keeps its filing date (the bug dropped all of them)
    assert all(x.notice_date is not None for x in rows)


def test_il_pdf_not_provided_count_is_none() -> None:
    """'# WORKERS AFFECTED: Not Provided' yields no count, not a fabricated one."""
    rows = parse_il_pdf(_pdf("sample_pdf_2005.pdf"))
    r = _first(rows, "Doumak, Inc.")
    assert r.layoff_count is None


def test_il_pdf_all_rows_have_employer_and_date() -> None:
    for name in (
        "sample_pdf_1999.pdf",
        "sample_pdf_2005.pdf",
        "sample_pdf_2010.pdf",
        "sample_pdf_2019.pdf",
    ):
        rows = parse_il_pdf(_pdf(name))
        assert rows, name
        assert all(r.employer and r.notice_date for r in rows), name


def test_il_pdf_raises_on_non_pdf() -> None:
    with pytest.raises(ParseFailed):
        parse_il_pdf(b"not a pdf")


# ---------------------------------------------------------------------------
# Archive-page link discovery
# ---------------------------------------------------------------------------
# The SharePoint _layouts/download.aspx wrapper's SourceUrl query param is
# normally an absolute URL, but the site started emitting a site-relative
# SourceUrl for the newest month (seen live 2026-08-05) — a relative URL
# passed straight to httpx blew up with "missing an 'http://' protocol".

_ARCHIVE_HTML_MIXED_SOURCEURL = (
    "<html><body>\n"
    '<a href="/_layouts/download.aspx?SourceUrl=/DownloadPrint/'
    'June2026MonthlyWARNReport.xlsx">June 2026</a>\n'
    '<a href="/_layouts/download.aspx?SourceUrl=https://www.illinoisworknet.com'
    '/DownloadPrint/May2026MonthlyWARNReport.xlsx">May 2026</a>\n'
    "</body></html>\n"
)


@respx.mock
def test_il_discover_latest_url_resolves_relative_sourceurl() -> None:
    respx.get(_ARCHIVE_URL).mock(
        return_value=httpx.Response(200, content=_ARCHIVE_HTML_MIXED_SOURCEURL)
    )
    url = _discover_latest_url()
    assert url == "https://www.illinoisworknet.com/DownloadPrint/June2026MonthlyWARNReport.xlsx"


# Top of the live archive page, 2026-10-07: three naming schemes in a row. The
# old 'Monthly.?WARN' href regex matched only the no-space June name, so fetch()
# kept re-reading June 2026 (`not_modified`) while July and August went unread.
_ARCHIVE_HTML_2026_10 = (
    "<html><body>\n"
    '<a href="/_layouts/download.aspx?SourceUrl=/DownloadPrint/'
    'WARN%20Report%20Monthly%20July%202026.xlsx">July 2026</a>\n'
    '<a href="/_layouts/download.aspx?SourceUrl=/DownloadPrint/'
    'Aug%202026%20Monthly%20WARN%20Report.xlsx">Aug 2026</a>\n'
    '<a href="/_layouts/download.aspx?SourceUrl=/DownloadPrint/'
    'June2026MonthlyWARNReport.xlsx">June 2026</a>\n'
    '<a href="/_layouts/download.aspx?SourceUrl=https://www.illinoisworknet.com'
    '/DownloadPrint/Dec%202025%20Monthly%20WARN%20Report.xlsx">Dec 2025</a>\n'
    "</body></html>\n"
)


@respx.mock
def test_il_discover_latest_url_picks_newest_month_across_naming_schemes() -> None:
    respx.get(_ARCHIVE_URL).mock(
        return_value=httpx.Response(200, content=_ARCHIVE_HTML_2026_10)
    )
    assert _discover_latest_url() == (
        "https://www.illinoisworknet.com/DownloadPrint/"
        "Aug%202026%20Monthly%20WARN%20Report.xlsx"
    )

# Nov 2026 arrived as 'Nov_2026_Monthly_WARN_Report.xlsx'. '_' is a word
# character, so the month regex's '\s*' never matched it, the link was dropped,
# and October stayed "latest" with no error (found 2026-12-12).
@pytest.mark.parametrize(
    "name, expected",
    [
        ("Nov_2026_Monthly_WARN_Report.xlsx", (2026, 11)),
        ("WARN_Report_Monthly_Dec-2026.xlsx", (2026, 12)),
        ("Nov. 2026 Monthly WARN Report.xlsx", (2026, 11)),
        ("October2026MonthlyWARNReport.xlsx", (2026, 10)),
        ("Sept%202026%20Monthly%20WARN%20Report.xlsx", (2026, 9)),
        ("WARN%20Report%20Monthly%20July%202026.xlsx", (2026, 7)),
    ],
)
def test_il_file_month_tolerates_separators(name: str, expected: tuple[int, int]) -> None:
    assert _file_month("https://www.illinoisworknet.com/DownloadPrint/" + name) == expected


# Snapshot of the live archive page, 2026-12-12 (Nov 2026 on top, underscored).
_ARCHIVE_HTML_2026_12 = (_FIXTURES / "archive_2026_12.html").read_bytes()


@respx.mock
def test_il_discover_latest_url_picks_underscored_nov_2026_from_live_page() -> None:
    respx.get(_ARCHIVE_URL).mock(
        return_value=httpx.Response(200, content=_ARCHIVE_HTML_2026_12)
    )
    assert _discover_latest_url() == (
        "https://www.illinoisworknet.com/DownloadPrint/Nov_2026_Monthly_WARN_Report.xlsx"
    )


@respx.mock
def test_il_discover_latest_url_raises_on_unreadable_report_month_on_top() -> None:
    html = _ARCHIVE_HTML_2026_10.replace(
        "<html><body>\n",
        '<html><body>\n<a href="/_layouts/download.aspx?SourceUrl=/DownloadPrint/'
        'WARN_Report_2026_11.xlsx">Nov 2026</a>\n',
    )
    respx.get(_ARCHIVE_URL).mock(return_value=httpx.Response(200, content=html))
    with pytest.raises(ScrapeFailed, match=r"WARN_Report_2026_11"):
        _discover_latest_url()


@respx.mock
def test_il_discover_latest_url_ignores_unreadable_report_below_newest() -> None:
    html = _ARCHIVE_HTML_2026_10.replace(
        "</body>",
        '<a href="/DownloadPrint/WARN_Act_FAQ.xlsx">faq</a>\n</body>',
    )
    respx.get(_ARCHIVE_URL).mock(return_value=httpx.Response(200, content=html))
    assert _discover_latest_url().endswith("Aug%202026%20Monthly%20WARN%20Report.xlsx")


@respx.mock
def test_il_discover_latest_url_skips_dated_non_report_xlsx() -> None:
    html = _ARCHIVE_HTML_2026_10.replace(
        "<html><body>\n",
        '<html><body>\n<a href="/DownloadPrint/Layoff_Contacts_Dec_2026.xlsx">c</a>\n',
    )
    respx.get(_ARCHIVE_URL).mock(return_value=httpx.Response(200, content=html))
    assert _discover_latest_url().endswith("Aug%202026%20Monthly%20WARN%20Report.xlsx")


@respx.mock
def test_il_discover_latest_url_ignores_undated_non_report_xlsx() -> None:
    html = _ARCHIVE_HTML_2026_10.replace(
        "</body>",
        '<a href="/DownloadPrint/LayoffContacts.xlsx">contacts</a>\n</body>',
    )
    respx.get(_ARCHIVE_URL).mock(return_value=httpx.Response(200, content=html))
    assert _discover_latest_url().endswith("Aug%202026%20Monthly%20WARN%20Report.xlsx")


def test_il_parses_nov_2026_report() -> None:
    rows = get_scraper("IL").parse((_FIXTURES / "nov2026.xlsx").read_bytes())
    ferrara = [r for r in rows if r.employer == "Ferrara Candy Company"]
    assert len(ferrara) == 1
    assert ferrara[0].notice_date == date(2026, 11, 5)
    assert ferrara[0].layoff_count == 154
    assert ferrara[0].city == "Chicago"
    heartland = [
        r for r in rows
        if r.employer == "Heartland Human Care Services" and r.notice_date == date(2026, 11, 10)
        and "supplemental" not in r.extra
    ]
    assert sorted(r.layoff_count for r in heartland) == [1, 1, 14]


@respx.mock
def test_il_discover_archive_xlsx_urls_resolves_relative_sourceurl() -> None:
    respx.get(_ARCHIVE_URL).mock(
        return_value=httpx.Response(200, content=_ARCHIVE_HTML_MIXED_SOURCEURL)
    )
    urls = _discover_archive_xlsx_urls()
    assert urls == [
        "https://www.illinoisworknet.com/DownloadPrint/June2026MonthlyWARNReport.xlsx",
        "https://www.illinoisworknet.com/DownloadPrint/May2026MonthlyWARNReport.xlsx",
    ]


def test_il_left_shifted_row_puts_county_and_naics_back() -> None:
    """2021-2024 archive revisions omit TYPE OF LAYOFF, shifting the tail one
    column left: the NAICS landed in county (seen as county '335911' in prod)."""
    cols = [c for c in _COLS if c != "CEJA RELATED"]  # the 2021-2024 layout
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(cols)
    ws.append(["Energizer", None, "200 Corporate Dr", "Dixon, IL 61021", "No", "No",
               "3", "1", "Storage Battery Mfg", "Twenty additional workers",
               date(2021, 10, 4), date(2021, 12, 3), None, None,
               20, "Consolidation", "Lee", "335911", None])
    buf = io.BytesIO()
    wb.save(buf)

    (row,) = get_scraper("IL").parse(buf.getvalue())

    assert (row.county, row.naics_code, row.layoff_count) == ("Lee", "335911", 20)
    assert row.extra["event_causes"] == "Consolidation"
    assert row.extra["layoff_type"] is None


def test_il_left_shift_with_ceja_column_takes_county_from_it() -> None:
    row_vals = list(_ROWS[1])
    # TYPE OF LAYOFF omitted: cause, CEJA value, county, NAICS each slide left.
    row_vals[15:20] = ["Restructuring", "No", "Peoria", "484110", None]
    (row,) = get_scraper("IL").parse(_build_xlsx([tuple(row_vals)]))
    assert (row.county, row.naics_code) == ("Peoria", "484110")


def test_il_numeric_county_with_naics_present_is_left_alone() -> None:
    row_vals = list(_ROWS[0])
    row_vals[18] = "123"  # odd county value, but NAICS present: not a shifted row
    (row,) = get_scraper("IL").parse(_build_xlsx([tuple(row_vals)]))
    assert (row.county, row.naics_code) == ("123", "331110")


# ---------------------------------------------------------------------------
# SUPPLEMENTAL NOTICES section
# ---------------------------------------------------------------------------

# 2020-2024 layout: contact/phone columns, "INTIAL NOTICE DATE" (sic).
_SUPP_COLS_2021 = [
    "COMPANY NAME:", "DBA", "COMPANY ADDRESS:", "CITY, STATE, ZIP:",
    "COMPANY CONTACT:", "TELEPHONE:", "UNION:", "BUMPING RIGHTS:",
    "LOCAL WORKFORCE AREA:", "REGION NUMBER & NAME:", "TYPE OF COMPANY:",
    "SUPP INFORMATION", "INTIAL NOTICE DATE:", "SUPP NOTICE DATE:",
    "FIRST LAYOFF DATE:", "ENDING LAYOFF DATE:", "ADDITIONAL WORKERS AFFECTED:",
    "EVENT CAUSES:       ", "COUNTY:", "COMPANY NAICS:",
]


def _supp_vals(name: str, workers: object, city: str = "Chicago, IL 60601") -> list:
    return [name, None, "1 Main St", city, "Pat", "555-0100", "No", "No", "7",
            "4", "Retail", f"{workers} additional workers", date(2021, 1, 4),
            date(2021, 3, 2), date(2021, 4, 1), None, workers, "COVID-19",
            "Cook", 452210]


def _main_plus_supp_xlsx(supp_rows: list[list], *, own_sheet: bool = False) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(_COLS)
    ws.append(list(_ROWS[0]))
    ws.append([])
    supp_ws = wb.create_sheet("Supplemental Notices") if own_sheet else ws
    supp_ws.append([None, "SUPPLEMENTAL NOTICES"])
    supp_ws.append(_SUPP_COLS_2021)
    for r in supp_rows:
        supp_ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


@pytest.mark.parametrize("initial, supp, workers", [
    ("INTIAL NOTICE RECEIVED DATE:", "SUPP NOTICE RECEIVED DATE:", "ADDITIONAL WORKERS AFFECTED:"),
    ("INTIAL NOTICE DATE:", "SUPP NOTICE DATE:", "# WORKERS AFFECTED:"),
    ("INITIAL NOTICE DATE", "SUPP NOTICE DATE", "ADDITIONAL WORKERS AFFECTED"),
])
def test_il_supp_header_variants_detected(initial: str, supp: str, workers: str) -> None:
    hdr = _supp_header(("COMPANY NAME:", "DBA", "SUPP INFORMATION", initial, supp, workers))
    assert hdr is not None
    cols = (hdr["INITIAL NOTICE DATE"], hdr["SUPP NOTICE DATE"], hdr["WORKERS AFFECTED"])
    assert cols == (3, 4, 5)


def test_il_main_header_is_not_a_supp_header() -> None:
    assert _supp_header(tuple(_COLS)) is None
    assert _supp_header((None, "SUPPLEMENTAL NOTICES")) is None


def test_il_supp_row_adding_workers_is_its_own_notice() -> None:
    rows = get_scraper("IL").parse(_main_plus_supp_xlsx([_supp_vals("Acme Steel Works", 25)]))
    main, supp = rows
    assert main.layoff_count == 280 and "supplemental" not in main.extra
    assert supp.notice_date == date(2021, 3, 2)  # SUPP NOTICE DATE, not the initial one
    assert supp.layoff_count == 25
    assert supp.effective_date == date(2021, 4, 1)
    assert (supp.city, supp.zip, supp.county, supp.naics_code) == (
        "Chicago", "60601", "Cook", "452210")
    assert supp.address == "1 Main St, Chicago, IL 60601"
    assert supp.closure_type == "Layoff"
    assert supp.notes == "25 additional workers"
    assert supp.is_supplemental is True and main.is_supplemental is False
    assert main.notes is None
    assert supp.extra["supplemental"] == "Y"
    assert supp.extra["initial_notice_date"] == "2021-01-04"
    assert supp.extra["supp_info"] == "25 additional workers"
    assert supp.extra["event_causes"] == "COVID-19"
    assert notice_id(supp) != notice_id(main)


@pytest.mark.parametrize("workers", [0, -2, "-3", "N/A", None])
def test_il_supp_row_without_added_workers_is_skipped(workers: object) -> None:
    rows = get_scraper("IL").parse(_main_plus_supp_xlsx([_supp_vals("Acme", workers)]))
    assert [r.employer for r in rows] == ["Acme Steel Works"]


def test_il_supp_row_with_unparseable_supp_date_is_skipped() -> None:
    vals = _supp_vals("Acme", 5)
    vals[13] = "TBD"
    rows = get_scraper("IL").parse(_main_plus_supp_xlsx([vals]))
    assert [r.employer for r in rows] == ["Acme Steel Works"]


def test_il_supp_section_on_its_own_sheet() -> None:
    """Sep 2020 put the section on a 'Supplemental Notices' sheet."""
    rows = get_scraper("IL").parse(
        _main_plus_supp_xlsx([_supp_vals("Acme", 5), _supp_vals("Beta", 0)], own_sheet=True)
    )
    assert [(r.employer, r.layoff_count, r.extra.get("supplemental")) for r in rows] == [
        ("Acme Steel Works", 280, None), ("Acme", 5, "Y")]


# notice_ids of the main-table rows, as produced before the supplemental fix:
# these must never change (they key existing prod rows).
_NOV_2026_MAIN_IDS = [
    "55cbbc5d46adc8a72e9d154e0758b926", "3ac2965ee76599395486bf299b951e2e",
    "9c91f72536208e0af39347bfd9d772d7", "22dd3f44dc4cf101c73a50f3607220ec",
]
_SAMPLE_MAIN_IDS = [
    "05b57feaa6afa32211ed79b2bc4a26ca", "a148041e111cc5081091894aaef0ea2a",
    "db8f9086856a9e290b049671638b458b", "ad2717a22d4fba9e71cae4b950c131b7",
    "01c930c968c5b23a34cafc3fd9f6ba65", "a30dc7f8cd36f4ddd2344ebf6cd32281",
    "e3a67d6322f933d75c02b9c8a1917997", "5b47892a105f49136241735ba6431d52",
    "fd0ea39e15e599ffca4cceca8cf149b7",
]


@pytest.mark.parametrize("fixture, expected", [
    ("nov2026.xlsx", _NOV_2026_MAIN_IDS), ("sample.xlsx", _SAMPLE_MAIN_IDS),
])
def test_il_main_table_notice_ids_unchanged(fixture: str, expected: list[str]) -> None:
    rows = get_scraper("IL").parse((_FIXTURES / fixture).read_bytes())
    assert [notice_id(r) for r in rows if "supplemental" not in r.extra] == expected


def test_il_nov_2026_supplemental_rows() -> None:
    rows = get_scraper("IL").parse((_FIXTURES / "nov2026.xlsx").read_bytes())
    supp = [r for r in rows if r.extra.get("supplemental") == "Y"]
    # GreenWood (-2), Norvax (0) and Republic National (0) are schedule
    # changes / reductions, not notices.
    assert [(r.employer, r.notice_date, r.layoff_count) for r in supp] == [
        ("Heartland Human Care Services", date(2026, 11, 10), 121),
        ("Heartland Human Care Services", date(2026, 11, 10), 3),
        ("Heartland Human Care Services", date(2026, 11, 10), 11),
        ("Heartland Human Care Services", date(2026, 11, 10), 7),
        ("Volante of Arlington Heights (at Mariella of Arlington Heights)",
         date(2026, 11, 12), 4),
        ("UnityPoint Health", date(2026, 8, 6), 50),
        ("SMBC MANUBANK", date(2026, 6, 4), 1),
        ("LGSTX Services, Inc.", date(2026, 6, 2), 215),
    ]
    lgstx = supp[-1]
    assert lgstx.extra["initial_notice_date"] == "2025-02-17"
    assert lgstx.effective_date == date(2025, 5, 16)
    assert (lgstx.city, lgstx.zip, lgstx.county) == ("Aurora", "60502", "DuPage")
    # '6/30/2026 or w/in 14 days after' is not a date.
    assert supp[2].effective_date is None


def test_il_supp_rows_are_flagged_with_notes_and_derived_type() -> None:
    rows = get_scraper("IL").parse((_FIXTURES / "nov2026.xlsx").read_bytes())
    supp = [r for r in rows if r.is_supplemental]
    assert supp == [r for r in rows if (r.extra or {}).get("supplemental") == "Y"]
    for r in supp:
        assert r.notes == r.extra["supp_info"]
        assert r.closure_type in ("Closure", "Layoff")
        assert not (r.closure_type or "").startswith("Supplemental notice")
    assert not any(r.notes for r in rows if not r.is_supplemental)


def test_il_rows_below_unrecognised_supp_marker_are_skipped() -> None:
    amendment = ("Amendment Co", *_ROWS[1][1:])
    data = _build_xlsx([
        _ROWS[0],
        (None, "SUPPLEMENTAL NOTICES"),
        ("COMPANY NAME:", "SOMETHING NEW", "DATE SUPP RECEIVED"),
        amendment,
    ])
    names = {r.employer for r in get_scraper("IL").parse(data)}
    assert "Acme Steel Works" in names and "Amendment Co" not in names
