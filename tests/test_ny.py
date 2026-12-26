"""NY scraper tests against a fixture CSV from the Tableau Public dashboard."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from warn_v2.pipeline.validate import validate
from warn_v2.scrapers.base import ParseFailed, ScrapeFailed
from warn_v2.scrapers.registry import get_scraper
from warn_v2.scrapers.states.ny import _crosstab_download, _parse_address

FIXTURE = (
    Path(__file__).resolve().parent.parent
    / "warn_v2"
    / "scrapers"
    / "fixtures"
    / "ny"
    / "sample.csv"
)


@pytest.fixture
def ny_sample_csv() -> bytes:
    return FIXTURE.read_bytes()


# ---------------------------------------------------------------------------
# Core parsing
# ---------------------------------------------------------------------------

def test_ny_parses_all_rows(ny_sample_csv: bytes) -> None:
    scraper = get_scraper("NY")
    rows = scraper.parse(ny_sample_csv)
    assert len(rows) == 11


def test_ny_first_row_fields(ny_sample_csv: bytes) -> None:
    scraper = get_scraper("NY")
    rows = scraper.parse(ny_sample_csv)
    first = rows[0]

    assert first.state == "NY"
    assert first.employer == "Empire Foods Inc."
    assert first.notice_date == date(2026, 5, 15)
    assert first.effective_date == date(2026, 8, 1)
    assert first.layoff_count == 150
    assert first.closure_type == "Closure"
    assert first.city == "New York"
    assert first.zip == "10016"
    assert first.county == "New York"
    assert first.extra.get("layoff_type") == "Permanent"
    assert first.source_url == "https://dol.ny.gov/warn-dashboard"


def test_ny_passes_validation(ny_sample_csv: bytes) -> None:
    scraper = get_scraper("NY")
    rows = scraper.parse(ny_sample_csv)
    result = validate(scraper, rows)
    assert result.ok, result.reason


def test_ny_layoff_count_populated(ny_sample_csv: bytes) -> None:
    """New source provides layoff_count inline — no longer deferred to enrichment."""
    scraper = get_scraper("NY")
    rows = scraper.parse(ny_sample_csv)
    assert all(r.layoff_count is not None for r in rows)
    counts = [r.layoff_count for r in rows]
    assert max(counts) == 552  # Long Island Medical Center


def test_ny_multi_site_employer(ny_sample_csv: bytes) -> None:
    """An employer with multiple impacted sites produces one row per site."""
    scraper = get_scraper("NY")
    rows = scraper.parse(ny_sample_csv)
    cayuga = [r for r in rows if r.employer == "Cayuga Home for Children"]
    assert len(cayuga) == 2
    zips = {r.zip for r in cayuga}
    assert "13021" in zips


def test_ny_raises_on_missing_header(ny_sample_csv: bytes) -> None:
    scraper = get_scraper("NY")
    with pytest.raises(ParseFailed, match="missing expected columns"):
        scraper.parse(b"Col A,Col B\nfoo,bar\n")


def test_ny_raises_on_empty_csv() -> None:
    scraper = get_scraper("NY")
    with pytest.raises(ParseFailed, match="no header row"):
        scraper.parse(b"")


# ---------------------------------------------------------------------------
# Address parsing
# ---------------------------------------------------------------------------

def test_parse_address_double_space_separator() -> None:
    _addr, city, zip_ = _parse_address("1440 Broadway  New York City, NY, 10018")
    assert city == "New York City"
    assert zip_ == "10018"


def test_parse_address_standard() -> None:
    _addr, city, zip_ = _parse_address("420 Park Ave S  New York, NY, 10016")
    assert city == "New York"
    assert zip_ == "10016"


def test_parse_address_fallback_no_double_space() -> None:
    """Addresses without double-space separator fall back to last comma split."""
    _addr, city, zip_ = _parse_address("456 Johnson Avenue 420 Brooklyn, NY, 11237")
    assert city == "Brooklyn"
    assert zip_ == "11237"


def test_parse_address_empty() -> None:
    addr, city, zip_ = _parse_address("")
    assert addr is None
    assert city is None
    assert zip_ is None


def test_parse_address_full_address_preserved() -> None:
    raw = "33 Hudson Yards  New York, NY, 10001"
    addr, _, _ = _parse_address(raw)
    assert addr == raw


# ---------------------------------------------------------------------------
# Tableau crosstab export (UTF-16, tab-separated) — the format fetch() returns
# ---------------------------------------------------------------------------

def test_ny_parses_utf16_crosstab_export() -> None:
    raw = FIXTURE.with_name("crosstab_utf16.csv").read_bytes()
    assert raw[:2] == b"\xff\xfe"
    rows = get_scraper("NY").parse(raw)

    assert len(rows) == 5
    first = rows[0]
    assert first.employer == "Weil, Gotshal & Manges, LLP"
    assert first.notice_date == date(2026, 11, 6)
    assert first.effective_date == date(2027, 2, 4)
    assert first.layoff_count == 157
    assert first.closure_type == "Closure"
    assert first.city == "New York"
    assert first.zip == "10022"
    assert first.county == "New York"
    assert first.extra.get("layoff_type") == "Permanent"


# --- Tableau crosstab export (#492, #511): the .csv endpoint is gone, and the
# --- dialog preselects a pivoted sheet and defaults to Excel.


class _Thumb:
    def __init__(self, name: str, selected: bool) -> None:
        self.name, self.selected = name, selected

    def inner_text(self) -> str:
        return f" {self.name}\n"

    def get_attribute(self, _name: str) -> str:
        return "true" if self.selected else "false"

    def click(self) -> None:  # clicking toggles
        self.selected = not self.selected

    def wait_for(self, **_: object) -> None: ...


class _TableauPage:
    def __init__(self, sheets: dict[str, bool], path: Path) -> None:
        self.thumbs = [_Thumb(n, s) for n, s in sheets.items()]
        self.path = path
        self.format = "excel"
        self.exported: tuple[list[str], str] | None = None

    def click(self, selector: str, **_: object) -> None:
        if "export-crosstab" in selector:
            self.exported = ([t.name for t in self.thumbs if t.selected], self.format)

    def check(self, selector: str) -> None:
        assert "csv" in selector
        self.format = "csv"

    def locator(self, _selector: str):
        return SimpleNamespace(
            first=self.thumbs[0], count=lambda: len(self.thumbs), nth=self.thumbs.__getitem__
        )

    @contextmanager
    def expect_download(self, **_: object):
        yield SimpleNamespace(value=SimpleNamespace(path=lambda: self.path))


@pytest.mark.parametrize("target_selected", [False, True])
def test_ny_exports_only_the_flat_sheet_as_csv(target_selected: bool) -> None:
    export = FIXTURE.with_name("crosstab_utf16.csv")
    page = _TableauPage(
        {"Dash_Table": True, "A_Excel_Table": target_selected, "Map": False}, export
    )
    raw = _crosstab_download(page)
    assert page.exported == (["A_Excel_Table"], "csv")
    assert get_scraper("NY").parse(raw)


def test_ny_export_names_the_sheets_when_the_target_is_gone() -> None:
    page = _TableauPage({"Dash_Table": True, "Map": False}, FIXTURE)
    with pytest.raises(ScrapeFailed, match="Dash_Table"):
        _crosstab_download(page)
    assert page.exported is None
