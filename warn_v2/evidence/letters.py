"""The sentences of a filing letter that say why, without the people in it.

A letter names a contact person, its signer, officials and sometimes the
workers, and most of it is the same legal text in every letter. So only whole
sentences between the greeting and the signature that speak of a reason are kept,
and of those, one that may name a person or say how to reach one is dropped.
Losing a good sentence is better than publishing somebody's name.
"""
from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from warn_v2.db.models import EvidencePassage, Notice
from warn_v2.evidence.filings import passages
from warn_v2.letters.facts import has_contact
from warn_v2.pdf_extract import _extract_text

log = logging.getLogger(__name__)

MIN_WORDS, MAX_WORDS = 6, 100

_GREETING = re.compile(
    r"^[^\S\n]*(?:dear\b[^\n]*|to whom it may concern[^\n]*|ladies and gentlemen[^\n]*)$",
    re.IGNORECASE | re.MULTILINE)
_CLOSING = re.compile(
    r"^[^\S\n]*(?:(?:very )?(?:truly|sincerely)(?: yours)?|yours (?:very )?(?:truly|sincerely)"
    r"|respectfully(?: (?:submitted|yours))?|(?:best |kind |warm |with )*regards|cordially"
    r"|(?:cc|enclosures?|attachments?)\b[^\n]*)[^\w\n]*$",
    re.IGNORECASE | re.MULTILINE)
# A full stop after these does not end a sentence.
_ABBREVIATION = re.compile(
    r"(?:\b(?:inc|corp|co|ltd|llc|st|ste|ave|blvd|rd|dr|mr|mrs|ms|no|nos|dept|bldg|jr|sr|vs|etc|"
    r"stat|sec|tit|ch|u\.s|u\.s\.c|c\.f\.r|a\.m|p\.m|e\.g|i\.e|d\.b\.a|n\.a|jan|feb|mar|apr|aug|"
    r"sept?|oct|nov|dec)|\b[A-Z])\.$", re.IGNORECASE)
_REASON = re.compile(
    r"\bdue to\b|\bbecause\b|\bresult(?:s|ed|ing)? (?:of|from)\b|\bin (?:light|response|view)\b"
    r"|\bowing to\b|\bcaused? by\b|\battribut|\breasons?\b|\bcontracts?\b|\brelocat|\bbankrupt"
    r"|\bchapter (?:7|11)\b|\binsolven|\breceivership|\bsale\b|\bsell(?:s|ing)?\b|\bsold\b|\bacqui"
    r"|\bmerge|\bpurchase|\beconom|\brestructur|\breorgani|\bfinanc|\bfund(?:s|ing|ed)?\b"
    r"|\bconsolidat|\bcovid|\bpandemic|\bcoronavirus|\bfires?\b|\bstorm|\bhurricane|\bflood"
    r"|\blease\b|\bdemand\b|\bmarkets?\b|\bloss(?:es)?\b|\blost\b|\bdeci(?:ded|sion)|\bunable\b"
    r"|\bstrateg|\bforesee|\bunforesee|\bcosts?\b|\btransition", re.IGNORECASE)
_REACH = re.compile(
    r"@|\bcontact|\bquestions?\b|\b(?:tele)?phone\b|\bcall(?:ing)?\b|\be-?mail|\bext\b|\bfax\b"
    r"|\breach(?:ed)? (?:me|us|out|at)\b|\bundersigned\b|\bnames?\b|\bsigned\b"
    r"|\b\d{3}[-.\s]\d{4}\b|\bwww\.|https?:",
    re.IGNORECASE)
_TITLE = (
    r"(?:mayor|governor|president|director|manager|officer|superintendent|representative|"
    r"secretary|treasurer|agent|coordinator|commissioner|chair(?:man|woman|person)?|administrator|"
    r"supervisor|counsel|attorney|trustee|receiver|partner|owner|founder|ceo|cfo|coo|chro|svp|evp|"
    r"vp|senator|judge|sheriff|steward|honorable|hon)"
)
_NAME = r"[A-Z][a-z'\u2019]+(?:[ -](?:[A-Z]\.?|[A-Z][\w'\u2019]+)){1,3}"
# The most common ones, for a person named without a title. Not those that are
# also a place or a word (Austin, Grant, Dale). Companies named after a person
# are lost too.
_FIRST_NAMES = (
    "Aaron|Abigail|Adam|Adrian|Alan|Albert|Alex|Alexander|Alice|Alicia|Alison|Allison|Alyssa|"
    "Amanda|Amelia|Amy|Andre|Andrea|Andrew|Andy|Angela|Angelo|Anita|Ann|Anna|Anne|Annette|"
    "Anthony|Antonio|Arlene|Arthur|Audrey|Barbara|Barry|Becky|Benjamin|Bernard|Beth|Betty|"
    "Bill|Blake|Bob|Bobby|Bonnie|Brad|Bradley|Brandon|Brenda|Brent|Brett|Brian|"
    "Brittany|Bruce|Bryan|Caleb|Calvin|Candace|Carl|Carla|Carlos|Carol|Caroline|Carolyn|Carrie|"
    "Cassandra|Catherine|Cathy|Cecilia|Chad|Charlene|Charles|Charlie|Cheryl|Chris|"
    "Christina|Christine|Christopher|Cindy|Claire|Clarence|Claudia|Clifford|Cody|Colin|Colleen|"
    "Connie|Connor|Corey|Courtney|Craig|Curt|Curtis|Cynthia|Damon|Dan|Daniel|Danielle|"
    "Danny|Darlene|Darrell|Darren|Darryl|Dave|David|Deb|Debbie|Deborah|Debra|Delores|Denise|"
    "Dennis|Derek|Derrick|Devin|Diana|Diane|Dianne|Donald|Donna|Donnie|Doris|Dorothy|Doug|"
    "Douglas|Duane|Dustin|Dwayne|Dwight|Eddie|Edgar|Edith|Edward|Edwin|Eileen|Elaine|Eleanor|"
    "Elena|Elizabeth|Ellen|Emily|Emma|Eric|Erica|Erik|Erika|Erin|Ernest|Ethan|Evan|"
    "Evelyn|Felicia|Fernando|Floyd|Frances|Francisco|Frank|Fred|Frederick|Gail|Gary|Geoff|"
    "Geoffrey|George|Gerald|Gina|Gladys|Glenn|Gloria|Greg|Gregory|Hannah|Harold|Harry|"
    "Harvey|Heather|Heidi|Helen|Henry|Herbert|Herman|Howard|Hugh|Ian|Irene|Isaac|Ivan|Jack|"
    "Jackie|Jacob|Jacqueline|Jaime|Jake|James|Jamie|Jane|Janet|Janice|Jared|Jasmine|Jason|"
    "Javier|Jeanne|Jeff|Jeffrey|Jen|Jenna|Jennifer|Jenny|Jeremiah|Jeremy|Jerry|Jesse|Jessica|"
    "Jill|Jim|Joan|Joanne|Jodi|Jody|Joe|Joel|John|Johnny|Jon|Jonathan|Jorge|Jose|Joseph|"
    "Joshua|Joyce|Juan|Juanita|Judith|Judy|Julia|Julian|Julie|Justin|Karen|Karl|Kate|"
    "Katherine|Kathleen|Kathryn|Kathy|Katie|Kayla|Keith|Kelly|Ken|Kendra|Kenneth|Kenny|Kerry|"
    "Kevin|Kim|Kimberly|Kristen|Kristin|Kristina|Kurt|Kyle|Larry|Laura|Lauren|Leah|Leonard|"
    "Leroy|Leslie|Lillian|Linda|Lindsay|Lindsey|Lisa|Lois|Loretta|Lori|Louise|Lucille|Lucy|"
    "Luis|Luke|Manuel|Marc|Marcia|Margaret|Margie|Maria|Marie|Marilyn|Mario|Marissa|Marjorie|"
    "Mark|Marlene|Martha|Marvin|Mary|Mathew|Matt|Matthew|Maureen|Maurice|Maxine|Megan|Melanie|"
    "Melinda|Melissa|Melvin|Meredith|Michael|Micheal|Michelle|Miguel|Mike|Mildred|"
    "Miranda|Mitch|Molly|Monica|Monique|Nadine|Nancy|Natalie|Natasha|Nathan|Neal|Neil|Nicholas|"
    "Nick|Nicole|Nina|Noah|Nora|Norma|Olivia|Omar|Oscar|Pam|Pamela|Patricia|Patrick|"
    "Paul|Paula|Pauline|Pedro|Peggy|Pete|Peter|Phil|Philip|Phillip|Phyllis|Rachel|Rafael|"
    "Ralph|Ramon|Randall|Randy|Raul|Ray|Raymond|Rebecca|Regina|Renee|Rhonda|Ricardo|Richard|"
    "Rick|Ricky|Rita|Robert|Roberta|Roberto|Robin|Robyn|Rodney|Roger|Roland|Ron|Ronald|Ronnie|"
    "Rosemary|Roy|Ruben|Russell|Ruth|Ryan|Sabrina|Sally|Sam|Samantha|Samuel|Sandra|Sara|Sarah|"
    "Scott|Sean|Sergio|Seth|Shane|Shannon|Sharon|Shaun|Shawn|Sheila|Shelly|Sheri|Sherri|"
    "Sherry|Sheryl|Shirley|Sonia|Sophia|Stacey|Stacy|Stan|Stanley|Stephanie|Stephen|Steve|"
    "Steven|Susan|Suzanne|Sylvia|Tamara|Tammy|Tanya|Tara|Ted|Teresa|Teri|Terrance|"
    "Terri|Terry|Theresa|Thomas|Tiffany|Tim|Timothy|Tina|Todd|Tom|Toni|Tony|Tonya|Traci|"
    "Tracy|Travis|Trevor|Tricia|Tyler|Valerie|Vanessa|Veronica|Vicki|Vickie|Victor|"
    "Victoria|Vincent|Vivian|Walter|Wanda|Wayne|Wendy|Wesley|William|Willie|Yolanda|Yvette|"
    "Yvonne|Zachary"
)
_PERSON = re.compile(
    rf"\b(?:Mr|Mrs|Ms|Miss|Dr(?!,)|Messrs|Esq)\b"
    rf"|\b(?i:{_TITLE})\b\W{{1,3}}{_NAME}"
    rf"|{_NAME}, (?:[\w&]+ ){{0,4}}(?i:{_TITLE})\b"
    rf"|\b(?:{_FIRST_NAMES}) (?:[A-Z]\.? )?[A-Z][a-z]"
    # A letter typed in capitals.
    rf"|\b(?:{_FIRST_NAMES.upper()}) (?:[A-Z]\.? )?[A-Z]{{2}}"
    rf"|\b(?:MR|MRS|MS|MAYOR|GOVERNOR|SENATOR)\b\.? [A-Z]{{2}}"
    # A talk with somebody, who may go by a first name: "I asked Chip to ...".
    r"|\b(?:I|[Hh]e|[Ss]he) (?:asked|told|informed|said|met|spoke)\b"
    r"|\b(?!(?:We|They|It)\b)[A-Z][a-z]+ emphasi[sz]ed\b")
_COMPANY = re.compile(r"\b(?:inc|llc|llp|lp|corp|corporation|company|co|ltd|group)\b", re.I)
# "FROM: ... DATE: ...": a memo's or a form's fields, not a sentence. A page
# header in the middle of one repeats the addressee.
_FIELDS = re.compile(
    r"\b(?:from|to|date|name|title|re|subject|address|county|region):\s|\bpage \d+ of \d+\b"
    # "Each union's chief elected officer is as follows: ...", an address block.
    r"|\belected offic|\bdislocated worker unit\b.*\d{5}", re.IGNORECASE)
_WORD = re.compile(r"[^\W\d_]{3,}")


def prose(text: str) -> str:
    """The sentences of a letter that give a reason and name nobody, in order."""
    text = text.replace("\u00a0", " ")
    greeting = _GREETING.search(text)
    start = greeting.end() if greeting else 0
    closing = _CLOSING.search(text, start)
    end = closing.start() if closing else len(text)
    people = _people(text[:start], text[end:] if closing else "", greeting[0] if greeting else "")
    return " ".join(s for s in _sentences(text[start:end]) if _keep(s, people))


def _people(head: str, tail: str, greeting: str) -> set[str]:
    """Words of the names in the address and signature blocks. A page header
    repeats them in the middle of the letter."""
    dear = greeting if re.match(r"\W*dear\b", greeting, re.IGNORECASE) else ""
    blocks = [dear, *re.findall(rf"(?i:attn|attention|mr|mrs|ms|dr|hon)\b\W*({_NAME})", head)]
    # The signer comes first, or after the company; then the title and the city.
    lines = re.findall(rf"^\W*({_NAME})(?:, [JS]r\.?)?\W*$", "\n".join(tail.splitlines()[:8]),
                       re.MULTILINE)
    blocks += [line for line in lines if not _COMPANY.search(line)][:1]
    return {w.casefold() for b in blocks for w in _WORD.findall(b)}


def _sentences(text: str) -> list[str]:
    out: list[str] = []
    for part in re.split(r"(?<=[.!?])\s+(?=[\"\u201c(]?[A-Z0-9])", " ".join(text.split())):
        if out and _ABBREVIATION.search(out[-1]):
            out[-1] += f" {part}"
        else:
            out.append(part)
    return out


def _keep(sentence: str, people: set[str]) -> bool:
    words = sentence.split()
    plain = sum(w.strip(".,;:()\"\u201c\u201d'\u2019").isalpha() for w in words)
    return (
        MIN_WORDS <= len(words) <= MAX_WORDS
        and sentence[-1] in ".!"  # the questions are those of a form
        and plain >= 0.7 * len(words)  # not a table
        and _REASON.search(sentence) is not None
        and not _FIELDS.search(sentence)
        and not has_contact(sentence)
        and not _REACH.search(sentence)
        and not _PERSON.search(sentence)
        and not any(w.casefold() in people for w in re.findall(r"[A-Z][^\W\d_]+", sentence))
    )


@dataclass
class Stats:
    indexed: int = 0
    no_reason: int = 0
    missing: int = 0
    failed: int = 0


def index_letters(
    session: Session, pdf_dir: Path, *, state: str | None = None, max_minutes: float = 60
) -> Stats:
    """Read every stored letter that has no passages yet, newest first, committing
    each one. When the time is up, the next run continues."""
    stop = time.monotonic() + max_minutes * 60
    stats = Stats()
    query = (
        select(Notice.notice_id, Notice.pdf_path)
        .where(
            Notice.pdf_path.is_not(None),
            Notice.is_superseded.is_(False),
            ~select(EvidencePassage.id)
            .where(EvidencePassage.notice_id == Notice.notice_id).exists(),
        )
        .order_by(Notice.notice_date.desc().nulls_last(), Notice.notice_id)
    )
    if state is not None:
        query = query.where(Notice.state == state.upper())
    todo = session.execute(query).all()
    session.commit()  # don't sit in a transaction while reading scans
    for notice_id, pdf_path in todo:
        if time.monotonic() > stop:
            break
        try:
            text = _extract_text((pdf_dir / str(pdf_path)).read_bytes())
            # An empty passage marks a letter without a reason as read. So does a
            # scan without text: reading those again each night would use up the time.
            found = passages(prose(text).replace("\x00", "")) or [""]
            for position, passage in enumerate(found):
                session.add(EvidencePassage(notice_id=notice_id, position=position, text=passage))
            session.commit()
        except FileNotFoundError:
            stats.missing += 1
            continue
        except Exception:
            # One broken PDF must not keep the older ones waiting every night.
            log.exception("could not index the letter of %s", notice_id)
            session.rollback()
            stats.failed += 1
            continue
        if found == [""]:
            stats.no_reason += 1
        else:
            stats.indexed += 1
    return stats
