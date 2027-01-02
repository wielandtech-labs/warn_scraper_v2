"""The made-up data behind review apps and the load test (w_homelab#2930)."""
from __future__ import annotations

from datetime import date

import pytest
from click.testing import CliRunner
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from warn_v2 import demo_data
from warn_v2.cli import main
from warn_v2.db.models import Company, Notice

TODAY = date(2027, 1, 1)


def _rows(db: Session) -> list[tuple]:
    n = Notice
    return [tuple(row) for row in db.execute(
        select(n.notice_id, n.employer, n.state, n.notice_date, n.layoff_count)
        .order_by(n.notice_id)
    )]


def test_seeds_the_asked_number_of_notices_under_example_names(db: Session) -> None:
    written = demo_data.seed(db, notices=500, today=TODAY)
    assert written["notices"] == 500 == db.scalar(select(func.count()).select_from(Notice))
    assert all(employer.startswith("Example ") for _, employer, *_ in _rows(db))
    assert max(day for *_, day, _ in _rows(db)) <= TODAY
    # Every link points at a row that exists, and names agree.
    assert db.scalar(
        select(func.count()).select_from(Notice).join(Company)
        .where(Company.name == Notice.employer)
    ) == 500


def test_the_same_day_gives_the_same_rows(db: Session) -> None:
    demo_data.seed(db, notices=200, today=TODAY)
    first = _rows(db)
    db.rollback()
    assert not demo_data.has_notices(db)
    demo_data.seed(db, notices=200, today=TODAY)
    assert _rows(db) == first


def test_never_adds_to_a_database_with_notices(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real data must be safe from this command, whatever database it is pointed at."""
    db.add(Notice(notice_id="real", state="CA", employer="Acme"))
    db.commit()
    with pytest.raises(ValueError, match="already has notices"):
        demo_data.seed(db, notices=10)

    from warn_v2.db import session as db_session

    monkeypatch.setattr(db_session, "get_session_factory", lambda: lambda: db)
    result = CliRunner().invoke(main, ["seed-demo", "--notices", "10"])
    assert result.exit_code == 0, result.output
    assert "nothing added" in result.output
    assert [row[0] for row in _rows(db)] == ["real"]
