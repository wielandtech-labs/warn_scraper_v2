from datetime import date
from pathlib import Path

from warn_v2.pipeline.validate import validate
from warn_v2.scrapers.registry import get_scraper

RAW = (Path(__file__).parent / "source.pdf").read_bytes()


def _find(name: str) -> object:
    rows = get_scraper("LA").parse(RAW)
    (row,) = [r for r in rows if name in " ".join(r.employer.split()).replace("\u2019", "'")]
    return row


def test_every_notice_is_returned() -> None:
    scraper = get_scraper("LA")
    rows = scraper.parse(RAW)
    # One more notice has "Not specified" for a date. It may be kept without one.
    assert len([r for r in rows if r.notice_date]) == 23
    assert len(rows) <= 24
    assert validate(scraper, rows).ok


def test_first_row() -> None:
    row = _find("Dr. Reddy's Laboratories")
    assert (row.notice_date, row.layoff_count) == (date(2025, 1, 7), 107)
    assert row.effective_date == date(2025, 3, 14)
    assert (row.city, row.zip) == ("Shreveport", "71106")


def test_address_stays_out_of_the_name() -> None:
    row = _find("Boeing")
    assert (row.layoff_count, row.city, row.zip) == (89, "New Orleans", "70129")
    assert not any(c.isdigit() for c in row.employer)


def test_effective_date() -> None:
    assert _find("Cornerstone").effective_date == date(2025, 7, 31)
