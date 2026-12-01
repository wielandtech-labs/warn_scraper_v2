"""Per-state notice periods for the estimated effective_date."""
from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta

import pytest

from warn_v2.db.models import Company, Notice
from warn_v2.notice_period import (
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


def test_insert_uses_state_notice_period(db):
    nd = date(2026, 3, 1)
    upsert_notices(db, [
        NoticeRow(state="NY", employer="Acme NY", notice_date=nd, city="Albany"),
        NoticeRow(state="KY", employer="Acme KY", notice_date=nd, city="Lexington"),
    ])
    db.commit()

    by_state = {n.state: (n.effective_date, n.effective_date_estimated) for n in db.query(Notice)}
    assert by_state == {"NY": (nd + timedelta(days=90), True),
                        "KY": (nd + timedelta(days=60), True)}


def test_insert_with_source_date_is_not_estimated(db):
    upsert_notices(db, [NoticeRow(state="NY", employer="Acme", notice_date=date(2026, 3, 1),
                                  effective_date=date(2026, 5, 30), city="Albany")])
    db.commit()
    assert not db.query(Notice).one().effective_date_estimated


def test_reupsert_with_source_date_clears_flag_and_without_keeps_it(db):
    nd = date(2026, 3, 1)
    row = NoticeRow(state="NY", employer="Acme", notice_date=nd, city="Albany")
    upsert_notices(db, [row])
    db.commit()

    upsert_notices(db, [row])  # re-scrape, still no date: estimate stays
    db.commit()
    notice = db.query(Notice).one()
    assert (notice.effective_date, notice.effective_date_estimated) == (
        nd + timedelta(days=90), True)

    upsert_notices(db, [replace(row, effective_date=date(2026, 6, 15))])  # amendment
    db.commit()
    db.expire_all()
    notice = db.query(Notice).one()
    assert (notice.effective_date, notice.effective_date_estimated) == (date(2026, 6, 15), False)


def _bare(db, nid, state, notice_date, effective_date=None, estimated=False):
    company = Company(name=nid)
    db.add(company)
    db.flush()
    db.add(Notice(notice_id=nid, state=state, employer=nid, notice_date=notice_date,
                  effective_date=effective_date, effective_date_estimated=estimated,
                  company_id=company.id))
    db.commit()


def test_backfill_fills_missing_with_state_period(db):
    nd = date(2026, 3, 1)
    _bare(db, "nj", "NJ", nd)

    assert backfill_effective_dates(dry_run=False) == {"updated": 1}
    db.expire_all()
    notice = db.query(Notice).one()
    assert notice.effective_date == nd + timedelta(days=90)
    assert notice.effective_date_estimated


def test_audit_counts_flagged_estimates(db):
    nd = date(2026, 3, 1)
    _bare(db, "a", "NY", nd, nd + timedelta(days=90), estimated=True)
    _bare(db, "b", "NY", nd, nd + timedelta(days=90))  # real date at the minimum
    _bare(db, "c", "NY", nd, nd + timedelta(days=75))

    [ny] = [a for a in audit_states(db, state_filter="NY", today=date(2026, 12, 1))
            if a.state == "NY"]
    assert ny.estimated_dates == 1
