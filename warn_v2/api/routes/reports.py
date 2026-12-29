"""Routes: /reports — economic sentiment markdown (states, national, industries).

Two sources:
- The markdown reports are written by the /layoff-sentiment Claude Code skill
  and committed to warn_v2/reports/published/, so they ship inside the image.
- The JSON files (industries.json, forecasts.json, payloads.json) are written
  by `warn-v2 sentiment-report` (weekly CronJob) to the shared reports volume.
  The same job keeps past editions of the markdown there (reports/history.py).

Public, like /stats — everything here is aggregated public WARN data.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import UTC, date, datetime
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, ValidationError
from sqlalchemy.orm import Session

from warn_v2.api.deps import get_db
from warn_v2.companies.naics import SECTOR_NAME
from warn_v2.outlook.build import OUTLOOK_JSON
from warn_v2.reports.aggregate import NATIONAL_CODE, NATIONAL_NAME, _monthly_series
from warn_v2.reports.forecast import FORECASTS_JSON
from warn_v2.reports.generate import INDUSTRIES_JSON, PAYLOADS_JSON
from warn_v2.reports.history import (
    BACKFILL_DIR,
    PUBLISHED_DIR,
    REBUILT_DIR,
    SETTLED_AFTER_DAYS,
    Estimate,
    editions,
    generated_on,
    month_status,
    parse_forecast,
    rebuilt_forecasts,
)
from warn_v2.states import STATE_NAMES

log = logging.getLogger(__name__)

router = APIRouter(prefix="/reports", tags=["reports"])

_REPORTS_DIR = Path(os.getenv("REPORTS_DIR", "/var/reports"))
_PUBLISHED_DIR = PUBLISHED_DIR
_BACKFILL_DIR = BACKFILL_DIR
_REBUILT_DIR = REBUILT_DIR

# The report surface is the state list plus the national roll-up. "US" stays
# out of STATE_NAMES itself — that dict feeds the sitemap/state pages.
_REPORT_NAMES: dict[str, str] = {NATIONAL_CODE: NATIONAL_NAME, **STATE_NAMES}


class ReportInfo(BaseModel):
    state: str
    state_name: str
    generated_at: datetime  # the report's "_Generated" date


class IndustryScorecard(BaseModel):
    sector: str
    sector_name: str
    score: int | None  # 0-100, higher = healthier; None below MIN_NOTICES
    grade: str  # A-F or "N/A"
    cur_layoffs: int
    prior_layoffs: int
    cur_notices: int
    delta_pct: float | None
    generated_at: datetime  # industries.json mtime


class ForecastPointOut(BaseModel):
    month: str
    notice_count: int
    notice_count_lo: int
    notice_count_hi: int
    layoff_total: int
    layoff_total_lo: int
    layoff_total_hi: int


class ForecastOut(BaseModel):
    state: str
    model: str  # "ets-seasonal" | "ets-trend" | "ets-level"
    history_months: int
    last_history_month: str
    generated_at: datetime  # forecasts.json mtime
    points: list[ForecastPointOut]


class EstimateCheck(ForecastPointOut):
    """One published estimate next to what was then recorded. The actuals are
    today's counts; None while the month is still running."""

    status: str  # "pending" | "preliminary" | "settled"
    actual_notice_count: int | None
    actual_layoff_total: int | None
    layoffs_in_range: bool | None


class ForecastEdition(BaseModel):
    published_on: date
    points: list[EstimateCheck]


class RebuiltForecast(BaseModel):
    as_of: date
    points: list[EstimateCheck]


class ForecastRecord(BaseModel):
    state: str
    settled_after_days: int
    # Settled job-loss estimates over all editions, and how many of them fell
    # inside their 80% range.
    settled: int
    in_range: int
    editions: list[ForecastEdition]  # newest first
    # Weekly forecasts recomputed from database backups. They were in no
    # published report, so they stay out of the tally above. Newest first.
    rebuilt: list[RebuiltForecast]


def _today() -> date:  # patched in tests
    return date.today()


def _generated_at(path: Path) -> datetime:
    """The date in the report's "_Generated" line; mtime if it has none."""
    day = generated_on(path.read_text(encoding="utf-8"))
    if day is not None:
        return datetime(day.year, day.month, day.day, tzinfo=UTC)
    return datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)


def _markdown(path: Path) -> Response:
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Report not available")
    return Response(
        path.read_text(encoding="utf-8"), media_type="text/markdown; charset=utf-8"
    )


def _editions(name: str) -> dict[date, Path]:
    return editions(
        name,
        reports_dir=_REPORTS_DIR,
        published_dir=_PUBLISHED_DIR,
        backfill_dir=_BACKFILL_DIR,
    )


def _report(name: str, on: date | None) -> Response:
    """One report file: the current edition, or the one published on `on`."""
    if on is None:
        return _markdown(_PUBLISHED_DIR / name)
    path = _editions(name).get(on)
    if path is None:
        raise HTTPException(status_code=404, detail="Report not available")
    return _markdown(path)


@router.get("", response_model=list[ReportInfo])
def list_reports() -> list[ReportInfo]:
    """Jurisdictions with an available report (states + US)."""
    if not _PUBLISHED_DIR.is_dir():
        return []
    out: list[ReportInfo] = []
    for path in sorted(_PUBLISHED_DIR.glob("*.md")):
        code = path.stem
        if code not in _REPORT_NAMES:
            continue
        out.append(
            ReportInfo(
                state=code,
                state_name=_REPORT_NAMES[code],
                generated_at=_generated_at(path),
            )
        )
    return out


# Declared before /{state}: FastAPI matches routes in declaration order, so
# "industries" must not be swallowed by the state path parameter.
@router.get("/industries", response_model=list[IndustryScorecard])
def list_industry_scorecards() -> list[IndustryScorecard]:
    """Scorecard summary for every NAICS sector, worst score first."""
    path = _REPORTS_DIR / INDUSTRIES_JSON
    if not path.is_file():
        return []
    generated_at = datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)
    # The file on the PVC can be up to a week older than the running code, so
    # tolerate schema drift: skip rows the current model can't parse instead
    # of 500ing the endpoint until the next weekly CronJob rewrites the file.
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("unreadable %s: %s", INDUSTRIES_JSON, exc)
        return []
    out: list[IndustryScorecard] = []
    for row in rows:
        try:
            out.append(IndustryScorecard(**row, generated_at=generated_at))
        except (ValidationError, TypeError) as exc:
            log.warning("skipping stale %s row: %s", INDUSTRIES_JSON, exc)
    return out


@router.get("/industries/{sector}")
def get_industry_report(sector: str, on: date | None = None) -> Response:
    """The published scorecard for one NAICS sector, as markdown. `on` picks a
    past edition by date."""
    if sector not in SECTOR_NAME:  # whitelist doubles as a path-traversal guard
        raise HTTPException(status_code=404, detail="Unknown sector")
    return _report(f"industry_{sector}.md", on)


@router.get("/industries/{sector}/editions", response_model=list[date])
def list_industry_editions(sector: str) -> list[date]:
    """Dates of every kept edition of one sector's scorecard, newest first."""
    if sector not in SECTOR_NAME:
        raise HTTPException(status_code=404, detail="Unknown sector")
    return list(_editions(f"industry_{sector}.md"))


@router.get("/{state}/editions", response_model=list[date])
def list_state_editions(state: str) -> list[date]:
    """Dates of every kept edition of one report, newest first."""
    code = state.upper()
    if code not in _REPORT_NAMES:
        raise HTTPException(status_code=404, detail="Unknown state")
    return list(_editions(f"{code}.md"))


def _check(p: Estimate, actuals: dict[str, tuple[int, int]], today: date) -> EstimateCheck:
    status = month_status(p.month, today)
    # No rows for a finished month means nothing was filed.
    notices, layoffs = actuals.get(p.month, (0, 0))
    over = status != "pending"
    return EstimateCheck(
        month=p.month,
        notice_count=p.notices,
        notice_count_lo=p.notices_lo,
        notice_count_hi=p.notices_hi,
        layoff_total=p.layoffs,
        layoff_total_lo=p.layoffs_lo,
        layoff_total_hi=p.layoffs_hi,
        status=status,
        actual_notice_count=notices if over else None,
        actual_layoff_total=layoffs if over else None,
        layoffs_in_range=p.layoffs_lo <= layoffs <= p.layoffs_hi if over else None,
    )


@router.get("/{state}/forecast-record", response_model=ForecastRecord)
def get_forecast_record(state: str, db: Session = Depends(get_db)) -> ForecastRecord:
    """Every published forecast for one state (or US) next to the counts
    recorded since."""
    code = state.upper()
    if code not in _REPORT_NAMES:
        raise HTTPException(status_code=404, detail="Unknown state")
    published = {
        day: points
        for day, path in _editions(f"{code}.md").items()
        if (points := parse_forecast(path.read_text(encoding="utf-8")))
    }
    rebuilt = rebuilt_forecasts(code, _REBUILT_DIR)
    actuals: dict[str, tuple[int, int]] = {}
    months = [p.month for points in (*published.values(), *rebuilt.values()) for p in points]
    if months:
        first = min(months)
        series = _monthly_series(
            db,
            None if code == NATIONAL_CODE else code,
            date.fromisoformat(f"{first}-01"),
        )
        actuals = {month: (notices, layoffs) for month, notices, layoffs in series}

    today = _today()
    out = [
        ForecastEdition(published_on=day, points=[_check(p, actuals, today) for p in points])
        for day, points in published.items()
    ]
    settled = [c for e in out for c in e.points if c.status == "settled"]
    return ForecastRecord(
        state=code,
        settled_after_days=SETTLED_AFTER_DAYS,
        settled=len(settled),
        in_range=sum(1 for c in settled if c.layoffs_in_range),
        editions=out,
        rebuilt=[
            RebuiltForecast(as_of=day, points=[_check(p, actuals, today) for p in points])
            for day, points in rebuilt.items()
        ],
    )


def _forecast_point_out(row: dict) -> ForecastPointOut:
    return ForecastPointOut(
        month=row["month"],
        notice_count=row["notices"],
        notice_count_lo=row["notices_lo"],
        notice_count_hi=row["notices_hi"],
        layoff_total=row["layoffs"],
        layoff_total_lo=row["layoffs_lo"],
        layoff_total_hi=row["layoffs_hi"],
    )


# Declared before /{state}: same route-order requirement as /industries.
@router.get("/forecasts/{state}", response_model=ForecastOut)
def get_forecast(state: str) -> ForecastOut:
    """The latest 6-month forecast for one state (or US), built weekly
    alongside the sentiment reports. 404 when the file, or this
    jurisdiction within it, isn't available -- including a jurisdiction
    whose history never cleared the lowest forecast ladder tier."""
    code = state.upper()
    if code not in _REPORT_NAMES:  # whitelist doubles as a path-traversal guard
        raise HTTPException(status_code=404, detail="Unknown state")
    path = _REPORTS_DIR / FORECASTS_JSON
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Forecast not available")
    generated_at = datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)
    # The file on the PVC can be up to a week older than the running code, so
    # tolerate schema drift rather than 500ing until the next weekly run.
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        row = payload["jurisdictions"][code]
        return ForecastOut(
            state=code,
            model=row["model"],
            history_months=row["history_months"],
            last_history_month=row["last_history_month"],
            generated_at=generated_at,
            points=[_forecast_point_out(p) for p in row["points"]],
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Forecast not available") from None
    except (OSError, json.JSONDecodeError, ValidationError, TypeError) as exc:
        log.warning("unreadable %s: %s", FORECASTS_JSON, exc)
        raise HTTPException(status_code=404, detail="Forecast not available") from None


# Declared before /{state}: same route-order requirement as /industries.
@router.get("/outlook")
def get_outlook() -> Response:
    """The weekly outlook (outlook.json, written by the CronJob): trend tests,
    the unemployment link, and the claims that cleared their statistical
    gates. Served raw, like /payloads."""
    path = _REPORTS_DIR / OUTLOOK_JSON
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Outlook not available")
    return Response(path.read_bytes(), media_type="application/json")


# Declared before /{state}: same route-order requirement as /industries.
@router.get("/repeat-risk")
def get_repeat_risk_summary() -> dict[str, object]:
    """Headline numbers of the latest repeat-layoff backtest (written by the
    weekly ml-train CronJob) — what the company-page badge links to."""
    from warn_v2.ml.serve import public_enabled

    path = _REPORTS_DIR / "repeat_risk_backtest.json"
    if not public_enabled() or not path.is_file():
        raise HTTPException(status_code=404, detail="Not available")
    try:
        r = json.loads(path.read_text(encoding="utf-8"))
        chosen = r["chosen"]["model"]
        return {
            "as_of": r["as_of"],
            "model": chosen,
            "events": r["data"]["labelled_events"],
            "base_rate": r["data"]["labelled_prevalence"],
            "pooled": r["pooled"][chosen],
            "pooled_ex_2020": r["pooled_ex_2020"][chosen],
            "strongest_rule": r["pooled"]["prior_events"],
            "first_time_filers": next(
                (s for s in r["slices"]["history"] if s["slice"] == "first-time filer"), None
            ),
        }
    except (OSError, json.JSONDecodeError, KeyError, TypeError) as exc:
        log.warning("unreadable repeat_risk_backtest.json: %s", exc)
        raise HTTPException(status_code=404, detail="Not available") from None


# Declared before /{state}: same route-order requirement as /industries.
@router.get("/payloads")
def get_payloads() -> Response:
    """Every report's pre-computed figures (payloads.json, written by the
    weekly CronJob) -- the input the /layoff-sentiment skill writes its
    analysis from. Served raw: it is already JSON and only aggregated data."""
    path = _REPORTS_DIR / PAYLOADS_JSON
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Payloads not available")
    return Response(path.read_bytes(), media_type="application/json")


@router.get("/{state}")
def get_state_report(state: str, on: date | None = None) -> Response:
    """The published report for one state (or US), as markdown. `on` picks a
    past edition by date (see /editions)."""
    code = state.upper()
    if code not in _REPORT_NAMES:  # whitelist doubles as a path-traversal guard
        raise HTTPException(status_code=404, detail="Unknown state")
    return _report(f"{code}.md", on)
