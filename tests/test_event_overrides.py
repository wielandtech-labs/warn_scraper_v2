"""Admin overrides of event grouping: split, join, confirm (and the review queue)."""
from __future__ import annotations

from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from warn_v2 import auth
from warn_v2.db.models import Company, Location, Notice, NoticeEventOverride, User
from warn_v2.pipeline.events import EventInput, assign_events, group_events

D0 = date(2025, 1, 10)
PASSWORD = "correct horse battery staple"


def _n(nid, days, count, *, facility=1, split=False, join_to=None, supp=False):
    return EventInput(
        notice_id=nid, company_key="acme", facility_key=facility,
        notice_date=D0 + timedelta(days=days), layoff_count=count,
        is_supplemental=supp, split=split, join_to=join_to,
    )


def _shape(assigned):
    return {nid: (a.event_id, a.counted_layoffs) for nid, a in assigned.items()}


# ----- pure rules -----

def test_split_keeps_a_notice_out_of_earlier_events_but_later_ones_may_join_it():
    got = _shape(group_events([
        _n("a", 0, 500), _n("b", 60, 500, split=True), _n("c", 90, 500),
    ]))
    assert got == {"a": ("a", 500), "b": ("b", 500), "c": ("b", 0)}


def test_join_ignores_the_rules():
    # Different count, no location, beyond the gap: the admin says it restates "a".
    got = _shape(group_events([
        _n("a", 0, 500), _n("b", 400, 900, facility=None, join_to="a"),
    ]))
    assert got == {"a": ("a", 500), "b": ("a", 400)}


def test_join_to_a_later_or_unknown_notice_is_ignored():
    got = _shape(group_events([
        _n("a", 0, 500, join_to="b"), _n("b", 30, 100), _n("c", 60, 50, join_to="zz"),
    ]))
    assert got == {"a": ("a", 500), "b": ("b", 100), "c": ("c", 50)}


def test_join_reaches_a_supplemental():
    got = _shape(group_events([_n("a", 0, 100), _n("s", 30, 100, supp=True, join_to="a")]))
    assert got["s"] == ("a", 0)


# ----- API -----

@pytest.fixture()
def api_client(db):
    from warn_v2.api import app
    from warn_v2.api.deps import get_db

    def _override():
        yield db

    app.dependency_overrides[get_db] = _override
    client = TestClient(app, base_url="https://testserver", raise_server_exceptions=True)
    yield client
    app.dependency_overrides.clear()


def _login_as(db, api_client, role: str) -> User:
    u = User(email=f"{role}@example.com", password_hash=auth.hash_password(PASSWORD), role=role)
    db.add(u)
    db.commit()
    assert api_client.post(
        "/api/auth/login", json={"email": u.email, "password": PASSWORD}
    ).status_code == 200
    return u


@pytest.fixture()
def lakeland(db):
    """Three ~500-worker FL letters (one event), an amendment, and a TX notice."""
    co = Company(name="Stryker")
    loc = Location(state="FL", city="Lakeland")
    db.add_all([co, loc])
    db.flush()

    def add(nid, days, count, state="FL", **kw):
        db.add(Notice(notice_id=nid, state=state, employer="Stryker", company_id=co.id,
                      location_id=loc.id if state == "FL" else None,
                      notice_date=D0 + timedelta(days=days), layoff_count=count, **kw))

    add("a", 0, 500)
    add("b", 60, 520)
    add("c", 120, 500)
    add("amend", 150, 10, is_amendment=True)
    add("tx", 200, 300, state="TX")
    add("old", 10, 400, is_superseded=True)
    db.flush()
    assign_events(db)
    db.commit()


def _total(db, state="FL"):
    db.expire_all()
    return sum(n.counted_layoffs or 0 for n in db.query(Notice).filter_by(
        state=state, is_superseded=False))


def test_requires_admin(db, api_client, lakeland):
    _login_as(db, api_client, "paid")
    assert api_client.get("/api/admin/events/review").status_code == 403
    assert api_client.put("/api/admin/events/b/override",
                          json={"action": "split"}).status_code == 403


def test_review_queue_lists_count_rule_joins_most_removed_first(db, api_client, lakeland):
    _login_as(db, api_client, "admin")
    queue = api_client.get("/api/admin/events/review").json()
    # The amendment is the state's own word; "a" is an anchor.
    # b lists 520 and adds 20 (above 500); c adds 0: both take 500 out, tie by id.
    assert [(r["notice_id"], r["restated"]) for r in queue] == [("b", 500), ("c", 500)]
    assert queue[0]["anchor"]["notice_id"] == "a" and queue[0]["city"] == "Lakeland"
    assert api_client.get("/api/admin/events/review?state=TX").json() == []


def test_split_regroups_at_once_and_leaves_the_queue(db, api_client, lakeland):
    _login_as(db, api_client, "admin")
    assert _total(db) == 520
    event = api_client.put("/api/admin/events/c/override",
                           json={"action": "split", "note": "second wave"}).json()
    assert (event["event_id"], event["notice_count"], event["counted_layoffs"]) == ("c", 2, 500)
    assert _total(db) == 1020  # c is its own layoff now; the amendment followed it
    assert [r["notice_id"] for r in api_client.get("/api/admin/events/review").json()] == ["b"]
    row = db.get(NoticeEventOverride, "c")
    assert (row.action, row.note) == ("split", "second wave")

    # A later full regroup (the nightly run) keeps it.
    assign_events(db)
    db.commit()
    assert _total(db) == 1020

    # Clearing it hands the notice back to the rules.
    assert api_client.delete("/api/admin/events/c/override").json()["event_id"] == "a"
    assert _total(db) == 520
    assert api_client.delete("/api/admin/events/c/override").status_code == 404


def test_confirm_only_clears_the_queue(db, api_client, lakeland):
    _login_as(db, api_client, "admin")
    api_client.put("/api/admin/events/b/override", json={"action": "confirm"})
    assert [r["notice_id"] for r in api_client.get("/api/admin/events/review").json()] == ["c"]
    assert _total(db) == 520


def test_join_and_its_validation(db, api_client, lakeland):
    _login_as(db, api_client, "admin")
    api_client.put("/api/admin/events/c/override", json={"action": "split"})
    assert _total(db) == 1020

    def put(nid, **body):
        return api_client.put(f"/api/admin/events/{nid}/override", json=body)

    assert put("c", action="join").status_code == 400  # no target
    assert put("a", action="join", target_notice_id="c").status_code == 400  # later target
    assert put("tx", action="join", target_notice_id="a").status_code == 400  # other state
    assert put("c", action="join", target_notice_id="old").status_code == 400  # superseded
    assert put("c", action="join", target_notice_id="nope").status_code == 404
    assert put("c", action="split", target_notice_id="a").status_code == 400  # stray target
    assert put("nope", action="split").status_code == 404

    event = put("c", action="join", target_notice_id="b").json()
    assert event["event_id"] == "a" and event["notice_count"] == 4
    assert _total(db) == 520


def test_a_join_from_another_site_does_not_move_what_the_site_matches():
    # Admin joins a 900-worker no-location notice to a; a later 800 at a's
    # site must not restate that 900 (800 vs 500 is a new layoff).
    got = _shape(group_events([
        _n("a", 0, 500), _n("x", 100, 900, facility=None, join_to="a"), _n("z", 150, 800),
    ]))
    assert got == {"a": ("a", 500), "x": ("a", 400), "z": ("z", 800)}


def test_confirm_records_the_event_and_resurfaces_when_regrouped(db, api_client, lakeland):
    _login_as(db, api_client, "admin")
    assert api_client.put("/api/admin/events/a/override",
                          json={"action": "confirm"}).status_code == 400  # not grouped
    api_client.put("/api/admin/events/b/override", json={"action": "confirm"})
    assert db.get(NoticeEventOverride, "b").target_notice_id == "a"
    assert [r["notice_id"] for r in api_client.get("/api/admin/events/review").json()] == ["c"]

    # The anchor is superseded; b is regrouped onto nothing (stands alone or
    # anchors c). The confirmation no longer describes b: it comes back.
    db.get(Notice, "a").is_superseded = True
    db.flush()
    assign_events(db)
    db.commit()
    queue = {r["notice_id"]: r for r in api_client.get("/api/admin/events/review").json()}
    assert queue["b"]["stale_action"] == "confirm"


def test_a_join_whose_target_goes_away_resurfaces(db, api_client, lakeland):
    _login_as(db, api_client, "admin")
    api_client.put("/api/admin/events/c/override", json={"action": "split"})
    api_client.put("/api/admin/events/c/override", json={"action": "join", "target_notice_id": "b"})
    assert "c" not in [r["notice_id"] for r in api_client.get("/api/admin/events/review").json()]

    db.delete(db.get(Notice, "b"))  # e.g. purge-impossible-dates
    db.flush()
    assert db.get(NoticeEventOverride, "c") is not None  # the decision is kept
    assign_events(db)
    db.commit()
    queue = {r["notice_id"]: r for r in api_client.get("/api/admin/events/review").json()}
    assert queue["c"]["stale_action"] == "join"
