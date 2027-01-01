from datetime import date

from warn_v2.scrapers.registry import get_scraper

from .replay import load_responses, replay

FOLDER = "https://kcc.ky.gov/WARN%20notices/WARN%20Notices%202026/"
ENTRY = (
    b'<entry><content type="application/xml"><m:properties><d:Name>%(n)s</d:Name>'
    b"<d:ServerRelativeUrl>/WARN notices/WARN Notices 2026/%(n)s</d:ServerRelativeUrl>"
    b'<d:TimeLastModified m:type="Edm.DateTime">%(t)s</d:TimeLastModified>'
    b"</m:properties></content></entry>"
)


def _rows(pages: dict[str, bytes] | None = None) -> dict:
    scraper = get_scraper("KY")
    with replay(pages):
        return {r.employer: r for r in scraper.parse(scraper.fetch())}


def test_current_notices_arrive() -> None:
    rows = _rows()
    assert rows["Falls City Logistics"].notice_date == date(2026, 12, 8)
    assert rows["Falls City Logistics"].layoff_count == 205
    assert rows["Pennyrile Foods"].notice_date == date(2026, 11, 24)


def test_next_file_with_another_kind_of_name() -> None:
    # Not in the agent's copy: a newer file whose name holds no date at all.
    pages = load_responses()
    (listing,) = [u for u in pages if "/_api/" in u]
    first = ENTRY % {b"n": b"Copy of WARN (1).csv", b"t": b"2026-12-11T14:00:00Z"}
    pages[listing] = pages[listing].replace(b"<entry>", first + b"<entry>", 1)
    body = pages[FOLDER + "WARN%20Report%2012092026.csv"]
    pages[FOLDER + "Copy%20of%20WARN%20(1).csv"] = body.replace(
        b"Falls City Logistics", b"Held Out Freight"
    )
    assert _rows(pages)["Held Out Freight"].notice_date == date(2026, 12, 8)
