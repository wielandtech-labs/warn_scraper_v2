from datetime import date

from warn_v2.pipeline.validate import validate
from warn_v2.scrapers.registry import get_scraper

from .replay import load_responses, replay

PAGE = "https://cdle.colorado.gov/employers/layoff-separations/layoff-warn-list"
SHEETS = "https://docs.google.com/spreadsheets/d/"
NOW = "19jmo4Cwj933cmSBKV1t0zZ5O-2H5IpiLIhSH9MF8WF0"
NEXT = "1HeldOutSheetForTheSameYearAbCdEfGhIjKlMnOpQ"


def _rows(pages: dict[str, bytes] | None = None) -> list:
    scraper = get_scraper("CO")
    with replay(pages):
        rows = scraper.parse(scraper.fetch())
    assert validate(scraper, rows).ok
    return rows


def _found(rows: list) -> set[tuple]:
    return {(" ".join(r.employer.split()), r.notice_date, r.layoff_count) for r in rows}


def test_this_years_notices_arrive() -> None:
    assert ("TIAA", date(2026, 1, 2), 101) in _found(_rows())


def test_follows_a_replaced_sheet() -> None:
    # Not in the agent's copy: this year's list moves to a new spreadsheet.
    pages = load_responses()
    pages[PAGE] = pages[PAGE].replace(NOW.encode(), NEXT.encode())
    for url in [u for u in pages if NOW in u]:
        pages[url.replace(NOW, NEXT)] = pages[url].replace(b"TIAA", b"Held Out Annuity")
    assert ("Held Out Annuity", date(2026, 1, 2), 101) in _found(_rows(pages))
