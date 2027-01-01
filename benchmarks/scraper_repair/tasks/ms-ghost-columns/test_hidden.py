from datetime import date
from pathlib import Path

from warn_v2.pipeline.validate import validate
from warn_v2.scrapers.registry import get_scraper

RAW = (Path(__file__).parent / "source.pdf").read_bytes()


def test_every_notice_is_returned() -> None:
    scraper = get_scraper("MS")
    rows = scraper.parse(RAW)
    assert sorted(r.layoff_count for r in rows) == [52, 59, 60, 86, 425, 441]
    assert validate(scraper, rows).ok


def test_missing_notice_has_its_own_values() -> None:
    (row,) = [r for r in get_scraper("MS").parse(RAW) if r.layoff_count == 86]
    assert " ".join(row.employer.split()) == "Leggett & Platt Flooring Products"
    assert (row.city, row.county) == ("Houston", "Chickasaw")
    assert row.notice_date == date(2026, 5, 11)
    assert row.effective_date == date(2026, 6, 11)
