"""The real migration chain, run from empty on a real Postgres.

The rest of the suite builds its tables from the models, so a model change with
no migration (or one Postgres rejects) passes every other test and then fails in
prod. Skipped unless ``TEST_POSTGRES_URL`` is set (see test_upsert_postgres.py).
"""
from __future__ import annotations

import os
import subprocess
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from warn_v2.db.models import Base

_PG_URL = os.environ.get("TEST_POSTGRES_URL")

pytestmark = pytest.mark.skipif(
    not _PG_URL, reason="TEST_POSTGRES_URL not set (needs a real Postgres server)"
)

# Created by migrations only; the models don't declare them.
_MIGRATION_ONLY_INDEXES = {
    "ix_companies_name_normalized_trgm",
    "ix_companies_name_trgm",
    "ix_notices_employer_trgm",
    "ix_notices_is_superseded",
}


@pytest.fixture
def empty_database() -> Iterator[str]:
    """URL of a throwaway database (migrations create an extension, so a schema
    is not isolation enough)."""
    assert _PG_URL is not None
    name = f"test_{uuid.uuid4().hex}"
    admin = create_engine(_PG_URL, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    try:
        yield make_url(_PG_URL).set(database=name).render_as_string(hide_password=False)
    finally:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
        admin.dispose()


def test_migrations_build_the_schema_the_models_expect(empty_database: str) -> None:
    # As the migrate Job runs it, and with the plain scheme the prod secret may
    # carry: env.py has to pick the psycopg 3 driver itself (b4f01bb, 617ef8d).
    plain_url = empty_database.replace("postgresql+psycopg://", "postgres://")
    r = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=Path(__file__).resolve().parents[1],
        env={**os.environ, "DATABASE_URL": plain_url},
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stderr[-3000:]

    engine = create_engine(empty_database)
    try:
        with engine.connect() as conn:
            context = MigrationContext.configure(conn, opts={"compare_type": True})
            diff = compare_metadata(context, Base.metadata)
    finally:
        engine.dispose()
    unexpected = [
        d for d in diff
        if not (d[0] == "remove_index" and d[1].name in _MIGRATION_ONLY_INDEXES)
    ]
    assert not unexpected, f"models and migrations disagree: {unexpected}"
