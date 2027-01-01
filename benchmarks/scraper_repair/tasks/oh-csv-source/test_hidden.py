from datetime import date
from pathlib import Path

import pytest

from warn_v2.pipeline.validate import validate
from warn_v2.scrapers.base import ParseFailed
from warn_v2.scrapers.registry import get_scraper

RAW = (Path(__file__).parent / "source.csv").read_bytes()


def test_every_notice_is_returned() -> None:
    scraper = get_scraper("OH")
    rows = scraper.parse(RAW)
    assert len(rows) == 53
    assert validate(scraper, rows).ok


def test_fields() -> None:
    rows = {r.employer: r for r in get_scraper("OH").parse(RAW)}
    row = rows["Advanced Specialty Hospitals of Toledo"]
    assert row.notice_date == date(2026, 4, 9)
    assert row.effective_date == date(2026, 6, 8)
    assert row.layoff_count == 116
    assert (row.city, row.county) == ("Toledo", "Lucas")
    assert row.closure_type == "Closure"
    assert row.raw_notice_url.startswith("https://dam.assets.ohio.gov/")
    assert row.raw_notice_url.endswith(".pdf")


def test_date_range_uses_the_first_date() -> None:
    rows = {r.employer: r for r in get_scraper("OH").parse(RAW)}
    assert rows["A.O. Smith Corporation"].effective_date == date(2026, 8, 24)


def test_other_rows_in_the_same_layout() -> None:
    # Not in the agent's copy: new rows under the file's own first three lines.
    head = b"\n".join(RAW.replace(b"\r\n", b"\n").split(b"\n")[:3])
    raw = head + b"".join(
        b'\n"Held Out, Inc. %d",7/%d/2026,https://example.com/%d.pdf,Lima/Allen,Layoff,%d,'
        b"9/1/2026,(419) 555-0100,N" % (i, i, i, 40 + i)
        for i in range(1, 7)
    )
    rows = get_scraper("OH").parse(raw)
    assert [r.employer for r in rows] == [f"Held Out, Inc. {i}" for i in range(1, 7)]
    assert [r.layoff_count for r in rows] == [41, 42, 43, 44, 45, 46]
    assert rows[5].raw_notice_url == "https://example.com/6.pdf"


def test_still_rejects_the_wrong_file() -> None:
    # Fails on the old code only because the CSV itself is rejected first.
    assert get_scraper("OH").parse(RAW)
    with pytest.raises(ParseFailed):
        get_scraper("OH").parse(b"<html><body>Service unavailable</body></html>")
