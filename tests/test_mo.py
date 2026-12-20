from __future__ import annotations

import json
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
    def __init__(self, status: int) -> None:
        self.status = status


class _FakePage:
    """Stands in for a Playwright page: every year URL serves the given status."""

    def __init__(self, status: int, title: str, has_table: bool) -> None:
        self._status, self._title, self._has_table = status, title, has_table
        self.stash: str | None = None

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
