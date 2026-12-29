"""News behind notices: headline topics, company matching, sources, storage, API."""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import httpx
import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient
from sqlalchemy import select

from warn_v2.db.models import Company, CompanyArticle, Location, Notice, User
from warn_v2.news import web as web_module
from warn_v2.news.gdelt import Article, Gdelt, Throttled, clean_title
from warn_v2.news.notice import articles_for_notice
from warn_v2.news.relevance import (
    TOPICS,
    classify,
    page_confirms,
    search_names,
    title_is_enough,
)
from warn_v2.news.run import fetch_news, pending
from warn_v2.news.sec import Sec, SecUnavailable
from warn_v2.news.site import belongs_to, find_articles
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


def test_one_word_name_needs_a_place():
    places = {"florida", "lakeland"}
    assert title_is_enough("Stryker lays off 88 in Florida", ["stryker"], places)
    assert not title_is_enough("Fed on target as layoffs rise", ["target"], places)
    assert title_is_enough("Archer Aviation cuts jobs", ["archer aviation"], places)
    assert page_confirms("Genera Energy will close in Vonore, Tennessee.",
                         ["genera energy"], {"tennessee"})
    assert not page_confirms("Genera Energy will close.", ["genera energy"], {"tennessee"})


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


def _gdelt(*responses: httpx.Response) -> tuple[Gdelt, list[httpx.Request]]:
    queue, sent = list(responses), []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return queue.pop(0)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    return Gdelt(client, sleep=lambda s: None), sent


def _hits(*rows: tuple[str, str, str]) -> httpx.Response:
    return httpx.Response(200, json={"articles": [
        {"url": u, "title": t, "seendate": d, "domain": u.split("/")[2]} for u, t, d in rows
    ]})


def test_gdelt_retries_then_parses():
    gdelt, sent = _gdelt(
        httpx.Response(429), _hits(("https://n.test/1", "Acme Co . layoffs , closure",
                                    "20261203T120000Z")))
    (a,) = gdelt.search(["acme", "acme tools"], START, TODAY)
    assert (a.title, a.published_on, a.source_name) == (
        "Acme Co. layoffs, closure", date(2026, 12, 3), "n.test")
    assert sent[-1].url.params["query"].startswith('("acme" OR "acme tools") (layoffs')


def test_gdelt_gives_up_and_survives_a_rejected_query():
    gdelt, _ = _gdelt(*[httpx.Response(429)] * 6)
    with pytest.raises(Throttled):
        gdelt.search(["acme"], START, TODAY)
    gdelt, _ = _gdelt(httpx.Response(200, text="The specified phrase is too short."))
    assert gdelt.search(["ab"], START, TODAY) == []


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


def test_sec_outage_keeps_the_company_due(db, public_hosts):
    with pytest.raises(SecUnavailable):
        _sec([], status=503).filer("stryker")
    company, _ = _company(db, "Archer Aviation")
    gdelt = FakeGdelt([_news("https://n.test/3", "Archer Aviation closing")])
    stats = fetch_news(db, limit=5, web=_web({}), gdelt=gdelt, today=TODAY,
                       sec=_sec([], status=503))
    assert (stats.checked, stats.articles) == (1, 1)
    assert company.news_checked_at is None
    fetch_news(db, limit=5, web=_web({}), gdelt=gdelt, today=TODAY, sec=_sec(EXIT_COSTS))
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


class FakeGdelt:
    def __init__(self, articles=(), throttled=False):
        self.articles, self.throttled, self.calls = list(articles), throttled, 0

    def search(self, names, start, end):
        self.calls += 1
        if self.throttled:
            raise Throttled("HTTP 429")
        return self.articles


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


def _news(url, title, day=date(2026, 12, 3)):
    return Article(url, title, "n.test", "news", day)


def test_run_stores_only_confirmed_stories_once(db, public_hosts):
    company, _ = _company(db)
    gdelt = FakeGdelt([
        _news("https://n.test/1", "Packaging plant announces layoffs, closure"),  # page confirms
        _news("https://n.test/2", "Another plant announces layoffs"),  # page names no place
        _news("https://n.test/3", "Genera Energy to close Vonore plant"),
        _news("https://m.test/3", "Genera Energy to close Vonore plant"),  # syndicated
        _news("https://n.test/4", "Genera Energy names new CEO"),
    ])
    web = _web({
        "https://n.test/1": "<p>Genera Energy of Vonore, Tennessee is closing.</p>",
        "https://n.test/2": "<p>Genera Energy was mentioned.</p>",
    })
    stats = fetch_news(db, limit=5, web=web, gdelt=gdelt, today=TODAY)
    assert (stats.checked, stats.articles) == (1, 2)
    assert set(db.scalars(select(CompanyArticle.url))) == {"https://n.test/1", "https://n.test/3"}
    assert company.news_checked_at is not None

    # Not due again for two weeks; asked for by id, it adds nothing twice.
    assert fetch_news(db, limit=5, web=web, gdelt=gdelt, today=TODAY).checked == 0
    again = fetch_news(db, limit=5, company_id=company.id, web=web, gdelt=gdelt, today=TODAY)
    assert (again.checked, again.articles) == (1, 0)


def test_dry_run_stores_nothing(db, public_hosts):
    company, _ = _company(db)
    stats = fetch_news(db, limit=5, web=_web({}), today=TODAY, dry_run=True,
                       gdelt=FakeGdelt([_news("https://n.test/3", "Genera Energy closing")]))
    assert len(stats.found) == 1
    assert db.scalar(select(CompanyArticle)) is None
    assert company.news_checked_at is None


def test_throttled_companies_stay_due_and_stop_the_run(db, public_hosts):
    for i in range(7):
        _company(db, name=f"Acme Tools {'ABCDEFG'[i]}", notice_id=f"n{i}")
    gdelt = FakeGdelt(throttled=True)
    stats = fetch_news(db, limit=7, web=_web({}), gdelt=gdelt, today=TODAY)
    assert (stats.checked, gdelt.calls, stats.stopped_early) == (0, 5, True)
    assert db.scalar(select(Company).where(Company.news_checked_at.is_not(None))) is None


def test_one_failure_does_not_stop_the_run(db, public_hosts):
    bad, _ = _company(db, "Bad Pages Inc", notice_id="bad", days_ago=1)
    _company(db)

    class Breaks(FakeGdelt):
        def search(self, names, start, end):
            if names == ["bad pages"]:
                raise RuntimeError("odd page")
            return super().search(names, start, end)

    stats = fetch_news(db, limit=5, web=_web({}), today=TODAY,
                       gdelt=Breaks([_news("https://n.test/3", "Genera Energy closing")]))
    assert (stats.failed, stats.articles) == (1, 1)
    assert bad.news_checked_at is not None  # not first in the queue again tomorrow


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


def test_cli_fails_only_when_nothing_answered(db, monkeypatch):
    from warn_v2.cli import main
    from warn_v2.news import run

    for stats, code in [(run.Stats(throttled=3), 1), (run.Stats(checked=1, throttled=3), 0),
                        (run.Stats(), 0)]:
        monkeypatch.setattr(run, "fetch_news", lambda *a, _s=stats, **k: _s)
        assert CliRunner().invoke(main, ["fetch-news"]).exit_code == code


# --- what the notice page gets -----------------------------------------------


def _store(db, company, url, title, day):
    db.add(CompanyArticle(company_id=company.id, url=url, title=title, topic="closure",
                          source="news", source_name="n.test", published_on=day))
    db.commit()


def test_notice_articles_window_order_and_merges(db):
    canon, _ = _company(db, "Acme", notice_id="a", days_ago=400)
    dupe, notice = _company(db, "Acme LLC", notice_id="b", canonical_company_id=canon.id)
    d = notice.notice_date
    _store(db, canon, "https://n.test/near", "Acme closing a plant", d - timedelta(days=1))
    _store(db, canon, "https://m.test/near", "Acme closing a plant!", d - timedelta(days=2))
    _store(db, canon, "https://n.test/place", "Acme closing in Tennessee", d - timedelta(days=90))
    _store(db, dupe, "https://n.test/dupe", "Acme to shut site", d + timedelta(days=30))
    _store(db, canon, "https://n.test/old", "Acme closing years ago", d - timedelta(days=300))
    assert [a.url for a in articles_for_notice(db, notice)] == [
        "https://n.test/place", "https://n.test/near", "https://n.test/dupe"]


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
