from __future__ import annotations

import zipfile
from datetime import date
from pathlib import Path

import httpx
import pytest
import respx

from warn_v2.pipeline.validate import validate
from warn_v2.scrapers.base import ParseFailed
from warn_v2.scrapers.registry import get_scraper

FIXTURE = (
    Path(__file__).resolve().parent.parent
    / "warn_v2"
    / "scrapers"
    / "fixtures"
    / "ri"
    / "sample.xlsx"
)


@pytest.fixture
def ri_sample_xlsx() -> bytes:
    return FIXTURE.read_bytes()


def test_ri_parses_live_sample(ri_sample_xlsx: bytes) -> None:
    scraper = get_scraper("RI")
    rows = scraper.parse(ri_sample_xlsx)
    # Multi-sheet workbook: 2026 + 2025 + 2024 + Previous Years.
    assert len(rows) >= 20
    assert all(r.state == "RI" for r in rows)

    first = rows[0]
    assert "Ideal" in first.employer
    assert first.notice_date == date(2026, 5, 1)
    assert first.effective_date == date(2026, 7, 1)
    assert first.layoff_count == 9891


def test_ri_closure_type_populated(ri_sample_xlsx: bytes) -> None:
    scraper = get_scraper("RI")
    rows = scraper.parse(ri_sample_xlsx)
    closures = [r for r in rows if r.closure_type == "Closure"]
    assert closures, "expected at least some rows to be classified as Closure"
    # "Closing: No" is a layoff, not unknown.
    assert any(r.closure_type == "Layoff" for r in rows)


def test_ri_messy_count_parsed(ri_sample_xlsx: bytes) -> None:
    """'9,891 Remote Workers (2 from RI)' -> 9891."""
    scraper = get_scraper("RI")
    rows = scraper.parse(ri_sample_xlsx)
    first = rows[0]
    assert first.layoff_count == 9891


def test_ri_validation_passes(ri_sample_xlsx: bytes) -> None:
    scraper = get_scraper("RI")
    rows = scraper.parse(ri_sample_xlsx)
    result = validate(scraper, rows)
    assert result.ok, result.reason


def test_ri_raises_on_bad_xlsx() -> None:
    scraper = get_scraper("RI")
    with pytest.raises(ParseFailed):
        scraper.parse(b"this is not an xlsx file")


def test_ri_parses_truncated_central_directory(ri_sample_xlsx: bytes) -> None:
    """The 2026-06-29 upload is cut off mid-central-directory (no EOCD record);
    the member data is intact, so the rebuild fallback must recover all rows."""
    scraper = get_scraper("RI")
    expected = scraper.parse(ri_sample_xlsx)

    cen = ri_sample_xlsx.rfind(b"PK\x01\x02")
    assert cen > 0
    truncated = ri_sample_xlsx[: cen + 20]  # ends inside a central-dir entry
    with pytest.raises(zipfile.BadZipFile):
        import io

        import openpyxl

        openpyxl.load_workbook(io.BytesIO(truncated))  # sanity: really corrupt

    rows = scraper.parse(truncated)
    assert len(rows) == len(expected)
    assert rows[0].employer == expected[0].employer
    assert rows[0].layoff_count == expected[0].layoff_count


# ---------------------------------------------------------------------------
# Landing-page link discovery
# ---------------------------------------------------------------------------
# RI re-uploads the workbook under a new files/YYYY-MM/ path; the old URL kept
# serving a stale copy with 200 (seen 2026-12-12: 2025-06 file frozen at the
# 2026-10-08 Hasbro row while the page linked a 2026-10 file).

# The anchor as it appears on the live landing page, 2026-12-12.
_PAGE_HTML_2026_12 = (
    '<html><body><article class="qh__file-list__item">\n'
    '<a href="/sites/g/files/xkgbur571/files/2026-08/FINAL%20Babel%20Notice%20-%20UI.pdf">'
    "Babel</a>\n"
    '<a href="/sites/g/files/xkgbur571/files/2026-10/Warn%20Report%20%281%29.xlsx" '
    "class=\"qh__file-list__link\" target='_blank'>WARN Report</a>\n"
    "</article></body></html>\n"
)


def test_ri_pick_xlsx_url_from_live_page() -> None:
    from warn_v2.scrapers.states.ri import _pick_xlsx_url

    assert _pick_xlsx_url(_PAGE_HTML_2026_12) == (
        "https://dlt.ri.gov/sites/g/files/xkgbur571/files/2026-10/"
        "Warn%20Report%20%281%29.xlsx"
    )


def test_ri_pick_xlsx_url_prefers_newest_month() -> None:
    from warn_v2.scrapers.states.ri import _pick_xlsx_url

    html = (
        '<a href="/sites/g/files/xkgbur571/files/2025-06/Warn%20Report.xlsx">old</a>'
        '<a href="/sites/g/files/xkgbur571/files/2026-10/Warn%20Report%20%281%29.xlsx">new</a>'
        '<a href="/sites/g/files/xkgbur571/files/2026-03/Warn%20Report.xlsx">mid</a>'
    )
    assert "/files/2026-10/" in _pick_xlsx_url(html)


def test_ri_pick_xlsx_url_same_month_reupload_wins() -> None:
    from warn_v2.scrapers.states.ri import _pick_xlsx_url

    html = (
        '<a href="/files/2026-12/Warn%20Report%20%281%29.xlsx#x">reupload</a>'
        '<a href="/files/2026-12/Warn%20Report.xlsx">first</a>'
        '<a href="/files/2027-01/WARN%20Rapid%20Response%20Contacts.xlsx">other</a>'
    )
    assert _pick_xlsx_url(html).startswith(
        "https://dlt.ri.gov/files/2026-12/Warn%20Report%20%281%29.xlsx"
    )


def test_ri_pick_xlsx_url_raises_when_missing() -> None:
    from warn_v2.scrapers.base import ScrapeFailed
    from warn_v2.scrapers.states.ri import _pick_xlsx_url

    with pytest.raises(ScrapeFailed):
        _pick_xlsx_url('<a href="/files/2026-08/notice.pdf">pdf</a>')


@respx.mock
def test_ri_discover_url_fetches_landing_page() -> None:
    from warn_v2.scrapers.states.ri import PAGE_URL, _discover_url

    respx.get(PAGE_URL).mock(
        return_value=httpx.Response(200, content=_PAGE_HTML_2026_12)
    )
    assert "/files/2026-10/" in _discover_url()


def test_ri_closing_with_note_is_closure() -> None:
    """'Yes - HQ Relocating' (Hasbro, 2026-10) is a closing, not unknown."""
    import io

    import openpyxl

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "2026"
    ws.append(["2026 WARN Notices"])
    ws.append([])
    ws.append([])
    ws.append([
        "WARN Date", "Date Received", "Company Name", "Location of Layoffs",
        "Number Affected", "Effective Date", "Closing Yes/No", "Union Yes/No",
    ])
    for name, closing in [
        ("Hasbro, Inc.", "Yes - HQ Relocating"),
        ("Acme", "YES"),
        ("Beta", "No"),
    ]:
        ws.append([date(2026, 10, 8), None, name, "Pawtucket, RI", 10, None, closing, "No"])
    buf = io.BytesIO()
    wb.save(buf)

    rows = get_scraper("RI").parse(buf.getvalue())
    assert [r.closure_type for r in rows] == ["Closure", "Closure", "Layoff"]
