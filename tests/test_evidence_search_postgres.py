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

from warn_v2.db.models import (
    VECTOR_SIZE,
    Base,
    Company,
    CompanyArticle,
    EvidencePassage,
    EvidenceVector,
    Notice,
)
from warn_v2.evidence.search import search_evidence
from warn_v2.evidence.vectors import embed_evidence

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
    engine = create_engine(_PG_URL, connect_args={"options": f"-csearch_path={schema},public"})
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


def _letter(pg: Session, key: str, words: str, *, company: Company | None = None,
            employer="Acme Ohio", day: date | None = date(2026, 5, 1), **kw) -> None:
    pg.add(Notice(notice_id=key, state="OH", employer=employer, notice_date=day,
                  company_id=company.id if company else None, pdf_path=f"{key}.pdf", **kw))
    pg.flush()
    pg.add(EvidencePassage(notice_id=key, position=0, text=words))
    pg.flush()


def test_letters_are_found_with_their_notice(pg):
    acme = _company(pg, "Acme")
    unit = _company(pg, "Acme Ohio LLC", canonical_company_id=acme.id)
    _letter(pg, "a", "We lost the submarine contract.", company=unit)
    _letter(pg, "b", "We lost the submarine contract.", company=acme)  # the same, another site
    _letter(pg, "old", "An older submarine letter.", company=acme, is_superseded=True)
    _letter(pg, "empty", "", employer="Submarine Works")
    [found] = search_evidence(pg, "submarine")
    assert (found.kind, found.company_id, found.company) == ("letter", acme.id, "Acme")
    assert (found.article_id, found.topic, found.published_on) == (None, None, date(2026, 5, 1))
    assert found.url.endswith(f"/notices/{found.notice_id}")
    assert found.source_name == "WARN letter to Ohio"
    assert search_evidence(pg, "submarine", topic="closure") == []


def test_letter_filters_and_notices_without_company_or_date(pg):
    acme = _company(pg, "Acme")
    _letter(pg, "a", "Closing for lack of demand.", company=acme, day=date(2024, 1, 1))
    _letter(pg, "b", "Closing after a fire.", employer="Beta", day=None)
    _letter(pg, "c", "Closing after a flood.", employer="Gamma", day=None,
            effective_date=date(2026, 6, 1))
    _story(pg, acme, "Acme closing")

    def keys(**kw) -> set[str | None]:
        return {e.notice_id for e in search_evidence(pg, "closing", **kw)}

    assert keys() == {"a", "b", "c", None}
    assert keys(company_id=acme.id) == {"a", None}
    assert keys(after=date(2026, 5, 15)) == {"c"}
    assert keys(before=date(2024, 6, 1)) == {"a"}
    [beta] = [e for e in search_evidence(pg, "fire")]
    assert (beta.company_id, beta.company, beta.published_on) == (None, "Beta", None)


class _Fake:
    """Two meanings: texts about money and the rest. Records what it was given."""

    def __init__(self) -> None:
        self.seen: list[str] = []

    def texts(self, texts) -> list[list[float]]:
        self.seen += texts
        return [self.question(t) for t in texts]

    def question(self, question: str) -> list[float]:
        money = any(w in question.lower() for w in ("money", "cash", "debt"))
        return [1.0, 0.1 if money else 1.0] + [0.0] * (VECTOR_SIZE - 2)


def test_search_by_meaning_needs_no_shared_word(pg):
    fake = _Fake()
    acme, beta = _company(pg, "Acme"), _company(pg, "Beta")
    _story(pg, acme, "Acme opens a cafe")
    _story(pg, acme, "Acme is drowning in debt", day=date(2024, 1, 1))
    _story(pg, acme, "Acme cash is hidden", hidden_at=datetime.now(UTC))
    rejected = _story(pg, acme, "Acme cash rejected later", fits=None)
    report = _story(pg, beta, "BETA CORP: costs of closing sites", source="sec", fits=None)
    pg.add(EvidencePassage(article_id=report.id, position=0, text="We ran out of cash."))
    _letter(pg, "a", "Our debt is due.", company=acme)
    _letter(pg, "empty", "")
    stats = embed_evidence(pg, fake)
    assert (stats.embedded, stats.left) == (5, 0)
    assert {"BETA CORP: We ran out of cash.", "Acme Ohio: Our debt is due."} <= set(fake.seen)
    assert not any("hidden" in t or "costs of closing" in t for t in fake.seen)
    rejected.fits = False
    pg.flush()

    def found(**kw) -> list[str]:
        return [e.text for e in search_evidence(
            pg, "money?", meaning=fake.question("money?"), **kw)]

    assert search_evidence(pg, "money?") == []
    assert set(found()[:3]) == {
        "Acme is drowning in debt", "We ran out of cash.", "Our debt is due."}
    assert found()[3:] == ["Acme opens a cafe"]
    assert found(company_id=beta.id) == ["We ran out of cash."]
    assert found(before=date(2024, 6, 1)) == ["Acme is drowning in debt"]
    assert "Our debt is due." not in found(topic="closure")


def test_embedding_continues_and_follows_its_source(pg):
    acme = _company(pg, "Acme")
    first = _story(pg, acme, "Acme closes")
    assert embed_evidence(pg, _Fake(), max_minutes=0).left == 1
    assert embed_evidence(pg, _Fake()).embedded == 1
    _story(pg, acme, "Acme closes again")
    assert embed_evidence(pg, _Fake()).embedded == 1
    pg.delete(first)
    pg.commit()
    assert pg.query(EvidenceVector).count() == 1
