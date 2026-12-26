from __future__ import annotations

from datetime import date
from pathlib import Path

import httpx
import pytest

from warn_v2.pipeline.validate import validate
from warn_v2.scrapers.base import ParseFailed, ScrapeFailed
from warn_v2.scrapers.registry import get_scraper
from warn_v2.scrapers.states import sd

FIXTURE = (
    Path(__file__).resolve().parent.parent
    / "warn_v2"
    / "scrapers"
    / "fixtures"
    / "sd"
    / "sample.html"
)


@pytest.fixture
def sd_sample_html() -> bytes:
    return FIXTURE.read_bytes()


def test_sd_parses_live_sample(sd_sample_html: bytes) -> None:
    scraper = get_scraper("SD")
    rows = scraper.parse(sd_sample_html)
    assert len(rows) >= 10
    assert all(r.state == "SD" for r in rows)

    first = rows[0]
    assert "Republic National" in first.employer
    assert first.notice_date == date(2026, 5, 19)
    assert first.layoff_count == 53
    assert first.city == "Rapid City"
    assert first.raw_notice_url is not None


def test_sd_notice_url_is_pdf(sd_sample_html: bytes) -> None:
    scraper = get_scraper("SD")
    rows = scraper.parse(sd_sample_html)
    pdf_rows = [r for r in rows if r.raw_notice_url and ".pdf" in r.raw_notice_url]
    assert pdf_rows, "expected at least some rows to link to PDFs"


def test_sd_multi_city_location_uses_first(sd_sample_html: bytes) -> None:
    """'Rapid City, Sioux Falls' → city should be 'Rapid City'."""
    scraper = get_scraper("SD")
    rows = scraper.parse(sd_sample_html)
    first = rows[0]
    assert first.city == "Rapid City"


def test_sd_non_numeric_count_stripped(sd_sample_html: bytes) -> None:
    """'173 (nationwide)' → layoff_count 173."""
    scraper = get_scraper("SD")
    rows = scraper.parse(sd_sample_html)
    # JeniusBank row has "(nationwide)" suffix
    jb = next((r for r in rows if "Jenius" in r.employer), None)
    if jb:
        assert jb.layoff_count == 173


def test_sd_validation_passes(sd_sample_html: bytes) -> None:
    scraper = get_scraper("SD")
    rows = scraper.parse(sd_sample_html)
    result = validate(scraper, rows)
    assert result.ok, result.reason


def test_sd_raises_without_table() -> None:
    scraper = get_scraper("SD")
    with pytest.raises(ParseFailed):
        scraper.parse(b"<html><body><p>no table</p></body></html>")


# --- dlr.sd.gov answers ~40-50% of requests with a 503 (#132)


def _sd_get(monkeypatch: pytest.MonkeyPatch, statuses: list[int]) -> list[str]:
    calls: list[str] = []

    def get(url: str, **_: object) -> httpx.Response:
        calls.append(url)
        status = statuses[min(len(calls), len(statuses)) - 1]
        return httpx.Response(status, content=b"page", request=httpx.Request("GET", url))

    monkeypatch.setattr(sd.httpx, "get", get)
    monkeypatch.setattr(sd.time, "sleep", lambda *_: None)
    return calls


def test_sd_fetch_retries_through_intermittent_503(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _sd_get(monkeypatch, [503, 503, 503, 200])
    assert get_scraper("SD").fetch() == b"page"
    assert len(calls) == 4


def test_sd_fetch_gives_up_as_scrape_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _sd_get(monkeypatch, [503])
    with pytest.raises(ScrapeFailed, match="503"):
        get_scraper("SD").fetch()
    assert len(calls) == sd._FETCH_ATTEMPTS
