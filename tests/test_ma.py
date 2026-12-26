from __future__ import annotations

import sys
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from warn_v2.pipeline.validate import validate
from warn_v2.scrapers.base import ParseFailed
from warn_v2.scrapers.registry import get_scraper
from warn_v2.scrapers.states.ma import _discover_csv_links

FIXTURE = (
    Path(__file__).resolve().parent.parent
    / "warn_v2"
    / "scrapers"
    / "fixtures"
    / "ma"
    / "sample.json"
)


@pytest.fixture
def ma_sample() -> bytes:
    return FIXTURE.read_bytes()


def test_ma_parses_fixture(ma_sample: bytes) -> None:
    scraper = get_scraper("MA")
    rows = scraper.parse(ma_sample)
    assert len(rows) >= 5
    assert all(r.state == "MA" for r in rows)

    first = rows[0]
    assert first.employer
    assert first.notice_date is not None
    assert first.city is not None


def test_ma_layoff_counts_present(ma_sample: bytes) -> None:
    scraper = get_scraper("MA")
    rows = scraper.parse(ma_sample)
    with_count = [r for r in rows if r.layoff_count is not None]
    assert len(with_count) >= 5


def test_ma_validation_passes(ma_sample: bytes) -> None:
    scraper = get_scraper("MA")
    rows = scraper.parse(ma_sample)
    result = validate(scraper, rows)
    assert result.ok, result.reason


def test_ma_decode_csv_falls_back_to_cp1252() -> None:
    # A weekly file with an accented employer name encoded as Windows-1252
    # (byte 0xE9 for "é"), which utf-8-sig cannot decode. Regression for the
    # 2026-07 FY2027 file ("Labouré College of Healthcare, Inc.") whose single
    # cp1252 byte sank the entire download.
    from warn_v2.scrapers.states.ma import _decode_csv, _parse_csv

    csv_bytes = (
        "RECEIVED,EMPLOYER,CITY/TOWN,REGION,DATE(S) OF LAYOFFS,# EMPLOYEES IMPACTED\r\n"
        '7/1/2026,"Labouré College of Healthcare, Inc.","Milton, MA",'
        "Southeast,8/30/2026,65\r\n"
    ).encode("cp1252")

    rows = _parse_csv(_decode_csv(csv_bytes), "https://example/warn.csv")
    assert len(rows) == 1
    assert rows[0].employer == "Labouré College of Healthcare, Inc."
    assert rows[0].city == "Milton"


def test_ma_decode_csv_reads_utf8_bom() -> None:
    from warn_v2.scrapers.states.ma import _decode_csv

    assert _decode_csv("café".encode("utf-8-sig")) == "café"


def test_ma_raises_on_bad_input() -> None:
    scraper = get_scraper("MA")
    with pytest.raises(ParseFailed):
        scraper.parse(b"not valid json")


class _FakePage:
    """Minimal Playwright Page stub for _discover_csv_links.

    Yields no CSV anchor for the first ``empty_loads`` navigations (mimicking
    Akamai's bot-challenge page from a datacenter IP) and the real link
    afterwards.
    """

    def __init__(self, empty_loads: int) -> None:
        self.empty_loads = empty_loads
        self.goto_calls = 0

    def goto(self, url: str, **kwargs: object) -> None:
        self.goto_calls += 1

    def wait_for_selector(self, selector: str, **kwargs: object) -> None:
        if self.goto_calls <= self.empty_loads:
            raise TimeoutError("no anchor yet")

    def eval_on_selector_all(self, selector: str, script: str) -> list[str]:
        if self.goto_calls <= self.empty_loads:
            return []
        return ["https://www.mass.gov/files/csv/2026-06/WARN%20Report.csv"]


def test_ma_discover_retries_past_akamai_challenge() -> None:
    # First navigation returns the challenge page (no link); a reload clears it.
    page = _FakePage(empty_loads=1)
    urls = _discover_csv_links(page, attempts=3)
    assert urls == ["https://www.mass.gov/files/csv/2026-06/WARN%20Report.csv"]
    assert page.goto_calls == 2  # reloaded once before the link appeared


def test_ma_discover_returns_empty_after_exhausting_attempts() -> None:
    page = _FakePage(empty_loads=99)
    urls = _discover_csv_links(page, attempts=3)
    assert urls == []
    assert page.goto_calls == 3  # tried every attempt, then gave up


def test_ma_fetch_captures_the_csv_as_a_browser_download(monkeypatch, tmp_path) -> None:
    """Regression (1cc58af, 0acb306, da0f1c9): Akamai 403s the CSV for httpx and
    ctx.request; only a page navigation gets it, and that navigation *raises*
    "Download is starting" while the file arrives as a download."""
    csv_file = tmp_path / "warn.csv"
    csv_file.write_bytes(
        b"RECEIVED,EMPLOYER,CITY/TOWN,REGION,DATE(S) OF LAYOFFS,# EMPLOYEES IMPACTED\r\n"
        b"7/1/2026,Acme,Milton,Southeast,8/30/2026,65\r\n"
    )

    class Page(_FakePage):
        def goto(self, url: str, **kwargs: object) -> None:
            super().goto(url, **kwargs)
            if ".csv" in url:
                raise RuntimeError("Page.goto: Download is starting")

        @contextmanager
        def expect_download(self, **_: object):
            yield SimpleNamespace(value=SimpleNamespace(path=lambda: csv_file))

    # No ``request`` on the context: going back to ctx.request fails here.
    context = SimpleNamespace(new_page=lambda: Page(empty_loads=0))
    browser = SimpleNamespace(new_context=lambda **_: context, close=lambda: None)

    @contextmanager
    def sync_playwright():
        yield SimpleNamespace(chromium=SimpleNamespace(launch=lambda **_: browser))

    # CI installs no Playwright, so stand in for the module.
    api = ModuleType("playwright.sync_api")
    api.sync_playwright = sync_playwright  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "playwright", ModuleType("playwright"))
    monkeypatch.setitem(sys.modules, "playwright.sync_api", api)

    scraper = get_scraper("MA")
    rows = scraper.parse(scraper.fetch())
    assert [(r.employer, r.layoff_count) for r in rows] == [("Acme", 65)]
