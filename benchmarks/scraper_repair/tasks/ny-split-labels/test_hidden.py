from datetime import date
from pathlib import Path

from warn_v2.scrapers.states.ny import parse_ny_detail

RAW = (Path(__file__).parent / "details-2771.html").read_bytes()
URL = (
    "https://web.archive.org/web/20110102052247id_/"
    "http://www.labor.ny.gov/app/warn/details.asp?id=2771"
)


def test_the_notice_is_returned() -> None:
    (row,) = parse_ny_detail(RAW, URL)
    assert row.employer == "Angelica Textile Services, Inc."
    assert (row.notice_date, row.effective_date) == (date(2010, 6, 17), date(2010, 9, 16))
    assert row.layoff_count == 93


def test_every_field_is_filled() -> None:
    (row,) = parse_ny_detail(RAW, URL)
    assert (row.city, row.zip, row.county) == ("Ballston Spa", "12020", "Saratoga")
    assert row.closure_type == "Plant Closing"
    assert row.extra["control_number"] == "2009-0335"


def test_other_values_in_the_same_layout() -> None:
    # Not in the agent's copy.
    raw = RAW.replace(b"Angelica Textile Services", b"Held Out Linen")
    assert raw != RAW
    (row,) = parse_ny_detail(raw, URL)
    assert row.employer == "Held Out Linen, Inc."
