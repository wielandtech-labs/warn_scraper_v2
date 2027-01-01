"""A state respells a notice in its own list: one live copy must remain (#632)."""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import select

from warn_v2.db.models import Notice
from warn_v2.pipeline.respelled import same_employer
from warn_v2.pipeline.runner import run_state
from warn_v2.scrapers.base import NoticeRow

_DAY = date(2026, 3, 2)
_FIRST_SEEN = datetime(2026, 3, 3, tzinfo=UTC)


def _row(employer: str, count: int | None = 120, **kw) -> NoticeRow:
    fields = {"state": "MI", "city": "Monroe", "notice_date": _DAY, "layoff_count": count}
    return NoticeRow(employer=employer, **{**fields, **kw})


def _publish(*rows: NoticeRow) -> None:
    """One nightly run in which the state lists exactly ``rows``."""

    class _Scraper:
        state = "MI"
        source_url = "https://x"
        expected_row_range = (1, 100)
        required_fields = frozenset()
        raw_notice_url_is_pdf = True

        def fetch(self) -> bytes:
            return b"x"

        def parse(self, raw: bytes) -> list[NoticeRow]:
            return list(rows)

    run = run_state(_Scraper())
    assert run.status == "ok", run.error


def _live(db) -> list[tuple[str, int | None]]:
    db.expire_all()
    return sorted(
        (n.employer, n.layoff_count)
        for n in db.scalars(select(Notice).where(Notice.is_superseded.is_(False)))
    )


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("TerrAcsend", "TerrAscend"),
        ("Elevnce Health", "Elevance Health"),
        ("Acme DBA Roadrunner Foods", "Acme d/b/a Roadrunner Foods, Inc."),
        ("TerrAscend", "TerrAscend - Monroe Plant"),
    ],
)
def test_respelled_notice_replaces_the_old_copy(db, old, new) -> None:
    _publish(_row(old))
    first = db.scalars(select(Notice)).one()
    first.scraped_at = _FIRST_SEEN
    db.commit()

    _publish(_row(new))

    assert _live(db) == [(new, 120)]
    kept = db.scalars(select(Notice).where(Notice.is_superseded.is_(False))).one()
    # Still the notice first seen in March: alerts must not announce it again.
    assert kept.scraped_at.replace(tzinfo=UTC) == _FIRST_SEEN
    assert kept.counted_layoffs == 120

    _publish(_row(new))
    assert _live(db) == [(new, 120)]


def test_both_spellings_still_listed_are_two_sites(db) -> None:
    _publish(_row("Acme"))
    _publish(_row("Acme"), _row("Acme North Plant"))
    assert len(_live(db)) == 2


def test_state_without_notice_dates_matches_on_the_layoff_date(db) -> None:
    """MI lists only the layoff date, so notice_date is the day we first saw it."""
    layoff = date.today() + timedelta(days=60)
    kw = {"notice_date": layoff, "effective_date": layoff}
    _publish(_row("HealthEdge, d/b/a as UST HealthProof", **kw))
    old = db.scalars(select(Notice)).one()
    old.notice_date = first_seen = date.today() - timedelta(days=30)
    db.commit()

    _publish(_row("HealthEdge, d/b/a UST HealthProof", **kw))

    assert _live(db) == [("HealthEdge, d/b/a UST HealthProof", 120)]
    kept = db.scalars(select(Notice).where(Notice.is_superseded.is_(False))).one()
    assert kept.notice_date == first_seen


@pytest.mark.parametrize(
    "other",
    [
        _row("TerrAscend", 75),
        _row("TerrAscend", None),
        _row("TerrAscend", notice_date=date(2026, 3, 9)),
        _row("TerrAscend", city="Detroit"),
        _row("Unrelated Foundry"),
        _row("TerrAscend", address="900 Elm St"),
    ],
    ids=["count", "no-count", "date", "city", "employer", "street-number"],
)
def test_unproven_matches_stay(db, other) -> None:
    _publish(_row("TerrAcsend", address="12 Main St"))
    _publish(other)
    assert len(_live(db)) == 2


def test_one_row_split_into_its_sites(db) -> None:
    _publish(_row("USC", 75))
    sites = [_row("USC Keck", 40), _row("USC Norris", 20), _row("USC Village", 15)]
    _publish(*sites)
    assert _live(db) == [("USC Keck", 40), ("USC Norris", 20), ("USC Village", 15)]


def test_sites_joined_into_one_row(db) -> None:
    _publish(_row("Yelloh East", 1), _row("Yelloh West", 5))
    _publish(_row("Yelloh", 6))
    assert _live(db) == [("Yelloh", 6)]


def test_split_with_another_total_stays(db) -> None:
    _publish(_row("USC", 75))
    _publish(_row("USC Keck", 40), _row("USC Norris", 20))
    assert len(_live(db)) == 3


def test_sites_pair_with_their_own_address(db) -> None:
    _publish(_row("Acem Foods A", address="1 Oak St"), _row("Acem Foods B", address="2 Elm St"))
    _publish(_row("Acme Foods B", address="2 Elm St"), _row("Acme Foods A", address="1 Oak St"))
    assert _live(db) == [("Acme Foods A", 120), ("Acme Foods B", 120)]


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("Walmart Store 3528", "Walmart Store 3356"),
        ("Inc.", "LLC"),
        ("Macy's", "Kohl's"),
    ],
)
def test_different_employers(a, b) -> None:
    assert not same_employer(a, b)
