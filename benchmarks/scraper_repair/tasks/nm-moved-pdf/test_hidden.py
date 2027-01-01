from datetime import date
from pathlib import Path

import pytest

from warn_v2.scrapers.base import ScrapeFailed
from warn_v2.scrapers.registry import get_scraper

from .replay import load_responses, replay

PAGE = "https://www.dws.state.nm.us/Rapid-Response"
NEW = "https://www.dws.nm.gov/Portals/0/2026_WARN.pdf"
CURRENT = (Path(__file__).parent / "current.pdf").read_bytes()


def test_fetch_returns_the_current_file() -> None:
    with replay():
        raw = get_scraper("NM").fetch()
    assert raw == CURRENT


def test_rows_name_the_address_they_came_from() -> None:
    scraper = get_scraper("NM")
    with replay():
        rows = scraper.parse(scraper.fetch())
    assert len(rows) == 5
    assert {r.source_url for r in rows} == {NEW}
    (endeavors,) = [r for r in rows if r.employer == "Endeavors"]
    assert endeavors.notice_date == date(2026, 10, 29)


def test_follows_the_next_move() -> None:
    # Not in the agent's copy: the file moves again, to a relative link.
    pages = load_responses()
    pages[PAGE] = pages[PAGE].replace(NEW.encode(), b"/files/rr/2026_WARN.pdf")
    moved = "https://www.dws.state.nm.us/files/rr/2026_WARN.pdf"
    pages[moved] = pages.pop(NEW)
    scraper = get_scraper("NM")
    with replay(pages):
        rows = scraper.parse(scraper.fetch())
    assert {r.source_url for r in rows} == {moved}


def test_no_usable_link_fails_loudly() -> None:
    pages = load_responses()
    pages[PAGE] = b"<html><body>Request Rejected</body></html>"
    with replay(pages), pytest.raises(ScrapeFailed):
        get_scraper("NM").fetch()
