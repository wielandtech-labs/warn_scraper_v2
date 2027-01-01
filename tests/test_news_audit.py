"""The nightly news audit: its queue, its verdicts, and the skill's helper."""
from __future__ import annotations

import importlib.util
import json
from datetime import date, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from warn_v2 import auth
from warn_v2.api.routes import admin_articles
from warn_v2.db.models import Company, CompanyArticle, Location, Notice, User

DAY = date(2026, 12, 1)
HELPER = Path(__file__).parent.parent / ".claude/skills/news-audit/news_audit.py"


@pytest.fixture()
def client(db):
    from warn_v2.api import app
    from warn_v2.api.deps import get_db

    app.dependency_overrides[get_db] = lambda: db
    db.add_all([User(email=f"{r}@example.com", password_hash=auth.hash_password("long password 1"),
                     role=r) for r in ("free", "admin")])
    db.commit()
    yield TestClient(app, base_url="https://testserver")
    app.dependency_overrides.clear()


def _log_in(client, role="admin"):
    assert client.post("/api/auth/login", json={
        "email": f"{role}@example.com", "password": "long password 1"}).is_success


def _stories(db, *stories, **company):
    """One company with a notice in Vonore, TN and one long before in Ohio."""
    company = Company(name="Genera Energy Inc.", **company)
    place = Location(city="Vonore", state="TN", zip="1")
    db.add_all([company, place])
    db.flush()
    db.add_all([
        Notice(notice_id="new", state="TN", employer="G", company_id=company.id,
               location_id=place.id, notice_date=DAY),
        Notice(notice_id="old", state="OH", employer="G", company_id=company.id,
               notice_date=DAY - timedelta(days=900)),
    ])
    for n, (title, fits) in enumerate(stories, 1):
        db.add(CompanyArticle(id=n, company_id=company.id, url=f"https://n.test/{n}", title=title,
                              topic="closure", source="news", source_name="n.test",
                              published_on=DAY, fits=fits))
    db.commit()


def test_queue_and_verdicts(db, client):
    _stories(db, ("Genera Energy closing", True), ("Genera Energy closing 2", True),
             ("Genera Energy closing 3", None), ("Genera Energy closing 4", False),
             ("Crash closes road at Genera Energy", True),  # no notice shows it
             ("Genera Energy closing 6", True))
    url = "/api/admin/articles/"
    assert client.get(url + "unaudited").status_code == 401
    _log_in(client, "free")
    assert client.get(url + "unaudited").status_code == 403
    assert client.post(url + "audit", json={"checked": [1], "wrong": [1]}).status_code == 403
    _log_in(client)

    queue = client.get(url + "unaudited").json()
    assert [i["id"] for i in queue] == [6, 2, 1]
    assert (queue[0]["employer"], queue[0]["places"]) == (
        "Genera Energy Inc.", ["tennessee", "vonore"])
    assert len(client.get(url + "unaudited?limit=1").json()) == 1

    assert client.post(url + "audit", json={"checked": [1], "wrong": [2]}).status_code == 422
    # 3 is not vetted yet and 4 is already off: neither is the audit's to change.
    done = client.post(url + "audit", json={"checked": [1, 2, 3, 4], "wrong": [2, 4]})
    assert done.json() == {"checked": 2, "rejected": 1}
    db.expire_all()
    assert [db.get(CompanyArticle, n).fits for n in (1, 2, 3, 4)] == [True, False, None, False]
    assert [i["id"] for i in client.get(url + "unaudited").json()] == [6]
    # What an admin brings back stays.
    assert client.put(url + "2/keep").status_code == 200
    assert [i["id"] for i in client.get(url + "unaudited").json()] == [6]


def test_a_day_with_too_many_rejections_records_nothing(db, client, monkeypatch):
    monkeypatch.setattr(admin_articles, "MAX_AUDIT_REJECTS", 2)
    _stories(db, *[(f"Genera Energy closing {n}", True) for n in range(4)])
    _log_in(client)

    def audit(*wrong: int) -> int:
        return client.post("/api/admin/articles/audit",
                           json={"checked": [1, 2, 3, 4], "wrong": wrong}).status_code

    assert audit(1, 2, 3) == 409
    assert len(client.get("/api/admin/articles/unaudited").json()) == 4
    assert client.post("/api/admin/articles/audit",
                       json={"checked": [1, 2], "wrong": [1, 2]}).status_code == 200
    assert audit(3) == 409  # in a second call, too
    monkeypatch.setattr(admin_articles, "MAX_AUDIT_REJECT_SHARE", 0.5)
    assert audit(3) == 409  # 3 of the 4 read; ids read before don't count again
    monkeypatch.setattr(admin_articles, "MAX_AUDIT_REJECT_SHARE", 0.75)
    assert audit(3) == 200


def test_helper_submits_the_whole_queue(monkeypatch, tmp_path, capsys):
    spec = importlib.util.spec_from_file_location("news_audit", HELPER)
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    monkeypatch.setattr(helper, "QUEUE", tmp_path / "queue.json")
    story = {"employer": "Acme", "parent": None, "places": ["ohio"], "topic": "closure",
             "published_on": "2026-12-01", "source_name": "n.test", "title": "Acme closes"}
    sent: list[dict] = []

    def request(method, path, body=None):
        if method == "GET":
            return [{"id": n, **story} for n in (7, 8)]
        sent.append(body)
        return {"checked": 2, "rejected": len(body["wrong"])}

    monkeypatch.setattr(helper, "_request", request)
    helper.queue("2")
    assert "8 | Acme | ohio | closure, 2026-12-01, n.test | Acme closes" in capsys.readouterr().out
    for bad in ((), ("9",)):
        with pytest.raises(SystemExit):
            helper.submit(*bad)
    helper.submit("8")
    assert sent == [{"checked": [7, 8], "wrong": [8]}]
    assert json.loads(capsys.readouterr().out) == {"checked": 2, "rejected": 1}
    with pytest.raises(SystemExit):  # each queue once
        helper.submit("none")
