"""Startup and cross-language contracts whose breakage took prod (or CI) down."""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

from warn_v2.db.models import SCRAPER_SUCCESS_STATUSES
from warn_v2.db.session import _database_url

_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("scheme", ["postgres", "postgresql", "postgresql+psycopg"])
def test_database_url_always_uses_psycopg3(scheme: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression (b4f01bb, 617ef8d): only psycopg 3 is installed, and the first
    rewrite of the prefix produced "postgresql+psycopgql://"."""
    monkeypatch.setenv("DATABASE_URL", f"{scheme}://u:p@db:5432/warn")
    assert _database_url() == "postgresql+psycopg://u:p@db:5432/warn"


def test_scrapers_import_without_playwright() -> None:
    """Regression (b4437d9): the browser extra is optional, so one module-level
    Playwright import takes down every command that loads the registry."""
    code = (
        "import sys\n"
        "sys.modules['playwright'] = None\n"  # makes any import of it fail
        "from warn_v2.scrapers.registry import all_states\n"
        "assert {'GA', 'MA', 'MO', 'NY', 'WV'} <= set(all_states())\n"
    )
    r = subprocess.run([sys.executable, "-c", code], cwd=_ROOT, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_status_page_knows_every_success_status() -> None:
    """Regression (#151): the status page keeps its own copy of the success
    statuses, and showed healthy states as Failing when not_modified was added."""
    source = (_ROOT / "frontend/src/routes/status.tsx").read_text(encoding="utf-8")
    m = re.search(r"SUCCESS_STATUSES = new Set\(\[(.*?)\]\)", source, re.DOTALL)
    assert m, "SUCCESS_STATUSES not found in status.tsx"
    assert set(re.findall(r'"(\w+)"', m.group(1))) == set(SCRAPER_SUCCESS_STATUSES)
