import json
from datetime import date
from pathlib import Path

from warn_v2.scrapers.registry import get_scraper

RAW = (Path(__file__).parent / "source.json").read_bytes()


def _find(name: str, raw: bytes = RAW) -> object:
    (row,) = [r for r in get_scraper("MI").parse(raw) if r.employer.startswith(name)]
    return row


def test_every_notice_is_returned() -> None:
    assert len(get_scraper("MI").parse(RAW)) == 18


def test_new_notices_are_complete() -> None:
    row = _find("AUTOKINITON")
    assert (row.effective_date, row.layoff_count) == (date(2027, 1, 18), 136)
    assert row.county == "Wayne"
    row = _find("Grand River Analytics")
    assert (row.effective_date, row.layoff_count) == (date(2027, 1, 29), 31)
    assert row.county == "Kent"


def test_a_date_inside_a_sentence() -> None:
    row = _find("Huron Shores Plastics")
    assert (row.effective_date, row.layoff_count) == (date(2027, 2, 1), 52)
    assert row.county == "Alpena"


def test_other_values_in_the_same_layout() -> None:
    # Not in the agent's copy.
    text = json.dumps(json.loads(RAW)).replace("Grand River Analytics", "Held Out Analytics")
    assert _find("Held Out Analytics", text.encode()).layoff_count == 31
