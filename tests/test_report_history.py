"""Past report editions and the forecast record (warn_v2.reports.history)."""
from __future__ import annotations

import json
from datetime import date

import pytest
from fastapi.testclient import TestClient

from warn_v2.api.routes import reports as reports_mod
from warn_v2.db.models import Notice
from warn_v2.reports.history import (
    BACKFILL_DIR,
    PUBLISHED_DIR,
    REBUILT_DIR,
    archive_figures,
    archive_published,
    generated_on,
    month_status,
    parse_forecast,
    rebuilt_forecasts,
)

_OUTLOOK = """
## Monthly trend (last 12 months)

| Month | Notices | Workers affected | Same month last yr |
|---|---:|---:|---:|
| 2026-01 | 9 | 9 | 9 |

## Outlook — next 6 months (model estimate)

| Month | Notices (80% band) | Workers affected (80% band) |
|---|---:|---:|
| 2026-01 | 3 (1\u20135) | 1,000 (500\u20131,500) |
| 2026-02 | 3 (1\u20135) | 2,000 (1,500\u20132,500) |
| 2026-06 | 3 (0\u20135) | 1,000 (0\u20131,500) |
"""


def _md(day: str, body: str = "") -> str:
    return f"# Title\n\n_Generated {day} · windows_\n{body}"


@pytest.fixture
def client(tmp_path, monkeypatch: pytest.MonkeyPatch, db) -> TestClient:
    from warn_v2.api import app
    from warn_v2.api.deps import get_db

    published = tmp_path / "published"
    published.mkdir()
    monkeypatch.setattr(reports_mod, "_REPORTS_DIR", tmp_path / "volume")
    monkeypatch.setattr(reports_mod, "_PUBLISHED_DIR", published)
    monkeypatch.setattr(reports_mod, "_BACKFILL_DIR", tmp_path / "backfill")
    monkeypatch.setattr(reports_mod, "_REBUILT_DIR", tmp_path / "rebuilt")

    monkeypatch.setattr(reports_mod, "_today", lambda: date(2026, 4, 10))

    def _override():
        yield db

    app.dependency_overrides[get_db] = _override
    yield TestClient(app)
    app.dependency_overrides.clear()


def _three_editions(tmp_path) -> None:
    """One backfilled, one archived, one current."""
    old = tmp_path / "backfill" / "2026-01-05"
    old.mkdir(parents=True)
    (old / "US.md").write_text(_md("2026-01-05", _OUTLOOK), encoding="utf-8")
    current = tmp_path / "published" / "US.md"
    current.write_text(_md("2026-02-02"), encoding="utf-8")
    archive_published(tmp_path / "volume", tmp_path / "published")
    current.write_text(_md("2026-02-09"), encoding="utf-8")


def test_archive_keeps_replaced_reports_and_is_idempotent(tmp_path):
    published, volume = tmp_path / "published", tmp_path / "volume"
    published.mkdir()
    (published / "US.md").write_text(_md("2026-02-02"), encoding="utf-8")
    (published / "industry_31-33.md").write_text(_md("2026-02-02"), encoding="utf-8")
    assert archive_published(volume, published) == 2
    assert archive_published(volume, published) == 0

    (published / "US.md").write_text(_md("2026-02-09"), encoding="utf-8")
    assert archive_published(volume, published) == 1
    assert "2026-02-02" in (volume / "archive/2026-02-02/US.md").read_text(encoding="utf-8")
    assert "2026-02-09" in (volume / "archive/2026-02-09/US.md").read_text(encoding="utf-8")


def test_figures_are_kept_under_their_own_date(tmp_path):
    """forecasts.json keeps an older date when its last build failed."""
    (tmp_path / "payloads.json").write_text('{"as_of": "2026-02-09"}', encoding="utf-8")
    (tmp_path / "forecasts.json").write_text('{"as_of": "2026-02-02"}', encoding="utf-8")
    (tmp_path / "outlook.json").write_text("{truncated", encoding="utf-8")
    assert archive_figures(tmp_path) == 2
    assert archive_figures(tmp_path) == 0
    kept = sorted(str(p.relative_to(tmp_path)) for p in tmp_path.glob("archive/*/*"))
    assert kept == ["archive/2026-02-02/forecasts.json", "archive/2026-02-09/payloads.json"]


def test_editions_listed_newest_first_and_served_by_date(client, tmp_path):
    _three_editions(tmp_path)
    assert client.get("/api/reports/us/editions").json() == [
        "2026-02-09", "2026-02-02", "2026-01-05",
    ]
    assert "2026-02-09" in client.get("/api/reports/US").text
    for day in ("2026-01-05", "2026-02-02", "2026-02-09"):
        assert f"_Generated {day}" in client.get(f"/api/reports/US?on={day}").text
    assert client.get("/api/reports/US?on=2026-01-06").status_code == 404
    assert client.get("/api/reports/US?on=../../etc").status_code == 422
    assert client.get("/api/reports/ZZ/editions").status_code == 404


def test_industry_editions(client, tmp_path):
    path = tmp_path / "published" / "industry_31-33.md"
    path.write_text(_md("2026-02-02"), encoding="utf-8")
    archive_published(tmp_path / "volume", tmp_path / "published")
    path.write_text(_md("2026-02-09"), encoding="utf-8")
    base = "/api/reports/industries/31-33"
    assert client.get(f"{base}/editions").json() == ["2026-02-09", "2026-02-02"]
    assert "_Generated 2026-02-02" in client.get(f"{base}?on=2026-02-02").text
    assert client.get("/api/reports/industries/99/editions").status_code == 404


def test_forecast_record_scores_only_finished_months(client, tmp_path, db):
    _three_editions(tmp_path)
    for i, (state, day, layoffs) in enumerate(
        [
            ("CA", date(2026, 1, 3), 700),
            ("TX", date(2026, 1, 9), 400),
            ("CA", date(2026, 2, 3), 100),
            ("CA", date(2025, 12, 30), 9999),  # before the first estimate
        ]
    ):
        db.add(Notice(notice_id=f"h{i}", state=state, employer="E", notice_date=day,
                      layoff_count=layoffs))
    db.commit()

    body = client.get("/api/reports/US/forecast-record").json()
    # Editions without an Outlook table are left out.
    assert [e["published_on"] for e in body["editions"]] == ["2026-01-05"]
    jan, feb, jun = body["editions"][0]["points"]
    assert (jan["status"], jan["actual_layoff_total"], jan["layoffs_in_range"]) == (
        "settled", 1100, True)
    assert jan["actual_notice_count"] == 2
    # February ended 41 days before "today": shown, but not in the tally.
    assert (feb["status"], feb["actual_layoff_total"], feb["layoffs_in_range"]) == (
        "preliminary", 100, False)
    assert (jun["status"], jun["actual_layoff_total"], jun["layoffs_in_range"]) == (
        "pending", None, None)
    assert (body["settled"], body["in_range"]) == (1, 1)


def test_forecast_record_without_editions(client):
    body = client.get("/api/reports/US/forecast-record").json()
    assert (body["editions"], body["settled"]) == ([], 0)


def test_rebuilt_forecasts_are_compared_but_never_scored(client, tmp_path, db):
    point = {"month": "2026-01", "notices": 1, "notices_lo": 0, "notices_hi": 2,
             "layoffs": 100, "layoffs_lo": 50, "layoffs_hi": 150}
    for day in ("2026-01-05", "2026-01-12"):
        folder = tmp_path / "rebuilt" / day
        folder.mkdir(parents=True)
        (folder / "forecasts.json").write_text(
            json.dumps({"as_of": day, "jurisdictions": {"US": {"points": [point]}}})
        )
    db.add(Notice(notice_id="r1", state="CA", employer="E", notice_date=date(2026, 1, 3),
                  layoff_count=120))
    db.commit()

    body = client.get("/api/reports/US/forecast-record").json()
    assert [r["as_of"] for r in body["rebuilt"]] == ["2026-01-12", "2026-01-05"]
    check = body["rebuilt"][0]["points"][0]
    assert (check["status"], check["actual_layoff_total"], check["layoffs_in_range"]) == (
        "settled", 120, True)
    assert (body["editions"], body["settled"], body["in_range"]) == ([], 0, 0)
    assert client.get("/api/reports/US/editions").json() == []
    assert client.get("/api/reports/CA/forecast-record").json()["rebuilt"] == []


def test_shipped_rebuilt_figures_load():
    days = sorted(path.name for path in REBUILT_DIR.iterdir())
    assert [d.isoformat() for d in rebuilt_forecasts("US")] == days[::-1]
    for path in REBUILT_DIR.glob("*/*.json"):
        assert json.loads(path.read_text(encoding="utf-8"))["as_of"] == path.parent.name, path


@pytest.mark.parametrize(
    ("today", "status"),
    [
        (date(2026, 1, 31), "pending"),
        (date(2026, 2, 1), "preliminary"),
        (date(2026, 4, 1), "preliminary"),
        (date(2026, 4, 2), "settled"),
    ],
)
def test_month_status(today, status):
    assert month_status("2026-01", today) == status


def test_parse_forecast_reads_only_the_outlook_table():
    rows = parse_forecast(_md("2026-01-05", _OUTLOOK))
    assert [r.month for r in rows] == ["2026-01", "2026-02", "2026-06"]
    assert (rows[1].layoffs, rows[1].layoffs_lo, rows[1].layoffs_hi) == (2000, 1500, 2500)


def test_every_shipped_outlook_table_parses():
    """The reports are written by an agent; a table the parser can't read would
    silently drop out of the record."""
    files = [*PUBLISHED_DIR.glob("*.md"), *BACKFILL_DIR.glob("*/*.md")]
    for path in files:
        text = path.read_text(encoding="utf-8")
        assert len(parse_forecast(text)) == (6 if "\n## Outlook" in text else 0), path


def test_backfill_folders_match_the_reports_dates():
    for path in BACKFILL_DIR.glob("*/*.md"):
        day = generated_on(path.read_text(encoding="utf-8"))
        assert day is not None and day.isoformat() == path.parent.name, path
