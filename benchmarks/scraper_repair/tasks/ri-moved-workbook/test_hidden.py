from datetime import date

import pytest

from warn_v2.scrapers.base import ScrapeFailed
from warn_v2.scrapers.registry import get_scraper

from .replay import load_responses, replay

PAGE = "https://dlt.ri.gov/employers/worker-adjustment-and-retraining-notification-warn"
FILES = "https://dlt.ri.gov/sites/g/files/xkgbur571/files/"
NEW = FILES + "2026-10/Warn%20Report%20%281%29.xlsx"
OLD = FILES + "2025-06/Warn%20Report.xlsx"


def _dates(pages: dict[str, bytes] | None = None) -> set[date]:
    scraper = get_scraper("RI")
    with replay(pages):
        rows = scraper.parse(scraper.fetch())
    assert len(rows) >= 124
    return {r.notice_date for r in rows}


def test_current_notices_arrive() -> None:
    assert {date(2026, 10, 8), date(2026, 11, 18)} <= _dates()


def test_follows_the_next_upload() -> None:
    # Not in the agent's copy: uploaded again, under another month and name. The
    # address that is current today starts serving the out-of-date copy.
    pages = load_responses()
    link = b"files/2026-10/Warn%20Report%20%281%29.xlsx"
    assert pages[PAGE].count(link) == 1
    pages[PAGE] = pages[PAGE].replace(link, b"files/2026-12/Warn%20Report.xlsx")
    pages[FILES + "2026-12/Warn%20Report.xlsx"] = pages[NEW]
    pages[NEW] = pages[OLD]
    assert date(2026, 11, 18) in _dates(pages)


def test_no_workbook_link_fails_loudly() -> None:
    pages = load_responses()
    pages[PAGE] = b"<html><body>Request Rejected</body></html>"
    with replay(pages), pytest.raises(ScrapeFailed):
        get_scraper("RI").fetch()
