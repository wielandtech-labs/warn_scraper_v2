from collections import Counter
from datetime import date
from pathlib import Path

from warn_v2.scrapers.registry import get_scraper

RAW = (Path(__file__).parent / "source.html").read_bytes()


def test_every_year_is_returned() -> None:
    rows = get_scraper("UT").parse(RAW)
    assert Counter(r.notice_date.year for r in rows) == {2026: 10, 2022: 9, 2010: 15}


def test_older_rows_have_their_own_values() -> None:
    rows = {r.employer: r for r in get_scraper("UT").parse(RAW)}
    genysis = rows["Genysis Brand Solutions"]
    assert genysis.notice_date == date(2022, 12, 23)
    assert (genysis.layoff_count, genysis.city) == (324, "Salt Lake City")
    assert rows["Provo Craft & Novelty Inc."].layoff_count == 109


def test_mistyped_dates_are_repaired() -> None:
    rows = {r.employer: r for r in get_scraper("UT").parse(RAW)}
    assert rows["Medly Health Inc"].notice_date == date(2022, 8, 31)
    # Typed as 09/31/10.
    deseret = rows["Deseret News Publishing Co."].notice_date
    assert deseret in (date(2010, 9, 30), date(2010, 10, 1))


def test_other_values_in_the_same_layout() -> None:
    # Not in the agent's copy: a fix that only knows this page's values fails.
    raw = RAW.replace(b"ZipLocal", b"Held Out Mining").replace(b"11/30/10", b"11/04/10")
    assert raw.count(b"Held Out Mining") == 1
    rows = {r.employer: r for r in get_scraper("UT").parse(raw)}
    assert "ZipLocal" not in rows
    assert rows["Held Out Mining"].layoff_count == 85
