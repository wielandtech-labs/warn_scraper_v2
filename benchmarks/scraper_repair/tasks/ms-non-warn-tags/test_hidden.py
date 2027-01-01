from pathlib import Path

from warn_v2.scrapers.registry import get_scraper

RAW = (Path(__file__).parent / "source.pdf").read_bytes()


def test_the_same_notices_as_the_report_are_marked() -> None:
    rows = get_scraper("MS").parse(RAW)
    assert len(rows) == 7
    assert {" ".join(r.employer.split()) for r in rows if r.extra.get("non_warn")} == {
        "NOV Energy Products Services",
        "Birdsong Peanuts- Aberdeen",
        "New Way Trucks",
    }
