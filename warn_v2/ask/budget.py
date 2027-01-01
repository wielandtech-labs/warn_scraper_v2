"""The daily spending limit, and the record of what each question used.

A request is paid for before it is sent: ``reserve`` books the most it can cost,
in one statement that fails if the day's limit would be passed, and ``settle``
replaces that with the real cost. So questions at the same moment can't pass the
limit together, and a crash in between leaves too much booked, never too little.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import UTC, date, datetime

from sqlalchemy import update
from sqlalchemy.orm import Session

from warn_v2.db.models import AskBudget


def daily_cap() -> int:
    """In millionths of a dollar."""
    return round(float(os.environ.get("ASK_DAILY_USD") or 2) * 1_000_000)


def today() -> date:
    return datetime.now(UTC).date()


@dataclass(frozen=True)
class Reservation:
    day: date
    microusd: int


def spent(db: Session) -> int:
    """Today's spending so far, with what is booked for running questions."""
    row = db.get(AskBudget, today())
    return row.microusd if row else 0


def reserve(db: Session, microusd: int) -> Reservation | None:
    """None when it doesn't fit in what is left of today's limit."""
    if db.get_bind().dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    else:  # tests run SQLite
        from sqlalchemy.dialects.sqlite import insert  # type: ignore[assignment]
    day = today()
    db.execute(insert(AskBudget).values(day=day, microusd=0).on_conflict_do_nothing())
    booked = db.execute(
        update(AskBudget)
        .where(AskBudget.day == day, AskBudget.microusd + microusd <= daily_cap())
        .values(microusd=AskBudget.microusd + microusd)
        .returning(AskBudget.day)
        .execution_options(synchronize_session=False)
    ).first()
    db.commit()
    return Reservation(day, microusd) if booked else None


def settle(db: Session, reservation: Reservation, microusd: int) -> None:
    db.execute(
        update(AskBudget)
        .where(AskBudget.day == reservation.day)
        .values(microusd=AskBudget.microusd - reservation.microusd + microusd)
        .execution_options(synchronize_session=False)
    )
    db.commit()
