"""Past editions of the published reports, and how their forecasts turned out.

A new set of reports overwrites the last one in warn_v2/reports/published/, so
the weekly sentiment-report CronJob first copies the current set to
<reports volume>/archive/<date>/, along with the last run's JSON figures, which
that run is about to replace. Editions from before the archive existed ship
in the image under backfill/<date>/ (restored from git history).

rebuilt/<date>/ holds the JSON figures of weekly runs that were overwritten
before the archive existed, recomputed from database backups of those nights.
No report was written from them, so they are never listed as editions.

Forecasts are read back from the reports' own Outlook tables rather than from
forecasts.json, so what gets scored is exactly what readers were shown.
"""
from __future__ import annotations

import json
import os
import re
from calendar import monthrange
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

PUBLISHED_DIR = Path(__file__).resolve().parent / "published"
BACKFILL_DIR = Path(__file__).resolve().parent / "backfill"
REBUILT_DIR = Path(__file__).resolve().parent / "rebuilt"
ARCHIVE_SUBDIR = "archive"
# industries.json is left out: payloads.json holds the same scores.
FIGURE_FILES = ("payloads.json", "forecasts.json", "outlook.json")

# States post notices late, so a month's count keeps rising after it ends.
# Before this many days have passed, a comparison is only preliminary.
SETTLED_AFTER_DAYS = 60

# Every report opens with an italic "_Generated YYYY-MM-DD ..." line. File
# mtimes inside the image are checkout time, not report time.
GENERATED_RE = re.compile(r"^_Generated (\d{4}-\d{2}-\d{2})", re.MULTILINE)

_CELL = r"\s*([\d,]+) \(([\d,]+)\u2013([\d,]+)\)\s*"
_FORECAST_ROW_RE = re.compile(rf"^\|\s*(\d{{4}}-\d{{2}})\s*\|{_CELL}\|{_CELL}\|\s*$", re.MULTILINE)


@dataclass(slots=True, frozen=True)
class Estimate:
    month: str  # "YYYY-MM"
    notices: int
    notices_lo: int
    notices_hi: int
    layoffs: int
    layoffs_lo: int
    layoffs_hi: int


def generated_on(markdown: str) -> date | None:
    match = GENERATED_RE.search(markdown)
    if match is None:
        return None
    try:
        return date.fromisoformat(match.group(1))
    except ValueError:
        return None


def _keep(reports_dir: Path, day: date, name: str, content: str) -> bool:
    """Write one file into archive/<day>/; False if it is already there."""
    dest = reports_dir / ARCHIVE_SUBDIR / day.isoformat() / name
    if dest.is_file() and dest.read_text(encoding="utf-8") == content:
        return False
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, dest)
    return True


def archive_figures(reports_dir: Path) -> int:
    """Copy the last run's JSON files into the archive, each under its own
    as_of date; returns how many were written. An unreadable file is skipped."""
    written = 0
    for name in FIGURE_FILES:
        path = reports_dir / name
        if not path.is_file():
            continue
        content = path.read_text(encoding="utf-8")
        try:
            day = date.fromisoformat(json.loads(content)["as_of"])
        except (ValueError, KeyError, TypeError):
            continue
        written += _keep(reports_dir, day, name, content)
    return written


def archive_published(reports_dir: Path, published_dir: Path = PUBLISHED_DIR) -> int:
    """Copy the current reports into the archive; returns how many were
    written. Files already archived unchanged are skipped, so every weekly run
    can call this."""
    written = 0
    for path in sorted(published_dir.glob("*.md")):
        content = path.read_text(encoding="utf-8")
        day = generated_on(content)
        if day is None:
            continue
        written += _keep(reports_dir, day, path.name, content)
    return written


def editions(
    name: str,
    *,
    reports_dir: Path,
    published_dir: Path = PUBLISHED_DIR,
    backfill_dir: Path = BACKFILL_DIR,
) -> dict[date, Path]:
    """Every edition of one report file ("US.md"), newest first."""
    found: dict[date, Path] = {}
    for root in (backfill_dir, reports_dir / ARCHIVE_SUBDIR):
        if not root.is_dir():
            continue
        for folder in root.iterdir():
            try:
                day = date.fromisoformat(folder.name)
            except ValueError:
                continue
            if (folder / name).is_file():
                found[day] = folder / name
    current = published_dir / name
    if current.is_file():
        day_now = generated_on(current.read_text(encoding="utf-8"))
        if day_now is not None:
            found[day_now] = current
    return dict(sorted(found.items(), reverse=True))


def parse_forecast(markdown: str) -> list[Estimate]:
    """The rows of a report's "## Outlook" table; [] when it has none."""
    _, _, outlook = markdown.partition("\n## Outlook")
    section = outlook.split("\n## ", 1)[0]
    out = []
    for month, *cells in _FORECAST_ROW_RE.findall(section):
        out.append(Estimate(month, *(int(c.replace(",", "")) for c in cells)))
    return out


def rebuilt_forecasts(code: str, rebuilt_dir: Path = REBUILT_DIR) -> dict[date, list[Estimate]]:
    """One jurisdiction's forecasts from the rebuilt weekly figures, newest first."""
    out: dict[date, list[Estimate]] = {}
    for path in rebuilt_dir.glob("*/forecasts.json"):
        doc = json.loads(path.read_text(encoding="utf-8"))
        row = doc["jurisdictions"].get(code)
        if row is not None:
            out[date.fromisoformat(doc["as_of"])] = [Estimate(**p) for p in row["points"]]
    return dict(sorted(out.items(), reverse=True))


def month_status(month: str, today: date) -> str:
    """ "pending" until the month is over, "preliminary" while late filings are
    still arriving, then "settled"."""
    year, mo = int(month[:4]), int(month[5:7])
    end = date(year, mo, monthrange(year, mo)[1])
    if today <= end:
        return "pending"
    return "settled" if today > end + timedelta(days=SETTLED_AFTER_DAYS) else "preliminary"
