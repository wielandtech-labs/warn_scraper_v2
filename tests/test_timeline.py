"""The "What led to this?" timeline: what is on it, in what order, and what never is."""
from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from warn_v2.db.models import Company, CompanyArticle, EvidencePassage, Location, Notice
from warn_v2.evidence.timeline import company_timeline, notice_timeline, other_place

DAY = date(2026, 6, 1)


@pytest.fixture
def add(db):
    company = Company(name="Genera Energy Inc")
    db.add(company)
    db.flush()

    class Add:
        root = company

        def notice(self, key: str, day: date | None, city="Vonore", state="TN", **kw) -> Notice:
            place = Location(city=city, state=state)
            db.add(place)
            db.flush()
            kw = {"company_id": company.id, "event_id": key, **kw}
            n = Notice(notice_id=key, state=state, employer="Genera Energy", notice_date=day,
                       location_id=place.id, **kw)
            db.add(n)
            db.commit()
            return n

        def story(self, title: str, day: date, source="news", **kw) -> CompanyArticle:
            a = CompanyArticle(
                company_id=company.id, url=f"https://n.test/{title}/{day}", title=title,
                topic="closure", source=source, source_name="n.test", published_on=day, **kw)
            db.add(a)
            db.commit()
            return a

        def passage(self, text: str, **kw) -> None:
            db.add(EvidencePassage(text=text, **{"position": 0, **kw}))
            db.commit()

    return Add()


def test_every_kind_of_evidence_in_date_order(db, add):
    notice = add.notice("now", DAY, layoff_count=40, pdf_path="now.pdf")
    add.notice("before", date(2025, 3, 1), city="Dayton", state="OH", layoff_count=12)
    add.notice("later", date(2026, 7, 1))
    add.passage("We lost the contract.", notice_id="now")
    add.story("Genera Energy closing a plant", date(2026, 5, 1))
    add.story("Genera Energy closes for good", date(2026, 6, 20))
    sec = add.story("GENERA: costs of closing sites", date(2026, 4, 1), source="sec")
    add.passage("The board approved closing the plant.", article_id=sec.id)
    add.passage("Second part.", article_id=sec.id, position=1)

    steps = notice_timeline(db, notice)
    assert [(s.kind, s.title) for s in steps] == [
        ("notice", "WARN notice for Dayton, Ohio"),
        ("sec", "GENERA: costs of closing sites"),
        ("news", "Genera Energy closing a plant"),
        ("letter", "The employer's letter"),
        ("notice", "WARN notice for Vonore, Tennessee"),
        ("news", "Genera Energy closes for good"),
    ]
    assert [s.current for s in steps].index(True) == 4
    assert (steps[0].url, steps[0].workers) == ("/notices/before", 12)
    assert steps[1].text == "The board approved closing the plant."
    assert steps[2].text is None
    assert (steps[3].text, steps[3].url) == ("We lost the contract.", "/api/notices/now/pdf")


def test_hidden_and_rejected_stories_never_appear(db, add):
    notice = add.notice("now", DAY)
    add.story("Genera Energy closing a plant", DAY, hidden_at=datetime.now(UTC))
    add.story("Genera Energy closing a plant | Other Paper", date(2026, 5, 30))  # a copy of it
    add.story("Genera Energy closing its arena", DAY, fits=False)
    add.story("Genera Energy closing offices", DAY)
    for steps in (notice_timeline(db, notice), company_timeline(db, add.root)):
        assert [s.title for s in steps if s.kind == "news"] == ["Genera Energy closing offices"]


def test_filings_of_one_day_are_one_step_and_restated_ones_none(db, add):
    notice = add.notice("now", DAY)
    add.notice("amended", date(2026, 6, 9), event_id="now")
    day = date(2026, 1, 5)
    add.notice("a", day, layoff_count=10)
    add.notice("b", day, city="Dayton", state="OH", layoff_count=5)
    add.notice("a2", date(2026, 2, 5), event_id="a", layoff_count=10)
    add.notice("gone", date(2026, 3, 5), is_superseded=True)
    steps = notice_timeline(db, notice)
    assert [(s.title, s.workers, s.url) for s in steps if not s.current] == [
        ("2 WARN notices in Ohio, Tennessee", 15, f"/companies/{add.root.id}")]
    # An amendment leads back to what came before the first filing, without that filing itself.
    amended = notice_timeline(db, db.get(Notice, "amended"))
    assert [s.title for s in amended] == [
        "2 WARN notices in Ohio, Tennessee", "WARN notice for Vonore, Tennessee"]


def test_a_letter_filed_twice_is_shown_once_and_only_while_its_file_is_there(db, add):
    notice = add.notice("now", DAY, pdf_path="now.pdf")
    add.notice("copy", date(2026, 6, 9), event_id="now", pdf_path="copy.pdf")
    add.notice("nofile", date(2026, 6, 9), event_id="now")
    add.passage("We lost the contract.", notice_id="now")
    add.passage("We lost the contract.", notice_id="copy")
    add.passage("No longer on the site.", notice_id="nofile")
    letters = [s for s in notice_timeline(db, notice) if s.kind == "letter"]
    assert [(s.date, s.text) for s in letters] == [(DAY, "We lost the contract.")]


@pytest.mark.parametrize(("title", "place"), [
    ("Genera Energy closing Vonore plant after Dayton one", None),
    ("Genera Energy closing its Tennessee plant", None),
    ("Genera Energy closing Dayton plant", "Dayton"),
    ("Genera Energy closing Memphis, Tennessee plant", "Memphis"),
    ("Genera Energy closing West Virginia plant", "West Virginia"),
    ("Genera Energy closing Kansas City plant", None),  # which state?
    ("Genera Energy closing a mobile unit", None),
    ("Genera Energy closing plants", None),
    ("Genera Energy is closing two plants - Virginia Business", None),
])
def test_a_headline_about_another_place_is_marked(db, add, title, place):
    notice = add.notice("now", DAY)
    cities = {"Vonore", "Dayton", "Memphis", "Mobile"}
    assert other_place(title, notice, cities) == place


def test_an_employers_own_name_is_not_a_place(db, add):
    notice = add.notice("now", DAY, city="Seattle, Spokane, Renton", state="WA")
    add.root.name = "Alaska Airlines"
    for title in ("Alaska Air Group lays off 100", "Alaska Airlines cuts jobs in Ohio and Renton"):
        assert other_place(title, notice, {"Spokane", "Dayton"}) is None
    assert other_place("Alaska Air Group lays off 100 in Ohio", notice, set()) == "Ohio"


def test_the_company_timeline_shows_the_latest_first(db, add):
    for n in range(12):
        add.notice(f"n{n}", date(2026, 1, 1 + n))
    add.story("Genera Energy closes for good", date(2027, 1, 1))  # no notice near it
    steps = company_timeline(db, add.root)
    assert len(steps) == 12 and [s.top for s in steps] == [False] * 6 + [True] * 6


def test_without_a_date_or_company(db, add):
    assert notice_timeline(db, add.notice("undated", None)) == []
    alone = add.notice("alone", DAY, company_id=None)
    assert [s.current for s in notice_timeline(db, alone)] == [True]
    empty = Company(name="Nobody")
    db.add(empty)
    db.commit()
    assert company_timeline(db, empty) == []


def test_api(db, add):
    from fastapi.testclient import TestClient

    from warn_v2.api import app
    from warn_v2.api.deps import get_db

    add.notice("now", DAY)
    add.story("Genera Energy closing plants", DAY)
    app.dependency_overrides[get_db] = lambda: db
    try:
        client = TestClient(app)
        got = client.get("/api/notices/now/timeline").json()
        assert [s["kind"] for s in got] == ["news", "notice"]
        assert len(client.get(f"/api/companies/{add.root.id}/timeline").json()) == 2
        assert client.get("/api/notices/none/timeline").status_code == 404
        assert client.get("/api/companies/99/timeline").status_code == 404
    finally:
        app.dependency_overrides.clear()


def test_west_virginia_is_not_virginia(db, add):
    notice = add.notice("now", DAY, city=None, state="VA")
    title = "Genera Energy closing West Virginia plant"
    assert other_place(title, notice, set()) == "West Virginia"
    assert other_place(f"{title} and one in Virginia", notice, set()) is None
