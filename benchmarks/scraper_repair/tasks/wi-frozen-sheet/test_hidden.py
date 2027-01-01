from datetime import date

from warn_v2.closure import normalize_closure_category
from warn_v2.scrapers.registry import get_scraper

from .replay import replay


def _rows() -> list:
    scraper = get_scraper("WI")
    with replay():
        return scraper.parse(scraper.fetch())


def test_current_notices_arrive() -> None:
    found = {(r.employer, r.notice_date, r.layoff_count) for r in _rows()}
    assert {
        ("Wantable, Inc.", date(2026, 12, 9), 196),
        ("Quad/Graphics Commercial & Specialty, LLC", date(2026, 11, 17), 48),
        ("Triple Canopy, Inc.", date(2026, 11, 16), 97),
        ("Associated Spring US, LLC", date(2026, 11, 13), 42),
        ("Colony Brands, Inc.", date(2026, 11, 6), 82),
    } <= found


def test_fields_are_filled() -> None:
    (row,) = [r for r in _rows() if r.employer == "Wantable, Inc."]
    assert (row.city, row.county) == ("Milwaukee", "Milwaukee")
    assert normalize_closure_category(row.closure_type) == "Closure"


def test_footnotes_stay_out_of_the_name() -> None:
    rows = _rows()
    assert any(r.notice_date == date(2026, 12, 9) for r in rows)
    assert not [r.employer for r in rows if "*" in r.employer or "<" in r.employer]


def test_the_whole_year_is_there() -> None:
    dates = [r.notice_date for r in _rows()]
    assert sum(d.year == 2026 for d in dates) >= 60
    assert date(2026, 2, 25) in dates
