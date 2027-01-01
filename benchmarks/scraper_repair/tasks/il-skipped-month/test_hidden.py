from datetime import date
from pathlib import Path

from warn_v2.scrapers.registry import get_scraper

from .replay import load_responses, replay

PAGE = "https://www.illinoisworknet.com/LayoffRecovery/Pages/ArchivedWARNReports.aspx"
FILES = "https://www.illinoisworknet.com/DownloadPrint/"
NOVEMBER = (Path(__file__).parent / "nov.xlsx").read_bytes()


def _fetch(pages: dict[str, bytes] | None = None) -> bytes:
    with replay(pages):
        return get_scraper("IL").fetch()


def test_fetch_returns_november() -> None:
    assert _fetch() == NOVEMBER


def test_november_notices_arrive() -> None:
    rows = get_scraper("IL").parse(_fetch())
    (ferrara,) = [r for r in rows if r.employer == "Ferrara Candy Company"]
    assert ferrara.notice_date == date(2026, 11, 5)
    assert (ferrara.layoff_count, ferrara.city) == (154, "Chicago")


def test_next_month_in_the_same_style() -> None:
    # Not in the agent's copy. Listed last, so page order can't be the answer.
    pages = load_responses()
    link = b'<a href="/_layouts/download.aspx?SourceUrl=/DownloadPrint/%s">x</a></body>'
    name = b"Dec_2026_Monthly_WARN_Report.xlsx"
    assert pages[PAGE].count(b"</body>") == 1
    pages[PAGE] = pages[PAGE].replace(b"</body>", link % name)
    pages[FILES + name.decode()] = b"december"
    assert _fetch(pages) == b"december"
