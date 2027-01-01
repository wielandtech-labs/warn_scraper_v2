import io
from datetime import date, datetime
from pathlib import Path

import openpyxl

from warn_v2.scrapers.registry import get_scraper

from .replay import load_responses, replay

PAGE = "https://www.illinoisworknet.com/LayoffRecovery/Pages/ArchivedWARNReports.aspx"
FILES = "https://www.illinoisworknet.com/DownloadPrint/"
NOVEMBER = Path(__file__).parent / "2026-11.xlsx"


def _rows(pages: dict[str, bytes] | None = None) -> list:
    scraper = get_scraper("IL")
    with replay(pages):
        return scraper.parse(scraper.fetch())


def _december() -> bytes:
    """November's report with its dates moved on a month and one name changed."""
    book = openpyxl.load_workbook(NOVEMBER)
    for cell in (c for row in book.active.iter_rows() for c in row):
        if isinstance(cell.value, datetime) and (cell.value.year, cell.value.month) == (2026, 11):
            cell.value = cell.value.replace(month=12)
        elif cell.value == "Ferrara Candy Company":
            cell.value = "Held Out Candy"
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def test_november_notices_arrive() -> None:
    (ferrara,) = [r for r in _rows() if r.employer == "Ferrara Candy Company"]
    assert ferrara.notice_date == date(2026, 11, 5)
    assert (ferrara.layoff_count, ferrara.city) == (154, "Chicago")


def test_next_month_in_the_same_style() -> None:
    # Not in the agent's copy. Listed last, so page order can't be the answer.
    pages = load_responses()
    link = b'<a href="/_layouts/download.aspx?SourceUrl=/DownloadPrint/%s">x</a></body>'
    name = b"Dec_2026_Monthly_WARN_Report.xlsx"
    assert pages[PAGE].count(b"</body>") == 1
    pages[PAGE] = pages[PAGE].replace(b"</body>", link % name)
    pages[FILES + name.decode()] = _december()
    (row,) = [r for r in _rows(pages) if r.employer == "Held Out Candy"]
    assert row.notice_date == date(2026, 12, 5)
