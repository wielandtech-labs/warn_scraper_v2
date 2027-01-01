from datetime import date

import pytest

from warn_v2.scrapers.base import ScrapeFailed
from warn_v2.scrapers.registry import get_scraper

from .replay import load_responses, replay

FOLDER = "https://edd.ca.gov/siteassets/files/jobs_and_training/warn/"
NEW = FOLDER + "warn_report1.xlsx"
OLD = "https://edd.ca.gov/Jobs_and_Training/warn/WARN_Report.xlsx"


def _rows(pages: dict[str, bytes] | None = None) -> list:
    scraper = get_scraper("CA")
    with replay(pages):
        return scraper.parse(scraper.fetch())


def test_current_notices_arrive() -> None:
    dates = [r.notice_date for r in _rows()]
    assert sum(d >= date(2026, 7, 1) for d in dates) == 12


def test_follows_the_next_rename() -> None:
    # Not in the agent's copy: the file is renamed again, and the address that is
    # current today starts serving the out-of-date copy.
    pages = load_responses()
    for url, body in pages.items():
        pages[url] = body.replace(b"warn/warn_report1.xlsx", b"warn/warn_report_26-27.xlsx")
    pages[FOLDER + "warn_report_26-27.xlsx"] = pages[NEW]
    pages[NEW] = pages[OLD]
    assert max(r.notice_date for r in _rows(pages)) >= date(2026, 7, 1)


def test_no_report_link_fails_loudly() -> None:
    pages = load_responses()
    for url in pages:
        if not url.endswith(".xlsx"):
            pages[url] = b"<html><body>Request Rejected</body></html>"
    with replay(pages), pytest.raises(ScrapeFailed):
        get_scraper("CA").fetch()
