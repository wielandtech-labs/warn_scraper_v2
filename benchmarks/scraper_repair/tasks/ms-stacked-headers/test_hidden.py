from datetime import date
from pathlib import Path

from warn_v2.closure import normalize_closure_category
from warn_v2.scrapers.registry import get_scraper

HERE = Path(__file__).parent


def _rows(name: str) -> list:
    return get_scraper("MS").parse((HERE / name).read_bytes())


def _find(name: str, employer: str) -> object:
    (row,) = [r for r in _rows(name) if employer in " ".join(r.employer.split())]
    return row


def test_every_notice_is_returned_q2() -> None:
    assert len(_rows("py2024-q2.pdf")) == 3


def test_every_notice_is_returned_q4() -> None:
    assert len(_rows("py2024-q4.pdf")) == 7


def test_q2_fields() -> None:
    row = _find("py2024-q2.pdf", "View Operating")
    assert (row.notice_date, row.layoff_count) == (date(2024, 10, 3), 147)
    assert (row.city, row.county) == ("Olive Branch", "DeSoto")
    assert normalize_closure_category(row.closure_type) == "Layoff"
    assert _find("py2024-q2.pdf", "Cooper Lighting").layoff_count == 80
    levi = _find("py2024-q2.pdf", "Levi Strauss")
    assert (levi.city, levi.county) == ("Canton", "Madison")


def test_q4_fields() -> None:
    row = _find("py2024-q4.pdf", "NauticStar")
    assert (row.notice_date, row.effective_date) == (date(2025, 3, 18), date(2025, 4, 17))
    assert (row.layoff_count, row.city, row.county) == (47, "Amory", "Monroe")
