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


def test_a_table_of_contents_is_not_the_section():
    contents = ("Item 2.05 Costs Associated with Exit or Disposal Activities 2 "
                "Item 9.01 Financial Statements and Exhibits 3 ")
    assert "closing the Ohio plant" in item_section(contents + REPORT, "2.05")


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


def test_one_odd_report_does_not_stop_the_rest(db, reports, monkeypatch):
    from warn_v2.evidence import filings

    def page_text(html: str) -> str:
        if html == "odd":
            raise ValueError("odd")
        return html

    monkeypatch.setattr(filings, "page_text", page_text)
    reports("https://sec.test/odd")
    reports("https://sec.test/a")
    web = FakeWeb({"https://sec.test/odd": "odd", "https://sec.test/a": REPORT})
    stats = index_filings(db, web, sleep=lambda _: None)
    assert (stats.failed, stats.indexed) == (1, 1)


LETTER = """ACME CORP
May 1, 2026
Attn: Jordan Example
Dear Mayor Placeholder:

Acme Corp will permanently close its Ohio plant because it lost the Navy contract.
Jordan Example decided on the sale of the remaining stock last week.
The decision was made by Sam Sample, Chief Executive Officer, after a loss of funding.
Our union workers are represented because of a contract by Ms. Invented.
The closing is due to high costs, so call Pat at (555) 010-0000.
The reason was explained to William Pretend before the sale.
Employees have no bumping rights and will be paid for sixty days.
Is this separation a result of a State emergency?

Sincerely,
ACME HOLDINGS LLC
Robin Q. Madeup, Jr.
Plant Manager
"""


def test_only_reasons_without_people_are_kept_from_a_letter():
    from warn_v2.evidence.letters import prose

    assert prose(LETTER) == (
        "Acme Corp will permanently close its Ohio plant because it lost the Navy contract.")
    # A page header repeats the signer's name in the middle of a later page.
    signed = LETTER.replace("Employees have no", "Due to costs Madeup and employees have no")
    assert "Madeup" not in prose(signed)
    assert prose("") == ""
    capitals = "THE PLANT CLOSES DUE TO ITS SALE. IT WAS SOLD LAST WEEK BY WILLIAM PRETEND."
    assert prose(capitals) == "THE PLANT CLOSES DUE TO ITS SALE."


def test_common_words_of_the_greeting_are_not_names():
    from warn_v2.evidence.letters import prose

    text = ("To Whom It May Concern:\nThe plant closes on May 4 due to a lack of demand.\n"
            "Very truly yours,\nAcme Corp\nRobin Madeup\n")
    assert prose(text) == "The plant closes on May 4 due to a lack of demand."
    assert prose(text.replace("The plant", "The Acme plant")).startswith("The Acme plant")


@pytest.mark.parametrize("leak", [
    "Foreman 1 Operator 3 Zelda Madeup June 4, 2025 Page 2 of 2 Jobs end due to the sale.",
    "The jobs end due to the sale and the chief elected officer is as follows: Zelda Madeup.",
    "Dislocated Worker Unit PO Box 1 Madison, WI 53707 Zelda Madeup jobs end due to the sale.",
    "Maureen Madeup, Department of Labor, was told that the jobs end due to the sale.",
    "I asked Zelda to share the reasons behind the sale with us.",
    "Zelda emphasized that the sale is not about the quality of the work.",
])
def test_names_that_once_got_through(leak):
    from warn_v2.evidence.letters import prose

    assert prose(f"{leak} The plant closes due to high costs.") == (
        "The plant closes due to high costs.")


def test_index_reads_each_letter_once(db, tmp_path, monkeypatch):
    from warn_v2.db.models import Notice
    from warn_v2.evidence import letters

    def add(key: str, body: str | None, **kw) -> None:
        if body is not None:
            (tmp_path / f"{key}.pdf").write_text(body)
        db.add(Notice(notice_id=key, state="OH", employer="Acme", pdf_path=f"{key}.pdf", **kw))

    add("good", LETTER)
    add("blank", "")
    add("lost", None)
    add("odd", "odd")
    add("old", LETTER, is_superseded=True)
    db.add(Notice(notice_id="none", state="OH", employer="Acme"))
    db.commit()
    asked = []

    def extract(pdf: bytes) -> str:
        asked.append(pdf.decode())
        if pdf == b"odd":
            raise ValueError("odd")
        return pdf.decode()

    monkeypatch.setattr(letters, "_extract_text", extract)
    assert letters.index_letters(db, tmp_path, max_minutes=-1) == letters.Stats()
    assert asked == []
    assert letters.index_letters(db, tmp_path) == letters.Stats(
        indexed=1, no_reason=1, missing=1, failed=1)
    stored = {p.notice_id: p.text for p in db.scalars(select(EvidencePassage))}
    assert set(stored) == {"good", "blank"}
    assert stored["blank"] == "" and "lost the Navy contract" in stored["good"]

    asked.clear()
    letters.index_letters(db, tmp_path, state="ny")
    assert asked == []
    letters.index_letters(db, tmp_path)
    assert asked == ["odd"]
