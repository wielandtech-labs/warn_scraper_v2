from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from warn_v2.pipeline.validate import validate
from warn_v2.scrapers.base import ParseFailed
from warn_v2.scrapers.registry import get_scraper

FIXTURE = (
    Path(__file__).resolve().parent.parent
    / "warn_v2"
    / "scrapers"
    / "fixtures"
    / "ky"
    / "sample.csv"
)


@pytest.fixture
def ky_sample_csv() -> bytes:
    return FIXTURE.read_bytes()


def test_ky_parses_live_sample(ky_sample_csv: bytes) -> None:
    scraper = get_scraper("KY")
    rows = scraper.parse(ky_sample_csv)
    assert len(rows) >= 5
    assert all(r.state == "KY" for r in rows)


def test_ky_first_row(ky_sample_csv: bytes) -> None:
    scraper = get_scraper("KY")
    rows = scraper.parse(ky_sample_csv)
    first = rows[0]
    assert "Battelle" in first.employer
    assert first.notice_date == date(2026, 5, 7)
    assert first.layoff_count == 3
    assert first.county == "Madison"
    assert first.closure_type == "Closure"


def test_ky_extra_fields(ky_sample_csv: bytes) -> None:
    scraper = get_scraper("KY")
    rows = scraper.parse(ky_sample_csv)
    first = rows[0]
    assert first.extra.get("wda") == "Bluegrass"
    assert first.extra.get("notice_number") == "Notice 2804"


def test_ky_notice_url(ky_sample_csv: bytes) -> None:
    """Salesforce-hosted notice URLs are captured in raw_notice_url."""
    scraper = get_scraper("KY")
    rows = scraper.parse(ky_sample_csv)
    with_url = [r for r in rows if r.raw_notice_url]
    assert with_url, "expected at least one row to have a notice URL"
    assert "salesforce.com" in with_url[0].raw_notice_url


def test_ky_large_layoff(ky_sample_csv: bytes) -> None:
    """Blue Oval SK Group notice has 1 514 employees affected."""
    scraper = get_scraper("KY")
    rows = scraper.parse(ky_sample_csv)
    blue_oval = next((r for r in rows if "Blue Oval" in (r.employer or "")), None)
    assert blue_oval is not None, "expected Blue Oval SK Group entry"
    assert blue_oval.layoff_count == 1514


def test_ky_validation_passes(ky_sample_csv: bytes) -> None:
    scraper = get_scraper("KY")
    rows = scraper.parse(ky_sample_csv)
    result = validate(scraper, rows)
    assert result.ok, result.reason


def test_ky_raises_on_bad_csv() -> None:
    scraper = get_scraper("KY")
    with pytest.raises(ParseFailed):
        scraper.parse(b"this is not csv data \x00\x01\x02")


def test_ky_raises_on_empty_csv() -> None:
    """A CSV with only a header row and no data rows raises ParseFailed."""
    scraper = get_scraper("KY")
    header = (
        b'"Company: Company Name","Notice Type","Notice: Notice Number",'
        b'"Closure or Layoff?","County","Date Received","NAICS","Notice URL",'
        b'"Number of Employees Affected","Projected Date","Trade",'
        b'"Type of Employees Affected","Workforce Board"\n'
    )
    with pytest.raises(ParseFailed):
        scraper.parse(header)


def _sp_listing(files: list[tuple[str, str]]) -> bytes:
    """Minimal SharePoint REST Atom feed: one entry per (name, last_modified)."""
    entries = "".join(
        "<entry><content><m:properties>"
        f"<d:Name>{name}</d:Name>"
        f'<d:TimeLastModified m:type="Edm.DateTime">{modified}</d:TimeLastModified>'
        "</m:properties></content></entry>"
        for name, modified in files
    )
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<feed xmlns="http://www.w3.org/2005/Atom"'
        ' xmlns:d="http://schemas.microsoft.com/ado/2007/08/dataservices"'
        ' xmlns:m="http://schemas.microsoft.com/ado/2007/08/dataservices/metadata">'
        f"{entries}</feed>"
    ).encode()


def test_ky_discover_csv_picks_newest_by_modified_time(monkeypatch) -> None:
    """Mixed naming schemes: name order would pick the Oct 28 file (from the
    2026 folder listing of 2026-12-12), but the Dec 9 file is the latest."""
    import httpx

    from warn_v2.scrapers.states import ky

    listing = _sp_listing([
        ("WARN Report 2026-02-04.csv", "2026-02-04T16:40:14Z"),
        ("WARN Report-2026-10-28-09-00-05.csv", "2026-10-28T13:11:17Z"),
        ("WARN Report 11042026.csv", "2026-11-04T15:30:14Z"),
        ("WARN Report 12092026.csv", "2026-12-09T15:16:17Z"),
        ("WARN Report 12102026.xlsx", "2026-12-10T10:00:00Z"),  # not a CSV
    ])
    seen: list[str] = []

    def fake_get(url, **kwargs):
        seen.append(url)
        return httpx.Response(200, content=listing, request=httpx.Request("GET", url))

    monkeypatch.setattr(ky.httpx, "get", fake_get)
    assert ky._discover_csv_url(2026) == (
        "https://kcc.ky.gov/WARN%20notices/WARN%20Notices%202026/"
        "WARN%20Report%2012092026.csv"
    )
    assert "TimeLastModified" in seen[0]

    # Equal modified times break by name.
    tied = _sp_listing([("b.csv", "2026-12-09T00:00:00Z"), ("a.csv", "2026-12-09T00:00:00Z")])
    assert ky._latest_file(tied, ".csv") == "b.csv"
