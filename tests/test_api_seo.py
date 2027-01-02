"""Tests for SEO metadata injection, sitemap, robots, and RSS feeds."""
from __future__ import annotations

import re
from datetime import date
from pathlib import Path
from xml.etree.ElementTree import fromstring

import pytest
from fastapi.testclient import TestClient

from warn_v2.api.seo import (
    DEFAULT_TITLE,
    PageMeta,
    content_page_paths,
    page_meta_for_path,
    render_index,
    site_base_url,
)
from warn_v2.db.models import Company, Notice
from warn_v2.states import STATE_NAMES

_BASE_HTML = (
    "<!doctype html><html><head>"
    '<meta name="description" content="default desc" />'
    "<title>Default Title</title>"
    "</head><body><div id=root></div></body></html>"
)


@pytest.fixture()
def api_client(db):
    from warn_v2.api import app
    from warn_v2.api.deps import get_db

    def _override():
        yield db

    app.dependency_overrides[get_db] = _override
    client = TestClient(app, raise_server_exceptions=True)
    yield client
    app.dependency_overrides.clear()


def _notice(db, state="CA", employer="Acme Inc", notice_date=date(2026, 1, 15),
            layoff_count=100, closure_category=None):
    n = Notice(
        notice_id=f"seo_{state}_{notice_date}_{employer[:8]}",
        state=state,
        employer=employer,
        notice_date=notice_date,
        layoff_count=layoff_count,
        closure_category=closure_category,
    )
    db.add(n)
    db.flush()
    return n


# --- page_meta_for_path -----------------------------------------------------

def test_meta_home():
    meta = page_meta_for_path("/")
    assert meta.title == DEFAULT_TITLE
    assert meta.path == "/"


def test_meta_state_page():
    meta = page_meta_for_path("/states/ca")
    assert "California" in meta.title
    assert meta.path == "/states/CA"  # canonical uppercases the code


def test_meta_state_trailing_slash_and_query_normalised():
    meta = page_meta_for_path("/states/tx/?foo=bar")
    assert "Texas" in meta.title
    assert meta.path == "/states/TX"


def test_meta_unknown_state_is_a_404():
    meta = page_meta_for_path("/states/zz")
    assert (meta.status, meta.noindex) == (404, True)
    assert meta.path == "/states/zz"


def test_meta_content_pages_have_bespoke_titles():
    for path in content_page_paths():
        meta = page_meta_for_path(path)
        assert meta.title != DEFAULT_TITLE
        assert meta.path == path


def test_meta_app_pages_have_bespoke_titles():
    for path in ("/notices", "/companies", "/map", "/stats"):
        meta = page_meta_for_path(path)
        assert meta.title != DEFAULT_TITLE
        assert meta.path == path


def test_meta_unknown_route_is_a_404():
    """Unknown paths used to get the homepage meta with a 200: an unlimited
    space of indexable soft-404s."""
    meta = page_meta_for_path("/no-such-page")
    assert (meta.status, meta.noindex) == (404, True)
    assert meta.title != DEFAULT_TITLE


def _router_paths() -> list[str]:
    src = (Path(__file__).parents[1] / "frontend" / "src" / "router.tsx").read_text(
        encoding="utf-8"
    )
    return re.findall(r'path: "(/[^"]*)"', src)


def test_every_static_client_route_is_served_with_200():
    """The server's route allowlist must track frontend/src/router.tsx, or a
    real page goes out as a 404. Parametrised routes are covered below."""
    static = [p for p in _router_paths() if "$" not in p]
    assert len(static) > 15  # the regex still matches the router's syntax
    for path in static:
        assert page_meta_for_path(path).status == 200, path


def test_every_parametrised_client_route_is_handled():
    dynamic = {p for p in _router_paths() if "$" in p}
    handled = {
        "/notices/$noticeId", "/companies/$companyId", "/states/$state",
        "/reports/industry/$sector",
    }
    assert dynamic == handled, "new parametrised route: add it to page_meta_for_path"
    assert page_meta_for_path("/reports/industry/23").status == 200
    assert page_meta_for_path("/reports/industry/99").status == 404


def test_private_routes_are_noindexed_not_404():
    for path in ("/login", "/account", "/admin/companies"):
        meta = page_meta_for_path(path)
        assert (meta.status, meta.noindex) == (200, True), path


# --- render_index -----------------------------------------------------------

def test_render_index_overrides_title_and_description():
    meta = PageMeta("My Title", "My description", "/states/CA")
    html = render_index(_BASE_HTML, meta)
    assert "<title>My Title</title>" in html
    assert "Default Title" not in html
    assert 'content="My description"' in html
    assert "default desc" not in html


def test_render_index_injects_canonical_and_og():
    meta = PageMeta("T", "D", "/states/CA")
    html = render_index(_BASE_HTML, meta)
    assert f'rel="canonical" href="{site_base_url()}/states/CA"' in html
    assert 'property="og:title" content="T"' in html
    assert f'property="og:image" content="{site_base_url()}/og-image.png"' in html
    assert 'name="twitter:card" content="summary_large_image"' in html
    assert 'type="application/rss+xml"' in html
    # injected before the single closing head tag
    assert html.count("</head>") == 1


def test_render_index_escapes_quotes_in_meta():
    meta = PageMeta('A "quoted" title', 'desc & ampersand', "/x")
    html = render_index(_BASE_HTML, meta)
    assert '"quoted"' not in html.split("<title>")[1].split("</title>")[0] or "&quot;" in html
    assert "&amp;" in html


def test_site_base_url_from_env(monkeypatch):
    monkeypatch.setenv("SITE_BASE_URL", "https://example.test/")
    assert site_base_url() == "https://example.test"  # trailing slash stripped


# --- /robots.txt and /sitemap.xml -------------------------------------------

def test_robots_txt(api_client):
    resp = api_client.get("/robots.txt")
    assert resp.status_code == 200
    assert "Sitemap:" in resp.text
    assert "/sitemap.xml" in resp.text
    assert "Disallow: /api/" in resp.text


def test_sitemap_lists_all_states_and_content(api_client):
    resp = api_client.get("/sitemaps/pages.xml")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("application/xml")
    root = fromstring(resp.content)
    ns = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    locs = {el.text for el in root.findall(".//sm:loc", ns)}
    base = site_base_url()
    # every state, the states index, and content pages are present
    for code in STATE_NAMES:
        assert f"{base}/states/{code}" in locs
    assert f"{base}/states" in locs
    for path in content_page_paths():
        assert f"{base}{path}" in locs


def test_donate_page_has_meta_and_is_in_sitemap(api_client):
    assert "/donate" in content_page_paths()
    meta = page_meta_for_path("/donate")
    assert "Donate" in meta.title
    assert not meta.noindex
    locs = api_client.get("/sitemaps/pages.xml").text
    assert f"{site_base_url()}/donate" in locs


def test_how_its_built_page_is_served_linked_and_in_sitemap(api_client):
    """Issue #624. An unknown path gets a 404 from the SPA fallback."""
    meta = page_meta_for_path("/how-its-built")
    assert meta.status == 200 and not meta.noindex
    assert "How WARN Index Is Built" in meta.title
    assert f"{site_base_url()}/how-its-built" in api_client.get("/sitemaps/pages.xml").text
    root = Path(__file__).resolve().parents[1]
    assert 'to="/how-its-built"' in (root / "frontend/src/components/Layout.tsx").read_text()
    assert "https://warnindex.com/how-its-built" in (root / "README.md").read_text()


def test_social_page_has_meta_and_is_in_sitemap(api_client):
    assert "/social" in content_page_paths()
    meta = page_meta_for_path("/social")
    assert "Social" in meta.title
    assert not meta.noindex
    locs = api_client.get("/sitemaps/pages.xml").text
    assert f"{site_base_url()}/social" in locs


def test_ask_page_has_meta_and_is_in_sitemap(api_client):
    meta = page_meta_for_path("/ask")
    assert meta.status == 200 and not meta.noindex
    assert f"{site_base_url()}/ask" in api_client.get("/sitemaps/pages.xml").text


# --- RSS feeds --------------------------------------------------------------

def test_feed_rss_returns_recent_notices(api_client, db):
    _notice(db, state="CA", employer="Acme Inc", notice_date=date(2026, 1, 1))
    _notice(db, state="TX", employer="Texas Co", notice_date=date(2026, 2, 1))
    db.commit()

    resp = api_client.get("/feed.rss")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("application/rss+xml")
    root = fromstring(resp.content)
    items = root.findall(".//item")
    assert len(items) == 2
    titles = {it.findtext("title") for it in items}
    assert "Texas Co (TX)" in titles


def test_feed_rss_guid_is_domain_independent(api_client, db, monkeypatch):
    """guid must not embed the host, or a domain change re-notifies every subscriber."""
    n = _notice(db, state="CA", employer="Acme Inc")
    db.commit()

    def guids() -> list[str]:
        root = fromstring(api_client.get("/feed.rss").content)
        items = root.findall(".//item")
        assert all(it.find("guid").get("isPermaLink") == "false" for it in items)
        return [it.findtext("guid") for it in items]

    before = guids()
    assert before == [f"warn-v2:notice:{n.notice_id}"]
    monkeypatch.setenv("SITE_BASE_URL", "https://moved.example")
    # The link follows the new origin; the guid does not.
    root = fromstring(api_client.get("/feed.rss").content)
    assert root.findtext(".//item/link").startswith("https://moved.example/")
    assert guids() == before


def test_feed_rss_excludes_superseded(api_client, db):
    _notice(db, state="CA", employer="Active Co")
    sup = _notice(db, state="CA", employer="Old Co", notice_date=date(2026, 1, 1))
    sup.is_superseded = True
    db.commit()

    root = fromstring(api_client.get("/feed.rss").content)
    titles = {it.findtext("title") for it in root.findall(".//item")}
    assert any("Active Co" in t for t in titles)
    assert not any("Old Co" in t for t in titles)


def test_state_feed_rss_filters_by_state(api_client, db):
    _notice(db, state="CA", employer="Cali Co")
    _notice(db, state="TX", employer="Texas Co", notice_date=date(2026, 2, 1))
    db.commit()

    root = fromstring(api_client.get("/states/CA/feed.rss").content)
    titles = [it.findtext("title") for it in root.findall(".//item")]
    assert titles == ["Cali Co (CA)"]


def test_state_feed_rss_unknown_state_404(api_client, db):
    db.commit()
    assert api_client.get("/states/ZZ/feed.rss").status_code == 404


# --- JSON-LD, Dynamic Detail Meta, and Fallback Tests ------------------------

def test_render_index_injects_json_ld():
    payload = {"@context": "https://schema.org", "@type": "Dataset", "name": "Test"}
    meta = PageMeta("T", "D", "/api-docs", json_ld=payload)
    html = render_index(_BASE_HTML, meta)
    assert '<script type="application/ld+json">' in html
    assert '"@type": "Dataset"' in html
    assert '"name": "Test"' in html


def test_render_index_injects_semantic_fallback():
    meta = PageMeta("Test Page Title", "Test description text", "/notices")
    html = render_index(_BASE_HTML, meta)
    assert '<div id="root">' in html
    assert (
        '<h1 style="font-size:1.75rem;font-weight:700;margin-bottom:0.75rem">'
        "Test Page Title</h1>"
    ) in html
    assert "Test description text" in html
    assert '<a href="/notices"' in html


def test_meta_json_ld_schemas():
    # Home has WebSite and Dataset schemas
    home = page_meta_for_path("/")
    assert home.json_ld is not None
    assert isinstance(home.json_ld, list)
    types = {item["@type"] for item in home.json_ld}
    assert "WebSite" in types
    assert "Dataset" in types

    # API docs has Dataset schema
    api_docs = page_meta_for_path("/api-docs")
    assert api_docs.json_ld is not None
    assert any(
        (item["@type"] == "Dataset" if isinstance(item, dict) else False)
        for item in (api_docs.json_ld if isinstance(api_docs.json_ld, list) else [api_docs.json_ld])
    )

    # FAQ and WARN Act have FAQPage schema
    faq = page_meta_for_path("/faq")
    assert faq.json_ld is not None
    warn_act = page_meta_for_path("/warn-act")
    assert warn_act.json_ld is not None

    # Mini-WARN laws has TechArticle, FAQPage, and BreadcrumbList
    mini_warn = page_meta_for_path("/mini-warn-laws")
    assert mini_warn.json_ld is not None
    assert isinstance(mini_warn.json_ld, list)
    mini_types = {item["@type"] for item in mini_warn.json_ld}
    assert "TechArticle" in mini_types
    assert "FAQPage" in mini_types
    assert "BreadcrumbList" in mini_types
    assert "California" in mini_warn.title or "Mini-WARN" in mini_warn.title

    # Cited by has Dataset schema and BreadcrumbList
    cited_by = page_meta_for_path("/cited-by")
    assert cited_by.json_ld is not None
    assert isinstance(cited_by.json_ld, list)
    cited_types = {item["@type"] for item in cited_by.json_ld}
    assert "Dataset" in cited_types
    assert "BreadcrumbList" in cited_types
    assert "Press Kit" in cited_by.title

    # State page has BreadcrumbList schema
    ca = page_meta_for_path("/states/CA")
    assert ca.json_ld is not None
    assert ca.json_ld["@type"] == "BreadcrumbList"


def test_meta_company_detail_page_with_and_without_db(db):
    comp = Company(id=999, name="Initech Corporation")
    db.add(comp)
    db.commit()

    # With DB
    with_db = page_meta_for_path("/companies/999", db=db)
    assert "Initech Corporation" in with_db.title
    assert "Initech Corporation" in with_db.description
    assert with_db.json_ld["@type"] == "BreadcrumbList"

    # Without DB falls back gracefully
    without_db = page_meta_for_path("/companies/999")
    assert "Company #999" in without_db.title


def test_meta_notice_detail_page_with_and_without_db(db):
    _notice(db, state="OH", employer="Cleveland Dynamics", layoff_count=150)
    db.commit()
    nid = "seo_OH_2026-01-15_Clevelan"

    # With DB: employer, place, size and month make each page's title unique
    with_db = page_meta_for_path(f"/notices/{nid}", db=db)
    assert with_db.title.startswith("Cleveland Dynamics Layoffs: 150 Workers in Ohio (Jan 2026)")
    assert "on January 15, 2026: 150 workers affected" in with_db.description
    assert (with_db.status, with_db.noindex) == (200, False)

    # Without DB falls back gracefully
    without_db = page_meta_for_path(f"/notices/{nid}")
    assert "WARN Layoff Notice Filing" in without_db.title


def test_meta_unknown_notice_and_company_are_404s(db):
    assert page_meta_for_path("/notices/nope", db=db).status == 404
    assert page_meta_for_path("/companies/424242", db=db).status == 404
    # No DB to ask: a generic 200, never a false 404
    assert page_meta_for_path("/companies/424242").status == 200


def test_meta_superseded_notice_is_noindexed(db):
    n = _notice(db, employer="Dupe Co")
    n.is_superseded = True
    db.commit()
    meta = page_meta_for_path(f"/notices/{n.notice_id}", db=db)
    assert (meta.status, meta.noindex) == (200, True)
    assert 'name="robots" content="noindex"' in render_index(_BASE_HTML, meta)
    assert 'rel="canonical"' not in render_index(_BASE_HTML, meta)


def test_meta_company_summarises_history_and_merged_dupe_canonicalises(db):
    db.add_all([Company(id=7, name="Globex"), Company(id=8, name="Globex Inc",
                                                     canonical_company_id=7)])
    a = _notice(db, state="CA", employer="Globex", notice_date=date(2019, 3, 1),
                layoff_count=100)
    b = _notice(db, state="TX", employer="Globex Inc", notice_date=date(2025, 6, 2),
                layoff_count=1200)
    a.company_id, b.company_id = 7, 8
    db.commit()

    canon = page_meta_for_path("/companies/7", db=db)
    assert canon.description == (
        "Globex: 2 WARN layoff notices since 2019, affecting 1,300 workers in "
        "2 states. Latest filing June 2, 2025."
    )
    dupe = page_meta_for_path("/companies/8", db=db)
    assert dupe.path == "/companies/7"  # canonical points at the merge target
    # titled by its own name, like the client does; history is the merged whole
    assert dupe.title.startswith("Globex Inc Layoffs")
    assert dupe.description.startswith("Globex Inc: 2 WARN layoff notices")


def test_spa_serves_404_status_for_unknown_paths(tmp_path, db):
    from warn_v2.api import create_app

    (tmp_path / "index.html").write_text(_BASE_HTML, encoding="utf-8")
    client = TestClient(create_app(static_dir=tmp_path))
    assert client.get("/states/CA").status_code == 200
    assert client.get("/notices").status_code == 200
    missing = client.get("/companies/31337")
    assert missing.status_code == 404
    assert missing.headers["content-type"].startswith("text/html")  # still the SPA
    assert client.get("/no-such-page").status_code == 404


def test_spa_redirects_detail_urls_carrying_list_params(tmp_path, db):
    from warn_v2.api import create_app

    (tmp_path / "index.html").write_text(_BASE_HTML, encoding="utf-8")
    client = TestClient(create_app(static_dir=tmp_path), follow_redirects=False)
    resp = client.get("/companies/7?sort_by=layoff_total&sort_dir=desc")
    assert (resp.status_code, resp.headers["location"]) == (301, "/companies/7")
    resp = client.get("/notices/a%3Fb?page=2&utm_source=x")
    assert (resp.status_code, resp.headers["location"]) == (301, "/notices/a%3Fb?utm_source=x")
    assert client.get("/notices?state=CA&page=1").status_code == 200


def test_reports_page_redirects_to_outlook(tmp_path, db):
    """The Reports page became part of Outlook; links to it must keep working,
    and the industry scorecards stay where they were."""
    from warn_v2.api import create_app

    (tmp_path / "index.html").write_text(_BASE_HTML, encoding="utf-8")
    client = TestClient(create_app(static_dir=tmp_path), follow_redirects=False)
    for path, to in (
        ("/reports", "/outlook"),
        ("/reports/", "/outlook"),
        ("/reports?utm_source=x", "/outlook?utm_source=x"),
    ):
        resp = client.get(path)
        assert (resp.status_code, resp.headers["location"]) == (301, to)
    assert client.get("/reports/industry/23").status_code == 200


def _locs(resp) -> list[str]:
    assert resp.status_code == 200
    ns = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    return [el.text for el in fromstring(resp.content).findall(".//sm:loc", ns)]


def test_sitemap_index_covers_every_company_and_notice(api_client, db, monkeypatch):
    from warn_v2.api.routes import seo as seo_routes

    monkeypatch.setattr(seo_routes, "_SITEMAP_CHUNK", 2)
    db.add_all([Company(id=c, name=f"Co {c}") for c in (1, 2, 3)])
    db.add(Company(id=4, name="Co 4 dupe", canonical_company_id=1))
    db.add(Company(id=5, name="No visible notices"))
    for cid, st, day in ((1, "CA", 1), (2, "NY", 2), (3, "TX", 3), (4, "OH", 4)):
        _notice(db, state=st, employer=f"Co {cid}", notice_date=date(2026, 1, day)).company_id = cid
    hidden = _notice(db, state="WA", employer="Co 5")
    hidden.company_id, hidden.is_superseded = 5, True
    db.commit()

    base = site_base_url()
    children = _locs(api_client.get("/sitemap.xml"))
    assert children == [f"{base}/sitemaps/{n}.xml" for n in
                        ("pages", "companies-0", "companies-1", "notices-0", "notices-1")]
    companies = (_locs(api_client.get("/sitemaps/companies-0.xml"))
                 + _locs(api_client.get("/sitemaps/companies-1.xml")))
    # canonical ids only (4 rolls up into 1); 5 has no visible notice
    assert companies == [f"{base}/companies/{c}" for c in (1, 2, 3)]
    first = api_client.get("/sitemaps/companies-0.xml").text
    assert "<lastmod>2026-01-04</lastmod>" in first  # company 1's latest, via its dupe
    notices = (_locs(api_client.get("/sitemaps/notices-0.xml"))
               + _locs(api_client.get("/sitemaps/notices-1.xml")))
    assert len(notices) == 4 and not any("WA" in n for n in notices)
    assert api_client.get("/sitemaps/notices-9.xml").status_code == 404


# --- crawler-visible body content and lastmod -------------------------------

def _root(html: str) -> str:
    return html.split('<div id="root">', 1)[1]


def test_notice_page_renders_facts_and_cross_links(db):
    from warn_v2.db.models import Location

    db.add(Company(id=40, name="Vandelay Industries"))
    db.add(Location(id=41, city="Toledo", state="OH"))
    n = _notice(db, state="OH", employer="Vandelay <Industries>", layoff_count=250)
    n.company_id, n.location_id = 40, 41
    n.closure_type = "Plant Closure"
    n.source_url = "https://jfs.ohio.gov/warn"
    n.raw_notice_url = "javascript:alert(1)"
    db.commit()

    body = _root(render_index(_BASE_HTML, page_meta_for_path(f"/notices/{n.notice_id}", db=db)))
    assert '<a href="/companies/40"' in body
    assert "Vandelay &lt;Industries&gt;" in body and "<Industries>" not in body
    assert "Toledo, OH" in body and '<a href="/states/OH"' in body
    assert "250" in body and "Plant Closure" in body and "January 15, 2026" in body
    assert 'href="https://jfs.ohio.gov/warn" rel="nofollow noopener"' in body
    assert "javascript:" not in body


def test_company_page_lists_its_notices_including_merged_dupes(db):
    db.add_all([Company(id=50, name="Hooli"), Company(id=51, name="Hooli LLC",
                                                     canonical_company_id=50)])
    a = _notice(db, state="CA", employer="Hooli", notice_date=date(2025, 1, 1))
    b = _notice(db, state="WA", employer="Hooli LLC", notice_date=date(2026, 2, 1))
    a.company_id, b.company_id = 50, 51
    db.commit()

    body = _root(render_index(_BASE_HTML, page_meta_for_path("/companies/50", db=db)))
    assert body.index(f"/notices/{b.notice_id}") < body.index(f"/notices/{a.notice_id}")
    assert '<a href="/states/CA"' in body and '<a href="/states/WA"' in body


def test_state_page_lists_latest_notices_in_that_state_only(db):
    ca = _notice(db, state="CA", employer="Initrode")
    tx = _notice(db, state="TX", employer="Chotchkies")
    gone = _notice(db, state="CA", employer="Superseded Co")
    gone.is_superseded = True
    db.commit()

    body = _root(render_index(_BASE_HTML, page_meta_for_path("/states/ca", db=db)))
    assert f"/notices/{ca.notice_id}" in body
    assert f"/notices/{tx.notice_id}" not in body
    assert f"/notices/{gone.notice_id}" not in body
    assert '<a href="/notices?state=CA"' in body


def test_home_links_latest_notices_and_every_state(db):
    n = _notice(db, employer="Penetrode")
    db.commit()
    body = _root(render_index(_BASE_HTML, page_meta_for_path("/", db=db)))
    assert f"/notices/{n.notice_id}" in body
    assert all(f'<a href="/states/{c}"' in body for c in STATE_NAMES)


def test_body_content_degrades_without_db():
    # No DB: pages still render (head tags + nav), just without the lists.
    assert page_meta_for_path("/states/CA").fallback_html is None
    assert '<a href="/states/CA"' in page_meta_for_path("/").fallback_html


def test_sitemaps_carry_lastmod_for_notices_and_state_pages(api_client, db):
    _notice(db, state="CA", employer="A", notice_date=date(2026, 3, 1))
    _notice(db, state="CA", employer="B", notice_date=date(2026, 5, 9))
    _notice(db, state="NY", employer="C", notice_date=date(2025, 7, 4))
    db.commit()

    base = site_base_url()
    pages = api_client.get("/sitemaps/pages.xml").text
    assert f"<loc>{base}/states/CA</loc><lastmod>2026-05-09</lastmod>" in pages
    assert f"<loc>{base}/states/NY</loc><lastmod>2025-07-04</lastmod>" in pages
    assert f"<loc>{base}/</loc><lastmod>2026-05-09</lastmod>" in pages
    # Nothing filed in AK: no date rather than a made-up one
    assert f"<loc>{base}/states/AK</loc><changefreq>" in pages

    notices = api_client.get("/sitemaps/notices-0.xml").text
    assert notices.count("<lastmod>") == 3


def test_organization_links_profiles():
    home = page_meta_for_path("/")
    website = next(item for item in home.json_ld if item["@type"] == "WebSite")
    org = website["publisher"]
    assert org["@type"] == "Organization"
    assert "https://www.linkedin.com/company/warn-index/" in org["sameAs"]
    assert "https://huggingface.co/warn-index" in org["sameAs"]
    assert "https://www.kaggle.com/warnindex" in org["sameAs"]
    assert "https://bsky.app/profile/warnindex.com" in org["sameAs"]


def test_dataset_json_ld_has_zenodo_doi():
    from warn_v2.api.seo import _dataset_json_ld
    assert _dataset_json_ld()["identifier"] == "https://doi.org/10.5281/zenodo.23902958"


def test_dataset_json_ld_links_mirrors():
    from warn_v2.api.seo import _dataset_json_ld
    same_as = _dataset_json_ld()["sameAs"]
    assert "https://huggingface.co/datasets/warn-index/us-warn-layoffs" in same_as
    assert any(u.startswith("https://www.kaggle.com/datasets/warnindex/") for u in same_as)


# --- Crawlable list pages ---------------------------------------------------

def _many_notices(db, count):
    out = []
    for i in range(count):
        n = Notice(notice_id=f"list_{i:03d}", state="CA", employer=f"Employer {i:03d}",
                   notice_date=date(2026, 1, 1), layoff_count=10)
        db.add(n)
        out.append(n)
    db.commit()
    return out


def test_page_from_query_ignores_filtered_and_sorted_views():
    from warn_v2.api.seo import page_from_query

    assert page_from_query("/notices", b"page=3") == 3
    assert page_from_query("/notices/", b"page=3") == 3
    assert page_from_query("/notices", b"") == 1
    assert page_from_query("/notices", b"page=abc") == 1
    assert page_from_query("/notices", b"page=0") == 1
    assert page_from_query("/notices", b"page=" + b"9" * 400) == 10**6
    # A tracking parameter, or the SPA spelling out its default sort, changes nothing.
    assert page_from_query("/notices", b"page=3&utm_source=x") == 3
    assert page_from_query("/notices", b"page=3&sort_by=notice_date&sort_dir=desc") == 3
    assert page_from_query("/companies", b"page=3&sort_by=layoff_total") == 3
    # A filtered or re-sorted view is not the plain list.
    assert page_from_query("/notices", b"state=CA&page=3") == 1
    assert page_from_query("/notices", b"page=3&sort_dir=asc") == 1
    assert page_from_query("/companies", b"page=3&sort_by=name") == 1
    # Only the two lists paginate.
    assert page_from_query("/states/CA", b"page=3") == 1


def test_notices_list_is_paginated_with_self_canonical_pages(db):
    _many_notices(db, 120)  # 3 pages of 50

    first = page_meta_for_path("/notices", db=db)
    assert first.path == "/notices"
    body = _root(render_index(_BASE_HTML, first))
    assert body.count('href="/notices/list_') == 50
    assert '<a href="/notices?page=2"' in body and '<a href="/notices?page=3"' in body

    second = page_meta_for_path("/notices", db=db, page=2)
    assert second.path == "/notices?page=2" and "Page 2" in second.title
    html = render_index(_BASE_HTML, second)
    assert '<link rel="canonical" href="https://warnindex.com/notices?page=2" />' in html
    body = _root(html)
    assert '<a href="/notices"' in body  # page 1 is the bare URL
    # No row appears on two pages, and together the pages cover every notice.
    third = _root(render_index(_BASE_HTML, page_meta_for_path("/notices", db=db, page=3)))
    ids = [re.findall(r'href="/notices/(list_\d+)"', b) for b in (
        _root(render_index(_BASE_HTML, first)), body, third)]
    assert [len(x) for x in ids] == [50, 50, 20]
    assert len({i for page in ids for i in page}) == 120


def test_list_page_past_the_end_is_a_404(db):
    _many_notices(db, 5)
    meta = page_meta_for_path("/notices", db=db, page=2)
    assert meta.status == 404 and meta.noindex
    assert page_meta_for_path("/companies", db=db, page=9).status == 404


def test_companies_list_links_companies_largest_first(db):
    db.add_all([Company(id=60, name="Small Co"), Company(id=61, name="Big Co"),
                Company(id=62, name="Big Co #2", canonical_company_id=61),
                Company(id=63, name="No Notices Inc")])
    a = _notice(db, employer="Small Co", layoff_count=5)
    b = _notice(db, employer="Big Co", layoff_count=500)
    c = _notice(db, employer="Big Co #2", layoff_count=40)
    a.company_id, b.company_id, c.company_id = 60, 61, 62
    db.commit()

    body = _root(render_index(_BASE_HTML, page_meta_for_path("/companies", db=db)))
    assert body.index('href="/companies/61"') < body.index('href="/companies/60"')
    assert "2 notices · 540 workers" in body
    # Merged duplicates and companies with nothing to show aren't listed.
    assert 'href="/companies/62"' not in body and 'href="/companies/63"' not in body


def test_list_page_without_its_rows_is_not_indexable():
    # No DB: page 1 keeps its canonical, a later page can't be verified.
    assert not page_meta_for_path("/notices").noindex
    assert page_meta_for_path("/notices", page=7).noindex


def test_merged_duplicate_page_does_not_list_itself_as_an_alias(db):
    db.add_all([Company(id=64, name="Initech"),
                Company(id=65, name="LLC Initech", canonical_company_id=64),
                Company(id=66, name="Store 12 Initech", canonical_company_id=64)])
    for cid, emp in ((64, "Initech"), (65, "LLC Initech"), (66, "Store 12 Initech")):
        _notice(db, employer=emp).company_id = cid
    db.commit()
    body = _root(render_index(_BASE_HTML, page_meta_for_path("/companies/65", db=db)))
    aliases = body.split("Also filed as", 1)[1].split("</p>", 1)[0]
    assert "Store 12 Initech" in aliases and "LLC Initech" not in aliases


def test_pager_reaches_any_page_in_three_links():
    from warn_v2.api.seo import _pager

    def linked(page, last=1930):
        html = _pager("/notices", page, last)
        return {int(p) for p in re.findall(r"\?page=(\d+)", html)} | {1}

    assert 1200 in linked(1) and 1230 in linked(1200) and 1234 in linked(1230)
    assert _pager("/notices", 1, 1) == ""


def test_spa_serves_paginated_list_from_query_string(tmp_path, db, monkeypatch):
    from warn_v2.api import create_app
    from warn_v2.db import session as session_mod

    _many_notices(db, 60)
    monkeypatch.setattr(session_mod, "get_session_factory", lambda: lambda: _Unclosed(db))
    (tmp_path / "index.html").write_text(_BASE_HTML, encoding="utf-8")
    client = TestClient(create_app(static_dir=tmp_path))

    page2 = client.get("/notices?page=2")
    assert page2.status_code == 200
    assert 'href="https://warnindex.com/notices?page=2"' in page2.text
    assert page2.text.count('href="/notices/list_') == 10
    assert client.get("/notices?page=3").status_code == 404
    # A filter keeps the unpaginated canonical.
    assert 'rel="canonical" href="https://warnindex.com/notices"' in client.get(
        "/notices?state=CA&page=2").text


class _Unclosed:
    """The test session, minus close(): the SPA handler closes what it opens."""

    def __init__(self, db):
        self._db = db

    def __getattr__(self, name):
        return getattr(self._db, name)

    def close(self):
        pass


def test_state_page_links_its_largest_employers(db):
    db.add(Company(id=70, name="Globex"))
    n = _notice(db, state="CA", employer="Globex", layoff_count=900)
    n.company_id = 70
    db.commit()
    body = _root(render_index(_BASE_HTML, page_meta_for_path("/states/CA", db=db)))
    assert '<a href="/companies/70"' in body and "900 workers" in body


# --- Company pages: content no other page has -------------------------------

def _at(notice, company_id, location):
    notice.company_id, notice.location_id = company_id, location.id


def test_single_notice_company_page_has_more_than_its_notice(db):
    from warn_v2.db.models import Location

    newark = Location(id=80, city="Newark", state="NJ")
    db.add(newark)
    db.add_all([
        Company(id=81, name="Green Beans Coffee", naics_code="722515",
                naics_desc="Snack and Nonalcoholic Beverage Bars",
                website="https://www.greenbeans.example/"),
        Company(id=82, name="Newark Diner", naics_code="722511"),
        Company(id=83, name="Newark Steel"),
        Company(id=84, name="Trenton Cafe", naics_code="722515"),
        # An unverified industry match must not be presented as a peer.
        Company(id=85, name="Mislabelled LLC", naics_code="722515",
                enrichment_confidence=0.6),
    ])
    db.flush()
    trenton = Location(id=86, city="Trenton", state="NJ")
    db.add(trenton)
    own = _notice(db, state="NJ", employer="Green Beans Coffee", layoff_count=8,
                  notice_date=date(2021, 8, 1), closure_category="Closure")
    _at(own, 81, newark)
    for cid, loc, emp in ((82, newark, "Newark Diner"), (83, newark, "Newark Steel"),
                          (84, trenton, "Trenton Cafe"), (85, trenton, "Mislabelled LLC")):
        _at(_notice(db, state="NJ", employer=emp, layoff_count=50,
                        notice_date=date(2021, 9, 1)), cid, loc)
    db.commit()

    body = _root(render_index(_BASE_HTML, page_meta_for_path("/companies/81", db=db)))
    assert "has one WARN notice on record, for its site in Newark, NJ" in body
    assert "site closure" in body
    assert "Snack and Nonalcoholic Beverage Bars (NAICS 722515)" in body
    assert 'href="https://www.greenbeans.example/" rel="nofollow noopener"' in body
    assert ">greenbeans.example</a>" in body

    nearby = body.split("Other employers with WARN notices in Newark, NJ", 1)[1]
    nearby, industry = nearby.split("Other Food Services and Drinking Places", 1)
    assert 'href="/companies/82"' in nearby and 'href="/companies/83"' in nearby
    assert 'href="/companies/84"' not in nearby and 'href="/companies/81"' not in nearby
    assert "employers with layoffs in New Jersey" in industry
    assert 'href="/companies/82"' in industry and 'href="/companies/84"' in industry
    assert 'href="/companies/83"' not in industry and 'href="/companies/85"' not in industry


def test_multi_notice_company_page_summarises_years_places_and_largest(db):
    from warn_v2.db.models import Location

    sf, sea = Location(id=90, city="San Francisco", state="CA"), Location(
        id=91, city="Seattle", state="WA")
    db.add_all([sf, sea, Company(id=92, name="Hooli"),
                Company(id=93, name="Hooli XYZ", canonical_company_id=92)])
    db.flush()
    a = _notice(db, state="CA", employer="Hooli", notice_date=date(2024, 3, 1),
                layoff_count=100)
    b = _notice(db, state="WA", employer="Hooli XYZ", notice_date=date(2026, 2, 1),
                layoff_count=700)
    _at(a, 92, sf)
    _at(b, 93, sea)
    db.commit()

    body = _root(render_index(_BASE_HTML, page_meta_for_path("/companies/92", db=db)))
    assert ("Hooli has filed 2 WARN notices between 2024 and 2026, for 2 locations "
            "in 2 states, covering 800 workers in total.") in body
    assert f'<a href="/notices/{b.notice_id}"' in body and "700 workers in Seattle, WA" in body
    assert "<li>2024: 1 notice · 100 workers</li>" in body
    assert body.index('href="/states/WA"') < body.index('href="/states/CA"')  # most workers first
    assert "Also filed as" in body and "Hooli XYZ" in body


def test_related_endpoint_prefers_filings_closest_in_time(api_client, db):
    from warn_v2.db.models import Location

    city = Location(id=95, city="Reno", state="NV")
    db.add(city)
    db.add_all([Company(id=96, name="Subject"), Company(id=97, name="Same Month"),
                Company(id=98, name="Years Earlier")])
    db.flush()
    for cid, emp, when in ((96, "Subject", date(2025, 6, 1)),
                           (97, "Same Month", date(2025, 6, 20)),
                           (98, "Years Earlier", date(2012, 1, 1))):
        _at(_notice(db, state="NV", employer=emp, notice_date=when), cid, city)
    db.commit()

    data = api_client.get("/api/companies/96/related").json()
    assert data["place"] == "Reno, NV"
    assert [c["name"] for c in data["nearby"]] == ["Same Month", "Years Earlier"]
    assert data["industry"] is None and data["same_industry"] == []
    assert api_client.get("/api/companies/424242/related").status_code == 404


def test_related_scope_and_company_ranking_are_cached_between_requests(api_client, db):
    from warn_v2.api.routes.companies import clear_related_cache
    from warn_v2.api.seo import clear_ranking_cache
    from warn_v2.db.models import Location

    city = Location(id=110, city="Boise", state="ID")
    db.add_all([city, Company(id=111, name="Subject Co"), Company(id=112, name="Neighbour One")])
    db.flush()
    for cid, emp in ((111, "Subject Co"), (112, "Neighbour One")):
        _at(_notice(db, state="ID", employer=emp), cid, city)
    db.commit()

    def nearby(cid):
        return [c["name"] for c in api_client.get(f"/api/companies/{cid}/related").json()["nearby"]]

    def listed():
        return _root(render_index(_BASE_HTML, page_meta_for_path("/companies", db=db)))

    assert nearby(111) == ["Neighbour One"]
    assert 'href="/companies/112"' in listed()

    db.add(Company(id=113, name="Late Arrival"))
    db.flush()
    _at(_notice(db, state="ID", employer="Late Arrival"), 113, city)
    db.commit()

    # One city's rows serve every company in it: the neighbour's own request
    # reuses them (minus itself) and doesn't see the new filing yet.
    assert nearby(112) == ["Subject Co"]
    assert 'href="/companies/113"' not in listed()

    clear_related_cache()
    clear_ranking_cache()
    assert sorted(nearby(111)) == ["Late Arrival", "Neighbour One"]
    assert 'href="/companies/113"' in listed()


def test_notice_page_says_a_restatement_is_counted_once(db):
    first = _notice(db, state="FL", employer="Stryker", layoff_count=500,
                    notice_date=date(2025, 1, 10))
    later = _notice(db, state="FL", employer="Stryker", layoff_count=530,
                    notice_date=date(2025, 3, 1))
    later.event_id, later.counted_layoffs = first.notice_id, 30
    db.commit()

    body = _root(render_index(_BASE_HTML, page_meta_for_path(f"/notices/{later.notice_id}", db=db)))
    assert "Counted in totals" in body and "30 additional workers" in body

    later.counted_layoffs = 1
    db.commit()
    body = _root(render_index(_BASE_HTML, page_meta_for_path(f"/notices/{later.notice_id}", db=db)))
    assert "1 additional worker:" in body
    later.counted_layoffs = None  # count unknown: no claim about it
    db.commit()
    body = _root(render_index(_BASE_HTML, page_meta_for_path(f"/notices/{later.notice_id}", db=db)))
    assert "additional" not in body and "restates an" in body
    assert f'<a href="/notices/{first.notice_id}"' in body

    first.event_id = first.notice_id
    db.commit()
    body = _root(render_index(_BASE_HTML, page_meta_for_path(f"/notices/{first.notice_id}", db=db)))
    assert "Counted in totals" not in body
