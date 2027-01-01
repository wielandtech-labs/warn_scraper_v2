from datetime import date

from warn_v2.scrapers.registry import get_scraper

from .replay import replay


def _rows() -> dict:
    scraper = get_scraper("OR")
    with replay():
        rows = scraper.parse(scraper.fetch())
    tracks = {r.extra["track_number"]: r for r in rows}
    assert len(tracks) == len(rows)
    return tracks


def test_every_listed_notice_is_returned_once() -> None:
    assert len(_rows()) == 40


def test_newest_notice_arrives() -> None:
    row = _rows()["9637"]
    assert row.employer == "Rainforest Routes, LLC"
    assert row.notice_date == date(2026, 10, 6)


def test_known_counties_are_kept_and_others_not_guessed() -> None:
    rows = _rows()
    assert rows["9299"].county == "Multnomah"
    assert not rows["9637"].county
