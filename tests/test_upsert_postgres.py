"""Postgres-path tests for ``upsert_notices`` (the ``ON CONFLICT`` branch).

The rest of the suite runs on SQLite, which takes the SELECT-then-INSERT
branch instead.  These need a real server, so they are skipped unless
``TEST_POSTGRES_URL`` is set, e.g.::

    docker run --rm -d --name wv2-pg -e POSTGRES_PASSWORD=pw \
        -p 127.0.0.1:55432:5432 pgvector/pgvector:0.8.7-pg17
    TEST_POSTGRES_URL=postgresql+psycopg://postgres:pw@127.0.0.1:55432/postgres \
        python -m pytest tests/test_upsert_postgres.py

Each test works in its own throwaway schema and drops it afterwards.
"""
from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from datetime import date, timedelta

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

from warn_v2.db.models import Base, Notice
from warn_v2.pipeline.storage import upsert_notices
from warn_v2.scrapers.base import NoticeRow

_PG_URL = os.environ.get("TEST_POSTGRES_URL")

pytestmark = pytest.mark.skipif(
    not _PG_URL, reason="TEST_POSTGRES_URL not set (needs a real Postgres server)"
)

_NOTICE_DATE = date(2026, 3, 1)
_ESTIMATE = _NOTICE_DATE + timedelta(days=60)
_REAL_DATE = date(2026, 3, 22)


def _row(**kw) -> NoticeRow:
    base = {
        "state": "KY",
        "employer": "Acme KY",
        "notice_date": _NOTICE_DATE,
        "city": "Lexington",
        "zip": "40502",
    }
    base.update(kw)
    return NoticeRow(**base)


@pytest.fixture
def pg() -> Iterator[Session]:
    assert _PG_URL is not None
    schema = f"test_{uuid.uuid4().hex}"
    admin = create_engine(_PG_URL, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(_PG_URL, connect_args={"options": f"-csearch_path={schema},public"})
    try:
        Base.metadata.create_all(engine)
        with Session(engine) as session:
            yield session
    finally:
        engine.dispose()
        with admin.connect() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


def _stale_pre_read(session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the next upsert's pre-read miss the notice, as it does when another
    writer inserts the same notice between our read and our write."""
    real_get = session.get

    def get(entity, ident, **kw):
        if entity is Notice:
            return None
        return real_get(entity, ident, **kw)

    monkeypatch.setattr(session, "get", get)


def test_estimate_does_not_replace_a_real_date_inserted_concurrently(pg, monkeypatch):
    # Writer B got there first, with the source's real date.
    upsert_notices(pg, [_row(effective_date=_REAL_DATE)])
    pg.commit()

    # Writer A read before B's insert, so it built an estimate.
    _stale_pre_read(pg, monkeypatch)
    upsert_notices(pg, [_row()])
    pg.commit()
    pg.expire_all()

    notice = pg.query(Notice).one()
    assert notice.effective_date == _REAL_DATE
    assert notice.effective_date_estimated is False


def test_estimate_fills_a_row_inserted_concurrently_without_a_date(pg, monkeypatch):
    # Writer B's row has no date.  upsert_notices always stores one when the
    # row has a notice_date, so set it to NULL directly.
    upsert_notices(pg, [_row(effective_date=_REAL_DATE)])
    pg.execute(text("UPDATE notices SET effective_date = NULL"))
    pg.commit()

    _stale_pre_read(pg, monkeypatch)
    upsert_notices(pg, [_row()])
    pg.commit()
    pg.expire_all()

    notice = pg.query(Notice).one()
    assert notice.effective_date == _ESTIMATE
    assert notice.effective_date_estimated is True


def test_real_date_still_replaces_an_estimate(pg):
    upsert_notices(pg, [_row()])
    pg.commit()
    assert pg.query(Notice).one().effective_date_estimated is True

    upsert_notices(pg, [_row(effective_date=_REAL_DATE)])
    pg.commit()
    pg.expire_all()

    notice = pg.query(Notice).one()
    assert notice.effective_date == _REAL_DATE
    assert notice.effective_date_estimated is False


def test_reupsert_without_a_date_keeps_the_real_one(pg):
    upsert_notices(pg, [_row(effective_date=_REAL_DATE)])
    pg.commit()

    upsert_notices(pg, [_row()])
    pg.commit()
    pg.expire_all()

    notice = pg.query(Notice).one()
    assert notice.effective_date == _REAL_DATE
    assert notice.effective_date_estimated is False


def test_raced_upsert_does_not_count_the_notice_as_new(pg, monkeypatch):
    # Writer B inserted the notice first and counted it as new.
    assert upsert_notices(pg, [_row(effective_date=_REAL_DATE)]) == (1, 1)
    pg.commit()

    # Writer A's pre-read ran before B's insert, so it saw no row; its
    # INSERT ... ON CONFLICT only updated B's row, so it must not count it.
    _stale_pre_read(pg, monkeypatch)
    assert upsert_notices(pg, [_row()]) == (1, 0)
    pg.commit()
    assert pg.query(Notice).count() == 1


def test_notes_update_and_supplemental_flag_syncs(pg):
    upsert_notices(pg, [_row(notes="first text", is_supplemental=True)])
    pg.commit()
    upsert_notices(pg, [_row(notes="revised text", is_supplemental=True)])
    pg.commit()
    pg.expire_all()
    notice = pg.query(Notice).one()
    assert (notice.notes, notice.is_supplemental) == ("revised text", True)

    upsert_notices(pg, [_row(notes=None, is_supplemental=False)])
    pg.commit()
    pg.expire_all()
    notice = pg.query(Notice).one()
    assert (notice.notes, notice.is_supplemental) == ("revised text", False)


def test_upsert_regroups_events_on_postgres(pg):
    # A re-scrape that flags the later notice as an amendment folds it into
    # the first notice's event, through the ON CONFLICT path.
    later = _NOTICE_DATE + timedelta(days=60)
    upsert_notices(pg, [_row(layoff_count=140), _row(notice_date=later, layoff_count=9)])
    upsert_notices(pg, [
        _row(layoff_count=140),
        _row(notice_date=later, layoff_count=9, is_amendment=True),
    ])
    pg.expire_all()
    rows = pg.execute(
        select(Notice.notice_date, Notice.event_id, Notice.counted_layoffs, Notice.is_amendment)
        .order_by(Notice.notice_date)
    ).all()
    first_id = pg.scalars(select(Notice.notice_id).where(Notice.notice_date == _NOTICE_DATE)).one()
    assert [(r.event_id, r.counted_layoffs, r.is_amendment) for r in rows] == [
        (first_id, 140, False), (first_id, 0, True),
    ]
