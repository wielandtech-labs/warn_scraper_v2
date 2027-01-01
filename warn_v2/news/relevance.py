"""Which headlines may explain a layoff, and whether they are about this company.

Showing another company's bankruptcy on a notice is worse than showing
nothing, so every rule here prefers a miss to a wrong match.
"""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable

from warn_v2.companies.normalize import canonical_name, is_unsearchable, search_name

_SITE = (
    r"\b(?:facility|facilities|plants?|factory|factories|headquarters|hq|campus|footprint|warehouses?|"
    r"manufacturing|operations|(?:distribution|fulfillment) cent(?:er|re)s?)\b"
)

_LABOR = (
    r"\b(?:workers?|employees|staff|unions?|unionized|nurses|teachers|drivers|pilots|machinists|"
    r"mechanics|teamsters|uaw|seiu|ufcw|afscme|cwa|dockworkers|longshoremen|miners|"
    r"flight attendants|baristas|writers|actors)\b"
)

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
        ("strike", r"\b(?:on|threaten\w*|avoid\w*|avert\w*|end(?:s|ed|ing)?) strike\b"
                   r"|\bstrike (?:vote|authori[sz]ation|deadline|threat|looms|begins|ends|enters|"
                   r"continues|at|against|over|notice)\b|\bstriking\b.{0,20}" + _LABOR
                   + r"|" + _LABOR + r".{0,60}\b(?:strike|striking|walkouts?|picket\w*)\b"
                   r"|\bstrike\b.{0,40}" + _LABOR
                   + r"|\bpicket lines?\b|\bwalk\w* off (?:the )?job\b|\bwork stoppages?\b"
                   r"|\blabor dispute\b"
                   r"|\block(?:s|ed|ing)? out\b.{0,20}" + _LABOR),
        ("restructuring", r"\brestructur\w+|\breorgani[sz]\w+|\bconsolidat(?:e|es|ing|ion)\b"
                          r"|\bcost[ -](?:cutting|savings?|reductions?)\b"
                          r"|\b(?:loses|lost|loss of)\b.{0,30}\bcontract\b"),
        ("merger", r"\bacqui(?:re|res|red|ring|sition)\b|\bmerg(?:er|es|ing)\b"
                   r"|\b(?:sells|sold to|to sell|sale of|divest\w*)\b"),
        # A place of work that grows or opens, not a product line or a market.
        ("expansion", r"\bexpan(?:d|ds|ding|sion)\b.{0,60}" + _SITE
                      + r"|" + _SITE + r".{0,30}\bexpansion\b"
                      r"|\b(?:new|opens?|opening|builds?|building|breaks? ground on)\b.{0,40}"
                      + _SITE),
        # Last: "to cut 200 jobs over tariffs" is about layoffs. Not the stock market.
        ("tariffs", r"^(?!.*\b(?:stocks?|shares|markets?|wall st(?:reet)?|dow|nasdaq|futures|"
                    r"investors?|analysts?|economists?|recession|rebound|surges?|soars?|gdp|"
                    r"inflation|economy|downgrade[sd]?|jim cramer|deals?|predicts?|finds|"
                    r"top pick|says$)\b)"
                    r".*\b(?:tariffs?|trade war|import (?:duty|duties|tax(?:es)?))\b"),
    ]
]
TOPICS = tuple(topic for topic, _ in _TOPICS)
# Enough for a two-word name to count without a place.
_TELLING = {"bankruptcy", "closure", "layoffs", "strike", "tariffs"}

# "Closes" that shut nothing: deals, funding, share prices, weather.
_OTHER_CLOSE = re.compile(
    r"\bclos(?:e|es|ed|ing|ure)\b(?: of)?(?: (?:its|the|on|a|an|previously|announced|"
    r"\$[\d.,]+ ?\w*))* (?:acquisition|merger|deal|funding|financing|round|series|offering|"
    r"sale|transaction|purchase|ipo|placement|loan|bell|price|higher|lower|up|down|at|to|gap|"
    r"in on|for (?:the )?(?:holidays?|christmas|thanksgiving|weather|snow|storm))\b"
    r"|\b(?:shares|stocks?(?: markets?)?) clos\w+|\bclos(?:es?|ed|ing)\b (?:\S+ ){0,5}offerings?\b"
    r"|\bgovernment shutdowns?\b"
    r"|\bclosing (?:costs|arguments|ceremony|date|remarks|time)\b"
    r"|\b(?:up|even|too|so|highest|lowest|record|market|the|us) close\b|\bclose calls?\b"
    # A road, but not "closes Wall Street office", or a day off: "closed on Christmas".
    r"|\b(?:clos(?:e|es|ed|ing)|shut(?:s|ting)?(?: down)?) (?:\w+ ){0,3}(?:lanes?|roads?|streets?|"
    r"traffic|i-\d+|us[ -]\d+|highway|interstate)\b"
    r"(?!(?: \S+){0,2} (?:stores?|offices?|locations?|restaurants?|branch(?:es)?|shops?|sites?|"
    r"hospitals?|hotels?|plants?|factory|warehouses?|facility|center)\b)"
    r"|\bclos(?:e|es|ed|ing) (?:early|(?:on |for |all |over )*(?:the )?(?:entire )?(?:christmas|"
    r"thanksgiving|easter|new year\S*|july 4\w*|sundays|weekend))\b"
    r"|\bshut(?:s|ting)? down early\b"
    r"|\b(?:road|lane|street|bridge|school|highway|holiday|airspace) closures?\b"
    r"|\bclos(?:e|es|ed|ing) (?:\w+ ){0,5}gaps?\b|\bholiday (?:hours|schedule)\b.*"
    r"|\b(?:open(?:ed)?|closed) (?:or|and) (?:open|closed)\b.*",
    re.IGNORECASE,
)


# Strikes that are no labor dispute, and the price list of a utility.
_OTHER_STRIKE = re.compile(
    r"\b(?:air|drone|missile|rocket|lightning|bird|military|nuclear|israeli|russian|us|u\.s\.|"
    r"ukrainian|iranian|hunger|preemptive|retaliatory|deadly) ?strikes?\b"
    r"|\bairstrikes?\b|\bstrik(?:es?|ing) (?:(?:an?|the|its|new|major|right|first|"
    r"tentative|last-minute|labor|contract|union|merger|\$\S+|[mb]illion) ){0,4}"
    r"(?:deals?|agreements?|balance|partnership|pacts?|chord|gold|oil|out|zone|price|force|team|resemblance)\b"
    r"|\b(?:electric\w*|energy|power|water|gas|feed-in|mobile|data|grid|retail) tariffs?\b",
    re.IGNORECASE,
)

# Somebody else's business: a law firm's or bank's client, or a fund trading shares.
_NOT_ITS_OWN = re.compile(
    r"\b(?:advis(?:es|ed|ing)|represent(?:s|ed|ing))\b"
    r"|\bshares (?:of|sold|bought|acquired|purchased)\b|\binsider (?:sells|buys)\b"
    r"|\b(?:sells?|buys?|acquires?|purchases?)\b.{0,30}\bshares\b|\binsider selling\b"
    r"|\bsells? \$[\d,.]+ .{0,20}\bstock\b"
    r"|\b(?:sells?|buys?)\b.{0,60}\((?:nyse|nasdaq)\b.{0,12}stock\b"
    r"|\bholdings (?:cut|lowered|trimmed|raised|reduced|boosted|increased|lifted) by\b"
    r"|\b(?:stake|position|holdings) in\b"
    r"|\b(?:shareholder|investor) (?:alert|notice)\b|\bclass action\b"
    r"|\binvestigates? (?:the )?merger\b",
    re.IGNORECASE,
)


def classify(title: str) -> str | None:
    """The topic of a headline, or None when it says nothing about why a
    company would cut, close, move or grow."""
    if _NOT_ITS_OWN.search(title):
        return None
    text = _OTHER_STRIKE.sub(" ", _OTHER_CLOSE.sub(" ", title))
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


def clean_title(title: str) -> str:
    """GDELT puts spaces around punctuation: "Monroe Co . announces layoffs , closure"."""
    s = re.sub(r"\s+", " ", title).strip()
    s = re.sub(r" ([,.;:!?%)])", r"\1", s)
    return re.sub(r"([($]) ", r"\1", s)


def story_key(title: str) -> str:
    """The same for every copy of a wire story: sites add their own name to
    the headline ("... To Close All Stores | 104.1 The Edge")."""
    head = re.split(r"\s[|\u2013\u2014-]\s", title)[0]
    return norm(head if len(head.split()) >= 5 else title)


def contains(text: str, phrase: str) -> bool:
    """Whole-word phrase match; both sides already through norm()."""
    return bool(phrase) and f" {phrase} " in f" {text} "


# What is left of "AMERICA, INC., d/b/a ..." says nothing.
_NOT_NAMES = {"america", "american", "united states", "usa", "remote workers", "remote employees"}
# A date that a state filed in the name column: "June 30, 2023 (23 employees)".
_DATE = re.compile(
    r"(?:january|february|march|april|may|june|july|august|september|october|november|december)"
    r" \d+\b")
# A name of only these words is shared by many employers: "Regional Medical
# Center", "St. Mary's Medical Center", "The Primary School".
_GENERIC = frozenset(
    "behavioral care center centers children clinic college community concordia county "
    "distribution education family fish food foods francis fulfillment general good group health "
    "healthcare high holy home hospital hotel john joseph learning luke mark market mary medical "
    "memorial mercy middle natural nursing primary regional rehabilitation restaurant restaurants "
    "rural saint samaritan school schools service services solutions st store stores system "
    "systems testing university vincent".split())

# Somebody or something else with the name in it, as norm() writes it: the
# arena a bank sponsors, or another company.
_NAMESAKES = re.compile(
    r"\b(?:one wells fargo"
    r"|(?:wells fargo|citizens bank|bank of america|us bank|u s bank|tiaa bank|pnc|chase) "
    r"(?:center|park|field|stadium|arena|tower|plaza|championship|"
    r"building(?! (?:an?|new|its|the|\d+)\b))"
    r"|first citizens bank|citizens bank trust"
    r"|block (?:energy|real estate|communications|around|of|traffic|anchin)"
    r"|(?:anchin|irwin|on the) block"
    r"|great dane (?:pub|brew\w*|airlines|hilldale)"
    r"|st christopher (?:school|ce|hospital))\b")
# Property brokers announce their clients' deals as their own news.
_BROKER = re.compile(r"(?:jones lang lasalle|jll|cushman wakefield|cbre|marcus millichap)\b")
_PROPERTY_DEAL = re.compile(
    r"\b(?:sales?|sells?|sold|trades|(?:re)?financing|disposition|portfolio|notes offering|"
    r"acquired by|clos(?:e|es|ed|ing) .*(?:leases?|square))\b"
    r"|\bjones lang lasalle inc(?:orporated:|\. \(via public\))",
    re.IGNORECASE)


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
        if len(out) < 3 or out in _NOT_NAMES or out in _GENERIC or _DATE.match(out):
            return ""
        return out

    own = brand(name)
    names = [own] if own else []
    up = brand(parent) if parent else ""
    if own and up and up != own:
        first = own.split()[0]
        if len(first) >= 4 and up.split()[0] == first:
            names.append(up)
    return names


def is_generic(name: str) -> bool:
    """Whether many employers share this normalized name."""
    return all(word in _GENERIC for word in name.split())


def _without_namesakes(text: str, name: str) -> str:
    """Normalized text less the phrases that only contain the name, unless the
    company itself is called that ("Aramark at Wells Fargo Center")."""
    return text if _NAMESAKES.search(name) else _NAMESAKES.sub(" | ", text)


def _is_client_deal(title: str, topic: str | None, name: str) -> bool:
    """Whether a property broker only handled the sale or lease in the headline."""
    return (topic in {"closure", "merger", "expansion"} and bool(_BROKER.match(name))
            and bool(_PROPERTY_DEAL.search(title)))


def mentions_place(text: str, places: Iterable[str]) -> bool:
    """Whether normalized text names one of the (normalized) cities or states."""
    return any(contains(text, p) for p in places)


def is_about(
    title: str, desc: str, topic: str, names: Iterable[str], places: Iterable[str]
) -> bool:
    """Whether a story is about this company. The headline must name it. Names
    are shared, and "Target" or "Gap" are ordinary words, so the headline or
    summary must also name a place it filed for, unless the name has three
    words or more, or two and the story is of the kind a notice is about.
    With a generic name, the headline itself must name the place.
    A name that is itself such a place ("Huntington Beach") never counts.
    """
    whole = norm(title)
    places = set(places)
    for name in names:
        if name in places or _is_client_deal(title, topic, name):
            continue
        text = _without_namesakes(whole, name)
        words = name.count(" ") + 1
        if not contains(text, name) or (words <= 2 and not _capitalized(title, name)):
            continue
        generic = is_generic(name)
        if not generic and (words >= 3 or (words == 2 and topic in _TELLING)):
            return True
        # The place must stand apart from the name ("Boston Scientific").
        about = text if generic else f"{text} {norm(desc)}"
        if mentions_place(f" {about} ".replace(f" {name} ", " "), places):
            return True
    return False


def still_fits(title: str, names: Iterable[str], places: Iterable[str]) -> bool:
    """Whether a stored press story passes today's rules, as far as its headline
    can tell: rules get stricter after stories were stored."""
    topic = classify(title)
    text = norm(title)
    places = set(places)
    return topic is not None and any(
        contains(_without_namesakes(text, n), n) and not _is_client_deal(title, topic, n) and (
            not is_generic(n) or mentions_place(f" {text} ".replace(f" {n} ", " "), places))
        for n in names if n not in places)


def _capitalized(title: str, name: str) -> bool:
    """"Block lays off 900", not "resolution to block plan"; "At Home closes
    stores", not "chemicals spilt at home"."""
    capitalized = " ".join(
        norm(w) for w in title.split() if not w.lstrip("'\"(\u2018\u201c")[:1].islower()
    )
    return contains(" ".join(capitalized.split()), name)


def names_brand(title: str, names: Iterable[str], domain: str) -> bool:
    """Whether a headline on the company's own site is about the company, not a
    blog post: it carries the first word of its name, or the site's name."""
    text = norm(title)
    label = re.sub(r"[^a-z0-9]", "", domain.split(".")[-2])
    return any(contains(text, n.split()[0]) for n in names) or label in text.replace(" ", "")
