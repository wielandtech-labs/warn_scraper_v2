from collections import Counter
from datetime import date
from pathlib import Path

from warn_v2.closure import normalize_closure_category
from warn_v2.scrapers.registry import get_scraper

RAW = (Path(__file__).parent / "source.html").read_bytes()


def _category(row: object) -> str | None:
    return normalize_closure_category(row.closure_type)


def test_every_notice_has_a_category() -> None:
    rows = get_scraper("WA").parse(RAW)
    assert Counter(map(_category, rows)) == {"Layoff": 9, "Closure": 6}


def test_categories_are_the_states_own() -> None:
    rows = {(r.employer, r.notice_date): _category(r) for r in get_scraper("WA").parse(RAW)}
    assert rows["Starbucks", date(2026, 5, 15)] == "Layoff"
    assert rows["Starbucks", date(2026, 3, 27)] == "Closure"
    assert rows["Novanta Corporation", date(2026, 5, 7)] == "Closure"
