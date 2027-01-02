"""Tests for conservative company-name normalization."""
from __future__ import annotations

import pytest

from warn_v2.companies.normalize import (
    alt_queries,
    canonical_name,
    cleaned_key,
    dba_name,
    is_place_only,
    is_site_tail,
    is_unsearchable,
    legal_head,
    match_is_consistent,
    search_name,
    website_domain,
)


def test_legal_form_variants_collapse():
    keys = {
        canonical_name("Acme Inc"),
        canonical_name("Acme, LLC"),
        canonical_name("ACME"),
        canonical_name("Acme Inc."),
        canonical_name("Acme Co."),
    }
    assert keys == {"acme"}


def test_leading_the_collapses():
    # "The Boeing Company" must key the same as "Boeing Company" / "Boeing".
    keys = {
        canonical_name("The Boeing Company"),
        canonical_name("Boeing Company"),
        canonical_name("BOEING"),
        canonical_name("The Boeing Co."),
    }
    assert keys == {"boeing"}
    assert canonical_name("The Home Depot") == "home depot"


def test_leading_the_only_token_kept():
    # A bare "The" has no other tokens — must not strip down to "".
    assert canonical_name("The") == "the"


def test_website_domain_strips_scheme_www_and_path():
    assert website_domain("http://www.boeing.com") == "boeing.com"
    assert website_domain("https://boeing.com/careers?x=1") == "boeing.com"
    assert website_domain("boeing.com") == "boeing.com"
    assert website_domain("WWW.Boeing.COM") == "boeing.com"


def test_website_domain_empty_for_missing():
    assert website_domain(None) == ""
    assert website_domain("") == ""
    assert website_domain("   ") == ""


def test_website_domain_rejects_non_domains():
    # Junk/placeholder values must not become a matchable host.
    assert website_domain("N/A") == ""
    assert website_domain("none") == ""
    assert website_domain("http://localhost") == ""


def test_descriptive_words_preserved_no_over_merge():
    # These are DIFFERENT companies — must not collapse.
    assert canonical_name("Smith Services") != canonical_name("Smith Technologies")
    assert canonical_name("Smith Services") == "smith services"
    assert canonical_name("Acme Holdings") == "acme holdings"  # 'holdings' kept


def test_multiple_trailing_legal_tokens_stripped():
    assert canonical_name("Widgets Co Inc") == "widgets"


def test_punctuation_and_whitespace():
    assert canonical_name("  Foo  &  Bar,  Inc.  ") == "foo bar"


def test_all_legal_tokens_falls_back():
    # Degenerate name made only of legal tokens — keep something rather than "".
    assert canonical_name("LLC") == "llc"


def test_leading_store_number_prefix_stripped():
    # Branches of one org distinguished only by a (NNNN) location code collapse.
    keys = {
        canonical_name("(1045) San Diego LGBT Community Center"),
        canonical_name("(1640) San Diego LGBT Community Center"),
        canonical_name("(3636) San Diego LGBT Community Center"),
    }
    assert keys == {"san diego lgbt community center"}


def test_hash_store_number_stripped():
    assert canonical_name("Food 4 Less #364") == canonical_name("Food 4 Less #12")
    assert canonical_name("Food 4 Less #364") == "food 4 less"


def test_leading_number_without_parens_is_kept():
    # "24" is part of the name, not a store code — must not be stripped.
    assert canonical_name("24 Hour Fitness USA Inc.") == "24 hour fitness usa"


def test_empty_and_none():
    assert canonical_name("") == ""
    assert canonical_name(None) == ""


# ---------------------------------------------------------------------------
# search_name — external-search query cleaning (case-preserving)
# ---------------------------------------------------------------------------

def test_search_name_strips_dash_site_segments():
    assert search_name("Google - Bordeaux") == "Google"
    assert search_name("Google - 242") == "Google"
    assert search_name("Amazon - SNA 20") == "Amazon"


def test_search_name_strips_trailing_site_numbers():
    assert search_name("MV Transportation 4499") == "MV Transportation"
    assert search_name("10x Genomics, Inc. (6230)") == "10x Genomics, Inc."


def test_search_name_strips_store_markers():
    assert search_name("(1045) San Diego LGBT Community Center") == (
        "San Diego LGBT Community Center"
    )
    assert search_name("Food 4 Less #364") == "Food 4 Less"


def test_search_name_keeps_real_names_intact():
    assert search_name("Mercedes-Benz USA") == "Mercedes-Benz USA"  # hyphen, not dash segment
    assert search_name("Jo-Ann Stores Support Center, Inc.") == (
        "Jo-Ann Stores Support Center, Inc."
    )
    assert search_name("24 Hour Fitness USA Inc.") == "24 Hour Fitness USA Inc."
    # dash segment with its own legal form is a real entity, not a site tag
    assert search_name("Acme - Widgets LLC") == "Acme - Widgets LLC"
    assert search_name("Manna Beverages MBV-CA LLC 6725") == "Manna Beverages MBV-CA LLC"


def test_search_name_degenerate_inputs():
    assert search_name("") == ""
    assert search_name(None) == ""
    assert search_name("4499") == "4499"  # nothing left after strip -> original


# ---------------------------------------------------------------------------
# search_name — aggressive cleaning, driven by real WARN names that previously
# fell through to claude/edgar without a unique id (see PR notes).
# ---------------------------------------------------------------------------

def test_search_name_strips_trailing_parentheticals():
    # Any trailing (...) — not just numeric — is a site/branch designator.
    assert search_name("Epic Games Inc. (Remote Employees in Los Angeles)") == (
        "Epic Games Inc."
    )
    assert search_name("Chevron (N. FM 1788)") == "Chevron"
    assert search_name("ABM Texas (TCC South)") == "ABM Texas"
    assert search_name("Right at School, LLC (KI Jones Elementary)") == "Right at School, LLC"
    assert search_name("Cushman & Wakefield (1000)") == "Cushman & Wakefield"
    assert search_name("Blue Shield of California (San Diego)") == "Blue Shield of California"


def test_search_name_strips_dba_clause():
    assert search_name("Good Sports Plus Ltd. dba Arc") == "Good Sports Plus Ltd."
    assert search_name("GMRI, Inc. d/b/a Eddie V's") == "GMRI, Inc."
    assert search_name("Sapango Inc., dba Tre Posti") == "Sapango Inc."


def test_search_name_strips_descriptive_clause():
    assert search_name("TC&Js Enterprises, franchise operator of Chick-fil-A") == (
        "TC&Js Enterprises"
    )
    # A plain ", Inc." clause must NOT be cut.
    assert search_name("McDonald's Restaurants of California, Inc.") == (
        "McDonald's Restaurants of California, Inc."
    )


def test_search_name_decodes_html_entities():
    assert search_name("McDonald&rsquo;s Restaurants of California, Inc.") == (
        "McDonald's Restaurants of California, Inc."
    )
    assert search_name("Ben &amp; Jerry's") == "Ben & Jerry's"


def test_search_name_strips_appended_address():
    assert search_name("Peraton 1875 Explorer St Reston, VA 20190") == "Peraton"
    assert search_name("Nitto, Inc 809 Principal Ct Chesapeake, VA 23320") == "Nitto, Inc"


def test_search_name_strips_wide_dash_segments():
    assert search_name("Blue Shield of California - Oakland") == "Blue Shield of California"
    assert search_name("Crothall Healthcare - Lakewood Regional Medical Center") == (
        "Crothall Healthcare"
    )
    assert search_name("Scout Distribution, LLC - San Diego") == "Scout Distribution, LLC"
    assert search_name("PULAU Corporation - GMDT") == "PULAU Corporation"


def test_search_name_collapses_multiple_entities():
    assert search_name(
        "10 Roads Express LLC, 10 Roads Service, LLC, 10 Roads Logistics, LLC"
    ) == "10 Roads Express LLC"


def test_search_name_collapses_long_roster_of_distinct_entities():
    # The name that wedged the enricher for ~24 consecutive runs (2026-09):
    # a dozen DIFFERENT companies in one cell, 256 chars, which the provider
    # typed keystroke-by-keystroke straight into a 30 s timeout.
    roster = (
        "Holland America Group, Carnival UK, Westmark Hotels, Inc., Tour Alaska, "
        "Inc., Royal Hyway Tours, Inc., Anchorage Westmark Hotel, Escorted Tour "
        "Operations, Anchorage Transportation, Anchorage Rail Division, Fairbanks "
        "Westmark Hotel, Fairbanks Transportation"
    )
    assert search_name(roster) == "Holland America Group"
    # A segment that is nothing but a legal suffix rejoins its entity.
    assert search_name(
        "Westmark Hotels, Inc., Tour Alaska, Inc., Royal Hyway Tours, Inc., "
        "Anchorage Westmark Hotel, Escorted Tour Operations, Anchorage "
        "Transportation, Anchorage Rail"
    ) == "Westmark Hotels, Inc."


def test_search_name_keeps_short_comma_lists_intact():
    # Below the roster threshold nothing changes: plenty of real names carry
    # commas, and truncating them would lose the searchable entity.
    for name in (
        "Merritt Hospitality, LLC Warner Center Marriott Woodland Hills",
        "Telemundo Network Group LLC, NBCUniversal Media, LLC, and NBC "
        "Universal Production Services, LLC",
        "Gulf Coast Optometry, P.A.",
    ):
        assert search_name(name) == name


def test_search_name_repeated_stem_without_comma_is_kept():
    # Prose repetition is NOT a comma-delimited entity list — leave it alone.
    assert search_name("Los Angeles County of Los Angeles") == (
        "Los Angeles County of Los Angeles"
    )
    assert search_name("New York New York Hotel") == "New York New York Hotel"


def test_search_name_strips_facility_suffix():
    assert search_name("Home Depot Design Center") == "Home Depot"
    assert search_name("Target Corp. Distribution Center") == "Target Corp."


def test_search_name_keeps_facility_like_real_names():
    # "X Logistics/Data/Service Center" can be the company's real name — keep it.
    assert search_name("5 Star Logistics Center") == "5 Star Logistics Center"
    assert search_name("Acme Data Center") == "Acme Data Center"


def test_search_name_collapses_embedded_newlines():
    # Multi-line stored names would otherwise defeat every trailing-anchored
    # rule (".*$" can't cross a "\n"), leaving the clause un-stripped.
    assert search_name(
        "Hollywood Palladium, a subsidiary of Live Nation\nEntertainment, Inc."
    ) == "Hollywood Palladium"
    assert search_name(
        "Advance Stores Company, Incorporated and its subsidiary,\nGolden State Supply LLC"
    ) == "Advance Stores Company, Incorporated"


def test_search_name_strips_and_its_subsidiary_clause():
    assert search_name(
        "Advance Stores Company, Incorporated and its subsidiary, Golden State Supply LLC"
    ) == "Advance Stores Company, Incorporated"
    assert search_name("Acme Corp and its subsidiaries") == "Acme Corp"


def test_search_name_strips_trailing_star_annotation():
    # Footnote/status tails glued to a paren, or introduced by a spaced asterisk.
    assert search_name("Health Net, Inc. (CANCELLED)**") == "Health Net, Inc."
    assert search_name(
        "Bloomin' Brands (Outback Steakhouse) *Due to COVID-19 Tampa, FL 33607"
    ) == "Bloomin' Brands"
    assert search_name(
        "Busch Gardens Williamsburg *Due to COVID-19 Williamsburg, VA 23185"
    ) == "Busch Gardens Williamsburg"


def test_search_name_preserves_mid_name_star():
    # A "*" without leading whitespace is part of the name, not an annotation.
    assert search_name("E*Trade Financial") == "E*Trade Financial"


def test_search_name_strips_unbalanced_open_paren():
    assert search_name("Tyson Foods, Inc. (Amarillo B-Shift Operations") == (
        "Tyson Foods, Inc."
    )


def test_search_name_long_input_is_safe():
    # Guard against ReDoS in the address regex: a digit-prefixed name with no
    # real ZIP must return promptly, not backtrack catastrophically.
    pathological = "Acme 12 " + ("a" * 6000)
    assert isinstance(search_name(pathological), str)


def test_search_name_strips_layered_trailing_junk():
    # OH-history names layer "(County) count" behind the paren rule: the count
    # hides the parenthetical unless the trailing block runs to a fixed point.
    assert search_name("Lexington Precision Corporation (Trumbull) 150") == (
        "Lexington Precision Corporation"
    )
    assert search_name("DuPont (Pickaway) 65") == "DuPont"
    assert search_name("Insurance.com Solon (Cuyahoga) 144") == "Insurance.com Solon"
    assert search_name("KUEHNE + NAGEL (KN) 2026") == "KUEHNE + NAGEL"
    assert search_name("LAZ Parking (Hartford)1") == "LAZ Parking"


def test_search_name_strips_trailing_conjunction():
    assert search_name(
        "Alliance Castings Company, LLC Alliance (Stark) 394 and"
    ) == "Alliance Castings Company, LLC Alliance"
    assert search_name("Lockheed Martin Corporation Rotary &") == (
        "Lockheed Martin Corporation Rotary"
    )


def test_search_name_keeps_real_short_number_names():
    # The 1-2 digit count strip is anchored on ")]"/"county" — bare trailing
    # short numbers are part of the name.
    assert search_name("Motel 6") == "Motel 6"
    assert search_name("Pier 1") == "Pier 1"
    assert search_name("Take 5 Oil Change") == "Take 5 Oil Change"
    assert search_name("3M") == "3M"


def test_search_name_strips_trailing_brackets():
    assert search_name(
        "GE Transportation Systems (General Electric Company) [Erie Plant]"
    ) == "GE Transportation Systems"
    assert search_name(
        "KBR [Earth Resources Observation & Science (EROS) Data Center]"
    ) == "KBR"
    assert search_name(
        "Piercing Pagoda (General Operations) [Zale Delaware, Inc.]"
    ) == "Piercing Pagoda"


def test_search_name_strips_leading_status_markers():
    assert search_name("**JC Penney (Cancelled)") == "JC Penney"
    assert search_name("*RESCINDED* Advanced Packaging, Inc.") == (
        "Advanced Packaging, Inc."
    )
    assert search_name("UPDATE First Brands Group Cuyahoga 4") == (
        "First Brands Group Cuyahoga 4"
    )
    assert search_name("**CoreLogic Credco, LLC (Cancelled)") == "CoreLogic Credco, LLC"


def test_search_name_keeps_lowercase_update_like_words():
    # The status-word strip is case-sensitive: a real company that happens to
    # start with "Update" must survive.
    assert search_name("Update Parts Inc") == "Update Parts Inc"
    assert search_name("Revised Editions LLC") == "Revised Editions LLC"
    # Mid-name stars are untouched.
    assert search_name("E*Trade Financial") == "E*Trade Financial"


def test_dba_name_extracts_trade_name():
    # The mirror image of the _DBA strip: the trade-name side, cleaned.
    assert dba_name("Managed Services-IDS (dba Cardinal Health)") == "Cardinal Health"
    assert dba_name("GMRI, Inc. d/b/a Eddie V's") == "Eddie V's"
    assert dba_name("Bush Industries Inc. d/b/a eSolutions Group") == "eSolutions Group"
    assert dba_name("Duckhorn Wine Company DBA Kosta Browne Winery") == (
        "Kosta Browne Winery"
    )
    assert dba_name("Community Counseling of Bristol County (aka CCBC)") == "CCBC"
    assert dba_name("115 New Montgomery LLC, DBA The Bird") == "The Bird"


def test_dba_name_returns_none_when_useless():
    assert dba_name("Acme Inc") is None  # no marker
    assert dba_name(None) is None
    assert dba_name("") is None
    assert dba_name("Acme Inc dba Services") is None  # generic trade name
    # A name that IS the marker word is not a clause.
    assert dba_name("DBA Holdings LLC") is None


def test_is_unsearchable_flags_lone_generic_token():
    # The dangerous over-strip: distinguishing info was only in the parens.
    assert is_unsearchable(search_name("Alliance (Piera Barbaglia Shaheen Health)"))
    assert is_unsearchable(search_name("Alliance (Virgil Roberts)"))
    assert is_unsearchable("Services")
    # Strong, unique single tokens are still searchable.
    assert not is_unsearchable(search_name("Chevron (N. FM 1788)"))
    assert not is_unsearchable("Peraton")
    assert not is_unsearchable("GI Alliance Management, LLC")


def test_match_is_consistent_guard():
    # Faithful matches: share a DISTINCTIVE token with the original.
    assert match_is_consistent("Epic Games Inc. (Remote Employees)", "Epic Games, Inc.")
    assert match_is_consistent("Chevron (N. FM 1788)", "Chevron Corporation")
    assert match_is_consistent("Peraton 1875 Explorer St Reston, VA", "Peraton Inc")
    assert match_is_consistent("Crothall Healthcare", "Crothall Healthcare Services")
    # Unfaithful: an over-strip resolved to an unrelated company → reject the unique id.
    assert not match_is_consistent("Peraton 1875 Explorer St", "Booz Allen Hamilton")
    assert not match_is_consistent("Midwest Perishables Inc.", "Acme Corporation")


def test_match_is_consistent_rejects_generic_only_overlap():
    # A shared INDUSTRY word between two different firms is not the same company.
    assert not match_is_consistent("Acme Healthcare", "Sutter Healthcare")
    assert not match_is_consistent("Midwest Logistics", "Eastern Logistics")
    assert not match_is_consistent("Premier Staffing", "National Staffing Solutions")


def test_match_is_consistent_trusts_provider_for_tokenless_names():
    # Ampersand/short names reduce to no significant tokens; auto-rejecting would
    # lock them out of a unique id forever, so trust the provider's match instead.
    assert match_is_consistent("AT&T", "AT&T Inc")
    assert match_is_consistent("H&M", "H&M Inc")


def test_match_is_consistent_fuses_ampersand_initialisms():
    # "T&H" tokenizes to "t h" once punctuation drops, and the provider spells it
    # "T & H" — the fused "th" token lets the exact match through (a conf=1.00
    # provider hit was previously rejected on exactly this shape).
    assert match_is_consistent("T&H Services LLC", "T & H Services, LLC")
    assert match_is_consistent("T & H Services, LLC", "T&H Services LLC")
    assert match_is_consistent("A B C Manufacturing", "ABC Manufacturing")
    # But a different initialism plus a generic word is still not the same firm.
    assert not match_is_consistent("T&H Services LLC", "B&G Services Inc")


def test_is_unsearchable_flags_junk_and_truncated_names():
    # Scraped header fragments stored as company names.
    assert is_unsearchable("# AFFECTED 85")
    assert is_unsearchable("# AFFECTED/ EFFECTIVE DATE:")
    # No letters at all (store numbers, dashes, counts).
    assert is_unsearchable("#1349")
    assert is_unsearchable("85")
    assert is_unsearchable("-")
    assert is_unsearchable("")
    # Truncated mid-phrase: any match would be guesswork.
    assert is_unsearchable("Bank of")
    assert is_unsearchable("Medical College of")
    assert is_unsearchable("American Medical Response of")
    # Real names stay searchable.
    assert not is_unsearchable("Bank of America")
    assert not is_unsearchable("3M")
    assert not is_unsearchable("Advantest, Inc.")
    assert not is_unsearchable("Sonic Drive In")  # 'in'/'at'/'to' are NOT dangling


def test_is_unsearchable_flags_over_long_queries():
    # Backstop for what _truncate_entity_list cannot shorten (no commas to
    # split on). Anything this long is a roster or a mangled cell, and it is
    # past what the provider's search box can be typed into inside its 30 s
    # action timeout — searching it wedges the whole run instead of missing.
    assert is_unsearchable("Acme Manufacturing " * 20)
    assert not is_unsearchable("Acme Manufacturing " * 2)


def test_alt_queries_cut_to_the_company_the_filing_glued_things_onto():
    # Legal entity followed by a site / second entity / facility.
    assert search_name("Safeway Inc. Store 0137") == "Safeway Inc."  # primary query already
    assert alt_queries("DRUMMOND CO., INC. SHOAL CREEK MINE") == ["DRUMMOND CO., INC."]
    assert alt_queries("Hallmark Cards, Inc. and Hallmark Marketing Company, LLC") == [
        "Hallmark Cards, Inc."
    ]
    assert alt_queries("Wickliffe Paper Company LLC-Verso Corp") == [
        "Wickliffe Paper Company LLC"
    ]
    # Contractor at a client site.
    assert alt_queries("Aramark at General Mills") == ["Aramark"]
    assert alt_queries("Seville Farms @ Tyler") == ["Seville Farms"]
    # Two entities joined by a slash: both sides, in order.
    assert alt_queries("US Airways/America West Airlines") == [
        "US Airways", "America West Airlines",
    ]
    # Unspaced site dash.
    assert alt_queries("Halliburton-Elmendorf") == ["Halliburton"]
    assert alt_queries("Walmart-Houston2") == ["Walmart"]
    assert alt_queries("International Business Machines-Coppell") == [
        "International Business Machines"
    ]
    # Zero-padded store number.
    assert alt_queries("Pappasito's 09") == ["Pappasito's"]
    # The dba trade name still comes first.
    assert alt_queries("Managed Services-IDS (dba Cardinal Health)")[0] == "Cardinal Health"


def test_alt_queries_leave_real_names_alone():
    for name in [
        "Ritz-Carlton", "The Ritz-Carlton Key Biscayne, Miami", "Coca-Cola Bottling",
        "Kerr-McGee Chemical LLC", "Save-A-Lot", "Mercedes-Benz USA", "Jo-Ann Stores",
        "Hewlett-Packard Co", "Motel 6", "Pier 1 Imports",
        "Toys R Us", "E*Trade", "Acme Inc",
        # Only more suffixes after the first one: nothing new to search.
        "ColoWyo Coal Company LP",
        # A hyphenated word, not a site.
        "GE Healthcare Bio-Sciences Corp.",
        None, "",
    ]:
        assert alt_queries(name) == [], name


def test_alt_queries_skip_a_bare_place_after_a_slash():
    # "Grenada" is a town, not a company; searching it alone risks a wrong unique id.
    assert alt_queries("Corinthian Furniture Corinth/Grenada") == [
        "Corinthian Furniture Corinth"
    ]
    # One-letter markers (T/A = "trading as") are not entity separators: no
    # "T" / "A Food Depot" sides, just the legal entity.
    assert alt_queries("Red Run Corporation T/A Food Depot") == ["Red Run Corporation"]


def test_alt_queries_cap_and_never_repeat_the_primary():
    name = "Steward Medical Group, Inc./Carney Hospital at Brighton Campus/Other Place"
    alts = alt_queries(name)
    assert 1 <= len(alts) <= 2
    assert search_name(name) not in alts


# ---------------------------------------------------------------------------
# Gaps found in the 2026-12 audit of provider misses
# ---------------------------------------------------------------------------

def test_search_name_strips_double_and_em_dash_sites():
    assert search_name("Kmart -- Store # 3608 -- Lakeland") == "Kmart"
    assert search_name("Delta Air Lines -- Miami") == "Delta Air Lines"
    assert search_name("King Companies--Workforce Alternatives") == "King Companies"
    assert search_name("General Motors, LLC \u2014 Lansing Region") == "General Motors, LLC"
    # As with " - ", a segment that is itself a legal entity is kept.
    assert search_name("Acme -- Widgets LLC") == "Acme -- Widgets LLC"


def test_search_name_strips_trailing_covid_tag():
    assert search_name("PSA Airlines COVID19") == "PSA Airlines"
    assert search_name("Ahern Rentals - COVID-19") == "Ahern Rentals"
    assert search_name("COVID19") == "COVID19"  # never down to nothing


def test_search_name_strips_trailing_status_words():
    assert search_name("Friday Health Plans Update") == "Friday Health Plans"
    assert search_name("Tyson Foods, Inc (Amarillo B-Shift Operations) Updated") == (
        "Tyson Foods, Inc"
    )
    assert search_name("MEDLAB mass layoff") == "MEDLAB"
    assert search_name("Boeing Huntington Beach RIF") == "Boeing Huntington Beach"
    assert search_name("Lockheed Martin-Rev to 7/20/15 WARN") == "Lockheed Martin"
    assert search_name("Public Storage Correction to 7/22/26 WARN") == "Public Storage"
    # Words that merely start like a status word are part of the name.
    assert search_name("Bay Correctional Facility") == "Bay Correctional Facility"


def test_search_name_strips_bank_charter_and_et_al():
    assert search_name("Capital One, N.A.") == "Capital One"
    assert search_name("Anchor Bank FSB") == "Anchor Bank"
    assert search_name("Gebbers Farms, Etal") == "Gebbers Farms"
    # One leftover word is too little to search on ("Harris" is any Harris).
    assert search_name("Harris N.A.") == "Harris N.A."


def test_search_name_strips_unhashed_store_numbers():
    assert search_name("Take 5 Department 189") == "Take 5"
    assert search_name("K-Mart Store No. 3321") == "K-Mart"
    assert search_name("Sur La Table, Store 122") == "Sur La Table"
    assert search_name("Dick's Sporting Goods Store #12") == "Dick's Sporting Goods"
    assert search_name("Company Store 2 LLC") == "Company Store 2 LLC"  # a legal entity
    assert search_name("Store #128") == "Store"  # no company in it at all
    assert is_unsearchable(search_name("Store #128"))


def test_search_name_strips_more_dba_and_subsidiary_spellings():
    assert search_name("Gulf Coast Optometry, P.A., D.Ba. Global Care Optometry") == (
        "Gulf Coast Optometry, P.A."
    )
    assert dba_name("Gulf Coast Optometry, P.A., D.Ba. Global Care Optometry") == (
        "Global Care Optometry"
    )
    assert search_name("Ideal Mortgage Bankers d/b/a/ Lend America") == "Ideal Mortgage Bankers"
    assert dba_name("Ideal Mortgage Bankers d/b/a/ Lend America") == "Lend America"
    assert dba_name("Acme Holdings d.b.a. Eddie V's") == "Eddie V's"
    assert search_name("Welcome Wagon a subsidiary of Move Inc.") == "Welcome Wagon"
    assert search_name("HMS Business Services, Inc. wholly owned subsidiary of HMS Holdings") == (
        "HMS Business Services, Inc."
    )


def test_search_name_keeps_first_of_semicolon_list():
    assert search_name("Harriet Carter Gifts, Inc.; Fresh Finds LLC; Wise and Well LLC") == (
        "Harriet Carter Gifts, Inc."
    )
    assert search_name("Ben &amp; Jerry&rsquo;s") == "Ben & Jerry's"  # entity ";" is not a list


def test_search_name_strips_address_without_zip():
    assert search_name("DRS Technologies 141 North Avenue Bridgeport, CT") == "DRS Technologies"
    assert search_name("Take 5 Oil Change, LLC") == "Take 5 Oil Change, LLC"
    assert search_name(
        "Avante-Waynesboro 4601 Sheridan Street, Suite 500 Hollywood, FL"
    ) == "Avante-Waynesboro"
    # A number in the name is not a street number.
    for name in ("Forever 21 Retail, CA", "Century 21 Real Estate, PA", "Route 66 Casino, NM"):
        assert search_name(name) == name
    assert search_name("Level 10 Construction, LP") == "Level 10 Construction, LP"


def test_search_name_folds_accents_and_inverted_the():
    assert search_name("Hard Rock Caf\u00e9 Miami") == "Hard Rock Cafe Miami"
    assert search_name("Acme\u2122 Widgets") == "Acme\u2122 Widgets"  # not "AcmeTM"
    assert cleaned_key("Bon App&eacute;tit") == cleaned_key("Bon Appetit")
    assert search_name("Cheesecake Factory Express, The") == "Cheesecake Factory Express"


def test_search_name_cuts_blank_runs_and_excel_returns():
    assert search_name("Arch Coal, Inc." + " " * 40 + "ICG Hazard, LLC") == "Arch Coal, Inc."
    assert search_name("Cinemark 14 Wichita_x000D_\nFalls") == "Cinemark 14 Wichita Falls"
    assert search_name("Acme  Widget Works") == "Acme Widget Works"
    assert search_name("AMENDED      Acme Widgets, Inc.") == "Acme Widgets, Inc."
    assert search_name("1045      San Diego Shelter") == "1045 San Diego Shelter"


def test_search_name_strips_minnesota_year_city_sector():
    assert search_name("Teleflex 2025 Maple Grove Manufacturing") == "Teleflex"
    assert search_name("Equiniti Trust Co 2025 Mendota Heights Admin & Support Services") == (
        "Equiniti Trust Co"
    )
    assert search_name("BLST Operating Company, LLC - 2023 Eden Prairie Information") == (
        "BLST Operating Company, LLC"
    )
    assert search_name("Vision 2020 Partners") == "Vision 2020 Partners"


def test_search_name_keeps_the_entity_a_unit_belongs_to():
    assert search_name("Regulus Group LLC's Tampa Facility") == "Regulus Group LLC"
    assert search_name("EATON CORPORATION'S SANTA ANA FACILITY") == "EATON CORPORATION"
    assert search_name("Macy's Home Store") == "Macy's Home Store"


def test_search_name_strips_address_with_zero_zip():
    assert search_name("Comcast 5401 Staples Mill Road Henrico, VA 0") == "Comcast"


def test_alt_queries_drop_trailing_company():
    assert alt_queries("KV PHARMACEUTICAL COMPANY") == ["KV PHARMACEUTICAL"]
    assert alt_queries("Swiss Tool Co., Inc.") == ["Swiss Tool"]
    assert alt_queries("Grandpa's Bus Co., Inc.") == ["Grandpa's Bus"]
    assert alt_queries("Eastman Kodak Company Office 12") == ["Eastman Kodak Company"]
    assert alt_queries("Kodak Company") == []  # one word is too little to search on


def test_legal_head():
    assert legal_head("RUSSELL CORP.-WETUMPKA") == "RUSSELL CORP."
    assert legal_head("Acme Widgets, Inc.") is None
    assert legal_head("National Company of Ohio") is None  # nothing distinctive before it
    assert legal_head("Aurora, CO Plant") is None  # Colorado, not "Co."


def test_is_site_tail():
    assert is_site_tail("12 cypress".split())
    assert is_site_tail("wichita falls distribution center".split())
    assert not is_site_tail("commercial airplane group".split())
    assert not is_site_tail("knit products".split())
    assert not is_site_tail(["center"])
    # With states, the place must be in one of them: Cleveland is in Ohio, not Oregon.
    assert is_site_tail("cleveland plant".split(), {"OR", "OH"})
    assert not is_site_tail("cleveland plant".split(), {"OR"})


@pytest.mark.parametrize(
    ("name", "sites"),
    [
        ("Portland - Production Facility", []),
        ("Portland - Production and Maintenance P", []),  # cut off by the source
        ("#3113 - Beaverton", []),
        ("Oregon - Remote Employees", [("OR", None, None)]),
        ("Oregon - Statewide", [("OR", None, None)]),
        ("Walker Rd - Hillsboro", []),
        ("1750 Quentin Rd.", [("PA", "Lebanon", None)]),
        ("Portland Facility", [("OR", "Portland", "Multnomah")]),
        ("Portland, Oregon Facility", [("OR", "Portland", None)]),
        ("Riverside Distribution Center", [("CA", "Riverside", None)]),
        ("Akron/Summit", [("OH", None, None)]),
        ("Warren/ Trumbull 56 (330) 385-7100 UFCW Local 880", [("OH", None, None)]),
        ("Dublin", [("OH", "(Franklin)", None)]),  # the notices name no other city
        ("Berkeley - C2 Educational Systems, Inc.", [("CA", "El Cerrito", None)]),
    ],
)
def test_place_only_names(name, sites):
    assert is_place_only(name, sites)


def test_name_fragments_are_unsearchable():
    for name in ("LLC", "and", "Operations", "Facility)", "Entertainment,"):
        assert is_unsearchable(search_name(name)), name
    assert not is_unsearchable(search_name("Southwest - Dallas Lovefield Airport"))


@pytest.mark.parametrize(
    ("name", "sites"),
    [
        ("City of Portland", [("OR", "Portland", None)]),
        ("Greenville County", [("SC", "Greenville", None)]),
        ("Lincoln University", [("PA", None, None)]),
        ("Portland General Electric", [("OR", "Portland", None)]),
        ("Hillsboro Medical Center", [("OR", "Hillsboro", None)]),
        ("Oregon Steel Mills", [("OR", "Portland", None)]),
        ("Columbia Sportswear", [("OR", "Portland", None)]),
        ("Corning Incorporated", [("NY", "Corning", None)]),
        ("Seattle Center", [("WA", "Seattle", None)]),
        ("Canton Manufacturing", [("PA", "Canton", None)]),
        ("Century 21 Stores", [("FL", None, None)]),
        ("Boise Cascade - Homedale Beam Plant", [("ID", "Homedale", None)]),
        ("State Street - Boston", [("MA", "Boston", None)]),
        ("DuPont (Pickaway) 65", [("OH", None, None)]),
        ("Hudson", [("FL", "Orlando", None)]),  # a shop chain working elsewhere
        ("Enterprise", [("UT", None, None), ("SC", "Columbia", None)]),
        ("Smithfield 601 North Church Street Smithfield, VA 23430", [("VA", "Smithfield", None)]),
        ("Ames Department Stores (Altoona)", []),
        ("Acme Widgets", [("CA", "Fresno", None)]),
        ("", []),
    ],
)
def test_employers_named_after_places_are_searchable(name, sites):
    assert not is_place_only(name, sites)


def test_leading_update_is_not_part_of_the_name() -> None:
    key = canonical_name("Republic National Distributing Company")
    assert canonical_name("UPDATE Republic National Distributing Company") == key
    assert canonical_name("UPDATE 2 Republic National Distributing Company") == key
    assert canonical_name("*UPDATED:  Starry, Inc.") == "starry"
    assert canonical_name("Update 3M Company") == "3m"
    assert canonical_name("Updater Services") == "updater services"
    assert canonical_name("Update Inc") == "update inc"
