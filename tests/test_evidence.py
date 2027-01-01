"""SEC report passages: which part of a report is kept, and when it is read."""
from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy import select

from warn_v2.db.models import Company, CompanyArticle, EvidencePassage
from warn_v2.evidence.filings import index_filings, item_section, passages

REPORT = (
    "FORM 8-K CURRENT REPORT Acme Corp 1 Main St (555) 010-0000 "
    "Item 1.01. Entry into a Material Definitive Agreement. The information in Item 2.05 below is "
    "incorporated by reference in this Item 1.01. "
    "Item\u20092.05 Costs Associated with Exit or Disposal Activities. On May 1 the board approved "
    "closing the Ohio plant. See Item 8.01 below. About 300 jobs end. "
    "Item 9.01. Financial Statements and Exhibits. Exhibit 99.1 SIGNATURES Jane Doe"
)


def test_only_the_items_own_section_is_kept():
    section = item_section(REPORT, "2.05")
    assert section.startswith("Item\u20092.05 Costs Associated")
    assert section.endswith("See Item 8.01 below. About 300 jobs end.")
    assert item_section(REPORT, "1.03") == ""


def test_the_signature_ends_the_last_section():
    text = "Item 2.05 Costs Associated with Exit Activities. Plant closes. SIGNATURE Jane Doe, CFO"
    assert item_section(text, "2.05").endswith("Plant closes.")


def test_passages_keep_every_word_within_the_size():
    text = "One two three. " * 30 + "word " * 100 + "x" * 130
    cut = passages(text, size=60)
    assert max(map(len, cut)) <= 60
    assert "".join("".join(cut).split()) == "".join(text.split())
    assert passages("") == []


class FakeWeb:
    def __init__(self, pages: dict[str, str]) -> None:
        self.pages, self.asked = pages, []

    def get(self, url: str):
        self.asked.append(url)
        return (self.pages[url], url) if url in self.pages else None


@pytest.fixture
def reports(db):
    company = Company(name="Acme Corp")
    db.add(company)
    db.flush()

    def add(url: str, source: str = "sec", **kw) -> CompanyArticle:
        article = CompanyArticle(
            company_id=company.id, url=url, title="ACME: costs of closing sites", source=source,
            topic="restructuring", source_name="SEC filing 8-K", published_on=date(2026, 5, 2),
            **kw)
        db.add(article)
        db.commit()
        return article

    return add


def test_index_reads_each_report_once_and_never_a_news_page(db, reports):
    reports("https://sec.test/a")
    reports("https://sec.test/down")
    reports("https://sec.test/odd")
    reports("https://paper.test/story", source="news")
    reports("https://acme.test/newsroom", source="company")
    web = FakeWeb({"https://sec.test/a": f"<p>{REPORT}</p>", "https://sec.test/odd": "<p>Hi</p>",
                   "https://paper.test/story": REPORT, "https://acme.test/newsroom": REPORT})
    stats = index_filings(db, web, sleep=lambda _: None)
    assert (stats.indexed, stats.no_section, stats.unavailable) == (1, 1, 1)
    assert all(url.startswith("https://sec.test/") for url in web.asked)
    [stored] = db.scalars(select(EvidencePassage))
    assert "closing the Ohio plant" in stored.text and "555" not in stored.text

    web.asked.clear()
    index_filings(db, web, sleep=lambda _: None)
    assert "https://sec.test/a" not in web.asked
