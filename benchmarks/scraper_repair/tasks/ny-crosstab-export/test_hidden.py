from datetime import date
from pathlib import Path

from warn_v2.scrapers.registry import get_scraper

RAW = (Path(__file__).parent / "source.csv").read_bytes()


def test_every_notice_is_returned() -> None:
    assert len(get_scraper("NY").parse(RAW)) == 5


def test_fields() -> None:
    rows = {r.employer: r for r in get_scraper("NY").parse(RAW)}
    row = rows["Weil, Gotshal & Manges, LLP"]
    assert row.notice_date == date(2026, 11, 6)
    assert row.effective_date == date(2027, 2, 4)
    assert row.layoff_count == 157
    assert row.closure_type == "Closure"
    assert (row.location_city or row.city, row.zip, row.county) == (
        "New York", "10022", "New York"
    )
    assert row.extra["layoff_type"] == "Permanent"


def test_other_values_in_the_same_layout() -> None:
    # Not in the agent's copy.
    text = RAW.decode("utf-16")
    assert "Weil, Gotshal & Manges, LLP" in text
    raw = text.replace("Weil, Gotshal & Manges, LLP", "Held Out, LLP").encode("utf-16")
    assert "Held Out, LLP" in {r.employer for r in get_scraper("NY").parse(raw)}
