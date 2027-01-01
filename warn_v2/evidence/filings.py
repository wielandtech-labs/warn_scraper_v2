"""Store what a company's 8-K says about closing, cutting, selling or failing.

Only the section under the item that made us link the report: the rest is
addresses, exhibits and other events. Reports to the SEC are public records, so
unlike a news story their text may be kept.
"""
from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from warn_v2.db.models import CompanyArticle, EvidencePassage
from warn_v2.news.sec import ITEMS, SPACING_S
from warn_v2.news.web import Web, page_text

log = logging.getLogger(__name__)

PASSAGE_CHARS = 1200
MAX_PASSAGES = 20  # of one report

_ITEM_OF = {topic: item for item, (topic, _) in ITEMS.items()}
# How the official item titles start. A report also names items in passing
# ("the information in Item 8.01 below"), which must not start or end a section.
_TITLES = (
    r"entry into|termination of|bankruptcy|mine safety|material|completion of|results of|"
    r"creation of|triggering|costs? associated|notice of|unregistered|changes? in|non-?reliance|"
    r"departure|election of|amendments?|temporary|submission|shareholder|regulation fd|"
    r"other events|financial statements"
)
_HEADING = re.compile(rf"\bitem\s*(\d\.\d\d)[\W_]*(?=(?:{_TITLES})\b)", re.IGNORECASE)
_SIGNATURE = re.compile(r"\bSIGNATURES?\b")


@dataclass
class Stats:
    indexed: int = 0
    no_section: int = 0
    unavailable: int = 0
    failed: int = 0


def item_section(text: str, item: str) -> str:
    """The text under one item's heading, or '' when it has none. The longest,
    when a table of contents names the item first."""
    best = ""
    headings = list(_HEADING.finditer(text))
    for i, heading in enumerate(headings):
        if heading[1] != item:
            continue
        end = headings[i + 1].start() if i + 1 < len(headings) else len(text)
        if signature := _SIGNATURE.search(text, heading.end(), end):
            end = signature.start()
        best = max(best, text[heading.start():end].strip(), key=len)
    return best


def passages(text: str, size: int = PASSAGE_CHARS) -> list[str]:
    """``text`` in pieces of at most ``size`` characters, cut between sentences
    where possible."""
    out: list[str] = []
    for sentence in re.split(r"(?<=[.;:!?])\s+", " ".join(text.split())):
        while len(sentence) > size:  # a table, or a list without full stops
            cut = sentence.rfind(" ", 1, size + 1)
            cut = cut if cut > 0 else size
            out.append(sentence[:cut])
            sentence = sentence[cut:].lstrip()
        if out and len(out[-1]) + 1 + len(sentence) <= size:
            out[-1] += f" {sentence}"
        elif sentence:
            out.append(sentence)
    return out


def index_filings(
    session: Session, web: Web, *, sleep: Callable[[float], None] = time.sleep
) -> Stats:
    """Read every linked report that has no passages yet, committing each one."""
    stats = Stats()
    todo = session.execute(
        select(CompanyArticle.id, CompanyArticle.url, CompanyArticle.topic)
        .where(
            CompanyArticle.source == "sec",
            CompanyArticle.hidden_at.is_(None),
            ~select(EvidencePassage.id)
            .where(EvidencePassage.article_id == CompanyArticle.id).exists(),
        )
        .order_by(CompanyArticle.id)
    ).all()
    session.commit()  # don't sit in a transaction while waiting on the network
    for article_id, url, topic in todo:
        sleep(SPACING_S)
        page = web.get(url)
        if page is None:
            stats.unavailable += 1
            continue
        try:
            section = item_section(page_text(page[0]), _ITEM_OF[topic])
            if not section:
                log.warning("no item %s section in %s", _ITEM_OF[topic], url)
                stats.no_section += 1
                continue
            for position, text in enumerate(passages(section)[:MAX_PASSAGES]):
                session.add(EvidencePassage(
                    article_id=article_id, position=position, text=text.replace("\x00", "")))
            session.commit()
        except Exception:
            # One odd report must not keep the later ones waiting every night.
            log.exception("could not index %s", url)
            session.rollback()
            stats.failed += 1
            continue
        stats.indexed += 1
    return stats
