from pathlib import Path

import warn_v2
from warn_v2.scrapers.registry import get_scraper

RAW = (Path(__file__).parent / "source.xlsx").read_bytes()
INTACT = (Path(warn_v2.__file__).parent / "scrapers/fixtures/ri/sample.xlsx").read_bytes()


def _key(rows: list) -> list[tuple]:
    return [(r.employer, r.notice_date, r.effective_date, r.layoff_count, r.city) for r in rows]


def test_every_notice_is_recovered() -> None:
    rows = get_scraper("RI").parse(RAW)
    assert len(rows) == 122
    assert _key(rows) == _key(get_scraper("RI").parse(INTACT))


def test_cut_at_another_point() -> None:
    # Not in the agent's copy: cut inside the first entry of the zip's file list.
    raw = INTACT[: INTACT.index(b"PK\x01\x02") + 20]
    assert len(raw) < len(RAW)
    assert _key(get_scraper("RI").parse(raw)) == _key(get_scraper("RI").parse(INTACT))
