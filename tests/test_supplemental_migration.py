"""Migration 89d076f724c0: IL supplemental rows move out of closure_type.

The migration's data step is a SQL copy of
``warn_v2.closure.supplemental_closure_type``; these tests run the real
migration on SQLite (its SQL is portable) and check it agrees with the Python
rule on strings taken from prod rows.
"""
from __future__ import annotations

import importlib.util
import os
import uuid
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text

from warn_v2.closure import normalize_closure_category, supplemental_closure_type

_MIGRATION = next(
    (Path(__file__).resolve().parents[1] / "warn_v2" / "db" / "migrations" / "versions")
    .glob("*_89d076f724c0_*.py")
)
_spec = importlib.util.spec_from_file_location("mig_89d076f724c0", _MIGRATION)
assert _spec and _spec.loader
migration = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(migration)

# Real SUPP INFORMATION texts from prod IL rows (2026-12).
_REAL = {
    "Company will permanently close on 12/31/26 and lay off 11 additional workers": "Closure",
    "Company will lay off 50 additional IL workers on 2/28/27": "Layoff",
    "Company to lay off 16 additional workers on 7/11/26": "Layoff",
    "Company is closing its assembly plant for an indefinite time period resulting in an "
    "additional 1321 indefinite layoffs starting 2/28/23.": "Closure",
    "Due to the continued temporary closure, effective June 29, the company will have an "
    "additional 215 workers on temporary furlough/layoff status": "Layoff",
    "Between Sept. 23 and March 1, 2021, 10 workers will be temporarily laid off for a "
    "period exceeding six months.": "Layoff",
    "Beginning July 23 or within two weeks thereafter, 1643 permanent will take place at "
    "the Belvidere Assembly Plant.": "Layoff",
    "Mariella revised the facility sale closing date from Nov. 24, or within 14 days "
    "after, to Jan. 11, 2027, or within 14 days after. The layoff total was changed "
    "from 61 to 65": "Layoff",
    "Company revised layoff schedule due to delaying facility closing": "Closure",
    # Not from prod: substring traps, the "shut" branch and case-insensitivity.
    "Company disclosed 12 additional affected employees": "Layoff",
    "See enclosed revised list of 4 additional workers": "Layoff",
    "Adds 6 shuttle drivers": "Layoff",
    "Plant SHUTDOWN moved up to 3/1": "Closure",
}


_PG_URL = os.environ.get("TEST_POSTGRES_URL")


@pytest.fixture(params=["sqlite", "postgresql"])
def conn(request):
    """A pre-migration ``notices`` table (only the columns the migration reads
    and writes). Postgres runs when TEST_POSTGRES_URL is set, in a throwaway
    schema (see tests/test_upsert_postgres.py)."""
    if request.param == "sqlite":
        engine = create_engine("sqlite://")
        schema = None
    else:
        if not _PG_URL:
            pytest.skip("TEST_POSTGRES_URL not set (needs a real Postgres server)")
        schema = f"test_{uuid.uuid4().hex}"
        engine = create_engine(_PG_URL, connect_args={"options": f"-csearch_path={schema}"})
    try:
        with engine.begin() as c:
            if schema:
                c.execute(text(f'CREATE SCHEMA "{schema}"'))
            c.execute(text(
                "CREATE TABLE notices (notice_id TEXT PRIMARY KEY, state TEXT, "
                "closure_type TEXT, closure_category TEXT)"
            ))
            yield c
    finally:
        if schema:
            with engine.begin() as c:
                c.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        engine.dispose()


def _migrate(conn, step) -> None:
    ctx = MigrationContext.configure(conn)
    with Operations.context(ctx):
        step()


def _insert(conn, rows: list[tuple[str, str, str | None, str | None]]) -> None:
    conn.execute(
        text("INSERT INTO notices VALUES (:i, :s, :t, :c)"),
        [{"i": i, "s": s, "t": t, "c": c} for i, s, t, c in rows],
    )


def test_python_rule_on_real_strings() -> None:
    for info, expected in _REAL.items():
        assert supplemental_closure_type(info) == expected, info
        # The derived type is its own category.
        assert normalize_closure_category(expected) == expected
    assert supplemental_closure_type(None) == "Layoff"


def test_upgrade_data_step_agrees_with_python(conn) -> None:
    rows = [(f"n{i}", "IL", f"Supplemental notice: {info}", None)
            for i, info in enumerate(_REAL)]
    rows += [
        ("bare", "IL", "Supplemental notice", None),
        ("plain", "IL", "Plant Closure", "Closure"),
        ("other-state", "OH", "Supplemental notice: closing", None),
    ]
    _insert(conn, rows)
    _migrate(conn, migration.upgrade)

    got = {
        r.notice_id: r for r in conn.execute(text(
            "SELECT notice_id, closure_type, closure_category, notes, is_supplemental "
            "FROM notices"
        ))
    }
    for i, info in enumerate(_REAL):
        r = got[f"n{i}"]
        assert r.notes == info
        assert r.is_supplemental == 1
        assert r.closure_type == supplemental_closure_type(info), info
        assert r.closure_category == normalize_closure_category(r.closure_type)
    bare = got["bare"]
    assert (bare.notes, bare.is_supplemental, bare.closure_type, bare.closure_category) == (
        None, 1, supplemental_closure_type(None), "Layoff")
    for untouched, (ctype, cat) in {
        "plain": ("Plant Closure", "Closure"),
        "other-state": ("Supplemental notice: closing", None),
    }.items():
        r = got[untouched]
        assert (r.closure_type, r.closure_category, r.notes) == (ctype, cat, None)
        # SQLite stores the server_default 'false' as that text; Postgres as False.
        assert r.is_supplemental in (0, "false")


def test_downgrade_restores_closure_type_text(conn) -> None:
    original = [
        ("a", "IL", "Supplemental notice: Company will lay off 50 additional IL workers", None),
        ("b", "IL", "Supplemental notice", None),
        ("c", "IL", "Layoff", "Layoff"),
    ]
    _insert(conn, original)
    _migrate(conn, migration.upgrade)
    _migrate(conn, migration.downgrade)

    cols = {c["name"] for c in inspect(conn).get_columns("notices")}
    assert "notes" not in cols and "is_supplemental" not in cols
    got = dict(conn.execute(text("SELECT notice_id, closure_type FROM notices")).all())
    assert got == {i: t for i, _, t, _ in original}


def test_frozen_sql_exclusions_match_python() -> None:
    from warn_v2.closure import _SUPP_NOT_CLOSURE

    assert migration._NOT_CLOSURE == _SUPP_NOT_CLOSURE
