from datetime import date

import pytest

from warn_v2.scrapers.base import ScrapeFailed
from warn_v2.scrapers.registry import get_scraper

from .replay import load_responses, replay

PAGE = "https://www.dws.state.nm.us/Rapid-Response"
NEW = "https://www.dws.nm.gov/Portals/0/2026_WARN.pdf"
MOVED = "https://www.dws.state.nm.us/files/rr/2026_WARN.pdf"


def _rows(pages: dict[str, bytes] | None = None) -> list:
    scraper = get_scraper("NM")
    with replay(pages):
        return scraper.parse(scraper.fetch())


def _check(rows: list) -> None:
    assert len(rows) == 5
    (endeavors,) = [r for r in rows if r.employer == "Endeavors"]
    assert endeavors.notice_date == date(2026, 10, 29)


def test_current_notices_arrive() -> None:
    _check(_rows())


def test_rows_say_where_to_find_the_notice() -> None:
    # The new PDF or the page that links it; not the out-of-date copy.
    assert {r.source_url for r in _rows()} <= {NEW, PAGE}


def test_follows_the_next_move() -> None:
    # Not in the agent's copy: the file moves again, to a relative link.
    pages = load_responses()
    pages[PAGE] = pages[PAGE].replace(NEW.encode(), b"/files/rr/2026_WARN.pdf")
    pages[MOVED] = pages.pop(NEW)
    _check(_rows(pages))


def test_no_usable_link_fails_loudly() -> None:
    pages = load_responses()
    pages[PAGE] = b"<html><body>Request Rejected</body></html>"
    with replay(pages), pytest.raises(ScrapeFailed):
        get_scraper("NM").fetch()
