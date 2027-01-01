import json
from datetime import date
from pathlib import Path

from warn_v2.closure import normalize_closure_category
from warn_v2.scrapers.states.pa import parse_pa_month

HERE = Path(__file__).parent


def _rows(month: int) -> dict:
    page = (HERE / f"2023-{month:02}.html").read_text()
    rows = parse_pa_month(json.dumps({"month": month, "html": page}).encode(), 2023)
    found = {" ".join(r.employer.split()): r for r in rows}
    assert len(found) == len(rows)
    return found


def test_only_employers_are_returned_april() -> None:
    rows = _rows(4)
    assert len(rows) == 9
    assert {"Lightning Source, LLC", "McKesson Corporation", "HVL, LLC"} <= set(rows)


def test_only_employers_are_returned_august() -> None:
    rows = _rows(8)
    assert len(rows) == 10
    assert not [name for name in rows if name.startswith(("Ending", "Beginning"))]


def test_the_rest_of_the_notice_is_kept() -> None:
    lightning = _rows(4)["Lightning Source, LLC"]
    assert lightning.layoff_count == 260
    assert normalize_closure_category(lightning.closure_type) == "Layoff"
    ames = _rows(8)["The AMES Companies"]
    assert ames.effective_date == date(2023, 10, 31)
    assert normalize_closure_category(ames.closure_type) == "Closure"
