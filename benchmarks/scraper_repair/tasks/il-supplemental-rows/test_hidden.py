from datetime import date
from pathlib import Path

from warn_v2.scrapers.registry import get_scraper

RAW = (Path(__file__).parent / "source.xlsx").read_bytes()


def _found() -> set[tuple]:
    rows = get_scraper("IL").parse(RAW)
    return {(r.employer.split(" (")[0].strip(), r.notice_date, r.layoff_count) for r in rows}


def test_added_layoffs_carry_the_date_they_were_added() -> None:
    nov10 = date(2026, 11, 10)
    assert {
        ("Heartland Human Care Services", nov10, 121),
        ("Heartland Human Care Services", nov10, 3),
        ("Heartland Human Care Services", nov10, 11),
        ("Heartland Human Care Services", nov10, 7),
        ("Volante of Arlington Heights", date(2026, 11, 12), 4),
        ("UnityPoint Health", date(2026, 8, 6), 50),
        ("SMBC MANUBANK", date(2026, 6, 4), 1),
        ("LGSTX Services, Inc.", date(2026, 6, 2), 215),
    } <= _found()


def test_first_notices_are_kept_and_old_dates_gone() -> None:
    found = _found()
    nov10 = date(2026, 11, 10)
    assert ("Ferrara Candy Company", date(2026, 11, 5), 154) in found
    assert {("Heartland Human Care Services", nov10, n) for n in (14, 1)} <= found
    assert ("Heartland Human Care Services", date(2026, 2, 17), 121) not in found
    assert ("UnityPoint Health", date(2026, 5, 1), 50) not in found


def test_fields_come_from_the_right_columns() -> None:
    (row,) = [r for r in get_scraper("IL").parse(RAW) if r.employer.startswith("LGSTX")]
    assert (row.city, row.zip, row.county) == ("Aurora", "60502", "DuPage")
