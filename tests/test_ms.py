from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from warn_v2.pipeline.validate import validate
from warn_v2.scrapers.base import ParseFailed, ScrapeFailed
from warn_v2.scrapers.registry import get_scraper

FIXTURE = (
    Path(__file__).resolve().parent.parent
    / "warn_v2"
    / "scrapers"
    / "fixtures"
    / "ms"
    / "sample.pdf"
)


@pytest.fixture
def ms_sample_pdf() -> bytes:
    return FIXTURE.read_bytes()


def test_ms_parses_live_sample(ms_sample_pdf: bytes) -> None:
    scraper = get_scraper("MS")
    rows = scraper.parse(ms_sample_pdf)
    assert len(rows) >= 1
    assert all(r.state == "MS" for r in rows)

    first = rows[0]
    assert "GXO" in first.employer
    assert first.notice_date == date(2026, 1, 6)
    assert first.effective_date == date(2026, 1, 31)
    assert first.layoff_count == 220
    assert first.city == "Southaven"
    assert first.county == "DeSoto"
    assert first.closure_type == "Closure"


def test_ms_wda_field_populated(ms_sample_pdf: bytes) -> None:
    scraper = get_scraper("MS")
    rows = scraper.parse(ms_sample_pdf)
    with_wda = [r for r in rows if r.extra.get("wda")]
    assert with_wda, "expected at least some rows to have a WDA (workforce area)"


def test_ms_multiline_company_name_joined(ms_sample_pdf: bytes) -> None:
    """'GXO\\nLogistics' should parse as 'GXO Logistics', not 'GXO'."""
    scraper = get_scraper("MS")
    rows = scraper.parse(ms_sample_pdf)
    gxo = next((r for r in rows if "GXO" in (r.employer or "")), None)
    assert gxo is not None
    assert "Logistics" in gxo.employer, "multi-line company name should be joined"


def test_ms_dot_date_separator_handled(ms_sample_pdf: bytes) -> None:
    """'4/3.2026' effective date (dot instead of slash) is parsed correctly."""
    scraper = get_scraper("MS")
    rows = scraper.parse(ms_sample_pdf)
    nike = next((r for r in rows if "NIKE" in (r.employer or "")), None)
    assert nike is not None, "expected NIKE entry"
    assert nike.effective_date == date(2026, 4, 3)


def test_ms_closure_type_populated(ms_sample_pdf: bytes) -> None:
    scraper = get_scraper("MS")
    rows = scraper.parse(ms_sample_pdf)
    with_type = [r for r in rows if r.closure_type]
    assert with_type, "expected at least some rows with a closure type"
    assert all(r.closure_type in ("Closure", "Layoff") for r in with_type)


def test_ms_non_warn_rows_tagged(ms_sample_pdf: bytes) -> None:
    """Reason/Comments "Non-WARN ..." rows are kept but tagged, so the storage
    upsert can bucket them as closure_category "Non-WARN"; "WARN ..." reasons
    must not trip the tag.  The PDF's own summary: 4 WARN, 3 NON-WARN (two of
    the three print their reason in a ghost column)."""
    scraper = get_scraper("MS")
    rows = scraper.parse(ms_sample_pdf)
    flagged = [r for r in rows if r.extra.get("non_warn")]
    assert [r.employer for r in flagged] == [
        "NOV Energy Products Services",
        "Birdsong Peanuts- Aberdeen",
        "New Way Trucks",
    ]
    assert flagged[0].extra["non_warn"] == "1"
    assert flagged[0].extra["reason"].startswith("Non-WARN")
    regency = next(r for r in rows if "Regency" in r.employer)
    assert regency.extra["reason"].startswith("WARN")
    assert "non_warn" not in regency.extra


def test_ms_validation_passes(ms_sample_pdf: bytes) -> None:
    scraper = get_scraper("MS")
    rows = scraper.parse(ms_sample_pdf)
    result = validate(scraper, rows)
    assert result.ok, result.reason


def test_ms_raises_on_bad_pdf() -> None:
    scraper = get_scraper("MS")
    with pytest.raises(ParseFailed):
        scraper.parse(b"this is not a pdf file")


def test_ms_values_in_ghost_columns() -> None:
    """PY2025-Q4: one employer and one Reason/Comments sit in the ghost
    columns right of their empty labelled cells, wrapped over continuation
    rows; the employer's row was silently dropped and the reason lost.
    """
    raw = (FIXTURE.parent / "sample_ghost_company.pdf").read_bytes()
    rows = get_scraper("MS").parse(raw)
    assert len(rows) == 6  # the PDF's own summary: 6 WARN notices
    lp = next(r for r in rows if r.notice_date == date(2026, 5, 11))
    assert lp.employer == "Leggett & Platt Flooring Products"
    assert lp.layoff_count == 86
    assert lp.city == "Houston"
    assert lp.county == "Chickasaw"
    assert lp.effective_date == date(2026, 6, 11)
    aramark = next(r for r in rows if r.employer.startswith("Aramark"))
    assert aramark.extra["reason"].endswith(
        "Due Businesses Circumstances/in negotiations with buyer"
    )
    assert [r.employer for r in rows] == [
        "Greenwood Leflore Hospital",
        "Stanley Black & Decker",
        "Laboratory Corporation of America",
        "Aramark Services, Inc",
        "Leggett & Platt Flooring Products",
        "Wheeler Fleet Solutions",
    ]


_OUTAGE_HTML = (
    b"<html><head><title>Important Update</title></head>"
    b"<body><p>MDES Services are Offline</p></body></html>"
)


def test_ms_fetch_non_pdf_is_fetch_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """Dec 2026: mdes.ms.gov answered every URL with a 200 outage page.

    That is the source being down, not a layout change, so fetch() must raise
    ScrapeFailed (fetch_failed) instead of handing HTML to the PDF parser.
    """
    from warn_v2.scrapers.states import ms

    monkeypatch.setattr(ms, "_discover_pdf_urls", lambda: [ms._FALLBACK_URL])
    monkeypatch.setattr(ms, "conditional_get", lambda *a, **k: _OUTAGE_HTML)
    invalidated: list[str] = []
    monkeypatch.setattr(ms.http_cache, "invalidate_state", invalidated.append)
    with pytest.raises(ScrapeFailed, match="Important Update"):
        get_scraper("MS").fetch()
    # conditional_get cached the outage page; it must be dropped, or the next
    # identical outage page hash-matches and reports not_modified (a success).
    assert invalidated == ["MS"]


def test_ms_fetch_passes_pdf_through(
    monkeypatch: pytest.MonkeyPatch, ms_sample_pdf: bytes
) -> None:
    from warn_v2.scrapers.states import ms

    monkeypatch.setattr(ms, "_discover_pdf_urls", lambda: [ms._FALLBACK_URL])
    monkeypatch.setattr(ms, "conditional_get", lambda *a, **k: ms_sample_pdf)
    assert get_scraper("MS").fetch() == ms_sample_pdf
