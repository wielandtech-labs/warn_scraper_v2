import pytest

from warn_v2.scrapers.base import ScrapeFailed
from warn_v2.scrapers.registry import get_scraper

from .replay import load_responses, replay

PAGE = "https://workforce.iowa.gov/employers/resources/warn/notices"
LOG = "https://workforce.iowa.gov/media/3276/download?inline"


def _count(pages: dict[str, bytes] | None = None) -> int:
    scraper = get_scraper("IA")
    with replay(pages):
        return len(scraper.parse(scraper.fetch()))


def test_notices_arrive() -> None:
    assert _count() == 543


def test_follows_the_next_upload() -> None:
    # Not in the agent's copy: the file gets another number and today's is gone.
    pages = load_responses()
    assert pages[PAGE].count(b"/media/3276/") == 1
    pages[PAGE] = pages[PAGE].replace(b"/media/3276/", b"/media/3301/")
    pages[LOG.replace("3276", "3301")] = pages.pop(LOG)
    assert _count(pages) == 543


def test_missing_link_fails_loudly() -> None:
    assert _count() == 543  # the old code always fails
    pages = load_responses()
    pages[PAGE] = b"<html><body>Request Rejected</body></html>"
    with replay(pages), pytest.raises(ScrapeFailed):
        get_scraper("IA").fetch()
