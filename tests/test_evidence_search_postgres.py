"""Evidence search. Full-text search exists only in Postgres, so this needs
``TEST_POSTGRES_URL`` (see test_upsert_postgres.py)."""
from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from warn_v2.db.models import Base, Company, CompanyArticle, EvidencePassage
from warn_v2.evidence.search import search_evidence

_PG_URL = os.environ.get("TEST_POSTGRES_URL")

pytestmark = pytest.mark.skipif(
    not _PG_URL, reason="TEST_POSTGRES_URL not set (needs a real Postgres server)"
)


@pytest.fixture
def pg() -> Iterator[Session]:
    assert _PG_URL is not None
    schema = f"test_{uuid.uuid4().hex}"
    admin = create_engine(_PG_URL, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(_PG_URL, connect_args={"options": f"-csearch_path={schema}"})
    try:
        Base.metadata.create_all(engine)
        with Session(engine) as session:
            yield session
    finally:
        engine.dispose()
        with admin.connect() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


def _company(pg: Session, name: str, **kw) -> Company:
    company = Company(name=name, **kw)
    pg.add(company)
    pg.flush()
    return company


_n = iter(range(10_000))


def _story(pg: Session, company: Company, title: str, *, source="news", topic="closure",
           day=date(2026, 5, 1), fits: bool | None = True, **kw) -> CompanyArticle:
    article = CompanyArticle(
        company_id=company.id, url=f"https://x.test/{next(_n)}", title=title, source=source,
        source_name="x.test", topic=topic, published_on=day, fits=fits, **kw)
    pg.add(article)
    pg.flush()
    return article


def _titles(pg: Session, query: str, **kw) -> list[str]:
    return [e.title for e in search_evidence(pg, query, **kw)]


def test_a_whole_question_finds_the_headline_that_answers_it(pg):
    acme = _company(pg, "Acme")
    _story(pg, acme, "Acme opens a cafe for visitors")
    _story(pg, acme, "Acme to close Ohio plant")
    _story(pg, acme, "Acme to close Ohio plant after losing Navy contract")
    assert _titles(pg, "Did Acme close because it lost a contract?")[0] == (
        "Acme to close Ohio plant after losing Navy contract")
    assert _titles(pg, "the of and") == []
    assert _titles(pg, "close & | ! ( :* 'plant") != []  # operators are only text


def test_a_hyphen_in_the_question_does_not_matter(pg):
    _story(pg, _company(pg, "Acme"), "Acme announces cost cutting plan")
    assert _titles(pg, "cost-cutting") == ["Acme announces cost cutting plan"]


def test_filters(pg):
    acme, beta = _company(pg, "Acme"), _company(pg, "Beta")
    unit = _company(pg, "Acme Ohio LLC", canonical_company_id=acme.id)
    _story(pg, acme, "Acme closing store A", day=date(2024, 1, 1))
    _story(pg, unit, "Acme closing store B", topic="layoffs")
    _story(pg, beta, "Beta closing store C")
    group = {"Acme closing store A", "Acme closing store B"}
    for member in (acme, unit):  # either record stands for the merged company
        found = search_evidence(pg, "closing", company_id=member.id)
        assert {e.title for e in found} == group
        assert {(e.company_id, e.company) for e in found} == {(acme.id, "Acme")}
    assert _titles(pg, "closing", company_id=999_999) == []
    assert _titles(pg, "closing", topic="layoffs") == ["Acme closing store B"]
    assert _titles(pg, "closing", before=date(2024, 1, 1)) == ["Acme closing store A"]
    assert set(_titles(pg, "closing", after=date(2024, 1, 2))) == {
        "Acme closing store B", "Beta closing store C"}


def test_hidden_and_rejected_stories_never_appear(pg):
    """An admin hides one copy of a wire story; the other sites' copies go too,
    also those of the company's other records."""
    acme, beta = _company(pg, "Acme"), _company(pg, "Beta")
    unit = _company(pg, "Acme Ohio LLC", canonical_company_id=acme.id)
    _story(pg, acme, "Acme will be closing all its stores", hidden_at=datetime.now(UTC))
    _story(pg, unit, "Acme will be closing all its stores | 104.1 The Edge")
    _story(pg, beta, "Acme will be closing all its stores")
    _story(pg, acme, "Stay At Home closing order", fits=False)
    _story(pg, acme, "Not checked yet: closing", fits=None)
    found = search_evidence(pg, "closing")
    assert {(e.company_id, e.title) for e in found} == {
        (beta.id, "Acme will be closing all its stores"), (acme.id, "Not checked yet: closing")}


def test_copies_of_one_story_count_once(pg):
    acme = _company(pg, "Acme")
    for site in "ABC":
        _story(pg, acme, f"Acme is closing its last Ohio plant | Station {site}")
    _story(pg, acme, "Closing")
    assert len(_titles(pg, "closing", limit=2)) == 2


def test_sec_reports_are_found_by_their_passages(pg):
    acme = _company(pg, "Acme")
    report = _story(pg, acme, "ACME CORP: costs of closing sites or cutting jobs", source="sec",
                    topic="restructuring", fits=None)
    for i, words in enumerate(["The board approved a plan.", "A tender for submarines was lost."]):
        pg.add(EvidencePassage(article_id=report.id, position=i, text=words))
    pg.flush()
    [found] = search_evidence(pg, "lost submarine tender")
    assert (found.kind, found.text, found.url) == (
        "sec", "A tender for submarines was lost.", report.url)
    report.hidden_at = datetime.now(UTC)
    pg.flush()
    assert search_evidence(pg, "lost submarine tender") == []


def test_one_report_on_two_merged_records_is_one_report(pg):
    acme = _company(pg, "Acme")
    unit = _company(pg, "Acme Ohio LLC", canonical_company_id=acme.id)
    copies = [_story(pg, c, "ACME CORP: costs of closing sites", source="sec", fits=None)
              for c in (acme, unit)]
    for report in copies:
        report.url = "https://sec.test/a"
        for i, words in enumerate(["Closing Ohio.", "Closing Texas."]):
            pg.add(EvidencePassage(article_id=report.id, position=i, text=words))
    pg.flush()
    assert sorted(e.text for e in search_evidence(pg, "closing")) == [
        "Closing Ohio.", "Closing Texas."]
    copies[0].hidden_at = datetime.now(UTC)
    pg.flush()
    assert search_evidence(pg, "closing") == []
