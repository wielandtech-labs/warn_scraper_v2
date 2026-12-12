"""WI live scraper — DWD layoff-notices year pages (static Drupal HTML).

Fixtures are the real 2026 (current-year, bare URL) and 2025 pages, saved
2026-12-12.
"""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import httpx
import pytest
import respx

from warn_v2.pipeline.dedup import notice_id
from warn_v2.pipeline.validate import validate
from warn_v2.scrapers.base import ParseFailed, ScrapeFailed
from warn_v2.scrapers.registry import get_scraper
from warn_v2.scrapers.states.wi import parse_wi_layoff_notices_html

FIXTURES = (
    Path(__file__).resolve().parent.parent / "warn_v2" / "scrapers" / "fixtures" / "wi"
)
CURRENT_URL = "https://dwd.wisconsin.gov/dislocatedworker/layoff-notices"
PREV_URL = "https://dwd.wisconsin.gov/dislocatedworker/layoff-notices/2025"


def _html(year: int) -> str:
    return (FIXTURES / f"layoff-notices-{year}.html").read_text(encoding="utf-8")


def _bundle(*pages: tuple[str, str]) -> bytes:
    return json.dumps({"pages": [{"url": u, "html": h} for u, h in pages]}).encode()


@pytest.fixture(scope="module")
def rows():
    raw = _bundle((CURRENT_URL, _html(2026)), (PREV_URL, _html(2025)))
    return get_scraper("WI").parse(raw)


def _find(rows, employer: str, **kw):
    hits = [
        r for r in rows
        if r.employer == employer and all(getattr(r, k) == v for k, v in kw.items())
    ]
    assert len(hits) == 1, f"{employer}: {len(hits)} rows"
    return hits[0]


def test_row_counts_per_page() -> None:
    rows_2026, _ = parse_wi_layoff_notices_html(_html(2026), CURRENT_URL)
    rows_2025, _ = parse_wi_layoff_notices_html(_html(2025), PREV_URL)
    assert len(rows_2026) == 65
    assert len(rows_2025) == 55
    assert {r.notice_date.year for r in rows_2026} == {2026}
    assert {r.notice_date.year for r in rows_2025} == {2025}


def test_known_row(rows) -> None:
    r = _find(rows, "Wantable, Inc.")
    assert r.state == "WI"
    assert r.notice_date == date(2026, 12, 9)
    assert r.effective_date == date(2027, 2, 9)
    assert r.layoff_count == 196
    assert r.city == "Milwaukee"
    assert r.county == "Milwaukee"
    assert r.closure_type == "CL"
    assert r.raw_notice_url == (
        "https://dwd.wisconsin.gov/sites/default/files/2026-12/2026120902.pdf"
    )
    assert r.source_url == CURRENT_URL
    assert r.extra == {
        "wda": "Milwaukee",
        "naics_description": "Clothing and Clothing Accessories Retailers",
        "notice_type_code": "CL",
    }


def test_notices_missing_from_frozen_sheet_are_parsed(rows) -> None:
    """The Google Sheet froze at 2026-11-05; these were filed after it."""
    expected = {
        ("Wantable, Inc.", date(2026, 12, 9), 196),
        ("PyraMax Bank (North Shore Bank)", date(2026, 12, 9), 29),
        ("The Catalight Foundation", date(2026, 12, 5), 2),
        ("Quad/Graphics Commercial & Specialty, LLC", date(2026, 11, 17), 48),
        ("Triple Canopy, Inc.", date(2026, 11, 16), 97),
        ("Associated Spring US, LLC", date(2026, 11, 13), 42),
        ("Colony Brands, Inc.", date(2026, 11, 6), 82),
    }
    got = {(r.employer, r.notice_date, r.layoff_count) for r in rows}
    assert expected <= got


def test_footnotes_stripped_from_company(rows) -> None:
    r = _find(rows, "TJ Hale")
    assert r.notice_date == date(2026, 2, 25)
    for r in rows:
        assert "*" not in r.employer, r.employer
        assert "<" not in r.employer and "&amp;" not in r.employer, r.employer


def test_amendment_rows_are_not_new_notices(rows) -> None:
    """'UPDATE n - X' and 'X - Revision n' rows amend an existing notice."""
    for r in rows:
        assert not r.employer.upper().startswith("UPDATE"), r.employer
        assert "Revision" not in r.employer, r.employer
    # Artisans has UPDATE 1 and UPDATE 2 rows; only the original notice stays.
    assert len([r for r in rows if r.employer == "Artisans Inc."]) == 1


def test_has_updates_flag(rows) -> None:
    assert _find(rows, "Artisans Inc.").extra["has_updates"] == "Y"
    # Amendment spelled "Unity Point Health" still flags "UnityPoint Health".
    assert _find(rows, "UnityPoint Health", notice_date=date(2026, 4, 20)).extra[
        "has_updates"
    ] == "Y"
    # 2025 notice amended from the "Updates to Previously Filed" table.
    assert _find(rows, "Wausau Equipment Company, LLC").extra["has_updates"] == "Y"
    assert "has_updates" not in _find(rows, "Wantable, Inc.").extra


def test_unknown_counts_and_dates(rows) -> None:
    r = _find(rows, "Ahlstrom Mosinee LLC")  # Affected Workers "TBD"
    assert r.layoff_count is None
    r = _find(rows, "Colony Brands, Inc.")  # Layoff Begin Date "Unknown"
    assert r.effective_date is None


def test_multi_site_notice_rows_keep_distinct_ids(rows) -> None:
    daybreak = [r for r in rows if r.employer == "Daybreak Foods, Inc."]
    assert {r.city for r in daybreak} == {"Palmyra", "Whitewater"}
    assert len({notice_id(r) for r in daybreak}) == 2


def test_validation_passes(rows) -> None:
    scraper = get_scraper("WI")
    result = validate(scraper, rows)
    assert result.ok, result.reason


def test_parse_raises_on_bad_bundle() -> None:
    scraper = get_scraper("WI")
    with pytest.raises(ParseFailed):
        scraper.parse(b"this is not json {{{")
    with pytest.raises(ParseFailed):
        scraper.parse(_bundle())


def test_parse_raises_without_notice_table() -> None:
    with pytest.raises(ParseFailed):
        get_scraper("WI").parse(_bundle((CURRENT_URL, "<html><p>moved</p></html>")))


def test_empty_new_year_page_is_not_a_failure() -> None:
    """Early January: the new year's page may have no notice tables yet."""
    empty = (
        "<html><head><title>2027 Layoff Notices and Updates Filed with DWD"
        "</title></head><body><p>No notices yet.</p></body></html>"
    )
    rows = get_scraper("WI").parse(
        _bundle((CURRENT_URL, empty), (PREV_URL, _html(2026)))
    )
    assert len(rows) == 65


@respx.mock
def test_fetch_bundles_current_and_previous_year() -> None:
    respx.get(CURRENT_URL).mock(return_value=httpx.Response(200, text=_html(2026)))
    respx.get(PREV_URL).mock(return_value=httpx.Response(200, text=_html(2025)))
    raw = get_scraper("WI").fetch()
    pages = json.loads(raw)["pages"]
    assert [p["url"] for p in pages] == [CURRENT_URL, PREV_URL]
    assert len(get_scraper("WI").parse(raw)) == 120


@respx.mock
def test_fetch_tolerates_missing_previous_year() -> None:
    respx.get(CURRENT_URL).mock(return_value=httpx.Response(200, text=_html(2026)))
    respx.get(PREV_URL).mock(return_value=httpx.Response(404))
    pages = json.loads(get_scraper("WI").fetch())["pages"]
    assert [p["url"] for p in pages] == [CURRENT_URL]


@respx.mock
def test_fetch_raises_on_current_page_error() -> None:
    respx.get(CURRENT_URL).mock(return_value=httpx.Response(403))
    with pytest.raises(ScrapeFailed):
        get_scraper("WI").fetch()
