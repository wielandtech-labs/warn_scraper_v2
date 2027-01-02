"""Event grouping: notices that restate one layoff count its workers once."""
from __future__ import annotations

from datetime import date, timedelta

from sqlalchemy import func, select

from warn_v2.db.models import Company, Location, Notice
from warn_v2.pipeline.events import (
    MAX_GAP_DAYS,
    EventInput,
    assign_events,
    group_events,
    street_key,
)
from warn_v2.pipeline.storage import upsert_notices
from warn_v2.scrapers.base import NoticeRow

D0 = date(2022, 1, 10)


def _n(nid, days, count, *, company="acme", facility=1, amend=False, supp=False, **site):
    return EventInput(
        notice_id=nid, company_key=company, facility_key=facility,
        notice_date=D0 + timedelta(days=days) if days is not None else None,
        layoff_count=count, is_amendment=amend, is_supplemental=supp, **site,
    )


def _shape(assigned):
    return {nid: (a.event_id, a.counted_layoffs) for nid, a in assigned.items()}


# ----- pure rules -----

def test_rolling_restatements_count_once():
    # Stryker Lakeland's shape: every letter restates the ~500 total.
    got = _shape(group_events([
        _n("a", 0, 523), _n("b", 150, 495), _n("c", 170, 497),
        _n("d", 300, 543), _n("e", 420, 530),
    ]))
    assert got == {
        "a": ("a", 523), "b": ("a", 0), "c": ("a", 0),
        "d": ("a", 20),  # 20 above the event's 523 so far
        "e": ("a", 0),
    }
    assert sum(c for _, c in got.values()) == 543


def test_gap_counts_from_latest_notice_and_is_inclusive():
    got = _shape(group_events([
        _n("a", 0, 100), _n("b", MAX_GAP_DAYS, 100), _n("c", 2 * MAX_GAP_DAYS + 1, 100),
    ]))
    assert got["b"] == ("a", 0)
    assert got["c"] == ("c", 100)  # one day past the gap: a new layoff


def test_different_counts_are_separate_layoffs():
    got = _shape(group_events([_n("a", 0, 100), _n("b", 30, 200), _n("c", 60, 105)]))
    assert got == {"a": ("a", 100), "b": ("b", 200), "c": ("a", 5)}


def test_newest_matching_event_wins():
    got = _shape(group_events([_n("a", 0, 100), _n("b", 30, 116), _n("c", 60, 112)]))
    assert got["c"] == ("b", 0)  # matches both; continues the latest run


def test_small_counts_never_match_on_count_alone():
    got = _shape(group_events([_n("a", 0, 6), _n("b", 30, 6)]))
    assert got == {"a": ("a", 6), "b": ("b", 6)}


def test_amendment_joins_whatever_its_count():
    # WV "Update to Previous Notice": the count fell from 140 to 9 remaining.
    got = _shape(group_events([_n("a", 0, 140), _n("b", 60, 9, amend=True)]))
    assert got == {"a": ("a", 140), "b": ("a", 0)}


def test_amendment_without_an_earlier_notice_stands_alone():
    assert _shape(group_events([_n("b", 60, 9, amend=True)])) == {"b": ("b", 9)}


def test_keys_must_match():
    got = _shape(group_events([
        _n("a", 0, 100), _n("b", 30, 100, company="other"), _n("c", 30, 100, facility=2),
    ]))
    assert {e for e, _ in got.values()} == {"a", "b", "c"}


def test_standalone_cases():
    got = _shape(group_events([
        _n("a", 0, 100),
        _n("same_day", 0, 100),          # two sites filed together, not a restatement
        _n("supp", 30, 100, supp=True),  # IL supplemental adds workers
        _n("nofac", 30, 100, facility=None),
        _n("nodate", None, 100),
    ]))
    assert all(eid == nid for nid, (eid, _) in got.items())


def test_unknown_counts():
    got = _shape(group_events([
        _n("a", 0, None), _n("b", 30, 50, amend=True), _n("c", 40, None, amend=True),
    ]))
    # An event with no count yet takes the first one it hears.
    assert got == {"a": ("a", None), "b": ("a", 50), "c": ("a", None)}


def test_result_does_not_depend_on_input_order():
    rows = [_n("a", 0, 500), _n("b", 90, 500), _n("c", 120, 480), _n("d", 10, 30)]
    assert _shape(group_events(rows)) == _shape(group_events(list(reversed(rows))))


# ----- one site under two locations (a location is one city + ZIP) -----

def _joined(first: dict, second: dict, counts=(100, 100)) -> bool:
    got = group_events([
        _n("a", 0, counts[0], city="mason", facility=1, **first),
        _n("b", 30, counts[1], city="mason", facility=2, **second),
    ])
    return got["b"].event_id == "a"


def test_same_street_address_joins_across_zips():
    # Kaiser Pleasanton: one address, the second ZIP mistyped.
    a, b = {"zip": "94588", "street": "5810 owen"}, {"zip": "91101", "street": "5810 owen"}
    assert _joined(a, b, (49, 51))
    assert not _joined(a, b, (49, 90))  # still needs a similar count


def test_other_sites_in_the_city_stay_apart():
    # Two Marriotts in Manhattan, 1,265 workers each.
    a, b = {"zip": "10036", "street": "1535 broa"}, {"zip": "10006", "street": "85 west"}
    assert not _joined(a, b)
    assert not _joined(a, b | {"amend": True})
    assert not _joined({"zip": "10036"}, {"zip": "10006"})  # no address: no proof


def test_missing_zip_joins_only_on_the_same_count():
    assert _joined({"zip": "45040"}, {})
    assert not _joined({"zip": "45040"}, {}, (100, 105))
    assert not _joined({"zip": "45040", "street": "1 main"}, {"street": "2 main"})


def test_amendment_finds_its_notice_under_another_zip():
    # Republic National, Cincinnati: the original and two updates, three counts of 56.
    got = _shape(group_events([
        _n("a", 0, 56, city="cincinnati", facility=1, zip="43215"),
        _n("b", 62, 56, city="cincinnati", facility=2, zip="45215", amend=True),
        _n("c", 101, 56, city="cincinnati", facility=1, zip="43215", amend=True),
    ]))
    assert got == {"a": ("a", 56), "b": ("a", 0), "c": ("a", 0)}


def test_own_location_comes_before_the_rest_of_the_city():
    got = group_events([
        _n("here", 0, 100, city="mason", facility=1, zip="45040"),
        _n("there", 20, 100, city="mason", facility=2, zip="45036"),
        _n("upd", 40, 80, city="mason", facility=1, zip="45040", amend=True),
    ])
    assert got["upd"].event_id == "here"


def test_street_key():
    for a, b in [
        ("5301 W. Idlewild Avenue, Tampa", "5301 Idlewild Avenue, Tampa"),
        ("1643 N.W. 136th Ave., Building H", "1643 NW 136th Ave"),
        ("7 RIVERPARK PLACE EAST", "7 RIVER PARK PLACE EAST"),
        ("1100 East 7th", "1100 East 7th Street"),
    ]:
        assert street_key(a) == street_key(b) is not None
    assert street_key("800 S Jordan Creek Pkwy") != street_key("801 S Jordan Creek Pkwy")
    assert street_key("85 Broad St.") != street_key("85 West Street")
    for none in (None, "", "Several NYC sites", "9th and Oak St", "100 West"):
        assert street_key(none) is None


# ----- database pass -----

def _notice(db, nid, days, count, *, company, location, superseded=False, state="FL"):
    n = Notice(
        notice_id=nid, state=state, employer=company.name,
        notice_date=D0 + timedelta(days=days), layoff_count=count,
        company_id=company.id, location_id=location.id, is_superseded=superseded,
    )
    db.add(n)
    return n


def _setup(db):
    co = Company(name="Stryker")
    loc = Location(state="FL", city="Lakeland")
    db.add_all([co, loc])
    db.flush()
    return co, loc


def _live_total(db):
    return db.scalar(
        select(func.sum(Notice.counted_layoffs)).where(Notice.is_superseded.is_(False))
    )


def test_assign_events_writes_and_is_idempotent(db):
    co, loc = _setup(db)
    for i, (days, count) in enumerate([(0, 500), (100, 500), (200, 530)]):
        _notice(db, f"n{i}", days, count, company=co, location=loc)
    db.flush()
    assert _live_total(db) == 1530  # the ORM copies layoff_count until grouping

    stats = assign_events(db, ["fl"])
    assert stats == {"notices": 3, "joined": 2, "updated": 3}
    assert _live_total(db) == 530
    assert {n.event_id for n in db.scalars(select(Notice))} == {"n0"}

    assert assign_events(db)["updated"] == 0


def test_superseded_anchor_hands_its_workers_on(db):
    co, loc = _setup(db)
    a = _notice(db, "a", 0, 500, company=co, location=loc)
    _notice(db, "b", 60, 500, company=co, location=loc)
    db.flush()
    assign_events(db)
    assert _live_total(db) == 500

    a.is_superseded = True
    db.flush()
    assign_events(db)
    db.expire_all()
    assert _live_total(db) == 500
    assert db.get(Notice, "b").event_id == "b"


def test_merged_companies_group_together(db):
    canon = Company(name="Boeing")
    loc = Location(state="FL", city="Titusville")
    db.add_all([canon, loc])
    db.flush()
    alias = Company(name="The Boeing Company", canonical_company_id=canon.id)
    db.add(alias)
    db.flush()
    _notice(db, "a", 0, 200, company=canon, location=loc)
    _notice(db, "b", 30, 200, company=alias, location=loc)
    db.flush()
    assign_events(db)
    assert _live_total(db) == 200


def test_assign_events_limits_to_given_states(db):
    co, loc = _setup(db)
    _notice(db, "fl1", 0, 100, company=co, location=loc)
    _notice(db, "fl2", 30, 100, company=co, location=loc)
    db.flush()
    assert assign_events(db, ["TX"]) == {"notices": 0, "joined": 0, "updated": 0}
    assert _live_total(db) == 200


def _row(day: int, count: int, **kw) -> NoticeRow:
    return NoticeRow(
        state="WV", employer="Arch Coal", city="Cowen", zip="26206",
        notice_date=D0 + timedelta(days=day), layoff_count=count, **kw,
    )


def test_upsert_regroups_and_syncs_amendment_flag(db):
    upsert_notices(db, [_row(0, 140)])
    upsert_notices(db, [_row(60, 9)])
    assert _live_total(db) == 149  # different counts, no flag: two layoffs

    # The next scrape reads the source's "Update to Previous Notice" marker.
    upsert_notices(db, [_row(0, 140), _row(60, 9, is_amendment=True)])
    db.expire_all()
    assert _live_total(db) == 140
    later = db.scalars(select(Notice).where(Notice.layoff_count == 9)).one()
    assert later.is_amendment and later.counted_layoffs == 0


def test_same_building_under_two_zips_counts_once(db):
    co = Company(name="Gottschalks")
    locs = [Location(state="CA", city="Fresno", zip=z) for z in ("93720", "93729")]
    db.add_all([co, *locs])
    db.flush()
    _notice(db, "a", 0, 339, company=co, location=locs[0]).address = "7 RIVERPARK PLACE EAST"
    _notice(db, "b", 83, 300, company=co, location=locs[1]).address = "7 RIVER PARK PLACE EAST"
    db.flush()
    assign_events(db)
    assert _live_total(db) == 339
