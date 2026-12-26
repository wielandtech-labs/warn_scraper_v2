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
    / "nm"
    / "sample.pdf"
)


@pytest.fixture
def nm_sample_pdf() -> bytes:
    return FIXTURE.read_bytes()


def test_nm_parses_live_sample(nm_sample_pdf: bytes) -> None:
    scraper = get_scraper("NM")
    rows = scraper.parse(nm_sample_pdf)
    assert len(rows) >= 1
    assert all(r.state == "NM" for r in rows)

    first = rows[0]
    assert "Atkore" in first.employer
    assert first.notice_date == date(2026, 4, 27)
    assert first.effective_date == date(2026, 6, 30)
    assert first.layoff_count == 51
    assert first.city == "Albuquerque"
    assert first.county == "Bernalillo"
    assert first.extra.get("wda") == "Central Region"


def test_nm_validation_passes(nm_sample_pdf: bytes) -> None:
    scraper = get_scraper("NM")
    rows = scraper.parse(nm_sample_pdf)
    result = validate(scraper, rows)
    assert result.ok, result.reason


def test_nm_raises_on_bad_pdf() -> None:
    scraper = get_scraper("NM")
    with pytest.raises(ParseFailed):
        scraper.parse(b"this is not a pdf file")


# --- 2026-12: current-year PDF moved to dws.nm.gov; discover it from the hub --

NEW_FIXTURE = FIXTURE.with_name("2026_dws_nm_gov.pdf")

# Trimmed from the live Rapid-Response page (2026-12-12): 2026 is absolute on
# the new domain, earlier years are relative with irregular filenames.
_PAGE_HTML = b"""
<html><body>
<a href="https://www.dws.nm.gov/Portals/0/2026_WARN.pdf">2026</a>
<a href="/Portals/0/DM/Business/2025_WARN.pdf">2025</a>
<a href="/Portals/0/DM/Business/2018_WARN10042018.pdf">2018</a>
<a href="/Portals/0/DM/Business/2016%20WARN.pdf">2016</a>
<a href="/Portals/0/DM/Business/Rapid_Response_Brochure.pdf">brochure</a>
</body></html>
"""
_PAGE_URL = "https://www.dws.state.nm.us/Rapid-Response"


def test_nm_pdf_links_resolve_relative_and_absolute() -> None:
    from warn_v2.scrapers.states.nm import _pdf_links, _year_pdf_url

    links = _pdf_links(_PAGE_HTML, _PAGE_URL)
    assert links == [
        "https://www.dws.nm.gov/Portals/0/2026_WARN.pdf",
        "https://www.dws.state.nm.us/Portals/0/DM/Business/2025_WARN.pdf",
        "https://www.dws.state.nm.us/Portals/0/DM/Business/2018_WARN10042018.pdf",
        "https://www.dws.state.nm.us/Portals/0/DM/Business/2016%20WARN.pdf",
    ]
    assert _year_pdf_url(links, 2026) == "https://www.dws.nm.gov/Portals/0/2026_WARN.pdf"
    assert _year_pdf_url(links, 2018).endswith("/2018_WARN10042018.pdf")
    assert _year_pdf_url(links, 2016).endswith("/2016%20WARN.pdf")
    assert _year_pdf_url(links, 2027) is None


def test_nm_parses_dws_nm_gov_edition() -> None:
    rows = get_scraper("NM").parse(NEW_FIXTURE.read_bytes())
    by_emp = {r.employer: r for r in rows}
    assert len(rows) == 5
    assert by_emp["Sierra Lobo"].layoff_count == 242
    assert by_emp["Sierra Lobo"].city == "Alamogordo"
    assert by_emp["UNM Medical Group"].layoff_count == 678
    # "July - August 2026" layoff date isn't a single date.
    assert by_emp["Conduent"].effective_date is None
    endeavors = by_emp["Endeavors"]
    assert endeavors.notice_date == date(2026, 10, 29)
    assert endeavors.layoff_count == 3
    assert endeavors.county is None and endeavors.city is None


class _Resp:
    def __init__(self, url: str, content: bytes) -> None:
        self.url = url
        self.content = content

    def raise_for_status(self) -> None:
        pass


def _fake_get(pages: dict[str, bytes], calls: list[str]):
    def fake_get(url: str, **_kw):
        calls.append(url)
        if url not in pages:
            raise AssertionError(f"unexpected GET {url}")
        return _Resp(url, pages[url])

    return fake_get


def _freeze_year(monkeypatch: pytest.MonkeyPatch, nm, year: int) -> None:
    class _D(date):
        @classmethod
        def today(cls) -> date:
            return date(year, 12, 12)

    monkeypatch.setattr(nm, "date", _D)


def test_nm_fetch_uses_discovered_current_year_url(monkeypatch: pytest.MonkeyPatch) -> None:
    from warn_v2.scrapers.states import nm

    new_url = "https://www.dws.nm.gov/Portals/0/2026_WARN.pdf"
    calls: list[str] = []
    monkeypatch.setattr(
        nm.httpx,
        "get",
        _fake_get({_PAGE_URL: _PAGE_HTML, new_url: NEW_FIXTURE.read_bytes()}, calls),
    )
    _freeze_year(monkeypatch, nm, 2026)

    scraper = nm.NMScraper()
    raw = scraper.fetch()
    assert calls == [_PAGE_URL, new_url]
    assert scraper.source_url == new_url
    assert all(r.source_url == new_url for r in scraper.parse(raw))


def test_nm_fetch_falls_back_to_previous_year_link(monkeypatch: pytest.MonkeyPatch) -> None:
    from warn_v2.scrapers.states import nm

    # Early January: no 2027 link yet, so the 2026 file is the latest.
    new_url = "https://www.dws.nm.gov/Portals/0/2026_WARN.pdf"
    calls: list[str] = []
    monkeypatch.setattr(
        nm.httpx,
        "get",
        _fake_get({_PAGE_URL: _PAGE_HTML, new_url: NEW_FIXTURE.read_bytes()}, calls),
    )
    _freeze_year(monkeypatch, nm, 2027)

    scraper = nm.NMScraper()
    scraper.fetch()
    assert calls == [_PAGE_URL, new_url]
    assert scraper.source_url == new_url


def test_nm_fetch_fails_loudly_without_links(monkeypatch: pytest.MonkeyPatch) -> None:
    from warn_v2.scrapers.base import ScrapeFailed
    from warn_v2.scrapers.states import nm

    # e.g. the WAF's 200 "Request Rejected" stub: no PDF links at all.
    calls: list[str] = []
    monkeypatch.setattr(
        nm.httpx, "get", _fake_get({_PAGE_URL: b"<html>Request Rejected</html>"}, calls)
    )
    with pytest.raises(ScrapeFailed, match="0 WARN PDF links"):
        nm.NMScraper().fetch()
    assert calls == [_PAGE_URL]


def test_nm_pdf_links_keep_query_string_links() -> None:
    from warn_v2.scrapers.states.nm import _pdf_links, _year_pdf_url

    html = b'<a href="https://www.dws.nm.gov/Portals/0/2026_WARN.pdf?ver=abc">2026</a>'
    links = _pdf_links(html, _PAGE_URL)
    assert _year_pdf_url(links, 2026) == "https://www.dws.nm.gov/Portals/0/2026_WARN.pdf?ver=abc"


def test_nm_backfill_stamps_each_pdf_url() -> None:
    from warn_v2.scripts.backfill_historical import _BACKFILL

    url = "https://www.dws.state.nm.us/Portals/0/DM/Business/2025_WARN.pdf"
    parse = _BACKFILL["NM"].parse_for_url(url)
    rows = parse(NEW_FIXTURE.read_bytes())
    assert rows and all(r.source_url == url for r in rows)


def test_nm_requests_look_like_a_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression (#86): the state's WAF answers a scraper-looking User-Agent with
    a 200 "The requested URL was rejected" page instead of the PDF."""
    from warn_v2.scrapers.states import nm

    _freeze_year(monkeypatch, nm, 2026)
    pdf = NEW_FIXTURE.read_bytes()
    agents: list[str] = []

    def waf_get(url: str, headers: dict[str, str] | None = None, **_: object):
        agent = (headers or {}).get("User-Agent", "python-httpx")
        agents.append(agent)
        if "Chrome/" not in agent or "warn" in agent.lower():
            return _Resp(url, b"<html>The requested URL was rejected.</html>")
        return _Resp(url, pdf if url.endswith(".pdf") else _PAGE_HTML)

    monkeypatch.setattr(nm.httpx, "get", waf_get)
    assert get_scraper("NM").fetch() == pdf
    assert len(agents) == 2  # landing page and PDF both got through
