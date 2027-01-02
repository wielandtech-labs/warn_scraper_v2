"""Conservative company-name normalization for consolidation.

`canonical_name` produces a comparison key that collapses *legal-form* variants
of the SAME company ("Acme Inc" / "Acme, LLC" / "ACME" -> "acme") without
collapsing genuinely different companies. It strips ONLY true legal-entity
suffixes — deliberately NOT the descriptive words in
``enrichment/lookup.py:_LEGAL_SUFFIXES`` (group/holdings/services/technologies/…),
which distinguish real companies and would over-merge ("Smith Services" vs
"Smith Technologies").
"""
from __future__ import annotations

import html
import re
import unicodedata
from collections.abc import Collection
from functools import cache
from urllib.parse import urlsplit

# True legal-entity suffixes only. Order doesn't matter; matched token-wise after
# punctuation is stripped, so "L.L.C" -> "llc" and "L L C" both normalize away.
_LEGAL_SUFFIXES: frozenset[str] = frozenset({
    "inc", "incorporated", "llc", "llp", "lllp", "lp", "ltd", "limited",
    "corp", "corporation", "co", "company", "plc", "pllc", "pc", "pa",
    "lc", "gmbh", "sa", "ag", "nv", "bv",
})

_PUNCT = re.compile(r"[^\w\s]")
_WS = re.compile(r"\s+")
# Store/location-number markers that distinguish branches of ONE company:
#   "(1045) San Diego LGBT Community Center"  -> drop the leading "(1045)"
#   "Food 4 Less #364"                        -> drop the "#364"
# Stripped before tokenizing so all branches collapse to the same key.
_LEADING_STORE_NO = re.compile(r"^\s*\(\s*\d+\s*\)\s*")
_HASH_STORE_NO = re.compile(r"#\s*\d+")
# OH files a revision as "UPDATE 2 Acme Inc": the same company as "Acme Inc".
_LEADING_UPDATE = re.compile(r"^\W*updated?\b(?:\s+\d+\b)?[\s:]+", re.IGNORECASE)


# Site-designator patterns for search_name (display-case query cleaning, distinct
# from canonical_name's lowercase comparison key). search_name strips the noise
# WARN filings wrap around the real company name so provider/EDGAR type-ahead can find
# it. Aggressive stripping is paired with acceptance-side certainty guards
# (match_is_consistent / is_unsearchable + the provider's similarity threshold),
# so casting a wide net can never persist a *wrong* unique id — at worst it degrades
# to today's no-match.
_TRAILING_SITE_NO = re.compile(r"(?:\s+\d{3,})+\s*$")
# u2013 = en dash; some WARN sources use it instead of a hyphen. The dash rule
# requires whitespace around the dash so hyphenated names ("Mercedes-Benz",
# "Jo-Ann", "MBV-CA") are untouched.
_DASH_SEGMENT = re.compile(r"\s+[-–]\s+(?P<seg>[^-–]+?)\s*$")  # noqa: RUF001
# "Good Sports Plus Ltd. dba Arc" / "GMRI, Inc. d/b/a Eddie V's" -> keep the
# legal entity before the trade name (consume an optional leading comma too).
_DBA = re.compile(r"\s*,?\s+(?:d/b/a/?|d\.b\.?a\.?|dba)\s+.*$", re.IGNORECASE)
# "TC&Js Enterprises, franchise operator of Chick-fil-A" -> drop the descriptive
# clause. Keyed on markers so it never cuts a ", Inc."/law-firm-style name.
_DESCRIPTIVE_CLAUSE = re.compile(
    r"\s*,\s*(?:a |an )?(?:franchise|franchisee|operator|division|subsidiary|"
    r"formerly|f/k/a|a/k/a|n/k/a)\b.*$",
    re.IGNORECASE,
)
# "Advance Stores Company, Incorporated and its subsidiary, Golden State ..." ->
# keep the parent. The subsidiary keyword trails "and its" rather than a bare
# comma, so _DESCRIPTIVE_CLAUSE (comma-anchored) misses it.
# "Welcome Wagon a subsidiary of Move Inc." has no comma either.
_SUBSIDIARY_CLAUSE = re.compile(
    r"\s+(?:and\s+its\s+subsidiar(?:y|ies)\b|"
    r"(?:a\s+)?(?:wholly[\s-]*owned\s+)?subsidiary\s+of\b|a\s+division\s+of\b).*$",
    re.IGNORECASE,
)
# "Harriet Carter Gifts, Inc.; Fresh Finds LLC": several entities, keep the first.
_SEMICOLON_LIST = re.compile(r"(?<=\w\w|\w\.)\s*;.*$")
# "Kmart -- Store # 3608 -- Lakeland", "General Motors, LLC \u2014 Lansing Region":
# unlike a single hyphen these never sit inside a name, so no spaces are needed.
_WIDE_DASH = re.compile(r"\s*(?:--+|\u2014)\s*(?P<seg>.*)$")
# "Take 5 Department 189", "K-Mart Store No. 3321", "Dick's ... Store #12".
_STORE_NO_TAIL = re.compile(
    r"[\s,-]+(?:store|unit|department|dept)\.?\s*(?:no\.?|number|#)?\s*:?\s*#?\s*\d+\b(?P<seg>.*)$",
    re.IGNORECASE,
)
# "Arch Coal, Inc.            ICG Hazard, LLC": a run of blanks is a lost line
# break or column gap (Kentucky's list); the company comes first.
_BLANK_RUN = re.compile(r"(?<=\w\w|\w\.)[ \u00a0]{4,}.*$", re.DOTALL)
# "Teleflex 2025 Maple Grove Manufacturing": Minnesota appends year, city, sector.
_YEAR_CITY_SECTOR = re.compile(
    r"[\s-]+20[12]\d(?:-\d+)?\s+[A-Z0-9].{0,40}\b(?:Manufacturing|Retail|Information|"
    r"Warehousing|Utilities|(?:Other|Professional) Services|Admin & Support(?: Services)?|"
    r"Social Assist)\s*$"
)
# "Regulus Group LLC's Tampa Facility": what follows belongs to the entity.
_ENTITY_POSSESSIVE = re.compile(
    r"(?<=\w)(?P<suffix>[\s,]+(?:inc|corp|corporation|company|llc)\.?)'s?\s.*$", re.IGNORECASE
)
# Trailing footnote/status annotation introduced by a spaced asterisk:
# "... *Due to COVID-19 Tampa, FL 33607". The required leading whitespace keeps
# mid-name stars ("E*Trade") safe.
_TRAILING_STAR_NOTE = re.compile(r"\s+\*.*$")
# An unbalanced trailing "(" with no closing paren: "Tyson Foods, Inc. (Amarillo
# B-Shift Operations". Balanced parens keep their ")", so this never fires on them.
_TRAILING_OPEN_PAREN = re.compile(r"\s*\([^()]*$")
# Any trailing parenthetical, applied repeatedly: "(Remote Employees ...)",
# "(KI Jones Elementary)", "(6230)". Supersedes the old numeric-only rule.
# Tolerates trailing footnote stars glued to the paren ("(CANCELLED)**").
_TRAILING_PAREN = re.compile(r"\s*\([^()]*\)\**\s*$")
# Same for square brackets: "GE Transportation Systems ... [Erie Plant]".
_TRAILING_BRACKET = re.compile(r"\s*\[[^\[\]]*\]\**\s*$")
# Trailing 1-2 digit affected-count, only when it directly follows a closing
# paren/bracket or the word "county" ("DuPont (Pickaway) 65"). The anchor keeps
# real short-number names ("Motel 6", "Pier 1", "Take 5 Oil Change") safe;
# 3+-digit counts are already handled by _TRAILING_SITE_NO.
_TRAILING_PAREN_COUNT = re.compile(r"([)\]]|\bcounty)\s*\d{1,2}\s*$", re.IGNORECASE)
# Dangling conjunction left over from a truncated multi-entity name:
# "Alliance Castings Company, LLC Alliance (Stark) 394 and".
_TRAILING_CONJ = re.compile(r"\s+(?:and|&|at)\s*$", re.IGNORECASE)
# Leading filing-status noise: bare star wrappers ("**JC Penney (Cancelled)",
# "*RESCINDED* Advanced Packaging, Inc.") and UPPERCASE status words
# ("UPDATE First Brands Group ..."). Case-sensitive on the words so an ordinary
# name like "Update Parts Inc" is never touched; a wrong strip on a genuinely
# star-named company degrades to a no-match per the module contract.
_LEADING_NOISE = re.compile(
    r"^\s*(?:\*+\s*|(?:UPDATED?|AMENDED|AMENDMENT|REVISED|RESCINDED|CORRECTED|"
    r"CANCELLED)\b\**[:\s-]+)"
)
# Appended worksite address, anchored on a trailing US state+ZIP — high
# precision. The leading-number requirement keeps real leading-number names
# ("10x Genomics", "3M", "10 Roads") safe; the middle is length-bounded so a
# digit-prefixed name without a real ZIP can't trigger catastrophic backtracking.
_TRAILING_ADDR_ZIP = re.compile(r"\s+\d{1,6}\s+.{0,80}?\b[A-Z]{2}\s+\d{5}(?:-\d{4})?\s*$")
# The same without a ZIP. Needs a street word, or "Forever 21 Retail, CA" and
# "Century 21 Real Estate, PA" read as addresses.
_TRAILING_ADDR_STATE = re.compile(
    r"\s+\d{1,6}\s+[^,]{0,40}?\b(?:Street|St|Avenue|Ave|Road|Rd|Boulevard|Blvd|Drive|Dr|"
    r"Lane|Ln|Way|Parkway|Pkwy|Circle|Court|Ct|Place|Pl|Highway|Hwy|Center|Plaza)\b"
    r".{0,60},\s*[A-Z]{2}(?:\s+0)?\s*$"  # Virginia writes a missing ZIP as "0"
)
# Notes a state's list appends to the employer: "PSA Airlines COVID19",
# "Friday Health Plans Update", "Lockheed Martin-Rev to 7/20/15 WARN".
_TRAILING_NOTE = re.compile(
    r"[\s*/-]+(?:covid[\s-]*(?:19)?|updated?|revised|amended|(?:mass\s+)?layoffs?|"
    r"(?:possible\s+)?closing|rif|(?:rev(?:ised|ision)?|correction)\s+to\s+\d.*)\s*$",
    re.IGNORECASE,
)
# Bank charter / "et al" tails. Two words must remain: "Harris N.A." alone
# would search for any company called Harris.
_TRAILING_CHARTER = re.compile(
    r"(?<=\w)(?P<sep>,?\s+)(?:N\.\s?A\.?|FSB|F\.S\.B\.?|(?i:et\.?\s?al\.?))\s*$"
)
_TRAILING_THE = re.compile(r",\s*the\s*$", re.IGNORECASE)
# Trailing facility descriptors: "Target Corp. Distribution Center" -> the
# parent; "Home Depot Design Center" -> "Home Depot". Kept narrow — only words
# that are unambiguously facility tags, never a company's own name (so "5 Star
# Logistics Center" / "X Data Center" are left intact).
_FACILITY_SUFFIX = re.compile(
    r"\s+(?:distribution|design|fulfillment)\s+(?:center|centre)\s*$",
    re.IGNORECASE,
)

# Single tokens too generic to search on their own: an aggressive strip that
# collapses a name to one of these (e.g. "Alliance (Piera Barbaglia ...)"
# -> "Alliance") would only ever match the provider by luck, so we skip the lookup.
_GENERIC_SINGLE_TOKENS: frozenset[str] = frozenset({
    "alliance", "services", "service", "solutions", "group", "associates",
    "partners", "holdings", "enterprises", "industries", "systems",
    "management", "center", "consulting", "logistics", "ministries",
    "foundation", "institute", "international", "national", "regional",
    "store",
})
# Pieces of a name that a source cut up ("Operations", "LLC", "and"): enriched as
# Marathon Petroleum, a gun store and others. Too common inside real names to
# join the set above, which also weakens match_is_consistent.
_GENERIC_ALONE: frozenset[str] = _GENERIC_SINGLE_TOKENS | _LEGAL_SUFFIXES | {
    "and", "communications", "entertainment", "facility", "hotel", "local", "operations",
    "plastics", "products", "resources",
}
# Joining words ignored when checking that a match stays faithful to the original.
_STOPWORDS: frozenset[str] = frozenset({
    "the", "of", "and", "for", "at", "in", "on", "to", "a", "an",
})
# Non-distinctive tokens for the faithfulness check: a match sharing ONLY one of
# these with the original is not evidence it's the same company ("Acme Healthcare"
# vs "Sutter Healthcare"). Superset of the single-token denylist plus common
# industry/descriptor words.
_GENERIC_MATCH_TOKENS: frozenset[str] = _GENERIC_SINGLE_TOKENS | frozenset({
    "health", "healthcare", "staffing", "restaurant", "restaurants", "hospital",
    "medical", "clinic", "care", "company", "corporation", "global", "american",
    "us", "usa", "capital", "financial", "technology", "technologies",
    "school", "schools", "transportation", "distribution", "manufacturing",
})
# Curly quotes (often arriving via HTML entities like &rsquo;) -> ASCII, so
# "McDonald" + curly apostrophe searches the same as "McDonald's".
_SMART_QUOTES = {
    0x2018: "'", 0x2019: "'", 0x201A: "'", 0x201B: "'",
    0x201C: '"', 0x201D: '"',
}


def search_name(name: str | None) -> str:
    """Clean a WARN company name into an external-search query.

    WARN filings wrap the real company name in per-site designators, worksite
    addresses, dba trade names, and descriptive clauses that make exact-ish
    search miss the actual entity. This strips all of that while preserving
    case. Aggressive by design: the acceptance-side guards (the provider's
    similarity threshold, ``is_unsearchable``, ``match_is_consistent``) ensure a
    wrong strip degrades to a no-match rather than a wrong unique id.
    """
    if not name:
        return ""
    s = html.unescape(name).translate(_SMART_QUOTES)  # "McDonald&rsquo;s" -> "McDonald's"
    s = s.replace("_x000D_", " ")  # Excel's escaped carriage return
    s = _cut_blank_run(s.strip())
    # Collapse embedded newlines/runs of whitespace up front: every trailing-
    # anchored rule below uses ``.*$``, which can't cross a "\n", so a multi-line
    # stored name would silently defeat the descriptive/paren/address strips.
    s = _WS.sub(" ", s)
    # "Caf\u00e9" -> "Cafe": the provider and other states spell it without accents.
    s = "".join(c for c in unicodedata.normalize("NFD", s) if not unicodedata.combining(c))
    # Leading status noise can stack ("**RESCINDED** Acme"); strip until stable,
    # but never down to nothing.
    head = s
    while True:
        stripped = _LEADING_NOISE.sub("", head, count=1)
        if stripped == head:
            break
        head = stripped
    if head.strip():
        s = head
    s = _SEMICOLON_LIST.sub("", s)
    s = _strip_tail(_WIDE_DASH, s)
    s = _LEADING_STORE_NO.sub("", s)
    s = _HASH_STORE_NO.sub(" ", _strip_tail(_STORE_NO_TAIL, s))
    s = _DBA.sub("", s)
    s = _DESCRIPTIVE_CLAUSE.sub("", s)
    s = _SUBSIDIARY_CLAUSE.sub("", s)
    s = _ENTITY_POSSESSIVE.sub(r"\g<suffix>", s)
    s = _YEAR_CITY_SECTOR.sub("", s)
    s = _truncate_repeated_entity(s)
    s = _truncate_entity_list(s)
    # Trailing junk stacks in layers ("... (Trumbull) 150": the count hides the
    # parenthetical from the paren rule), so run the whole trailing block to a
    # fixed point — each pass only ever shortens the string, so this terminates.
    while True:
        prev = s
        s = _TRAILING_STAR_NOTE.sub("", s)
        s = _TRAILING_OPEN_PAREN.sub("", s)
        s = _TRAILING_ADDR_ZIP.sub("", s)
        s = _TRAILING_ADDR_STATE.sub("", s)
        s = _TRAILING_NOTE.sub("", s)
        s = _TRAILING_THE.sub("", s)
        charterless = _TRAILING_CHARTER.sub("", s)
        if len(charterless.split()) >= 2:
            s = charterless
        # Trailing parens/brackets can stack ("Foo (Bar) (1234)"); strip until stable.
        while True:
            stripped = _TRAILING_BRACKET.sub("", _TRAILING_PAREN.sub("", s))
            if stripped == s:
                break
            s = stripped
        s = _TRAILING_PAREN_COUNT.sub(r"\1", s)
        s = _TRAILING_CONJ.sub("", s)
        s = _strip_dash_segment(s)
        s = _FACILITY_SUFFIX.sub("", s)
        s = _TRAILING_SITE_NO.sub("", s)
        if s == prev:
            break
    s = _WS.sub(" ", s).strip(" ,")
    return s if s else name


# Trade-name extraction for the dba retry: everything AFTER the marker, the
# mirror image of _DBA (which keeps the legal entity). Includes aka/fka — a
# former or alternate name is still a searchable identity.
_DBA_EXTRACT = re.compile(
    r"\b(?:d/b/a|d\.b\.?a\.?|dba|a/k/a|a\.k\.a\.?|aka|f/k/a|f\.k\.a\.?|fka)\b"
    r"[./:\s]+(?P<trade>.+)$",
    re.IGNORECASE,
)


def dba_name(name: str | None) -> str | None:
    """Return the cleaned trade-name side of a dba/aka/fka clause, or None.

    ``search_name`` keeps the legal entity and drops the trade name — the right
    default, but when the legal entity misses ("Managed Services-IDS (dba
    Cardinal Health)") the trade name is the better query. Works on the raw
    name because the clause often lives inside a parenthetical that
    ``search_name`` deletes outright.
    """
    if not name:
        return None
    s = _WS.sub(" ", html.unescape(name).translate(_SMART_QUOTES))
    m = _DBA_EXTRACT.search(s)
    if not m or m.start() == 0:  # a name that IS the marker word is not a clause
        return None
    trade = search_name(m.group("trade").strip(" ,").rstrip(")]").strip(" ,"))
    if not trade or is_unsearchable(trade):
        return None
    if trade.lower() == search_name(name).lower():
        return None
    return trade


# Fallback-query shapes for alt_queries(). Each only ever SHORTENS the primary
# query to a part of it, so a retry can't wander off to a name the filing never
# mentions; the worker's faithfulness guard still vets every hit.
# "Safeway Inc. Store" / "DRUMMOND CO., INC. SHOAL CREEK MINE" -> the legal
# entity: everything up to the first legal suffix that has more words after it.
# A run of suffixes stays together ("Wickliffe Paper Company LLC-Verso Corp").
_LEGAL_HEAD = re.compile(
    r"^(?P<head>.+?(?:[\s,]+(?:"
    + "|".join(sorted(_LEGAL_SUFFIXES, key=len, reverse=True))
    + r")\b\.?)+)(?=[\s,/-]+\w)",
    re.IGNORECASE,
)
# "Aramark at General Mills" / "X @ Y" / "X c/o Y" -> the contractor, X.
_AT_SITE = re.compile(r"\s+(?:at|@|c/o)\s+", re.IGNORECASE)
# "Vistra Corp./Luminant" -> each side. The (?<!\b\w) / (?!\w\b) guards keep
# one-letter markers ("d/b/a", "c/o", "T/A") from splitting.
_SLASH = re.compile(r"(?<!\b\w)\s*/\s*(?!\w\b)")
# "Halliburton-Elmendorf" / "Walmart-Houston2" -> the part before an UNSPACED
# site dash (the spaced form is already stripped by _strip_dash_segment).
_GLUED_SITE_DASH = re.compile(r"^(?P<head>.*[A-Za-z.)])\s?-\s?(?P<tail>[A-Z0-9][\w .']*)$")
# "Pappasito's 09" -> a zero-padded store number.
_PADDED_STORE_NO = re.compile(r"\s+0\d$")
# "KV Pharmaceutical Company" finds nothing, "KV Pharmaceutical" does.
_TRAILING_COMPANY = re.compile(
    r"[\s,]+(?:company|co)\b\.?(?:,?\s*(?:inc|llc|ltd)\.?)?$", re.IGNORECASE
)
# Retries per company: each is a full provider lookup against the daily cap.
_MAX_ALT_QUERIES = 2


def _only_legal_suffixes(s: str) -> bool:
    """True when ``s`` is nothing but legal suffixes and punctuation."""
    return all(t in _LEGAL_SUFFIXES for t in _PUNCT.sub(" ", s.lower()).split())


def _glued_site_head(q: str) -> str | None:
    """Head of a ``Name-Site`` query, or None when the dash is part of the name.

    "Ritz-Carlton", "Coca-Cola", "Kerr-McGee", "Save-A-Lot" and "Mercedes-Benz"
    are hyphenated names, not sites. The split needs a head that can stand as a
    company on its own: 2+ distinctive tokens, or one when the tail carries a
    digit ("Walmart-Houston2") or the token is long ("Halliburton").
    """
    m = _GLUED_SITE_DASH.match(q)
    if not m or "-" in m.group("head").split()[-1]:  # "Save-A-Lot", "Flex-N-Gate"
        return None
    head, tail = m.group("head").strip(" ,"), m.group("tail")
    if _only_legal_suffixes(tail.split()[-1]):  # "GE Healthcare Bio-Sciences Corp."
        return None
    # Distinctive tokens only: "Managed Services-IDS" must not fall back to the
    # generic "Managed Services", which a faithful-looking stranger could match.
    words = _significant_tokens(head) - _GENERIC_MATCH_TOKENS
    if len(words) >= 2 or (len(words) == 1 and (
        any(ch.isdigit() for ch in tail) or len(next(iter(words))) >= 9
    )):
        return head
    return None


def alt_queries(name: str | None) -> list[str]:
    """Fallback provider queries for a name whose primary query missed.

    Generalizes the dba retry. The primary ``search_name`` query keeps the whole
    cleaned string, which misses when the filing glues a second entity or a
    site onto the company: the ~7,000 genuine misses at the 2026-09 halfway
    point hit 6% for "X at Y", 14% for "X/Y" and 29% for "Name-City" against
    ~60% overall. Returns up to ``_MAX_ALT_QUERIES`` distinct, searchable
    queries, best first; never the primary query itself.
    """
    if not name:
        return []
    primary = search_name(name)
    candidates: list[str | None] = [dba_name(name)]
    m = _LEGAL_HEAD.match(primary)
    if m and not _only_legal_suffixes(primary[m.end():]):  # not "Co., Inc." -> "Co."
        candidates.append(m.group("head"))
    parts = _AT_SITE.split(primary, maxsplit=1)
    candidates.append(parts[0] if len(parts) > 1 else None)
    sides = _SLASH.split(primary)
    if len(sides) > 1:
        # A later side is not anchored to the start of the name, so it can be a
        # bare place ("Corinthian Furniture Corinth/Grenada"): demand two
        # distinctive tokens before it's worth a lookup.
        candidates.append(sides[0])
        candidates.extend(
            side for side in sides[1:]
            if len(_significant_tokens(side) - _GENERIC_MATCH_TOKENS) >= 2
        )
    candidates.append(_glued_site_head(primary))
    candidates.append(_PADDED_STORE_NO.sub("", primary))
    if not any(c and search_name(c).lower() != primary.lower() for c in candidates):
        bare = _TRAILING_COMPANY.sub("", primary)
        candidates.append(bare if len(bare.split()) > 1 else None)  # not "Kodak" alone

    out: list[str] = []
    seen = {primary.lower()}
    for c in candidates:
        if not c:
            continue
        q = search_name(c)
        if q.lower() in seen or is_unsearchable(q) or not _significant_tokens(q):
            continue
        seen.add(q.lower())
        out.append(q)
        if len(out) == _MAX_ALT_QUERIES:
            break
    return out


def legal_head(name: str | None) -> str | None:
    """The legal entity a site or unit is appended to ("BASF Corporation Orrville"
    -> "BASF Corporation"), or None."""
    q = search_name(name)
    m = _LEGAL_HEAD.match(q)
    if not m or _only_legal_suffixes(q[m.end():]):
        return None
    head = m.group("head")
    if re.search(r",\s*(?:CO|PA)$", head) and canonical_name(head) in _place_names():
        return None  # "Aurora, CO Plant": CO is Colorado
    return head if _significant_tokens(head) - _GENERIC_MATCH_TOKENS else None


# Words that name a site, not a business line: "Macy's Logistics" is not here
# because a division may be a different company with its own industry.
_SITE_WORDS: frozenset[str] = frozenset(
    "store stores plant plants facility facilities warehouse office offices site sites "
    "location locations branch terminal distribution center centre ctr dc unit department "
    "dept building bldg floor suite mall airport downtown north south east west northeast "
    "northwest southeast southwest central region regional area county city corporate "
    "headquarters hq hdq retail manufacturing mfg assembly production call operations "
    "operation no number street st avenue ave road rd blvd boulevard drive dr pkwy parkway "
    "hwy highway lane ln way and the at of in".split()
) | _LEGAL_SUFFIXES


@cache
def _place_names() -> frozenset[str]:
    """Lowercase US city, county and state names and state codes."""
    from warn_v2.geo import city_centroids, county_centroids
    from warn_v2.states import STATE_NAMES

    keys = [*city_centroids._load(), *county_centroids._load()]
    names = {canonical_name(k.split("|", 1)[1]) for k in keys}
    return frozenset(
        names
        | {k.split("|", 1)[0].lower() for k in keys}
        | {n.lower() for n in STATE_NAMES.values()}
    )


def is_site_tail(tokens: list[str], states: Collection[str] = ()) -> bool:
    """True when ``tokens`` (from ``cleaned_key``) only say where or what kind of
    site: "12 cypress", "corporate office", "wichita falls store". A lone
    "center" is not one: Target Center and Wells Fargo Center are arenas.

    Places must be in one of ``states`` (where the company filed); without any,
    every US place counts."""
    places = frozenset().union(*map(_state_places, states)) if states else _place_names()
    if tokens in (["center"], ["centre"]):
        return False
    i = 0
    while i < len(tokens):
        if tokens[i] in _SITE_WORDS or tokens[i].isdigit():
            i += 1
            continue
        for n in range(min(4, len(tokens) - i), 0, -1):
            if " ".join(tokens[i : i + n]) in places:
                i += n
                break
        else:
            return False
    return True


# --- names that are only a place (#564) ---
# Words that say "one of the employer's sites", so what is left is not a name:
# "Portland - Production Facility", "Oregon - Remote Employees". "Manufacturing",
# "center" and "stores" are not here: "Canton Manufacturing", "Seattle Center" and
# "Century 21 Stores" are employers.
_SITE_EVIDENCE = re.compile(
    r"\b(?:plants?|facilit(?:y|ies)|sites?|locations?|warehouses?|offices?|"
    r"headquarters|hq|employees?|remote|statewide|maintenance|call center|"
    r"distribution (?:center|ctr))\b"
)
# Words allowed beside the place without proving anything.
_UNIT_WORDS: frozenset[str] = (
    _SITE_WORDS - _LEGAL_SUFFIXES - {"of", "county", "department", "dept"}
) | {
    "remote", "employee", "employees", "statewide", "multiple", "various", "maintenance",
}
_LEADING_SITE_NO = re.compile(r"^\s*\(?#\s*\d+")
_STREET_NUMBER = re.compile(r"\b\d+\s+\w+")
_NAME_SEGMENT = re.compile(r"\s+[-\u2013]\s+|--+|[/,()]")
# "1750 Quentin Rd." anywhere, "Walker Rd" only beside a place. Spelled-out
# words need the house number: "State Street - Boston" is a bank.
_STREET = r"(?:rd|ave|blvd|dr|hwy|pkwy|ln)"
_NUMBERED_STREET = re.compile(
    rf"^\d+ (?:\w+ ){{1,4}}(?:{_STREET}|road|avenue|boulevard|drive|highway|parkway|lane|"
    r"street|st)$"
)
# Ohio rows that lost their employer: "Warren/ Trumbull 56 (330) 385-7100 UFCW".
_CITY_COUNTY_ROW = re.compile(
    r"^([a-z. ]+)/\s*([a-z ]+?)\s+(?:\d|\(|unknown\b)", re.IGNORECASE
)
_BARE_STREET = re.compile(rf"^(?:[a-z]+ ){{1,3}}{_STREET}$")
# Words that make a place name an employer's: "City of Conway", "Lincoln University".
_EMPLOYER_WORDS = frozenset({"of", "and", "the", "county", "university", "college"})


@cache
def _state_places(state: str) -> frozenset[str]:
    """City, county and state names of one state, lowercase, plus its code."""
    from warn_v2.geo import city_centroids, county_centroids
    from warn_v2.states import STATE_NAMES

    prefix = f"{state}|"
    keys = [*city_centroids._load(), *county_centroids._load()]
    return frozenset(
        {canonical_name(k[len(prefix):]) for k in keys if k.startswith(prefix)}
        | {state.lower(), STATE_NAMES.get(state, state).lower()}
    )


def _segment_place(tokens: list[str], places: frozenset[str]) -> str | None:
    """The one place a segment names besides unit words and numbers; "" when it
    names none; None when other words, or a second place, remain."""
    def unit(ts: list[str]) -> bool:
        return all(t in _UNIT_WORDS or t.isdigit() or len(t) == 1 for t in ts)

    for size in range(len(tokens), 0, -1):  # longest first: "Plant City", "North Canton"
        for i in range(len(tokens) - size + 1):
            place = " ".join(tokens[i : i + size])
            if place in places and unit(tokens[:i] + tokens[i + size :]):
                return place
    return "" if unit(tokens) else None


def is_place_only(
    name: str | None, worksites: Collection[tuple[str, str | None, str | None]]
) -> bool:
    """True when a WARN "company" only says where the site is, so a lookup would
    return whoever else carries the place name (#564: "#3113 - Beaverton", an auto
    parts store, became the city's school district).

    ``worksites`` are the (state, city, county) of the company's notices. The
    place must exist in every state it filed in, or any state without notices.

    Plenty of employers are named after a place (Corning, Hershey, Enterprise),
    so the place alone is not enough. The name must also show it means a site (a
    facility word, a store number in front, "City/County", a state after it), or
    the notices must name no other city. Legal suffixes, "City of X" and
    "X County" always mean an employer.
    """
    from warn_v2.geo import city_centroids
    from warn_v2.states import STATE_NAMES

    q = search_name(name)
    text = _WS.sub(" ", html.unescape(name or "")).strip()
    states = {s for s, _, _ in worksites}
    places = (
        frozenset.intersection(*(_state_places(s) for s in states)) if states else _place_names()
    )

    row = _CITY_COUNTY_ROW.match(text)
    if row and all(canonical_name(p) in places for p in row.groups()):
        return True

    def split(s: str) -> list[list[str]]:
        parts = (_PUNCT.sub(" ", p.lower()).split() for p in _NAME_SEGMENT.split(s))
        return [p for p in parts if p]

    head, segments = split(q), split(text)
    words = [t for seg in head for t in seg]
    if _NUMBERED_STREET.match(" ".join(words)):
        return True
    legal = _LEGAL_SUFFIXES - {s.lower() for s in states}  # "Aurora, CO": Colorado
    if "&" in q or any(w in _EMPLOYER_WORDS or w in legal for w in words):
        return False
    if len(segments) > 1 and _BARE_STREET.match(" ".join(segments[0])):
        return all(_segment_place(seg, places) for seg in segments[1:])
    named = [_segment_place(seg, places) for seg in head]
    if None in named or not any(named):
        return False
    found = [p for p in named if p]
    tail = [_segment_place(seg, places) for seg in segments if seg not in head]
    site_text = " ".join(
        " ".join(seg) for seg in segments if _segment_place(seg, places) is not None
    )
    if (
        _SITE_EVIDENCE.search(site_text)
        or _LEADING_SITE_NO.match(text)
        or len(found) > 1
        or q.endswith("/")
        # "Berkeley - C2 Educational Systems, Inc.": the employer comes second.
        or any(seg[-1] in legal for seg in segments if seg not in head)
    ):
        return True
    if any(w not in found[0].split() and not w.isdigit() for w in words):
        return False  # "Seattle Center", "Canton Manufacturing"
    if found[0] in {STATE_NAMES.get(s, "").lower() for s in states}:
        return True
    if any(p and p != found[0] for p in tail) or _STREET_NUMBER.search(text[len(q):]):
        return False  # "DuPont (Pickaway)", "Smithfield 601 North Church Street"
    # Ohio writes "City/County", and a lone county in parentheses is no city.
    cities = [(s, city.split("/")[0]) for s, city, _ in worksites if city]
    return bool(worksites) and all(
        city_centroids.lookup(s, c) is None or canonical_name(c) == found[0] for s, c in cities
    )


def _cut_blank_run(s: str) -> str:
    """Drop what follows a wide gap, unless that leaves only a status word, a
    number or a broken phrase ("AMENDED      Acme Widgets")."""
    head = _BLANK_RUN.sub("", s)
    return s if _LEADING_NOISE.match(head + " ") or is_unsearchable(head) else head


def _strip_tail(pattern: re.Pattern[str], s: str) -> str:
    """Keep what precedes ``pattern``, unless its ``seg`` ends in a legal entity
    (same exception as ``_strip_dash_segment``)."""
    m = pattern.search(s)
    if not m or not m.start():
        return s
    tail = _PUNCT.sub(" ", m.group("seg").lower()).split()
    return s if tail and tail[-1] in _LEGAL_SUFFIXES else s[: m.start()]


def _strip_dash_segment(s: str) -> str:
    """Drop a trailing ' - <segment>' worksite tag.

    Strips any spaced-dash trailing segment unless the segment is itself a legal
    entity (ends in a legal suffix), in which case it's the real company and we
    keep the whole string. Requires a non-trivial prefix to remain.
    """
    m = _DASH_SEGMENT.search(s)
    if not m:
        return s
    seg_tokens = m.group("seg").lower().replace(",", " ").split()
    if seg_tokens and seg_tokens[-1] in _LEGAL_SUFFIXES:
        return s  # "Acme - Widgets LLC": the segment is the entity
    prefix = s[: m.start()].strip(" ,")
    return prefix if prefix else s


def _truncate_repeated_entity(s: str) -> str:
    """Collapse a comma-delimited list of near-identical entities to the first.

    "10 Roads Express LLC, 10 Roads Service, LLC, 10 Roads Logistics, LLC" all
    resolve to one company; truncate at the comma-delimited segment that repeats
    the leading two-token stem. Requires the recurrence to begin a new
    comma-segment so prose repetition ("Los Angeles County of Los Angeles") is
    left alone.
    """
    if "," not in s:
        return s
    tokens = s.split()
    if len(tokens) < 4:
        return s
    stem = " ".join(tokens[:2])
    needle = ", " + stem
    idx = s.lower().find(needle.lower(), len(stem))
    if idx > 0:
        return s[:idx].strip(" ,")
    return s


# A name this long is a roster of several companies, not one company's name.
# It is also past what a browser-driven search box can take: the provider
# types the query keystroke-by-keystroke (~0.1 s/char) inside a 30 s action
# timeout, so an untruncated roster times out and takes the whole enricher run
# down with it (2026-09-02..08: ~24 consecutive runs enriched nothing).
_ENTITY_LIST_MAX = 120


def _truncate_entity_list(s: str) -> str:
    """Collapse an over-long comma-delimited roster of entities to the first.

    "Holland America Group, Carnival UK, Westmark Hotels, Inc., Tour Alaska,
    Inc., ..." names a dozen companies; only the leading one is searchable.
    The sibling rule ``_truncate_repeated_entity`` handles the case where the
    segments are spellings of ONE company; this one handles genuinely different
    companies, so it only fires above ``_ENTITY_LIST_MAX`` — ordinary names
    with commas are left exactly as they are. A segment that is nothing but a
    legal suffix rejoins its entity ("Westmark Hotels" + ", Inc.").
    """
    if len(s) <= _ENTITY_LIST_MAX or "," not in s:
        return s
    kept: list[str] = []
    for part in (p.strip() for p in s.split(",")):
        if not part:
            continue
        if kept and _PUNCT.sub("", part).strip().lower() not in _LEGAL_SUFFIXES:
            break
        kept.append(part)
    head = ", ".join(kept).strip(" ,")
    return head if head else s


def _fuse_initialisms(tokens: list[str]) -> list[str]:
    """Fuse runs of >=2 consecutive single-letter tokens into one token.

    Punctuation stripping tokenizes "T&H" and "T & H" differently ("t h" both,
    but only after the "&" is dropped); fusing the run to "th" gives both
    spellings the same distinctive token so the faithfulness check can see
    they agree. A lone single letter ("Toys R Us") is left as-is.
    """
    out: list[str] = []
    run: list[str] = []
    for t in tokens:
        if len(t) == 1 and t.isalpha():
            run.append(t)
            continue
        out.extend(["".join(run)] if len(run) >= 2 else run)
        run = []
        out.append(t)
    out.extend(["".join(run)] if len(run) >= 2 else run)
    return out


def _significant_tokens(name: str) -> set[str]:
    """Distinctive lowercase tokens of a name (no legal suffixes, stopwords,
    pure numbers, or single chars) — the basis for the faithfulness check."""
    return {
        t
        for t in _fuse_initialisms(canonical_name(name).split())
        if t not in _STOPWORDS and not t.isdigit() and len(t) > 1
    }


# Scraped table-header fragments that ended up stored as company names
# ("# AFFECTED 85", "# AFFECTED/ EFFECTIVE DATE:").
_HEADER_ARTIFACT = re.compile(r"#\s*AFFECTED|EFFECTIVE\s+DATE", re.IGNORECASE)
# A name cut off mid-phrase upstream ("Bank of", "Medical College of"): any
# match would be pure guesswork, so don't search at all. Deliberately narrow —
# "in"/"at"/"to" would false-positive on real names ("Sonic Drive In").
_DANGLING_LAST_TOKENS: frozenset[str] = frozenset({"of", "for", "the"})
# Hard ceiling on what may reach an external search. Above this a query is
# certainly a multi-entity roster or a mangled cell that _truncate_entity_list
# could not shorten (no commas to split on) — and at the provider's 70-130 ms
# per keystroke, 150 chars is ~20 s, comfortably inside its 30 s action timeout.
_MAX_QUERY_LEN = 150


def is_unsearchable(cleaned: str) -> bool:
    """True when a cleaned query is too generic or too broken to look up: a
    lone generic token ("Alliance"), a header artifact stored as a name, a
    string with no letters at all ("#1349"), a name truncated mid-phrase
    ("Bank of"), or a query too long to type into a search box. Lets aggressive
    stripping run without risking luck-of-the-draw matches."""
    tokens = cleaned.split()
    if not tokens:
        return True
    if len(cleaned) > _MAX_QUERY_LEN:
        return True
    if len(tokens) == 1 and tokens[0].lower().strip(",)") in _GENERIC_ALONE:
        return True
    if _HEADER_ARTIFACT.search(cleaned):
        return True
    if not any(ch.isalpha() for ch in cleaned):
        return True
    return tokens[-1].lower() in _DANGLING_LAST_TOKENS


def match_is_consistent(original: str, matched: str) -> bool:
    """True if a provider match stays faithful to the original WARN name.

    Aggressive cleaning casts a wide net; this is the acceptance guard. The
    matched entity must share a *distinctive* token with the *original* name: a
    common industry word ("healthcare", "logistics") shared between two
    different firms is not evidence they're the same company, so the shared set
    must contain at least one non-generic token.
    """
    orig = _significant_tokens(original)
    if not orig:
        # Ampersand/short names ("AT&T", "H&M") reduce to no significant tokens
        # (punctuation dropped, single letters excluded), so there's nothing to
        # check faithfulness against. Auto-rejecting would lock every such
        # company out of a unique id forever; trust the provider's own match +
        # similarity threshold instead.
        return True
    shared = orig & _significant_tokens(matched)
    return bool(shared - _GENERIC_MATCH_TOKENS)


def cleaned_key(name: str | None) -> str:
    """Site-variant grouping key: canonical form of the SEARCH-cleaned name.

    More aggressive than ``canonical_name`` alone — site designators collapse
    ("ABM Industries - 1120" and "ABM Industries Incorporated" share a key), so
    use it only where an acceptance guard backs it up (sibling enrichment
    propagation), never for destructive merging.
    """
    return canonical_name(search_name(name))


def differs_only_in_spacing(a: str, b: str) -> bool:
    """True for "TalkAmerica" / "Talk America", which share no whole token, so
    ``match_is_consistent`` can't see they agree. Needs a distinctive token on
    each side: "Global Health Care" / "Global Healthcare" could be two firms."""
    ka, kb = cleaned_key(a), cleaned_key(b)
    return (
        ka != kb
        and ka.replace(" ", "") == kb.replace(" ", "")
        and bool(_significant_tokens(a) - _GENERIC_MATCH_TOKENS)
        and bool(_significant_tokens(b) - _GENERIC_MATCH_TOKENS)
    )


def canonical_name(name: str | None) -> str:
    """Return the normalized comparison key for a company name (may be "")."""
    if not name:
        return ""
    cleaned = _HASH_STORE_NO.sub(" ", _LEADING_STORE_NO.sub("", _LEADING_UPDATE.sub("", name)))
    s = _PUNCT.sub(" ", cleaned.lower())
    tokens = _WS.sub(" ", s).split()
    # Drop a single leading "the" so "The Boeing Company" keys the same as
    # "Boeing Company" (-> "boeing"). Only when other tokens remain, so a name
    # that is nothing but "The" still has something to key on.
    if len(tokens) > 1 and tokens[0] == "the":
        tokens = tokens[1:]
    # Strip trailing legal suffixes (there can be more than one, e.g. "co inc").
    while tokens and tokens[-1] in _LEGAL_SUFFIXES:
        tokens.pop()
    if not tokens:  # name was nothing but legal tokens — fall back to the lot
        tokens = _WS.sub(" ", _PUNCT.sub(" ", name.lower())).split()
    return " ".join(tokens)


def website_domain(url: str | None) -> str:
    """Bare host of a company website, for same-company matching.

    Lowercases and strips the scheme, any userinfo/port, the path, and a leading
    "www." so "http://www.boeing.com/careers" and "boeing.com" both yield
    "boeing.com". Returns "" when there is no usable host.
    """
    if not url:
        return ""
    s = url.strip().lower()
    if "//" not in s:  # bare "boeing.com/x" -> give urlsplit a netloc to find
        s = "//" + s
    host = urlsplit(s).hostname or ""
    if host.startswith("www."):
        host = host[4:]
    if "." not in host:  # not a real domain ("N/A" -> "n", "none") -> no match
        return ""
    return host
