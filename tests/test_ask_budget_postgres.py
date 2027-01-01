"""The daily limit when questions arrive together. Needs ``TEST_POSTGRES_URL``
(see test_upsert_postgres.py): SQLite lets only one connection write."""
from __future__ import annotations

import os
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from warn_v2.ask import budget
from warn_v2.db.models import AskBudget

_PG_URL = os.environ.get("TEST_POSTGRES_URL")

pytestmark = pytest.mark.skipif(
    not _PG_URL, reason="TEST_POSTGRES_URL not set (needs a real Postgres server)"
)


def test_questions_at_the_same_moment_stay_inside_the_limit(monkeypatch) -> None:
    assert _PG_URL is not None
    monkeypatch.setenv("ASK_DAILY_USD", "1")
    schema = f"test_{uuid.uuid4().hex}"
    engine = create_engine(
        _PG_URL, pool_size=16, connect_args={"options": f"-csearch_path={schema}"})
    with engine.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    try:
        AskBudget.metadata.tables["ask_budget"].create(engine)

        def book(_: int) -> bool:
            with Session(engine) as db:
                return budget.reserve(db, 90_000) is not None

        with ThreadPoolExecutor(16) as pool:
            booked = list(pool.map(book, range(64)))
        assert sum(booked) == 11  # 11 x $0.09 fits in $1
        with Session(engine) as db:
            assert budget.spent(db) == 990_000
    finally:
        with engine.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        engine.dispose()
