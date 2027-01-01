from datetime import date
from pathlib import Path

import pytest

from warn_v2.pipeline.validate import validate
from warn_v2.scrapers.base import ParseFailed
from warn_v2.scrapers.registry import get_scraper

RAW = (Path(__file__).parent / "layoff-resources.html").read_bytes()
UCARE = "https://mn.gov/deed/assets/warn-2026-ucare_tcm1045-762701.pdf"


def _rows(raw: bytes = RAW) -> list:
    return get_scraper("MN").parse(raw)


def test_listed_notices_are_returned() -> None:
    rows = _rows()
    assert 28 <= len(rows) <= 31  # revised notices may be merged or kept
    assert {
        ("Newport Healthcare", date(2026, 9, 30)),
        ("Medtronic, Inc.", date(2026, 9, 25)),
        ("Heliene USA, Inc.", date(2026, 8, 5)),
        ("UCare", date(2026, 8, 3)),
        ("Estee Lauder Companies, Inc.", date(2026, 2, 24)),
    } <= {(r.employer, r.notice_date) for r in rows}
    assert validate(get_scraper("MN"), rows).ok


def test_each_notice_links_its_letter() -> None:
    (row,) = [r for r in _rows() if r.employer == "UCare"]
    assert UCARE in (row.raw_notice_url, row.source_url)


def test_other_values_in_the_same_layout() -> None:
    # Not in the agent's copy.
    assert RAW.count(b">UCare<") == 1
    rows = _rows(RAW.replace(b">UCare<", b">Held Out Health<"))
    (row,) = [r for r in rows if r.employer == "Held Out Health"]
    assert row.notice_date == date(2026, 8, 3)


def test_a_page_without_the_list_fails_loudly() -> None:
    assert _rows()  # the old code rejects the real page too
    with pytest.raises(ParseFailed):
        _rows(b"<html><head><title>Radware Captcha Page</title></head><body></body></html>")
