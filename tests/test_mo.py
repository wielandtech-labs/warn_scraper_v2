from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest
from bs4 import BeautifulSoup

from warn_v2.pipeline.validate import validate
from warn_v2.scrapers.base import ParseFailed, ScrapeFailed
from warn_v2.scrapers.registry import get_scraper

FIXTURE = (
    Path(__file__).resolve().parent.parent
    / "warn_v2"
    / "scrapers"
    / "fixtures"
    / "mo"
    / "sample.json"
)


@pytest.fixture
def mo_sample() -> bytes:
    return FIXTURE.read_bytes()


def test_mo_parses_fixture(mo_sample: bytes) -> None:
    scraper = get_scraper("MO")
    rows = scraper.parse(mo_sample)
    assert len(rows) >= 5
    assert all(r.state == "MO" for r in rows)

    first = rows[0]
    assert "TimKen" in first.employer
    assert first.notice_date == date(2025, 1, 7)
    assert first.layoff_count == 97


def test_mo_layoff_counts_present(mo_sample: bytes) -> None:
    scraper = get_scraper("MO")
    rows = scraper.parse(mo_sample)
    with_count = [r for r in rows if r.layoff_count is not None]
    assert len(with_count) >= 5


def test_mo_validation_passes(mo_sample: bytes) -> None:
    scraper = get_scraper("MO")
    rows = scraper.parse(mo_sample)
    result = validate(scraper, rows)
    assert result.ok, result.reason


def test_mo_raises_on_bad_input() -> None:
    scraper = get_scraper("MO")
    with pytest.raises(ParseFailed):
        scraper.parse(b"not valid json at all")


class _FakeResponse:
    def __init__(self, status: int, body: str = "") -> None:
        self.status = status
        self.ok = status < 400
        self._body = body

    def text(self) -> str:
        return self._body


class _FakeRequest:
    def __init__(self, status: int) -> None:
        self._status = status

    def get(self, _url, **_kw):
        return _FakeResponse(self._status)


class _FakePage:
    """Stands in for a Playwright page: every year URL serves the given status."""

    def __init__(self, status: int, title: str, has_table: bool) -> None:
        self._status, self._title, self._has_table = status, title, has_table
        self.stash: str | None = None
        self.request = _FakeRequest(status)  # the sitemap fallback's GET

    def goto(self, url, **_kw):
        self.url = url
        return _FakeResponse(self._status)

    def wait_for_selector(self, _sel, **_kw):
        if not self._has_table:
            raise TimeoutError("Timeout 15000ms exceeded")

    def content(self) -> str:
        return "<html><table><tr><td>Received</td><td>Title</td></tr></table></html>"

    def title(self) -> str:
        return self._title

    def wait_for_timeout(self, _ms) -> None:
        pass

    def evaluate(self, js: str):
        self.stash = js

    def stashed(self) -> dict:
        """The dict _navigate stashed (a JSON string assigned to a JS global)."""
        return json.loads(json.loads(self.stash.split(" = ", 1)[1]))


def test_mo_all_year_pages_down_is_fetch_failure() -> None:
    """Dec 2026: every jobs.mo.gov/warn/YYYY page served Incapsula's 503
    "Technical Difficulties" page. That is a source outage (fetch_failed),
    not a parser break, and the error must say what the site returned."""
    from warn_v2.scrapers.states import mo

    # has_table=True: the outage page must not count as data even when it
    # happens to match the "table, .no-results, main" selector.
    page = _FakePage(503, "Technical Difficulties", has_table=True)
    get_scraper("MO")._navigate(page)
    with pytest.raises(ScrapeFailed, match=r"503 Technical Difficulties"):
        mo._envelope(page.stashed())


def test_mo_selector_miss_is_reported() -> None:
    from warn_v2.scrapers.states import mo

    page = _FakePage(200, "Some Redesign", has_table=False)
    get_scraper("MO")._navigate(page)
    with pytest.raises(ScrapeFailed, match=r"'Some Redesign' has no table/main"):
        mo._envelope(page.stashed())


def test_mo_envelope_keeps_loaded_pages() -> None:
    from warn_v2.scrapers.states import mo

    page = _FakePage(200, "WARN Notices", has_table=True)
    get_scraper("MO")._navigate(page)
    env = json.loads(mo._envelope(page.stashed()))
    assert len(env["pages"]) >= 8  # 2019..current year
    assert set(env) == {"pages"}


# --- Sitemap fallback (year listings down, Dec 2026) ------------------------

NOTICES_FIXTURE = FIXTURE.parent / "notices.json"


def test_mo_notice_pages_parse_like_the_year_table() -> None:
    """Rows built from /warn-notice/ pages must hash to the notice_ids the
    year-table parser already stored, or the fallback would duplicate them.
    The expected ids are the production rows for these two notices."""
    from warn_v2.pipeline.dedup import notice_id

    rows = get_scraper("MO").parse(NOTICES_FIXTURE.read_bytes())
    by_id = {notice_id(r): r for r in rows}
    aramark = by_id["6769c0184fd68718b80706f2d3d9c117"]
    assert aramark.employer == "Aramark"
    assert aramark.notice_date == date(2026, 9, 16)
    assert aramark.city == "Berkeley St. Charles"  # year table joins with spaces
    assert aramark.layoff_count == 69
    assert aramark.effective_date == date(2026, 11, 16)
    assert aramark.source_url == "https://jobs.mo.gov/warn-notice/aramark-0"

    fedex = by_id["69914a9fc1d6996c3db08218ec6227ad"]
    assert fedex.city == "Earth City"
    assert fedex.county == "St. Louis (county)"
    assert fedex.closure_type == "Closing"
    assert fedex.layoff_count == 75
    assert fedex.effective_date == date(2026, 9, 28)


def test_mo_notice_fallback_drops_notices_the_listing_hides() -> None:
    """jobs.mo.gov serves ~40 notice pages (mostly 2020) that its year listing
    never shows. One edited recently (sitemap lastmod) must not slip in."""
    rows = get_scraper("MO").parse(NOTICES_FIXTURE.read_bytes())
    assert sorted(r.employer for r in rows) == ["Aramark", "Federal Express Corporation"]


def test_mo_envelope_uses_notices_when_no_year_page_loaded() -> None:
    from warn_v2.scrapers.states import mo

    stash = {"pages": [], "notices": [{"url": "u", "lastmod": "x", "html": "h"}],
             "errors": ["2026: 503 Technical Difficulties"]}
    assert json.loads(mo._envelope(stash)) == {"pages": [], "notices": stash["notices"]}


def test_mo_all_down_reports_the_sitemap_failure_too() -> None:
    from warn_v2.scrapers.states import mo

    page = _FakePage(503, "Technical Difficulties", has_table=False)
    get_scraper("MO")._navigate(page)
    with pytest.raises(ScrapeFailed, match=r"sitemap: no <urlset> after 4 tries"):
        mo._envelope(page.stashed())


def test_mo_notices_fill_only_years_whose_listing_failed(mo_sample: bytes) -> None:
    """A partial outage: the listed year's table stays authoritative, and
    notice pages only add rows for years with no listing."""
    listed = json.loads(mo_sample)["pages"]  # the 2025 listing
    notices = json.loads(NOTICES_FIXTURE.read_bytes())["notices"]  # 2026 notices
    scraper = get_scraper("MO")

    both = scraper.parse(json.dumps({"pages": listed, "notices": notices}).encode())
    only_listing = scraper.parse(json.dumps({"pages": listed}).encode())
    added = {r.employer for r in both} - {r.employer for r in only_listing}
    assert added == {"Aramark", "Federal Express Corporation"}

    # Same notices, but 2026 is now a listed year: they add nothing.
    relabeled = [dict(listed[0], url="https://jobs.mo.gov/warn/2026")]
    rows = scraper.parse(json.dumps({"pages": relabeled, "notices": notices}).encode())
    assert len(rows) == len(only_listing)


def test_mo_notice_dates_skip_malformed_time() -> None:
    from warn_v2.scrapers.states import mo

    art = BeautifulSoup(
        '<article><div class="field field--name-field-dates">'
        '<time datetime="garbage">x</time><time>no attr</time>'
        '<time datetime="2026-09-28T12:00:00Z">ok</time></div></article>',
        "html.parser",
    )
    assert mo._notice_dates(art, "field-dates") == [date(2026, 9, 28)]


def test_mo_select_recent_notice_urls() -> None:
    from warn_v2.scrapers.states import mo

    xml = """<urlset>
     <url><loc>https://jobs.mo.gov/warn-notice/new-co</loc>
      <lastmod>2026-12-08T08:47:05-08:00</lastmod></url>
     <url><loc>https://jobs.mo.gov/warn-notice/old-co</loc>
      <lastmod>2022-01-18T13:42:05-08:00</lastmod></url>
     <url><loc>https://jobs.mo.gov/warn-notice/bad-date</loc>
      <lastmod>last tuesday</lastmod></url>
     <url><loc>https://jobs.mo.gov/job-centers/sedalia</loc>
      <lastmod>2026-12-01T00:00:00-08:00</lastmod></url>
    </urlset>"""
    got = mo._recent_notice_urls(xml, since=date(2025, 12, 20))
    assert got == [("https://jobs.mo.gov/warn-notice/new-co", "2026-12-08T08:47:05-08:00")]
