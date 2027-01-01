from collections import Counter
from pathlib import Path

from warn_v2.closure import normalize_closure_category
from warn_v2.scrapers.registry import get_scraper

RAW = (Path(__file__).parent / "source.html").read_bytes()


def _categories() -> list[tuple[str, str | None]]:
    rows = get_scraper("NC").parse(RAW)
    return [(r.employer, normalize_closure_category(r.closure_type)) for r in rows]


def test_every_notice_has_a_category() -> None:
    assert Counter(c for _, c in _categories()) == {"Closure": 23, "Layoff": 18}


def test_categories_are_the_states_own() -> None:
    found = _categories()
    assert {c for e, c in found if e == "Avelo Airlines, Inc."} == {"Closure"}
    assert ("SMBC MANUBANK", "Layoff") in found
