"""The website in a real browser: the built SPA, served by the real API.

Needs the `browser` extra, a Chromium and a frontend build; without the package
or the build the file skips itself. CI's `browser` job has all three. Locally:

    (cd frontend && npm ci && npm run build)
    uv sync --extra dev --extra browser && uv run playwright install chromium
    uv run python -m pytest tests/test_browser.py

It tests whatever is in frontend/dist, so rebuild after changing the frontend.
Nothing leaves the machine: map tiles and fonts are answered by the test.
"""
from __future__ import annotations

import json
import re
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
import uvicorn
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from warn_v2.api import create_app
from warn_v2.api.routes import radar, reports, stats
from warn_v2.ask import answer as asking
from warn_v2.auth import hash_password
from warn_v2.db.models import (
    Base,
    Company,
    CompanyArticle,
    CompanyMergeSuggestion,
    EvidencePassage,
    Location,
    Notice,
    User,
)
from warn_v2.outlook.build import OUTLOOK_JSON, build_outlook

pytest.importorskip("playwright", reason="needs the browser extra")
from playwright.sync_api import Browser, Page, Route, expect, sync_playwright

_FRONTEND = Path(__file__).resolve().parents[1] / "frontend"
_DIST = _FRONTEND / "dist"
if not (_DIST / "index.html").exists():
    pytest.skip("needs a frontend build (npm run build)", allow_module_level=True)

_PASSWORD = "correct horse battery staple"
# These answer 404 for "nothing computed or stored for this one yet".
_NO_DATA = re.compile(r"/api/(logos/\d+|companies/\d+/repeat-risk|reports/forecasts/\w\w)$")
_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000d49444154789c6360606060000000050001a5f645400000000049454e44ae426082"
)

# Mid-month, so the current month always gets a projection (stats._pace_projection
# gives none in the first tenth of a period or on its last day).
_TODAY = date.today().replace(day=15)
_THIS_MONTH = _TODAY.replace(day=1)
_LAST_MONTH = (_THIS_MONTH - timedelta(days=1)).replace(day=1)


@pytest.fixture
def db_engine(tmp_path: Path):
    """Replaces conftest's in-memory engine: its single shared connection can't
    serve the parallel requests a browser makes."""
    engine = create_engine(
        f"sqlite:///{tmp_path / 'ui.sqlite'}", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    yield engine
    engine.dispose()


@pytest.fixture
def seeded(db: Session) -> Session:
    """Two states, one place each, over the last two months."""
    db.add_all([
        User(email="admin@example.com", password_hash=hash_password(_PASSWORD), role="admin"),
        Company(id=1, name="Kmart Corporation", name_normalized="kmart"),
        Company(id=2, name="K-Mart Store 7", name_normalized="k mart store 7"),
        Location(id=1, city="Dallas", state="TX", lat=Decimal("32.7767"), lon=Decimal("-96.7970")),
        Location(id=2, city="Fresno", state="CA", lat=Decimal("36.7378"), lon=Decimal("-119.7871")),
    ])
    db.flush()
    db.add_all([
        Notice(notice_id="tx-1", state="TX", employer="Kmart Corporation", company_id=1,
               location_id=1, notice_date=_LAST_MONTH, layoff_count=300, counted_layoffs=300,
               county_employment=30_000, county_employment_year=2024),
        Notice(notice_id="ca-1", state="CA", employer="K-Mart Store 7", company_id=2,
               location_id=2, notice_date=_THIS_MONTH, layoff_count=100, counted_layoffs=100),
    ])
    db.commit()
    return db


@pytest.fixture
def site(
    seeded: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[str]:
    """Base URL of the running site."""
    monkeypatch.setenv("AUTH_COOKIE_SECURE", "0")
    monkeypatch.setattr(stats, "_today", lambda: _TODAY)
    monkeypatch.setattr(reports, "_REPORTS_DIR", tmp_path)
    (tmp_path / OUTLOOK_JSON).write_text(json.dumps(build_outlook(seeded)), encoding="utf-8")
    server = uvicorn.Server(
        uvicorn.Config(create_app(static_dir=_DIST), host="127.0.0.1", port=0, log_level="error")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started:
        assert thread.is_alive() and time.monotonic() < deadline, "the API did not start"
        time.sleep(0.02)
    yield f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    server.should_exit = True
    thread.join(timeout=15)


@pytest.fixture(scope="module")
def browser() -> Iterator[Browser]:
    with sync_playwright() as p:
        b = p.chromium.launch()
        yield b
        b.close()


@dataclass
class Ui:
    page: Page
    errors: list[str] = field(default_factory=list)  # exceptions and failed requests
    external: list[str] = field(default_factory=list)  # URLs asked of other hosts

    def log_in(self) -> None:
        r = self.page.request.post(
            "/api/auth/login", data={"email": "admin@example.com", "password": _PASSWORD}
        )
        assert r.ok, r.text()


@pytest.fixture
def ui(browser: Browser, site: str) -> Iterator[Ui]:
    context = browser.new_context(
        base_url=site,
        viewport={"width": 1280, "height": 900},
        color_scheme="light",
        reduced_motion="reduce",  # no chart animation to wait out
        service_workers="block",  # its requests would bypass the routing below
    )
    ui = Ui(context.new_page())

    def outside(route: Route) -> None:
        url = route.request.url
        ui.external.append(url)
        if ".png" in url:
            route.fulfill(body=_PNG, content_type="image/png")
        else:
            route.fulfill(body=b"", content_type="application/x-protobuf")

    context.route(lambda url: url.startswith("http") and not url.startswith(site), outside)
    ui.page.on("pageerror", lambda e: ui.errors.append(f"uncaught: {e}"))
    ui.page.on(
        "response",
        # 401 is how the API says "not logged in" to every anonymous visitor.
        lambda r: ui.errors.append(f"{r.status} {r.url}")
        if r.status >= 400 and r.status != 401 and not (r.status == 404 and _NO_DATA.search(r.url))
        else None,
    )
    yield ui
    context.close()


# ----- Every page -----

_PARAMS = {"$noticeId": "tx-1", "$companyId": "1", "$state": "TX", "$sector": "44-45"}
_ROUTES = re.findall(
    r'^  path: "(/[^"]*)"', (_FRONTEND / "src/router.tsx").read_text(encoding="utf-8"), re.M
)


def test_route_list_was_found() -> None:
    assert {"/", "/map", "/notices/$noticeId"} <= set(_ROUTES)


@pytest.mark.parametrize("route", _ROUTES)
def test_page_renders(ui: Ui, route: str) -> None:
    """Every route in router.tsx shows its heading with no exception and no
    failed request. A new route with a new parameter needs a value in _PARAMS."""
    ui.log_in()
    path = "/".join(_PARAMS[p] if p.startswith("$") else p for p in route.split("/"))
    ui.page.goto(path)
    expect(ui.page.locator("h1").first).to_be_visible()
    ui.page.wait_for_load_state("networkidle")
    assert ui.errors == []


def test_a_link_to_the_mcp_instructions_shows_them(ui: Ui) -> None:
    """The endpoint itself answers a browser with an error, so links go to the
    section that explains it."""
    ui.page.goto("/api-docs#ai-assistants")
    heading = ui.page.get_by_role("heading", name="Ask an AI assistant")
    expect(heading).to_be_in_viewport()
    # In the viewport isn't enough: the sticky header used to cover it.
    top, header = heading.bounding_box(), ui.page.locator("header").first.bounding_box()
    assert top and header and top["y"] >= header["y"] + header["height"]
    expect(ui.page.get_by_text("https://warnindex.com/mcp", exact=True)).to_be_visible()


_TEXAS = "https://warnindex.com/notices?state=TX"


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Opens questions, with one answer to all, and lists what was asked."""
    given = asking.Answer(
        asking.ANSWERED,
        f"**[300 workers]({_TEXAS})** in Texas <img src=x>.\n\n- One\n- [Two]({_TEXAS})\n\n"
        f"| State | Workers |\n|---|---|\n| Texas | 300 |",
        [{"url": _TEXAS, "label": "300 workers"}], date(2027, 1, 1))
    questions: list[str] = []
    monkeypatch.setattr(asking, "service", lambda: (None, None))
    monkeypatch.setattr(asking, "has_budget", lambda db, model: True)
    monkeypatch.setattr(asking, "ask", lambda q, *rest: questions.append(q) or given)
    return questions


def test_a_question_gets_an_answer_with_links(ui: Ui, asked: list[str]) -> None:
    """Links and bold are shown as such, and HTML in an answer as text."""
    ui.page.goto("/")
    ui.page.get_by_role("link", name="Ask a question").click()
    ui.page.get_by_label("Your question").fill("  How many in Texas? ")
    ui.page.get_by_role("button", name="Ask", exact=True).click()
    link = ui.page.get_by_role("link", name="300 workers")
    expect(link).to_have_attribute("href", _TEXAS)
    expect(ui.page.get_by_text("in Texas <img src=x>.")).to_be_visible()
    expect(ui.page.get_by_role("link", name="Two")).to_be_visible()
    expect(ui.page.get_by_role("cell", name="300")).to_be_visible()
    expect(ui.page.get_by_text("Data as of")).to_be_visible()
    assert asked == ["How many in Texas?"]
    assert ui.errors == []


def test_a_question_from_the_homepage_is_asked_once(ui: Ui, asked: list[str]) -> None:
    """Each costs money, so neither a reload nor the back button asks again."""
    ui.page.goto("/")
    ui.page.get_by_label("Ask AI about US layoffs").fill("How many in Texas?")
    ui.page.keyboard.press("Enter")
    expect(ui.page.get_by_role("link", name="300 workers")).to_be_visible()
    expect(ui.page).to_have_url(re.compile(r"/ask$"))
    ui.page.reload()
    expect(ui.page.get_by_label("Your question")).to_have_value("")
    ui.page.go_back()
    expect(ui.page.get_by_label("Ask AI about US layoffs")).to_be_visible()
    ui.page.go_forward()
    expect(ui.page.get_by_label("Your question")).to_be_visible()
    ui.page.wait_for_load_state("networkidle")
    assert asked == ["How many in Texas?"]
    assert ui.errors == []


def test_header_search_offers_to_ask(ui: Ui, asked: list[str]) -> None:
    """Only when there is more than one word, and only asked when picked."""
    search = ui.page.get_by_role("combobox", name="Search companies or notices")
    offer = ui.page.get_by_role("option", name="Ask:")
    ui.page.goto("/radar")
    search.fill("Kmart")
    expect(ui.page.get_by_role("option", name="Kmart Corporation").first).to_be_visible()
    expect(offer).to_have_count(0)
    search.fill("why did Kmart close")
    expect(offer).to_be_visible()
    assert asked == []
    offer.click()
    expect(ui.page.get_by_role("link", name="300 workers")).to_be_visible()
    assert asked == ["why did Kmart close"]
    assert ui.errors == []


def test_questions_say_when_they_are_closed(ui: Ui) -> None:
    ui.page.goto("/ask")
    expect(ui.page.get_by_text("Questions are not available right now")).to_be_visible()
    ui.page.get_by_label("Your question").fill("How many in Texas?")
    expect(ui.page.get_by_role("button", name="Ask", exact=True)).to_be_disabled()
    ui.page.goto("/")
    ui.page.wait_for_load_state("networkidle")
    expect(ui.page.get_by_label("Ask AI about US layoffs")).to_have_count(0)


def test_radar_calendar_opens_a_day(
    ui: Ui, seeded: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The next day with a layoff is open at first; picking another day lists
    its notices and survives a reload."""
    monkeypatch.setattr(radar, "_today", lambda: _TODAY)
    soon, later = _TODAY + timedelta(days=1), _TODAY + timedelta(days=5)
    seeded.add_all([
        Notice(notice_id="r-1", state="TX", employer="Soon Foods", company_id=1,
               location_id=1, notice_date=_LAST_MONTH, effective_date=soon, layoff_count=40),
        Notice(notice_id="r-2", state="CA", employer="Later Steel", company_id=2,
               location_id=2, notice_date=_LAST_MONTH, effective_date=later, layoff_count=1200),
    ])
    seeded.commit()
    ui.page.goto("/")
    ui.page.locator("header").get_by_role("link", name="Radar", exact=True).click()
    expect(ui.page.get_by_role("link", name="Soon Foods")).to_be_visible()

    ui.page.get_by_role(
        "button", name=f"{later:%B} {later.day}: 1 notice, 1,200 workers"
    ).click()
    expect(ui.page.get_by_role("link", name="Later Steel")).to_contain_text("Fresno, CA")
    expect(ui.page.get_by_role("link", name="Soon Foods")).to_have_count(0)
    ui.page.reload()
    ui.page.get_by_role("link", name="Later Steel").click()
    expect(ui.page).to_have_url(re.compile(r"/notices/r-2$"))
    assert ui.errors == []


def test_header_fits_the_narrowest_desktop(ui: Ui) -> None:
    """A ninth nav item (#634) pushed "Sign in" off the edge at 1024px. Checked
    with wide letters, because the page uses each visitor's system font."""
    ui.page.set_viewport_size({"width": 1024, "height": 800})
    ui.page.goto("/radar")
    expect(ui.page.locator("header").get_by_role("link", name="Sign in")).to_be_visible()
    ui.page.add_style_tag(content="header { letter-spacing: 0.4px }")
    assert ui.page.evaluate("document.documentElement.scrollWidth <= innerWidth")


# ----- Maps -----


def _hover_state(page: Page, code: str) -> None:
    box = page.locator(f'svg path[data-code="{code}"]').bounding_box()
    assert box
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)


def test_choropleth_tooltip_follows_the_pointer(ui: Ui) -> None:
    """Regression (#149): the tooltip stuck on the first state hovered."""
    ui.page.goto("/states")
    tooltip = ui.page.locator("div.pointer-events-none.absolute", has_text="workers")
    ui.page.locator('svg path[data-code="TX"]').scroll_into_view_if_needed()
    _hover_state(ui.page, "TX")
    expect(tooltip).to_contain_text("Texas")
    expect(tooltip).to_contain_text("300 workers")
    # One jump, with no stop outside the map that would reset the tooltip.
    _hover_state(ui.page, "CO")
    expect(tooltip).to_contain_text("Colorado")
    expect(tooltip).not_to_contain_text("Texas")


def test_map_place_opens_its_notices(ui: Ui) -> None:
    """The pins are drawn by a worker from its own bundle, on a canvas: only a
    click that lands on one shows that all of it works."""
    ui.page.goto(f"/map?lat=32.7767&lon=-96.797&zoom=12&after={_LAST_MONTH}&mode=bubbles")
    panel = ui.page.get_by_role("region", name="Notices on the map")
    canvas = ui.page.locator("canvas.maplibregl-canvas")
    expect(canvas).to_be_visible()
    expect(panel.get_by_role("heading", name="Dallas")).to_have_count(0)

    def select() -> None:
        canvas.click()  # its centre, where the URL put Dallas
        expect(panel.get_by_role("heading", name="Dallas")).to_be_visible(timeout=1000)

    _retry(select)
    expect(panel.get_by_role("link", name="Kmart Corporation")).to_be_visible()


def test_map_range_applies_to_the_whole_range_view(ui: Ui) -> None:
    """Regression (PR "fix(map): make Range filter the combined map"): "All
    time" ignored the Range, so its buttons did nothing. Checked with bubbles,
    which must keep their mode across it."""
    ui.page.goto("/map?mode=bubbles")
    card = ui.page.get_by_role("region", name="Timeline")
    expect(card.get_by_role("slider", name="Period")).to_be_visible()

    def places(after: str | None):
        return ui.page.expect_response(
            lambda r: urlsplit(r.url).path == "/api/map-places"
            and parse_qs(urlsplit(r.url).query).get("after") == (after and [after])
        )

    with places("2015-01-01"):
        card.get_by_role("button", name="Whole range").click()
    # The controls that only move the time-lapse go with it.
    expect(card.get_by_role("slider", name="Period")).to_have_count(0)
    expect(card.get_by_role("group", name="Speed")).to_have_count(0)
    with places("2010-01-01"):
        card.get_by_role("button", name="Since 2010").click()
    with places(None):
        card.get_by_role("button", name="All time").click()
    with places((datetime.now(UTC).date() - timedelta(days=30)).isoformat()):  # as the page counts
        card.get_by_role("button", name=re.compile("^Date range")).click()
        card.get_by_role("button", name="30d").click()
    expect(ui.page.get_by_role("button", name="Bubbles")).to_have_attribute("aria-pressed", "true")
    expect(ui.page).to_have_url(re.compile("mode=bubbles"))


def test_old_filtered_map_link_still_shows_all_time(ui: Ui) -> None:
    """State pages link to /map?state=XX, which has always meant every date."""
    ui.page.goto("/map?state=TX")
    card = ui.page.get_by_role("region", name="Timeline")
    for name in ("Whole range", "All time"):
        expect(card.get_by_role("button", name=name)).to_have_attribute("aria-pressed", "true")
    # Choosing the default range must not read as an old link again.
    card.get_by_role("button", name="Since 2015").click()
    expect(ui.page).to_have_url(re.compile("since=2015"))
    expect(card.get_by_role("button", name="Since 2015")).to_have_attribute("aria-pressed", "true")


def _retry(action, attempts: int = 15) -> None:
    """The canvas gives no sign of when its pins are drawn, so try again."""
    for n in range(attempts):
        try:
            return action()
        except AssertionError:
            if n == attempts - 1:
                raise


@pytest.mark.parametrize("path", ["/map", "/notices/tx-1"])
def test_dark_basemap_tiles_carry_the_key(ui: Ui, path: str) -> None:
    """Regression (#304): CARTO refuses tiles without a key, which left the
    dark map blank. The two paths build their tile URLs separately."""
    ui.page.emulate_media(color_scheme="dark")
    with ui.page.expect_request(lambda r: "cartocdn.com" in r.url):
        ui.page.goto(path)
    ui.page.wait_for_load_state("networkidle")
    tiles = [u for u in ui.external if ".png" in u]
    assert tiles
    for url in tiles:
        assert (urlsplit(url).hostname or "").endswith("basemaps.cartocdn.com"), url
        assert re.search(r"/dark_all/\d+/\d+/\d+\.png\?key=\w+$", url), url


# ----- Charts -----


def test_projection_tooltip(ui: Ui) -> None:
    """Regression (#167): the last complete month, where the dashed line
    starts, listed its own total a second time as "(projected)"."""
    ui.page.goto("/stats")
    chart = ui.page.get_by_role("img", name="Line chart of workers affected")
    surface = chart.locator(".recharts-cartesian-grid")
    surface.scroll_into_view_if_needed()
    box = surface.bounding_box()
    assert box
    tooltip = chart.locator(".recharts-tooltip-wrapper")
    y = box["y"] + box["height"] / 2

    ui.page.mouse.move(box["x"] + 5, y)
    expect(tooltip.locator("li")).to_have_text(["Workers affected : 300"])
    ui.page.mouse.move(box["x"] + box["width"] - 5, y)
    expect(tooltip.locator("li")).to_have_text([
        re.compile(r"^Workers affected \(projected\) : \d+ projected \(100 to date\)$")
    ])


def test_by_state_chart_hides_under_a_state_filter(ui: Ui) -> None:
    """Regression (#320): that chart can't honour the filter, so it showed every
    state's totals on a page filtered to one."""
    ui.page.goto("/stats")
    heading = ui.page.get_by_role("heading", name="By state", exact=True)
    expect(heading).to_be_visible()
    # Regression (#104): the options were bare state codes.
    ui.page.get_by_label("State", exact=True).select_option(label="Texas")
    expect(ui.page.get_by_role("heading", name="Layoff trends in Texas")).to_be_visible()
    expect(heading).to_have_count(0)


# ----- Lists and admin -----


def test_notices_link_employers_to_their_company(ui: Ui) -> None:
    """Regression (#164)."""
    ui.page.goto("/notices")
    ui.page.get_by_role("link", name="Kmart Corporation").first.click()
    expect(ui.page).to_have_url(re.compile(r"/companies/1(\?|$)"))
    expect(ui.page.get_by_role("heading", level=1)).to_contain_text("Kmart Corporation")


@pytest.mark.parametrize(("path", "link", "back"), [
    ("/notices?state=TX", "/notices/tx-1", "← All notices"),
    ("/companies?sort_by=name&sort_dir=asc", "/companies/1", "← All companies"),
])
def test_detail_links_are_canonical_and_back_restores_the_list(
    ui: Ui, path: str, link: str, back: str
) -> None:
    """Regression (#580): list links carried ?sort_by=... onto every detail URL, so
    crawlers only ever saw parameterised duplicates of the canonical page."""
    ui.page.goto(path)
    section = "/" + link.split("/")[1]
    expect(ui.page.locator(f'a[href="{link}"]').first).to_be_visible()
    assert ui.page.locator(f'a[href^="{section}/"][href*="?"]').count() == 0

    ui.page.locator(f'a[href="{link}"]').first.click()
    expect(ui.page).to_have_url(re.compile(re.escape(link) + "$"))
    ui.page.reload()  # history state survives it
    ui.page.get_by_role("link", name=back).click()
    query = path.split("?")[1]
    expect(ui.page).to_have_url(re.compile(re.escape(query.split("&")[0])))

    # Opened directly there is no list to restore: a clean link, no params.
    ui.page.goto(link)
    expect(ui.page.get_by_role("link", name=back)).to_have_attribute("href", section)


def test_notice_shows_its_share_of_county_jobs(ui: Ui) -> None:
    ui.page.goto("/notices?sort_by=county_impact_pct&sort_dir=desc")
    expect(ui.page.locator("tbody tr").first).to_contain_text("1.00%")
    ui.page.goto("/notices/tx-1")
    expect(ui.page.get_by_text("1.00% of jobs in the county")).to_be_visible()
    expect(ui.page.get_by_text("30,000 (2024 average)")).to_be_visible()


def _navigator(name: str, value: str) -> str:
    return f"Object.defineProperty(navigator, '{name}', {{get: () => {value}}});"


@pytest.mark.parametrize(
    ("device", "framed"),
    [
        ("", True),
        (_navigator("userAgent", "'Mozilla/5.0 (Linux; Android 10; K)'"), False),
        (_navigator("pdfViewerEnabled", "false"), False),
        # Android's "Desktop site" mode: a Linux user agent on a touch screen.
        (
            "const mm = window.matchMedia.bind(window); window.matchMedia = (q) =>"
            " q === '(pointer: coarse)' ? { matches: true } : mm(q);",
            False,
        ),
    ],
    ids=["desktop", "android", "no-viewer", "touch"],
)
def test_notice_pdf_is_framed_only_where_it_renders(
    ui: Ui, seeded: Session, device: str, framed: bool
) -> None:
    """Regression for "fix(ui): open notice PDFs directly on phones": Chrome for
    Android shows "This content is blocked" for a framed PDF."""
    seeded.get_one(Notice, "tx-1").pdf_path = "n.pdf"
    seeded.commit()
    ui.page.route("**/api/notices/tx-1/pdf", lambda r: r.fulfill(body="a PDF"))
    # Headless Chromium has no PDF viewer; a desktop browser does.
    viewer = "" if "pdfViewerEnabled" in device else _navigator("pdfViewerEnabled", "true")
    ui.page.add_init_script(viewer + device)
    ui.page.goto("/notices/tx-1")
    opener = ui.page.get_by_role("link", name="Open the filed notice")
    preview = ui.page.get_by_role("button", name="Preview the filed notice")
    if framed:
        preview.click()
        expect(ui.page.get_by_title("Notice PDF")).to_be_visible()
        expect(opener).to_have_count(0)
    else:
        expect(opener).to_have_attribute("href", "/api/notices/tx-1/pdf")
        expect(preview).to_have_count(0)


def test_high_impact_alert_can_be_limited_to_a_state(ui: Ui) -> None:
    ui.page.goto("/")
    form = ui.page.locator(".card", has_text="layoff alerts")
    form.get_by_label("Only high-impact layoffs").check()
    form.get_by_label("State").select_option("TX")
    form.get_by_placeholder("you@example.com").fill("me@example.com")
    with ui.page.expect_request("**/api/subscriptions") as request:
        form.get_by_role("button", name="Subscribe").click()
    body = request.value.post_data_json
    assert (body["min_county_pct"], body["state"]) == (1, "TX")


def test_notices_filter_by_share_of_county_jobs(ui: Ui) -> None:
    ui.page.goto("/notices?min_county_pct=1")
    expect(ui.page.locator("tbody tr")).to_have_count(1)
    expect(ui.page.get_by_label("Minimum share of jobs in the county")).to_have_value("1")
    ui.page.get_by_label("Remove filter ≥ 1% of jobs in the county").click()
    expect(ui.page).not_to_have_url(re.compile("min_county_pct"))


def test_notice_timeline(ui: Ui, seeded: Session) -> None:
    ui.page.goto("/notices/ca-1")
    expect(ui.page.get_by_text("We have no stories linked to this notice.")).to_be_visible()
    seeded.add(CompanyArticle(
        company_id=1, url="https://news.test/kmart", title="Kmart to close Dallas warehouse",
        topic="closure", source="news", source_name="news.test", published_on=_LAST_MONTH,
    ))
    seeded.commit()
    ui.page.goto("/notices/tx-1")
    expect(ui.page.get_by_role(
        "link", name="Kmart to close Dallas warehouse", exact=True)).to_have_attribute(
        "href", "https://news.test/kmart")
    expect(ui.page.get_by_role("link", name="Archived copy: Kmart")).to_have_attribute(
        "href", f"https://web.archive.org/web/{_LAST_MONTH:%Y%m%d}/https://news.test/kmart")
    expect(ui.page.get_by_role("button", name="Show")).to_have_count(0)
    for n in range(7):
        seeded.add(CompanyArticle(
            company_id=1, url=f"https://news.test/{n}", title=f"Kmart to close store number {n}",
            topic="closure", source="news", source_name="news.test",
            published_on=_LAST_MONTH.replace(year=_LAST_MONTH.year - 3),
        ))
    seeded.commit()
    ui.page.reload()
    expect(ui.page.get_by_role("link", name="Archived copy")).to_have_count(6)
    ui.page.get_by_role("button", name="Show 2 more").click()
    expect(ui.page.get_by_role("link", name="Archived copy")).to_have_count(8)
    # One list, oldest first.
    expect(ui.page.get_by_role("link", name="Archived copy").last).to_have_accessible_name(
        "Archived copy: Kmart to close Dallas warehouse")
    expect(ui.page.get_by_role("link", name="Search Google News")).to_have_attribute(
        "href", re.compile(r"^https://news\.google\.com/search\?q=%22Kmart\+Corporation%22\+Dallas"))
    expect(ui.page.get_by_role("button", name="Hide")).to_have_count(0)


def test_timeline_quotes_the_letter_and_marks_other_places(ui: Ui, seeded: Session) -> None:
    notice = seeded.get_one(Notice, "tx-1")
    notice.pdf_path = "tx-1.pdf"
    reason = "We lost our largest contract. " * 20
    seeded.add_all([
        EvidencePassage(notice_id="tx-1", position=0, text=reason.strip()),
        CompanyArticle(
            company_id=1, url="https://news.test/ohio", title="Kmart to close Ohio warehouse",
            topic="closure", source="news", source_name="news.test", published_on=_LAST_MONTH),
    ])
    seeded.commit()
    ui.page.goto("/notices/tx-1")
    expect(ui.page.get_by_text("Other location: Ohio")).to_be_visible()
    expect(ui.page.get_by_text("This notice", exact=True)).to_be_visible()
    quote = ui.page.locator("blockquote")
    quote.get_by_role("button", name="Read more").click()
    expect(quote).to_have_text(reason.strip())
    ui.page.goto("/companies/1")
    expect(ui.page.get_by_role("heading", name="Timeline")).to_be_visible()
    expect(ui.page.get_by_role(
        "link", name="Kmart to close Ohio warehouse", exact=True)).to_be_visible()


def test_admin_hides_a_wrong_story(ui: Ui, seeded: Session) -> None:
    seeded.add(CompanyArticle(
        company_id=1, url="https://news.test/other", title="Kmart rival goes bankrupt",
        topic="bankruptcy", source="news", source_name="news.test", published_on=_LAST_MONTH,
    ))
    seeded.commit()
    ui.log_in()
    ui.page.goto("/notices/tx-1")
    ui.page.get_by_role("button", name="Hide: Kmart rival goes bankrupt").click()
    expect(ui.page.get_by_role("button", name="Undo hiding")).to_be_visible()
    ui.page.reload()
    expect(ui.page.get_by_text("We have no stories linked to this notice.")).to_be_visible()


def test_admin_brings_back_a_rejected_story(ui: Ui, seeded: Session) -> None:
    seeded.add(CompanyArticle(
        company_id=1, url="https://news.test/other", title="Kmart to close in Dallas", fits=False,
        topic="closure", source="news", source_name="news.test", published_on=_LAST_MONTH,
    ))
    seeded.commit()
    ui.log_in()
    ui.page.goto("/notices/tx-1")
    expect(ui.page.get_by_text("We have no stories linked to this notice.")).to_be_visible()
    ui.page.get_by_text("Rejected by the check (1)").click()
    ui.page.get_by_role("button", name="Keep: Kmart to close in Dallas").click()
    expect(ui.page.get_by_role("button", name="Hide: Kmart to close in Dallas")).to_be_visible()
    expect(ui.page.get_by_text("Rejected by the check")).to_have_count(0)


def test_hardest_hit_counties_show_their_sort(ui: Ui, seeded: Session) -> None:
    """The table arrives sorted by share, but its phone sort menu said "County"."""
    seeded.get(Location, 1).county = "Dallas"
    seeded.commit()
    ui.page.goto("/stats")
    header = ui.page.get_by_role("columnheader", name="% of employment")
    expect(header).to_have_attribute("aria-sort", "descending")
    ui.page.set_viewport_size({"width": 390, "height": 844})
    expect(ui.page.locator("select", has_text="% of employment")).to_have_value("impact_pct")


@pytest.mark.parametrize("path", ["/outlook", "/states/TX", "/reports/industry/44-45"])
def test_report_steps_back_to_a_past_edition(ui: Ui, path: str) -> None:
    """The picker works without expanding the report, which stays expanded."""
    ui.page.goto(path)
    picker = ui.page.get_by_label("Report edition")
    latest = picker.input_value()
    if path != "/outlook":
        ui.page.get_by_role("button", name="Read the full").click()
    ui.page.get_by_role("button", name="Older").click()
    expect(ui.page.get_by_text(re.compile("Generated 20"))).not_to_contain_text(latest)
    expect(ui.page.get_by_text(re.compile("Generated 20"))).to_contain_text(picker.input_value())
    if path != "/outlook":
        expect(ui.page.get_by_role("button", name="Show less")).to_be_visible()
    ui.page.get_by_role("button", name="Newer").click()
    expect(ui.page.get_by_text(re.compile("Generated 20"))).to_contain_text(latest)
    assert ui.errors == []


def test_outlook_looks_ahead_and_trends_looks_back(ui: Ui) -> None:
    """Reports became part of Outlook; the state trends moved to Trends."""
    ui.page.goto("/outlook")
    expect(ui.page.get_by_role("heading", name="Outlook — next 6 months")).to_be_visible()
    by_state = ui.page.locator("h4", has_text="Where layoffs are shifting")
    expect(by_state).to_have_count(1)
    expect(by_state).not_to_be_visible()
    ui.page.get_by_text("Figures by state, industry and month").click()
    expect(by_state).to_be_visible()
    expect(ui.page.get_by_role("button", name="Which states are trending")).to_have_count(0)

    nav = ui.page.locator("header nav")
    nav.get_by_role("link", name="Trends").click()
    expect(ui.page.get_by_role("button", name="Which states are trending")).to_be_visible()
    # They cover the whole country, so they go when one state is picked.
    ui.page.goto("/stats?state=TX")
    expect(ui.page.get_by_role("heading", name="Layoff trends in Texas")).to_be_visible()
    expect(ui.page.get_by_role("button", name="Which states are trending")).to_have_count(0)
    nav.get_by_role("link", name="Ask AI").click()
    expect(ui.page).to_have_url(re.compile(r"/ask$"))
    assert ui.errors == []


def test_merge_selection_survives_a_new_search(ui: Ui) -> None:
    """Regression (#319): the second search dropped the first one's ticks."""
    ui.log_in()
    ui.page.goto("/admin/companies")
    search = ui.page.get_by_placeholder("Company name contains…")

    search.fill("k-mart")
    search.press("Enter")
    ui.page.get_by_label("Merge K-Mart Store 7").check()
    search.fill("kmart")
    search.press("Enter")
    ui.page.get_by_label("Use Kmart Corporation as label").check()

    ui.page.on("dialog", lambda d: d.accept())
    ui.page.get_by_role("button", name="Merge 1 into “Kmart Corporation”").click()
    expect(ui.page.get_by_text("Merged — ")).to_be_visible()


def test_accept_all_takes_one_companys_suggestions_minus_the_rejected(
    ui: Ui, seeded: Session
) -> None:
    seeded.add_all([Company(id=i, name=f"Kmart {i}") for i in (3, 4, 5)])
    seeded.flush()
    # Already merged elsewhere: listed, but not offered to "Accept all".
    seeded.add(Company(id=6, name="Kmart 6", canonical_company_id=5))
    seeded.flush()
    seeded.add_all([
        CompanyMergeSuggestion(company_id=c, target_company_id=t, score=s, model_version="er-t")
        for c, t, s in ((2, 1, .99), (5, 4, .98), (3, 1, .97), (4, 1, .96), (6, 1, .95))
    ])
    seeded.commit()
    ui.log_in()
    ui.page.goto("/admin/companies")
    # A lone suggestion gets no "Accept all" of its own.
    expect(ui.page.get_by_role("button", name="Accept all")).to_have_count(1)
    ui.page.get_by_role("row", name="Kmart 3").get_by_role("button", name="Reject").click()

    ui.page.on("dialog", lambda d: d.accept())
    ui.page.get_by_role("button", name="Accept all 2").click()
    expect(ui.page.get_by_text("Accepted 2 — 2 rows updated.")).to_be_visible()
    # The other company's suggestion and the stale one are still waiting.
    expect(ui.page.get_by_role("button", name="Accept", exact=True)).to_have_count(2)
    seeded.expire_all()
    merged = {c.id: c.canonical_company_id for c in seeded.query(Company)}
    assert merged == {1: None, 2: 1, 3: None, 4: 1, 5: None, 6: 5}
