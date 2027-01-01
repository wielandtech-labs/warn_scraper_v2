"""OR historical backfill: the bundled HECC capture union.

Fixtures are real data:
  * hecc_capture_page.html — trimmed Wayback capture of the HECC list app
    (page=20&SortOrder=EstDate, 20250611180235): 10 dateless 1990s rows +
    10 dated rows, exercising the union build's dateless-drop path.
  * warn_v2/scrapers/data/or_archive.tar.gz — the real bundled union snapshot
    (461 dated master rows, 1989-2026).
"""
from __future__ import annotations

from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest

from warn_v2.db.models import Notice
from warn_v2.scrapers.base import ParseFailed
from warn_v2.scrapers.bundled import load_archive
from warn_v2.scrapers.states.or_ import (
    _ARCHIVE_TGZ,
    parse_hecc_list_page,
    parse_or_archive_csv,
)

FIXTURES = Path(__file__).resolve().parent.parent / "warn_v2" / "scrapers" / "fixtures" / "or"


@pytest.fixture
def capture_page() -> str:
    return (FIXTURES / "hecc_capture_page.html").read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# HECC list-page extraction (union regeneration tooling)
# ---------------------------------------------------------------------------

def test_capture_page_rows(capture_page: str) -> None:
    rows = parse_hecc_list_page(capture_page)
    assert len(rows) == 20
    dateless = [r for r in rows if not r["date"]]
    assert len(dateless) == 10  # 1990s-era rows: empty Notification Date cells
    cadre = next(r for r in rows if r["employer"] == "CADRE TECHNOLOGIES INC.")
    assert cadre["track"] == "0191"
    assert cadre["date"].startswith("11/24/1993")
    assert cadre["count"] == "50"
    assert cadre["city"] == "Beaverton"
    assert cadre["notice_path"] == "/Layoff/WARN/UploadIndex/191"


# ---------------------------------------------------------------------------
# Bundled union snapshot (the real committed artifact)
# ---------------------------------------------------------------------------

def test_bundled_union_snapshot() -> None:
    members = load_archive(_ARCHIVE_TGZ)
    assert [name for name, _ in members] == ["or_hecc_union.csv"]
    rows = parse_or_archive_csv(members[0][1])
    assert len(rows) == 461
    assert all(r.state == "OR" and r.employer and r.notice_date for r in rows)
    # Every row carries its HECC track number; tracks are unique (the union
    # key), spanning the full dated history.
    tracks = [r.extra["track_number"] for r in rows]
    assert len(set(tracks)) == len(tracks)
    years = sorted({r.notice_date.year for r in rows})
    assert years[0] == 1989 and years[-1] == 2026
    # 2009 (recession peak) is the largest pre-2020 year in the source.
    assert sum(1 for r in rows if r.notice_date.year == 2009) == 50
    # Dateless 1990s rows were dropped at build time — never bundled.
    salem = next(r for r in rows if r.extra["track_number"] == "1930")
    assert salem.employer == "Salem Hospital"
    assert salem.notice_date == date(2012, 6, 15)
    assert salem.layoff_count == 52
    assert salem.closure_type == "Permanent closure"
    assert salem.raw_notice_url == "https://ccwd.hecc.oregon.gov/Layoff/WARN/UploadIndex/1930"


def test_archive_csv_parse_failures() -> None:
    with pytest.raises(ParseFailed):
        parse_or_archive_csv(b"")


# ---------------------------------------------------------------------------
# Registry wiring
# ---------------------------------------------------------------------------

def test_or_backfill_end_to_end(db, monkeypatch) -> None:
    """`backfill-historical --state OR` needs no network: the state's Socrata
    dataset is private now, and fetching it failed the whole run (#566)."""
    from warn_v2.scripts import backfill_historical as bh

    def no_network(*args, **kwargs):
        raise httpx.ConnectError("no network")

    monkeypatch.setattr(httpx, "get", no_network)
    with patch.object(bh, "session_scope") as mock_scope:
        mock_scope.return_value.__enter__ = lambda _: db
        mock_scope.return_value.__exit__ = MagicMock(return_value=False)
        stats = bh.backfill_historical("OR")

    assert stats["years_attempted"] == 1
    # Four union pairs share (employer, date, city) across distinct tracks
    # (e.g. two Stanford's sites noticed the same day) and merge into one
    # notice each with summed counts before the upsert counts them — see
    # storage._merge_worksite_rows.
    assert stats["rows_seen"] == 461 - 4
    assert db.query(Notice).filter(Notice.state == "OR").count() == 461 - 4
