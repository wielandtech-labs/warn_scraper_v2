"""Which headlines may explain a layoff, and whether they are about this company.

Showing another company's bankruptcy on a notice is worse than showing
nothing, so every rule here prefers a miss to a wrong match.
"""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable

from warn_v2.companies.normalize import canonical_name, is_unsearchable, search_name

# First match wins, so the more telling reason comes first: "files for
# bankruptcy, will close all stores" is a bankruptcy.
_TOPICS: list[tuple[str, re.Pattern[str]]] = [
    (topic, re.compile(pattern, re.IGNORECASE))
    for topic, pattern in [
        ("bankruptcy", r"\bbankrupt\w*|\bchapter (?:7|11)\b|\binsolven\w+|\breceivership\b"),
        ("relocation", r"\brelocat\w+|\bmov(?:e|es|ing) (?:its |the )?(?:headquarters|hq|"
                       r"production|operations|manufacturing|jobs|plant)\b"),
        ("closure", r"\bclosures?\b|\bclos(?:e|es|ed|ing)\b|\bshut(?:s|ting)?[ -]?(?:down|ter\w*)"
                    r"|\bshutters?\b|\bshuttering\b|\bceas(?:e|es|ing) (?:operations|production)\b"
                    r"|\bwind(?:s|ing)?[ -]?down\b|\bliquidat\w+"),
        ("layoffs", r"\blay(?:s|ing)?[ -]?offs?\b|\blaid off\b|\bjob (?:cuts?|losses)\b"
                    r"|\b(?:cut(?:s|ting)?|eliminat\w+|slash\w*|shed(?:s|ding)?|trim\w*)\b"
                    r".{0,30}\b(?:jobs|positions|workers|employees|staff|workforce|roles)\b"
                    r"|\bworkforce reductions?\b|\breduction in force\b|\bfurlough\w*"),
        ("restructuring", r"\brestructur\w+|\breorgani[sz]\w+|\bconsolidat(?:e|es|ing|ion)\b"
                          r"|\bcost[ -](?:cutting|savings?|reductions?)\b"
                          r"|\b(?:loses|lost|loss of)\b.{0,30}\bcontract\b"),
        ("merger", r"\bacqui(?:re|res|red|ring|sition)\b|\bmerg(?:er|es|ing)\b"
                   r"|\b(?:sells|sold to|to sell|sale of|divest\w*)\b"),
        ("expansion", r"\bexpan(?:d|ds|ding|sion)\b"
                      r"|\b(?:new|opens?|opening|builds?|building)\b.{0,40}\b(?:facility|plant|"
                      r"factory|headquarters|hq|campus|warehouse|(?:distribution|fulfillment|"
                      r"manufacturing) cent(?:er|re))\b"),
    ]
]
TOPICS = tuple(topic for topic, _ in _TOPICS)

# "Closes" that shut nothing: deals, funding, share prices, weather.
_OTHER_CLOSE = re.compile(
    r"\bclos(?:e|es|ed|ing|ure)\b(?: of)?(?: (?:its|the|on|a|an|previously|announced|"
    r"\$[\d.,]+ ?\w*))* (?:acquisition|merger|deal|funding|financing|round|series|offering|"
    r"sale|transaction|purchase|ipo|placement|loan|bell|price|higher|lower|up|down|at|to|gap|"
    r"in on|for (?:the )?(?:holidays?|christmas|thanksgiving|weather|snow|storm))\b"
    r"|\b(?:shares|stocks?) clos\w+|\bgovernment shutdowns?\b"
    r"|\bclosing (?:costs|arguments|ceremony|date|remarks)\b"
    r"|\b(?:road|lane|street|bridge|school|highway) closures?\b",
    re.IGNORECASE,
)


# A law firm's or bank's client work: the deal is somebody else's.
_CLIENT_WORK = re.compile(r"\b(?:advis(?:es|ed|ing)|represent(?:s|ed|ing))\b", re.IGNORECASE)


def classify(title: str) -> str | None:
    """The topic of a headline, or None when it says nothing about why a
    company would cut, close, move or grow."""
    if _CLIENT_WORK.search(title):
        return None
    text = _OTHER_CLOSE.sub(" ", title)
    for topic, pattern in _TOPICS:
        # The words around a closed deal still say it is a merger.
        if pattern.search(title if topic == "merger" else text):
            return topic
    return None


def norm(text: str) -> str:
    """Lowercase words only; "Children's Place" and "Weil, Gotshal & Manges"
    come out the same however a site punctuates them."""
    s = "".join(
        c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c)
    ).lower()
    s = re.sub(r"['\u2018\u2019]s\b", "", s)
    s = re.sub(r"['\u2018\u2019]", "", s)
    return " ".join(w for w in re.sub(r"[^a-z0-9]+", " ", s).split() if w != "and")


def contains(text: str, phrase: str) -> bool:
    """Whole-word phrase match; both sides already through norm()."""
    return bool(phrase) and f" {phrase} " in f" {text} "


def search_names(name: str, parent: str | None = None) -> list[str]:
    """Normalized names to search a company by, or [] when none is safe.

    The parent only counts when it carries the same brand ("Stryker Employment
    Company" / "Stryker Corporation"). A holding company's news ("Bain
    Capital") is about its other companies.
    """
    def brand(raw: str) -> str:
        cleaned = search_name(raw)
        if is_unsearchable(cleaned):
            return ""
        # Drop the legal suffix from the punctuated name, so that norm() still
        # sees its apostrophes.
        words = cleaned.split()
        while len(words) > 1 and canonical_name(" ".join(words)) == canonical_name(
            " ".join(words[:-1])
        ):
            words.pop()
        out = norm(" ".join(words))
        out = out[4:] if out.startswith("the ") else out
        return out if len(out) >= 3 else ""

    own = brand(name)
    names = [own] if own else []
    up = brand(parent) if parent else ""
    if own and up and up != own:
        first = own.split()[0]
        if len(first) >= 4 and up.split()[0] == first:
            names.append(up)
    return names


def mentions_place(text: str, places: Iterable[str]) -> bool:
    """Whether normalized text names one of the (normalized) cities or states."""
    return any(contains(text, p) for p in places)


def title_is_enough(title: str, names: Iterable[str], places: Iterable[str]) -> bool:
    """Whether the headline alone ties the story to this company.

    A name of two words or more does. One word ("Target", "Gap") can be an
    ordinary word, so the headline must also name a place we expect.
    """
    text = norm(title)
    for name in names:
        if contains(text, name) and (" " in name or mentions_place(text, places)):
            return True
    return False


def names_brand(title: str, names: Iterable[str], domain: str) -> bool:
    """Whether a headline on the company's own site is about the company, not a
    blog post: it carries the first word of its name, or the site's name."""
    text = norm(title)
    label = re.sub(r"[^a-z0-9]", "", domain.split(".")[-2])
    return any(contains(text, n.split()[0]) for n in names) or label in text.replace(" ", "")


def page_confirms(page_text: str, names: Iterable[str], places: Iterable[str]) -> bool:
    """Whether an article names both the company and one of its notices' places."""
    text = norm(page_text)
    return any(contains(text, n) for n in names) and mentions_place(text, places)
