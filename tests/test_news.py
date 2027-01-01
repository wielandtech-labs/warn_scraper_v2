"""News behind notices: headline topics, company matching, sources, storage, API."""
from __future__ import annotations

import gzip
import json
from datetime import UTC, date, datetime, timedelta

import httpx
import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient
from sqlalchemy import select

from warn_v2.db.models import Company, CompanyArticle, Location, Notice, User
from warn_v2.news import web as web_module
from warn_v2.news.archive import Archive, Headline, Unavailable
from warn_v2.news.article import Article
from warn_v2.news.notice import articles_for_notice
from warn_v2.news.relevance import (
    TOPICS,
    classify,
    clean_title,
    is_about,
    search_names,
    still_fits,
    story_key,
)
from warn_v2.news.run import fetch_news, pending
from warn_v2.news.scan import scan_headlines
from warn_v2.news.sec import Sec, SecUnavailable
from warn_v2.news.site import belongs_to, find_articles
from warn_v2.news.vet import Ollama, vet_news
from warn_v2.news.web import Web, parse_date, published_date

TODAY = date(2026, 12, 29)
START = date(2026, 6, 1)


# --- headlines ---------------------------------------------------------------


@pytest.mark.parametrize(("title", "topic"), [
    ("Compostable packaging plant in Monroe Co. announces layoffs, closure", "closure"),
    ("Stryker lays off 88 workers at Florida facility", "layoffs"),
    ("Acme to cut 200 jobs in Ohio", "layoffs"),
    ("Acme files for Chapter 11, will close all stores", "bankruptcy"),
    ("Acme moving headquarters to Texas", "relocation"),
    ("Acme relocating production to Mexico", "relocation"),
    ("Acme opens new distribution center in Georgia", "expansion"),
    ("HealthEdge Expands India Footprint", "expansion"),
    ("Acme announces restructuring plan", "restructuring"),
    ("Beta to acquire Acme for $2B", "merger"),
    # A solvent wind-down must never be called a bankruptcy.
    ("Weil Partnership Approves Plan of Liquidation and Begins Orderly Wind-Down", "closure"),
    # "Closing" something other than a site.
    ("Acme closes $40 million Series B funding round", None),
    ("Acme shares close higher after earnings", None),
    ("Acme closes acquisition of Beta", "merger"),
    ("Road closures near the Acme plant this weekend", None),
    ("Weil Advises OTPP in $3.4B Acquisition by Silgan", None),
    ("Government shutdown delays Acme contract", None),
    # Other people's trades, and words that only look like news of a site.
    ("Armistice Capital Sells 120,000 Shares of Acme International, Inc.", None),
    ("Shareholder Alert: law firm investigates merger of Acme", None),
    ("Acme to launch new bidet seats, expand partnerships", None),
    ("Closing the equine nutrition gap", None),
    ("Acme workers go on strike in Tennessee", "strike"),
    ("Acme machinists vote to strike", "strike"),
    ("Second strike in a year at Acme: nurses walk off the job", "strike"),
    ("Acme locks out union workers", "strike"),
    ("Acme lays off 200 as strike drags on", "layoffs"),
    ("Acme strikes deal with union", None),
    ("Acme strikes a tentative labor agreement with union", None),
    ("Acme workers strike after rejecting deal", "strike"),
    ("Strike at Acme ends with new agreement", "strike"),
    ("Car strikes workers outside Acme store", None),
    ("Drone strike hits Acme plant, workers hurt", None),
    ("Lightning strike damages Acme store", None),
    ("Acme blames tariffs for gloomy forecast", "tariffs"),
    ("Acme to cut 200 jobs over tariffs", "layoffs"),
    ("Stocks fall as Acme lays off 200 over tariffs", "layoffs"),
    ("Acme stock soars after tariff pause", None),
    ("Acme lowers China GDP forecast due to tariffs", None),
    ("Acme files new electric tariff", None),
    ("Trump's tariff delay prolongs uncertainty, Acme says", None),
    ("Semi-truck carrying Acme catches on fire, shuts down lanes of westbound I-4", None),
    ("Crash closes I-41 near Acme", None),
    ("Acme to close Wall Street office", "closure"),
    ("Acme closes Highway 5 plant", "closure"),
    ("Acme closing Sunday after 40 years", "closure"),
    ("Why Acme is closed on Sundays", None),
    ("Acme US Closes Underwritten Public Offering of Senior Notes", None),
    ("ACME ANNOUNCES CLOSING OF RIGHTS OFFERING", None),
    ("Acme will be closed all Christmas weekend in Massachusetts", None),
    ("Acme to close early on July 3", None),
    ("Acme plant to close by Christmas", "closure"),
    ("Acme under investigation after multiple close calls", None),
    ("Sen. Angus S. King Jr. Sells Acme Inc. (NYSE:ACM) Stock", None),
    ("Insider Selling: Acme (NYSE:ACM) CAO Sells $140,953.88 in Stock", None),
    ("Acme (NYSE:ACM) to cut 900 jobs", "layoffs"),
    ("Acme (NASDAQ:ACME) Insider Sells $328,600.00 in Stock", None),
    ("Acme (NYSE:ACME) VP Sells 8,135 Shares", None),
    ("Acme up 8%, on track for highest close since 2015", None),
    ("Acme Park holiday closures", None),
    ("Acme names new chief executive", None),
])
def test_classify(title, topic):
    assert classify(title) == topic
    assert topic is None or topic in TOPICS


def test_search_names():
    assert search_names("Weil, Gotshal & Manges LLP") == ["weil gotshal manges"]
    assert search_names("Archer Aviation Inc. (190 W. Tasman Drive)") == ["archer aviation"]
    assert search_names("The Children\u2019s Place, Inc.") == ["children place"]
    # A parent of the same brand helps; a holding company's news is about others.
    assert search_names("Stryker Employment Company", "Stryker Corporation") == [
        "stryker employment", "stryker"]
    assert search_names("HealthEdge", "Bain Capital, LP") == ["healthedge"]
    assert search_names("# AFFECTED 85") == []
    # Not names, or no more than a kind of business.
    for name in ("June 30, 2023 (23 employees)", "Remote Workers", "Healthcare, Inc."):
        assert search_names(name) == []
    assert search_names("May Trucking") == ["may trucking"]


@pytest.mark.parametrize(("title", "desc", "names", "hit"), [
    ("Stryker lays off 88 in Florida", "", ["stryker"], True),
    ("Stryker lays off 88", "The Lakeland plant will close.", ["stryker"], True),
    ("Stryker lays off 88", "", ["stryker"], False),
    ("Plan to block layoffs in Florida", "", ["block"], False),  # a verb
    ("Archer Aviation cuts jobs", "", ["archer aviation"], True),
    ("Road closed after chemicals spilt at home", "", ["at home"], False),
    ("At Home closing 30 stores", "", ["at home"], True),
    ("Weil, Gotshal & Manges expands campus", "", ["weil gotshal manges"], True),
    # Named only in the summary: usually a story about somebody else.
    ("BioMarin laying off 119 in Florida", "Genentech is nearby.", ["genentech"], False),
    # The name is the place.
    ("Lakeland to close all parks", "", ["lakeland"], False),
    # Many employers share the name: the headline must say where.
    ("Nurses strike at St. Mary Medical Center", "Not in Florida.", ["st mary medical center"],
     False),
    ("St. Mary Medical Center in Lakeland cuts jobs", "", ["st mary medical center"], True),
    # The place is part of the name.
    ("Florida Blue expands facilities", "", ["florida blue"], False),
])
def test_is_about(title, desc, names, hit):
    assert is_about(title, desc, classify(title) or "", names, {"florida", "lakeland"}) is hit


@pytest.mark.parametrize(("title", "company", "fits"), [
    ("Aramark workers go on strike at Wells Fargo Center", "Wells Fargo Bank NA", False),
    ("Wells Fargo announces 50 more layoffs at Wells Fargo Tower", "Wells Fargo", True),
    ("First Citizens Bank to permanently close a local branch", "Citizens Bank", False),
    ("Citizens Bank closing New Kensington branch", "Citizens Bank", True),
    ("Block Energy acquires 10% share of Georgian oil, gas asset", "Block, Inc.", False),
    ("Block to cut more than 4,000 jobs amid AI disruption", "Block, Inc.", True),
    ("Block closed its Oakland office", "Block, Inc.", True),
    ("Inside the Block layoffs", "Block, Inc.", True),
    ("Oil change business moving into shuttered Wells Fargo building", "Wells Fargo", False),
    ("Wells Fargo building new campus in Irving", "Wells Fargo", True),
    ("Great Dane Pub & Brewing Co. closing its Hilldale spot", "Great Dane, LLC", False),
    ("Great Dane to lay off 155", "Great Dane, LLC", True),
    ("Nurses at St. Christopher\u2019s Hospital for Children go on strike",
     "St. Christopher's Inc. - Jennie Clarkson Campus", False),
    ("St. Christopher School to close for good June 30", "St. Christopher School", True),
    ("St. Christopher\u2019s child care charity declares bankruptcy",
     "St. Christopher's Inc. - Jennie Clarkson Campus", True),
    ("Jones Lang LaSalle Incorporated: Sale of Richardson Heights closes",
     "Jones Lang LaSalle, Inc.", False),
    ("Cushman & Wakefield closes 85,000-square-foot lease in Ann Arbor",
     "Cushman & Wakefield", False),
    ("Cushman & Wakefield acquires Santa Clarita realty advisors", "Cushman & Wakefield", True),
    ("CBRE to Shutter White Plains, New York Office", "CBRE, Inc.", True),
    ("CBRE to lay off staff after sale of a unit", "CBRE, Inc.", True),
])
def test_names_that_mean_someone_else(title, company, fits):
    names = search_names(company)
    assert names
    assert still_fits(title, names, set()) is fits
    topic = classify(title)
    assert is_about(title, "Florida", topic, names, {"florida"}) is fits


def test_a_company_named_after_its_venue_still_matches():
    assert still_fits("Aramark at Wells Fargo Center lays off 300 workers",
                      ["aramark at wells fargo center"], set())


def test_still_fits_a_shared_name_only_with_its_place():
    title = "Mercy Hospital plans to close in Chicago"
    assert still_fits(title, ["mercy hospital"], {"chicago", "illinois"})
    assert not still_fits(title, ["mercy hospital"], {"springfield", "missouri"})
    assert still_fits("Mayo Clinic to close six clinics", ["mayo clinic"], {"minnesota"})


def test_story_key():
    a = story_key("Acme And Beta To Close All Stores | 104.1 The Edge")
    assert a == "acme beta to close all stores"
    assert a == story_key("Acme and Beta to close all stores - KTVU")
    assert story_key("Acme - layoffs") == "acme layoffs"  # too short to drop a part


# --- fetching ----------------------------------------------------------------


@pytest.fixture()
def public_hosts(monkeypatch):
    monkeypatch.setattr(web_module, "_host_is_public", lambda host: host != "internal.test")


def _web(pages: dict[str, str | httpx.Response]) -> Web:
    def handler(request: httpx.Request) -> httpx.Response:
        page = pages.get(str(request.url))
        if page is None:
            return httpx.Response(404)
        return page if isinstance(page, httpx.Response) else httpx.Response(200, text=page)

    return Web(httpx.Client(transport=httpx.MockTransport(handler)))


def test_web_honours_robots_and_refuses_private_hosts(public_hosts):
    web = _web({
        "https://a.test/robots.txt": "User-agent: *\nDisallow: /private",
        "https://a.test/private/x": "secret",
        "https://a.test/ok": "fine",
        "https://a.test/hop": httpx.Response(302, headers={"location": "/private/x"}),
        "https://a.test/in": httpx.Response(302, headers={"location": "https://internal.test/"}),
        "https://internal.test/": "internal",
        "https://down.test/robots.txt": httpx.Response(503),
        "https://down.test/": "x",
    })
    assert web.get("https://a.test/ok") == ("fine", "https://a.test/ok")
    assert web.get("https://a.test/private/x") is None
    assert web.get("https://a.test/hop") is None  # robots apply after a redirect too
    assert web.get("https://a.test/in") is None
    assert web.get("https://down.test/") is None
    assert web.get("file:///etc/passwd") is None


def test_dates():
    assert parse_date("Tue, 01 Dec 2026 23:30:00 -0500") == date(2026, 12, 2)
    assert parse_date("20261203T120000Z") == date(2026, 12, 3)
    assert parse_date("soon") is None
    assert parse_date("March") is None
    assert published_date(
        '<script type="application/ld+json">{"datePublished": "2026-11-04T09:00:00Z"}</script>'
    ) == date(2026, 11, 4)
    # An invalid JSON escape once ended the run.
    assert published_date(
        '<script type="application/ld+json">{"datePublished": "2026\\x"}</script>') is None
    assert published_date("<p>undated</p>") is None


def test_company_site_newsroom(public_hosts):
    web = _web({
        "https://acmetools.test/": """<title>Acme Tools</title>
            <a href="/newport-news-shipbuilding">Newport News</a>
            <a href="/news/">News</a> <a href="https://other.test/news">Elsewhere</a>""",
        "https://acmetools.test/news/": """
            <a href="/2026/11/02/a"><time>Nov 2</time><h3>Acme Tools to close Ohio plant</h3></a>
            <a href="/news/b">Acme Tools relocating headquarters to Texas</a>
            <a href="/news/c">Acme Tools expands its Georgia warehouse</a>
            <a href="/2026/11/03/e">Five ways to handle layoffs with care</a>
            <a href="/news/d">Acme Tools wins a design award again</a>
            <a href="https://other.test/x">Somebody else to close Ohio plant</a>""",
        "https://acmetools.test/news/b":
            '<meta property="article:published_time" content="2026-10-01T00:00:00Z">',
        "https://acmetools.test/news/c":
            '<meta property="article:published_time" content="2019-10-01T00:00:00Z">',
    })
    found = find_articles(web, "http://www.acmetools.test", ["acme tools"], START, TODAY)
    assert [(a.title, a.published_on, a.source) for a in found] == [
        ("Acme Tools to close Ohio plant", date(2026, 11, 2), "company"),
        ("Acme Tools relocating headquarters to Texas", date(2026, 10, 1), "company"),
    ]


def test_company_site_feed(public_hosts):
    web = _web({
        "https://acme.test/": '<link type="application/rss+xml" href="/feed/">',
        "https://acme.test/feed/": """<?xml version="1.0"?><rss><channel>
            <item><title>Acme announces layoffs</title><link>https://acme.test/x</link>
            <pubDate>Mon, 02 Nov 2026 10:00:00 +0000</pubDate></item>
            <item><title>Acme closing plant</title><link>javascript:alert(1)</link>
            <pubDate>Mon, 02 Nov 2026 10:00:00 +0000</pubDate></item></channel></rss>""",
    })
    (a,) = find_articles(web, "acme.test", ["acme"], START, TODAY)
    assert (a.url, a.published_on) == ("https://acme.test/x", date(2026, 11, 2))


def test_someone_elses_website_is_not_read():
    """Enrichment gave "Del Mar Medical" the site scripps.org (cf. #564)."""
    assert not belongs_to("scripps.org", "<p>Scripps Health, San Diego</p>", ["del mar medical"])
    assert belongs_to("stryker.com", "", ["stryker employment"])
    assert belongs_to("wecontrolpain.com", "<p>Electrostim Medical Services, Inc.</p>",
                      ["electrostim medical services"])


# --- GDELT -------------------------------------------------------------------


def _gal(*rows: dict, damaged: bool = False) -> httpx.Response:
    body = gzip.compress("\n".join(json.dumps({"lang": "en", "domain": "n.test"} | r)
                                   for r in rows).encode())
    return httpx.Response(200, content=body[:20] if damaged else body)


def _archive(tmp_path, files: dict[str, httpx.Response], default: int = 404) -> Archive:
    """files: response by YYYYMMDDHHMM."""
    def handler(request: httpx.Request) -> httpx.Response:
        return files.get(request.url.path.split("/")[-1][:12], httpx.Response(default))

    return Archive(tmp_path, httpx.Client(transport=httpx.MockTransport(handler)))


DAY = date(2026, 12, 3)


def test_archive_keeps_topical_english_headlines_once(tmp_path):
    archive = _archive(tmp_path, {
        "202612030001": _gal(
            {"url": "https://n.test/1", "title": "Acme Co . layoffs , closure", "desc": "Ohio"},
            {"url": "https://n.test/2", "title": "Acme names new CEO"},
            {"url": "https://n.test/3", "title": "Acme layoffs", "lang": "es"},
        ),
        "202612030216": _gal({}, damaged=True),
        "202612032359": _gal({"url": "https://m.test/1", "title": "Acme Co. layoffs, closure"}),
    })
    rows = archive.fetch(DAY, TODAY)
    assert rows == [
        Headline("https://n.test/1", "Acme Co. layoffs, closure", "Ohio", "n.test", DAY)]
    archive.save(DAY, rows)
    assert list(archive.read(DAY)) == rows
    assert archive.missing(DAY, DAY + timedelta(days=2)) == [
        DAY + timedelta(days=2), DAY + timedelta(days=1)]


def test_a_new_edition_filters_the_full_list_again_without_a_download(tmp_path, monkeypatch):
    archive = _archive(tmp_path, {"202612030001": _gal(
        {"url": "https://n.test/1", "title": "Acme layoffs"},
        {"url": "https://n.test/2", "title": "Acme names new CEO"},
        {"url": "https://n.test/3", "title": ""},
    )})
    old = [_head(1, "Acme layoffs")]
    archive.save(DAY, old)  # from before full lists were kept
    (tmp_path / "2026" / "20261203.v2.jsonl.gz").rename(tmp_path / "2026" / "20261203.jsonl.gz")
    assert (list(archive.read(DAY)), archive.missing(DAY, DAY)) == (old, [DAY])
    archive.save(DAY, archive.fetch(DAY, TODAY))
    assert archive.missing(DAY, DAY) == []
    assert [p.name for p in (tmp_path / "2026").iterdir()] == ["20261203.v2.jsonl.gz"]

    monkeypatch.setattr("warn_v2.news.archive.EDITION", 3)
    monkeypatch.setattr("warn_v2.news.archive.classify", lambda t: "ceo" if "CEO" in t else None)
    offline = _archive(tmp_path, {}, default=503)
    assert offline.missing(DAY, DAY) == [DAY]
    assert [h.title for h in offline.fetch(DAY, TODAY)] == ["Acme names new CEO"]


def test_archive_tells_a_gap_from_an_outage(tmp_path):
    empty = _archive(tmp_path, {"202406060001": _gal()})
    assert empty.fetch(DAY, TODAY) == []  # GDELT has no files for some old days
    with pytest.raises(Unavailable):
        empty.fetch(TODAY - timedelta(days=1), TODAY)  # not there yet
    with pytest.raises(Unavailable):  # nothing is served at all: the files moved
        _archive(tmp_path / "x", {}).fetch(DAY, TODAY)
    with pytest.raises(Unavailable):
        _archive(tmp_path / "y", {}, default=503).fetch(DAY, TODAY)


def test_clean_title():
    assert clean_title("Weil , Gotshal  & Manges ( NY ) : what next ?") == (
        "Weil, Gotshal & Manges (NY): what next?")


# --- SEC ---------------------------------------------------------------------


def _sec(filings: list[tuple[str, str, str]], status: int = 200) -> Sec:
    """A Sec whose every filer has these (form, date, items)."""
    tickers = {str(i): {"cik_str": cik, "title": t} for i, (cik, t) in enumerate([
        (1, "STRYKER CORP"), (2, "Victoria's Secret & Co."), (3, "Acme Corp"), (4, "ACME INC"),
        (5, "Archer Aviation Inc."), (6, "Target Corp"),
    ])}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("company_tickers.json"):
            return httpx.Response(status, json=tickers)
        return httpx.Response(status, json={"filings": {"recent": {
            "form": [f[0] for f in filings], "filingDate": [f[1] for f in filings],
            "items": [f[2] for f in filings],
            "accessionNumber": [f"0001-26-{i}" for i in range(len(filings))],
            "primaryDocument": ["d8k.htm"] * len(filings),
        }}})

    return Sec(httpx.Client(transport=httpx.MockTransport(handler)), sleep=lambda s: None)


EXIT_COSTS = [("8-K", "2026-11-09", "2.05,9.01")]


def test_sec_picks_items_and_dates():
    sec = _sec([
        ("8-K", "2026-11-09", "2.05,9.01"),
        ("8-K", "2026-11-08", "2.02,9.01"),  # results
        ("8-K", "2026-10-01", "1.03,2.05"),
        ("8-K", "2020-10-01", "2.05"),
        ("10-Q", "2026-10-01", ""),
    ])
    found = sec.find_filings(_web({}), "Archer Aviation Inc.", [None], None, START, TODAY)
    assert [(a.topic, a.published_on, a.source) for a in found] == [
        ("restructuring", date(2026, 11, 9), "sec"), ("bankruptcy", date(2026, 10, 1), "sec")]
    assert found[0].url == "https://www.sec.gov/Archives/edgar/data/5/0001260/d8k.htm"
    assert found[0].title == "Archer Aviation Inc.: costs of closing sites or cutting jobs"


@pytest.mark.parametrize(("name", "parent", "website", "hits"), [
    ("Stryker Employment Company", "Stryker Corporation", None, 1),  # same brand
    ("Stryker", None, "http://www.stryker.com", 1),
    ("Target Inc", None, None, 0),  # one word: may be a namesake
    ("Acme Inc", "Acme Inc", None, 0),  # two filers of that name
    ("Private Tools LLC", None, None, 0),
])
def test_sec_matches_filers_by_exact_name(name, parent, website, hits):
    found = _sec(EXIT_COSTS).find_filings(_web({}), name, [parent], website, START, TODAY)
    assert len(found) == hits


@pytest.mark.parametrize(("text", "hits"), [
    ("We will close the AdoreMe offices.", 1), ("We will close other offices.", 0)])
def test_sec_parent_filing_must_name_the_subsidiary(public_hosts, text, hits):
    web = _web({"https://www.sec.gov/Archives/edgar/data/2/0001260/d8k.htm": text})
    found = _sec(EXIT_COSTS).find_filings(
        web, "AdoreMe, LLC", ["Victoria's Secret & Co."], None, START, TODAY)
    assert len(found) == hits


def test_sec_outage_keeps_the_company_due(db, monkeypatch):
    with pytest.raises(SecUnavailable):
        _sec([], status=503).filer("stryker")
    company, _ = _company(db, "Archer Aviation")
    FakeSite(monkeypatch, [_post("https://n.test/3", "Archer Aviation closing")])
    stats = fetch_news(db, limit=5, today=TODAY, sec=_sec([], status=503))
    assert (stats.checked, stats.articles) == (1, 1)
    assert company.news_checked_at is None
    fetch_news(db, limit=5, today=TODAY, sec=_sec(EXIT_COSTS))
    assert company.news_checked_at is not None
    assert db.scalar(select(CompanyArticle.topic).where(CompanyArticle.source == "sec")) == (
        "restructuring")


# --- the run -----------------------------------------------------------------


@pytest.fixture(autouse=True)
def no_sec(monkeypatch, request):
    """Runs find no filings unless a test passes its own Sec."""
    from warn_v2.news import run

    class NoFilings:
        def find_filings(self, *args):
            return []

    monkeypatch.setattr(run, "Sec", NoFilings)


def _company(db, name="Genera Energy Inc.", days_ago=20, notice_id="n1", **kw):
    company = Company(name=name, **kw)
    location = Location(city="Vonore", state="TN", zip=notice_id)
    db.add_all([company, location])
    db.flush()
    notice = Notice(notice_id=notice_id, state="TN", employer=name, company_id=company.id,
                    location_id=location.id, notice_date=TODAY - timedelta(days=days_ago))
    db.add(notice)
    db.commit()
    return company, notice


class FakeSite:
    def __init__(self, monkeypatch, articles=(), broken=()):
        from warn_v2.news import run

        def find(web, website, names, start, end):
            if names[0] in broken:
                raise RuntimeError("odd page")
            return list(articles)

        monkeypatch.setattr(run.site, "find_articles", find)


def _post(url, title, day=DAY, source="company"):
    return Article(url, title, "n.test", source, day)


def test_run_stores_each_story_once(db, monkeypatch):
    company, _ = _company(db)
    FakeSite(monkeypatch, [
        _post("https://n.test/3", "Genera Energy to close Vonore plant"),
        _post("https://m.test/3", "Genera Energy to close Vonore plant"),  # a copy
        _post("https://n.test/5", "Genera Energy to close Vonore plant", date(2026, 7, 1)),
        _post("https://n.test/4", "Genera Energy names new CEO"),
        _post("ftp://n.test/6", "Genera Energy layoffs"),
    ])
    stats = fetch_news(db, limit=5, today=TODAY)
    assert (stats.checked, stats.articles) == (1, 2)
    assert set(db.scalars(select(CompanyArticle.url))) == {"https://n.test/3", "https://n.test/5"}
    assert company.news_checked_at is not None

    # Not due again for two weeks; asked for by id, it adds nothing twice.
    assert fetch_news(db, limit=5, today=TODAY).checked == 0
    again = fetch_news(db, limit=5, company_id=company.id, today=TODAY)
    assert (again.checked, again.articles) == (1, 0)


def test_dry_run_stores_nothing(db, monkeypatch):
    company, _ = _company(db)
    FakeSite(monkeypatch, [_post("https://n.test/3", "Genera Energy closing")])
    stats = fetch_news(db, limit=5, today=TODAY, dry_run=True)
    assert len(stats.found) == 1
    assert db.scalar(select(CompanyArticle)) is None
    assert company.news_checked_at is None


def test_one_failure_does_not_stop_the_run(db, monkeypatch):
    bad, _ = _company(db, "Bad Pages Inc", notice_id="bad", days_ago=1)
    _company(db)
    FakeSite(monkeypatch, [_post("https://n.test/3", "Genera Energy closing")], {"bad pages"})
    stats = fetch_news(db, limit=5, today=TODAY)
    assert (stats.failed, stats.articles) == (1, 1)
    assert bad.news_checked_at is not None  # not first in the queue again tomorrow


# --- matching the headline archive -------------------------------------------


class FakeArchive(Archive):
    """`remote` is what GDELT serves; a day it lacks is an outage."""

    def __init__(self, folder, remote):
        super().__init__(folder)
        self.remote, self.asked = remote, []

    def _download(self, day, today):
        self.asked.append(day)
        if day not in self.remote:
            raise Unavailable("HTTP 503")
        return self.remote[day]


def _head(n, title, day=DAY, desc=""):
    return Headline(f"https://n.test/{n}", title, desc, "n.test", day)


def test_scan_matches_stories_from_any_time_before_a_notice(db, tmp_path):
    canon, _ = _company(db, "Genera Energy", days_ago=2000, notice_id="old")
    _company(db, "Genera Energy LLC", days_ago=20, notice_id="n1", canonical_company_id=canon.id)
    _company(db, "Acme Tools", days_ago=2000, notice_id="acme")
    long_ago = DAY - timedelta(days=1400)
    remote = {
        DAY: [_head(1, "Genera Energy to close plant"), _head(2, "Genera Energy layoffs"),
              _head(3, "Other Energy layoffs")],
        long_ago: [_head(4, "Genera Energy layoffs", long_ago),
                   _head(5, "Acme Tools layoffs", long_ago)],  # long after its only notice
    }
    archive = FakeArchive(tmp_path, remote)
    for since in (DAY, long_ago):
        scan_headlines(db, archive, since=since, today=since + timedelta(days=1), max_minutes=5)
    rows = db.execute(select(CompanyArticle.url, CompanyArticle.company_id, CompanyArticle.topic))
    assert sorted(map(tuple, rows)) == [
        ("https://n.test/1", canon.id, "closure"), ("https://n.test/2", canon.id, "layoffs"),
        ("https://n.test/4", canon.id, "layoffs")]


def test_scan_finds_older_stories_for_a_new_notice(db, tmp_path):
    archive = FakeArchive(tmp_path, {DAY: [_head(1, "Genera Energy to close plant")]})
    run = {"since": DAY, "today": DAY + timedelta(days=1), "max_minutes": 5}
    assert scan_headlines(db, archive, **run).articles == 0
    _company(db)
    stats = scan_headlines(db, archive, **run)
    assert (stats.articles, stats.downloaded, archive.asked) == (1, 0, [DAY])
    assert scan_headlines(db, archive, **run).articles == 0


def test_scan_stops_on_time_and_on_an_outage(db, tmp_path):
    archive = FakeArchive(tmp_path, {DAY: []})
    run = {"since": DAY - timedelta(days=9), "today": DAY + timedelta(days=1)}
    stats = scan_headlines(db, archive, max_minutes=-1, **run)
    assert (stats.downloaded, stats.left, archive.asked) == (0, 10, [])
    stats = scan_headlines(db, archive, max_minutes=5, **run)
    assert (stats.downloaded, stats.failed, stats.left) == (1, 3, 9)


def test_scan_dry_run_and_daily_cap(db, tmp_path):
    _company(db)
    cities = [_head(i, f"Genera Energy closing store number {i}") for i in range(9)]
    cities.append(_head(9, "Genera Energy closing in Vonore"))
    archive = FakeArchive(tmp_path, {DAY: cities})
    run = {"since": DAY, "today": DAY + timedelta(days=1), "max_minutes": 5}
    said: list[str] = []
    scan_headlines(db, archive, dry_run=True, echo=said.append, **run)
    assert "Vonore" in said[0]  # the headline naming the place comes first
    assert db.scalar(select(CompanyArticle)) is None
    assert not archive.has(DAY)
    assert scan_headlines(db, archive, **run).articles == 5


def test_pending_order_and_merged_companies(db):
    now = datetime(2026, 12, 29, tzinfo=UTC)
    canon, _ = _company(db, "Acme", days_ago=80, notice_id="a")
    _company(db, "Acme LLC", days_ago=5, notice_id="b", canonical_company_id=canon.id)
    fresh, _ = _company(db, "Beta", days_ago=10, notice_id="c")
    stale, _ = _company(db, "Gamma", days_ago=1, notice_id="d",
                        news_checked_at=now - timedelta(days=9))
    _company(db, "Delta", days_ago=1, notice_id="e", news_checked_at=now - timedelta(days=2))
    _company(db, "Old", days_ago=200, notice_id="f")
    due = pending(db, since=TODAY - timedelta(days=90),
                  recheck_before=now - timedelta(days=7), limit=10)
    assert due == [canon.id, fresh.id, stale.id]


def test_cli_fails_only_when_no_day_was_served(db, monkeypatch, tmp_path):
    from warn_v2.cli import main
    from warn_v2.news import scan

    for stats, code in [(scan.ScanStats(failed=3), 1), (scan.ScanStats(downloaded=1, failed=3), 0),
                        (scan.ScanStats(failed=1), 0),
                        (scan.ScanStats(), 0)]:
        monkeypatch.setattr(scan, "scan_headlines", lambda *a, _s=stats, **k: _s)
        out = CliRunner().invoke(main, ["scan-headlines", "--archive-dir", str(tmp_path)])
        assert out.exit_code == code, out.output


# --- what the notice page gets -----------------------------------------------


def _store(db, company, url, title, day):
    db.add(CompanyArticle(company_id=company.id, url=url, title=title, topic="closure",
                          source="news", source_name="n.test", published_on=day))
    db.commit()


def test_notice_articles_order_and_merges(db):
    canon, _ = _company(db, "Acme", notice_id="a", days_ago=400)
    dupe, notice = _company(db, "Acme LLC", notice_id="b", canonical_company_id=canon.id)
    d = notice.notice_date
    _store(db, canon, "https://n.test/near", "Acme closing a plant", d - timedelta(days=1))
    _store(db, canon, "https://m.test/near", "Acme closing a plant!", d - timedelta(days=2))
    _store(db, canon, "https://n.test/place", "Acme closing in Tennessee", d - timedelta(days=90))
    _store(db, dupe, "https://n.test/dupe", "Acme to shut down site", d + timedelta(days=30))
    _store(db, canon, "https://n.test/late", "Acme closing again", d + timedelta(days=91))
    _store(db, canon, "https://n.test/wrong", "Crash closes road at Acme", d)  # stored by old rules
    _store(db, canon, "https://n.test/other", "Beta closing a plant", d)
    for years in (1, 2, 3, 4, 5):
        _store(db, canon, f"https://n.test/{years}", f"Acme closing Tennessee site {years}",
               d - timedelta(days=370 * years))
    top = ["dupe", "near", "place", "1", "2", "3"]
    assert [a.url.split("/")[-1] for a in articles_for_notice(db, notice)] == [*top, "4", "5"]


def test_api(db):
    from warn_v2.api import app
    from warn_v2.api.deps import get_db

    company, notice = _company(db)
    _store(db, company, "https://n.test/1", "Genera Energy closing", notice.notice_date)
    db.add(Notice(notice_id="bare", state="TN", employer="No company"))
    db.commit()
    app.dependency_overrides[get_db] = lambda: db
    try:
        client = TestClient(app)
        assert client.get("/api/notices/n1/news").json() == [{
            "id": 1, "url": "https://n.test/1", "title": "Genera Energy closing",
            "topic": "closure", "source": "news", "source_name": "n.test",
            "published_on": notice.notice_date.isoformat(),
        }]
        assert client.get("/api/notices/bare/news").json() == []
        assert client.get("/api/notices/nope/news").status_code == 404
    finally:
        app.dependency_overrides.clear()


def _ollama(answers: dict[str, object], asked: list[dict] | None = None) -> Ollama:
    """answers: by headline; anything but a bool is sent back as it is."""
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        text = body["messages"][1]["content"]
        if asked is not None:
            asked.append(body)
        answer = next(a for title, a in answers.items() if title in text)
        if isinstance(answer, int) and not isinstance(answer, bool):
            return httpx.Response(answer)
        content = answer if isinstance(answer, str) else json.dumps({"about": "x", "keep": answer})
        return httpx.Response(200, json={"message": {"content": content}})

    return Ollama("http://ollama.test/", "m", httpx.Client(transport=httpx.MockTransport(handler)))


def test_vetting_takes_wrong_stories_off_a_notice(db):
    company, notice = _company(db, "Genera Energy Inc. - Vonore",
                               parent_company_name="Genera Energy Holdings")
    _, late = _company(db, "Genera Energy LLC", days_ago=5, notice_id="n2",
                       canonical_company_id=company.id)
    late.state = "CA"
    _, old = _company(db, "Genera Energy Co", days_ago=900, notice_id="old",
                      canonical_company_id=company.id)
    old.state = "OH"
    d = notice.notice_date
    for n, title in enumerate(("Genera Energy closing", "Genera Energy Arena closing for a game",
                               "Genera Energy layoffs")):
        _store(db, company, f"https://n.test/{n}", title, d)
    answers = {"Arena": False, "closing": True, "layoffs": "not json"}
    asked: list[dict] = []
    stats = vet_news(db, _ollama(answers, asked), max_minutes=1)
    assert (stats.kept, stats.rejected, stats.unclear, stats.left) == (1, 1, 1, 1)
    # Newest first, with the brand and the group's states from around the story on.
    text = asked[0]["messages"][1]["content"]
    assert text.startswith(
        "Employer: Genera Energy Inc. (part of Genera Energy Holdings)\n"
        "It is a US employer with sites in CA, TN and maybe elsewhere.\n"
        f"Headline ({d}): Genera Energy layoffs")
    assert {a.url[-1] for a in articles_for_notice(db, notice)} == {"0", "2"}
    assert [a.url[-1] for a in articles_for_notice(db, notice, rejected=True)] == ["1"]
    # Only the unclear one is asked again.
    asked.clear()
    stats = vet_news(db, _ollama({"layoffs": True}, asked), max_minutes=1)
    assert (stats.kept, stats.left, len(asked)) == (1, 0, 1)


def test_vetting_waits_while_ollama_is_off(db):
    company, notice = _company(db)
    _store(db, company, "https://n.test/1", "Genera Energy closing", notice.notice_date)
    _store(db, company, "https://n.test/2", "Genera Energy layoffs", notice.notice_date)
    stats = vet_news(db, _ollama({"layoffs": False, "closing": 503}), max_minutes=1)
    assert (stats.rejected, stats.left, stats.stopped) == (1, 1, "HTTPStatusError")
    assert [a.url[-1] for a in articles_for_notice(db, notice)] == ["1"]


def test_vetting_dry_run_time_limit_and_batches(db, monkeypatch):
    company, notice = _company(db)
    for n in range(5):
        _store(db, company, f"https://n.test/{n}", f"Genera Energy closing {n}", notice.notice_date)
    monkeypatch.setattr("warn_v2.news.vet.BATCH", 2)
    asked: list[dict] = []
    lines: list[str] = []
    model = _ollama({"closing": False}, asked)
    stats = vet_news(db, model, max_minutes=1, dry_run=True, echo=lines.append)
    assert (stats.rejected, stats.left, len(asked), len(lines)) == (5, 5, 5, 5)
    assert vet_news(db, model, max_minutes=0).left == 5


def test_hiding_a_story(db):
    from warn_v2.api import app
    from warn_v2.api.deps import get_db
    from warn_v2.auth import hash_password

    company, notice = _company(db)
    _store(db, company, "https://n.test/1", "Genera Energy closing", notice.notice_date)
    db.add_all([User(email=f"{r}@example.com", password_hash=hash_password("long password 1"),
                     role=r) for r in ("free", "admin")])
    db.commit()
    app.dependency_overrides[get_db] = lambda: db
    try:
        client = TestClient(app, base_url="https://testserver")

        def hide(hidden: bool, article: int = 1) -> int:
            return client.put(f"/api/admin/articles/{article}/hidden",
                              json={"hidden": hidden}).status_code

        def log_in(role: str) -> None:
            assert client.post("/api/auth/login", json={
                "email": f"{role}@example.com", "password": "long password 1"}).is_success

        def shown() -> list[str]:
            return [a["url"] for a in client.get("/api/notices/n1/news").json()]

        assert hide(True) == 401
        log_in("free")
        assert hide(True) == 403
        assert shown() == ["https://n.test/1"]
        log_in("admin")
        assert hide(True) == 200
        assert hide(True, article=99) == 404
        # A copy of the same story found later stays hidden too.
        _store(db, company, "https://m.test/1", "Genera Energy closing", notice.notice_date)
        assert shown() == []
        assert hide(False) == 200
        assert len(shown()) == 1

        _store(db, company, "https://n.test/3", "Genera Energy layoffs", notice.notice_date)
        _store(db, company, "https://m.test/3", "Genera Energy layoffs", notice.notice_date)
        for copy in (3, 4):  # keeping one is enough
            db.get(CompanyArticle, copy).fits = False
        db.commit()
        rejected = "/api/admin/articles/rejected?notice_id="
        assert [a["id"] for a in client.get(rejected + "n1").json()] == [3]
        assert client.get(rejected + "nope").status_code == 404
        assert client.put("/api/admin/articles/99/keep").status_code == 404
        assert client.put("/api/admin/articles/3/keep").status_code == 200
        assert (len(shown()), client.get(rejected + "n1").json()) == (2, [])
        log_in("free")
        assert client.get(rejected + "n1").status_code == 403
        assert client.put("/api/admin/articles/3/keep").status_code == 403
    finally:
        app.dependency_overrides.clear()


def test_two_sec_filings_with_one_title_both_show(db):
    company, notice = _company(db)
    for i, days in enumerate((1, 30)):
        db.add(CompanyArticle(
            company_id=company.id, url=f"https://www.sec.gov/{i}", title="Genera: costs",
            topic="restructuring", source="sec", source_name="SEC filing 8-K",
            published_on=notice.notice_date - timedelta(days=days)))
    db.commit()
    assert len(articles_for_notice(db, notice)) == 2
