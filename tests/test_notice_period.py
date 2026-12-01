"""Per-state notice periods for the estimated effective_date."""
from __future__ import annotations

from datetime import date, timedelta

import pytest

from warn_v2.db.models import Company, Notice
from warn_v2.notice_period import (
    estimated_effective_date,
    is_estimated_effective_date,
    notice_period_days,
)
from warn_v2.pipeline.storage import upsert_notices
from warn_v2.scrapers.base import NoticeRow
from warn_v2.scripts.audit import audit_states
from warn_v2.scripts.backfill_effective_dates import backfill_effective_dates


@pytest.mark.parametrize(
    ("state", "notice_date", "days"),
    [
        ("CA", date(2026, 3, 1), 60),
        ("ny", date(2026, 3, 1), 90),  # case-insensitive
        ("NY", date(2009, 1, 31), 60),  # before NY WARN took effect
        ("NY", date(2009, 2, 1), 90),
        ("NJ", date(2023, 4, 9), 60),  # before the 2023 amendments
        ("NJ", date(2023, 4, 10), 90),
        ("ME", date(2019, 9, 18), 60),
        ("ME", date(2019, 9, 19), 90),
        ("NE", date(2026, 7, 17), 60),
        ("NE", date(2026, 7, 18), 90),
        ("IA", date(2026, 3, 1), 60),  # shorter state period: federal 60 still binds
        ("VT", date(2026, 3, 1), 60),
        (None, date(2026, 3, 1), 60),
    ],
)
def test_notice_period_days(state, notice_date, days):
    assert notice_period_days(state, notice_date) == days


def test_is_estimated_matches_new_and_legacy_estimates():
    nd = date(2026, 3, 1)
    assert is_estimated_effective_date("NY", nd, nd + timedelta(days=90))
    assert is_estimated_effective_date("NY", nd, nd + timedelta(days=60))  # legacy flat
    assert not is_estimated_effective_date("NY", nd, nd + timedelta(days=91))
    assert not is_estimated_effective_date("CA", nd, nd + timedelta(days=90))
    assert not is_estimated_effective_date("NY", None, nd)
    assert not is_estimated_effective_date("NY", nd, None)


def test_insert_uses_state_notice_period(db):
    nd = date(2026, 3, 1)
    upsert_notices(db, [
        NoticeRow(state="NY", employer="Acme NY", notice_date=nd, city="Albany"),
        NoticeRow(state="KY", employer="Acme KY", notice_date=nd, city="Lexington"),
    ])
    db.commit()

    by_state = {n.state: n.effective_date for n in db.query(Notice)}
    assert by_state == {"NY": nd + timedelta(days=90), "KY": nd + timedelta(days=60)}


def _bare(db, nid, state, notice_date, effective_date=None):
    company = Company(name=nid)
    db.add(company)
    db.flush()
    db.add(Notice(notice_id=nid, state=state, employer=nid, notice_date=notice_date,
                  effective_date=effective_date, company_id=company.id))
    db.commit()


def test_backfill_fills_missing_with_state_period(db):
    nd = date(2026, 3, 1)
    _bare(db, "nj", "NJ", nd)

    assert backfill_effective_dates(dry_run=False) == {"updated": 1}
    db.expire_all()
    assert db.query(Notice).one().effective_date == nd + timedelta(days=90)


def test_backfill_reestimate_moves_only_stale_flat_estimates(db):
    nd = date(2026, 3, 1)
    flat = nd + timedelta(days=60)
    _bare(db, "ny-flat", "NY", nd, flat)  # stale estimate -> +90
    _bare(db, "ny-old", "NY", date(2008, 6, 1), date(2008, 7, 31))  # pre-law +60 stays
    _bare(db, "ny-real", "NY", nd, nd + timedelta(days=75))  # real date stays
    _bare(db, "ky-flat", "KY", nd, flat)  # 60 is right for KY

    assert backfill_effective_dates(dry_run=False) == {"updated": 0}  # off by default
    assert backfill_effective_dates(dry_run=True, reestimate=True) == {"updated": 1}
    db.expire_all()
    assert db.get(Notice, "ny-flat").effective_date == flat  # dry run wrote nothing

    assert backfill_effective_dates(dry_run=False, reestimate=True) == {"updated": 1}
    db.expire_all()
    got = {n.notice_id: n.effective_date for n in db.query(Notice)}
    assert got == {
        "ny-flat": nd + timedelta(days=90),
        "ny-old": date(2008, 7, 31),
        "ny-real": nd + timedelta(days=75),
        "ky-flat": flat,
    }


def test_audit_counts_state_period_estimates(db):
    nd = date(2026, 3, 1)
    _bare(db, "a", "NY", nd, nd + timedelta(days=90))
    _bare(db, "b", "NY", nd, nd + timedelta(days=60))  # legacy estimate still counted
    _bare(db, "c", "NY", nd, nd + timedelta(days=75))

    [ny] = [a for a in audit_states(db, state_filter="NY", today=date(2026, 12, 1))
            if a.state == "NY"]
    assert ny.estimated_dates == 2
