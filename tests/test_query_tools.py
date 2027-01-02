"""The query tools and the public MCP server at /mcp."""
from __future__ import annotations

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from warn_v2 import api_keys, auth
from warn_v2.api import mcp_server, query_tools, ratelimit
from warn_v2.api.query_tools import QueryError
from warn_v2.api.schemas import CompanyEnterpriseOut, CompanyOut
from warn_v2.db.models import Company, Location, Notice, ScraperRun, User

PROVIDER_FIELDS = set(CompanyEnterpriseOut.model_fields) - set(CompanyOut.model_fields)
HEADERS = {"Accept": "application/json, text/event-stream"}


def _company(db, name, **kw):
    c = Company(name=name, **kw)
    db.add(c)
    db.flush()
    return c


def _notice(db, nid, employer, company=None, state="TX", day=date(2024, 3, 1), workers=100, **kw):
    n = Notice(
        notice_id=nid, employer=employer, state=state, notice_date=day, layoff_count=workers,
        company_id=company.id if company else None, **kw,
    )
    db.add(n)
    db.flush()
    return n


@pytest.fixture()
def data(db):
    acme = _company(db, "Acme", naics_code="311999", enrichment_confidence=Decimal("1.00"))
    acme_dupe = _company(db, "ACME Foods LLC", canonical_company_id=acme.id)
    guess = _company(db, "Globex", naics_code="311111", enrichment_confidence=Decimal("0.80"))
    shop = _company(db, "Initech Stores", naics_code="445110")
    austin = Location(state="TX", city="Austin", county="Travis")
    db.add(austin)
    db.flush()
    _notice(db, "a1", "Acme Inc", acme, workers=200, location_id=austin.id, event_id="a1")
    # Restates a1: on its own it adds nothing.
    a2 = _notice(db, "a2", "Acme Inc", acme, day=date(2024, 4, 1), workers=200, event_id="a1")
    a2.counted_layoffs = 0
    _notice(db, "a3", "Acme Foods", acme_dupe, state="CA", day=date(2025, 1, 5), workers=None)
    _notice(db, "g1", "Globex", guess, workers=70, closure_category="Closure")
    _notice(db, "s1", "Initech", shop, state="CA", day=date(2025, 2, 1), workers=50,
            closure_category="Layoff")
    _notice(db, "m1", "Mississippi Event", state="MS", workers=900, closure_category="Non-WARN")
    _notice(db, "old", "Acme Inc", acme, workers=999, is_superseded=True)
    db.add(ScraperRun(state="TX", status="ok", started_at=datetime(2025, 2, 2, tzinfo=UTC),
                      finished_at=datetime(2025, 2, 2, tzinfo=UTC)))
    db.commit()
    return db


# --- the tools --------------------------------------------------------------


def test_totals_count_each_layoff_once(data):
    out = query_tools.layoff_totals(data)
    assert (out.notices, out.workers, out.notices_without_count) == (5, 320, 1)
    assert out.data_as_of == date(2025, 2, 2)
    assert any("1 of 5 notices give no worker count" in c for c in out.caveats)


@pytest.mark.parametrize("group_by", ["year", "month", "state", "company"])
def test_groups_add_up_to_the_total(data, group_by):
    out = query_tools.layoff_totals(data, group_by=group_by)
    assert sum(g.notices for g in out.groups) == out.notices
    assert sum(g.workers for g in out.groups) == out.workers
    assert all(g.url for g in out.groups)


def test_totals_match_the_websites_charts(data):
    from warn_v2.api.routes.stats import by_state

    ours = {(g.key, g.notices, g.workers)
            for g in query_tools.layoff_totals(data, group_by="state").groups}
    site = by_state(
        closure_category=None, industry=None, subsector=None, after=None, before=None, db=data
    )
    assert ours == {(s.state, s.notice_count, s.layoff_total) for s in site}


def test_company_groups_roll_up_merged_duplicates(data):
    groups = query_tools.layoff_totals(data, group_by="company").groups
    assert [(g.name, g.notices) for g in groups] == [
        ("Acme", 3), ("Globex", 1), ("Initech Stores", 1)
    ]


def test_industry_uses_confirmed_codes_only(data):
    out = query_tools.layoff_totals(data, group_by="industry")
    assert [(g.key, g.notices, g.workers) for g in out.groups] == [
        ("31-33", 2, 200), ("44-45", 1, 50)
    ]
    assert any("Only 3 of 5 notices have a confirmed industry" in c for c in out.caveats)
    found = query_tools.search_notices(data, industry="311")
    assert {n.notice_id for n in found.notices} == {"a1", "a2"}
    globex = query_tools.get_notice(data, notice_id="g1")
    assert globex.notice.industry is None


def test_search_total_equals_totals_count(data):
    for kw in ({}, {"state": "Texas"}, {"kind": "Non-WARN"}, {"employer": "acme"},
               {"min_workers": 60}, {"after": date(2024, 3, 2), "before": date(2025, 1, 31)}):
        found = query_tools.search_notices(data, **kw)
        assert found.total == query_tools.layoff_totals(data, **kw).notices == len(found.notices)


def test_more_groups_keeps_the_latest_periods(data):
    out = query_tools.layoff_totals(data, group_by="month", limit=2)
    assert [g.key for g in out.groups] == ["2025-01", "2025-02"]
    assert out.more_groups
    top = query_tools.layoff_totals(data, group_by="company", limit=1)
    assert [g.name for g in top.groups] == ["Acme"]
    assert top.more_groups


@pytest.mark.parametrize("kw", [
    {"state": "ZZ"}, {"industry": "99"}, {"industry": "manufacturing"}, {"employer": " "},
    {"employer": "%%"}, {"after": date(2025, 1, 2), "before": date(2025, 1, 1)},
])
def test_a_filter_that_cannot_apply_is_an_error(data, kw):
    """Dropping it would return unfiltered numbers that look like an answer."""
    with pytest.raises(QueryError):
        query_tools.layoff_totals(data, **kw)
    with pytest.raises(QueryError):
        query_tools.search_notices(data, **kw)


def test_coverage_caveats(data):
    unknown = query_tools.layoff_totals(data, state="AR")
    assert unknown.notices == 0
    assert any("no data for Arkansas" in c for c in unknown.caveats)
    early = query_tools.layoff_totals(data, state="TX", after=date(2020, 1, 1))
    assert any("Texas records start 2024-03-01" in c for c in early.caveats)
    national = query_tools.layoff_totals(data, after=date(2024, 1, 1))
    assert any("1 of 2 states have no records for 2024" in c for c in national.caveats)


def test_a_hole_in_the_records_is_not_reported_as_zero(data):
    """Georgia has no notices for 2007-2022, in the middle of its records."""
    for year in (2015, 2016, 2019):
        for i in range(6):
            _notice(data, f"ga{year}{i}", "Peach Co", state="GA", day=date(year, 5, 1 + i))
    data.commit()
    out = query_tools.layoff_totals(data, state="GA", after=date(2018, 1, 1),
                                    before=date(2018, 12, 31))
    assert out.workers == 0
    assert any("Georgia records are missing for 2018; zero there" in c for c in out.caveats)
    history = query_tools.company_history(data, name="acme")
    assert any("missing years: GA 2017-2018" in c for c in history.caveats)
    assert any("GA 2017-2018" in c for c in query_tools.layoff_totals(data).caveats)
    fine = query_tools.layoff_totals(data, state="GA", after=date(2019, 1, 1))
    assert not any("missing for" in c for c in fine.caveats)
    fresh = query_tools.data_freshness(data, state="GA")
    assert fresh.states[0].missing_years == "2017-2018"


def test_kind_says_how_many_notices_are_unlabelled(data):
    """Ohio labels none of its notices, so zero closures there is not a finding."""
    out = query_tools.layoff_totals(data, kind="Closure", state="TX")
    assert any("2 of the 3 notices" in c for c in out.caveats)
    assert not any("don't say whether" in c for c in query_tools.layoff_totals(data).caveats)


def test_unfinished_period_is_flagged(data, monkeypatch):
    monkeypatch.setattr(query_tools, "_today", lambda: date(2025, 2, 10))
    out = query_tools.layoff_totals(data, group_by="year")
    assert any("2025 is not over yet" in c for c in out.caveats)


def test_get_notice_shows_the_whole_event(data):
    out = query_tools.get_notice(data, notice_id="a2")
    assert [n.notice_id for n in out.same_layoff] == ["a1", "a2"]
    assert out.same_layoff_workers == 200
    assert out.url.endswith("/notices/a2")
    with pytest.raises(QueryError):
        query_tools.get_notice(data, notice_id="nope")


def test_company_history(data):
    out = query_tools.company_history(data, name="acme")
    assert (out.company.name, out.company.notices, out.company.workers) == ("Acme", 3, 200)
    assert [(s.state, s.notice_count) for s in out.by_state] == [("TX", 2), ("CA", 1)]
    assert [n.notice_id for n in out.latest_notices] == ["a3", "a2", "a1"]
    # A merged duplicate's name or id leads to the surviving company.
    assert query_tools.company_history(data, name="acme foods").company.name == "Acme"
    dupe = data.query(Company).filter_by(name="ACME Foods LLC").one()
    assert query_tools.company_history(data, company_id=dupe.id).company.name == "Acme"


def test_company_history_says_when_the_name_is_ambiguous(data):
    other = _company(data, "Acme Trucking")
    _notice(data, "t1", "Acme Trucking", other)
    data.commit()
    out = query_tools.company_history(data, name="ACME")
    assert out.company.name == "Acme"
    assert [m.name for m in out.other_matches] == ["Acme Trucking"]
    assert any("2 companies match" in c for c in out.caveats)


def test_company_history_prefers_the_main_record(data):
    """In the real data "Boeing" has 17 notices and "Boeing Company" 611."""
    for name, notices in (("Boeing", 1), ("The Boeing Company", 2), ("Boeing Parts Group", 3)):
        company = _company(data, name)
        for i in range(notices):
            _notice(data, f"{name}{i}", name, company)
    data.commit()
    assert query_tools.company_history(data, name="boeing").company.name == "The Boeing Company"


@pytest.mark.parametrize("kw", [{}, {"name": "x", "company_id": 1}, {"name": "nobody"},
                                {"company_id": 10**9}])
def test_company_history_errors(data, kw):
    with pytest.raises(QueryError):
        query_tools.company_history(data, **kw)


def test_data_freshness(data):
    out = query_tools.data_freshness(data)
    assert [s.state for s in out.states] == ["CA", "MS", "TX"]
    assert "AR" in out.states_without_data
    one = query_tools.data_freshness(data, state="tx")
    assert ([s.state for s in one.states], one.notices) == (["TX"], 3)


# --- over MCP ---------------------------------------------------------------


@pytest.fixture()
def client(db):
    from warn_v2.api import app
    from warn_v2.api.deps import get_db

    def _override():
        yield db

    app.dependency_overrides[get_db] = _override
    # "with" runs the app's lifespan, which starts the MCP session manager.
    with TestClient(app, base_url="https://warnindex.com") as c:
        yield c
    app.dependency_overrides.clear()


def _rpc(client, method, params=None, headers=None):
    return client.post(
        "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
        headers={**HEADERS, **(headers or {})},
    )


def _call(client, tool, headers=None, **args):
    resp = _rpc(client, "tools/call", {"name": tool, "arguments": args}, headers)
    assert resp.status_code == 200, resp.text
    return resp.json()["result"]


def test_a_new_client_connects_without_a_key(client, data):
    hello = _rpc(client, "initialize", {
        "protocolVersion": "2025-06-18", "capabilities": {},
        "clientInfo": {"name": "test", "version": "0"},
    }).json()["result"]
    assert hello["serverInfo"]["version"] == mcp_server.VERSION
    assert hello["instructions"] == mcp_server.INSTRUCTIONS
    tools = {t["name"]: t for t in _rpc(client, "tools/list").json()["result"]["tools"]}
    assert set(tools) == set(query_tools.TOOLS) == set(mcp_server.DESCRIPTIONS)
    for tool in tools.values():
        assert all(p.get("description") for p in tool["inputSchema"]["properties"].values())
        assert tool["annotations"]["readOnlyHint"] is True
        assert tool["inputSchema"]["additionalProperties"] is False
        assert "db" not in tool["inputSchema"]["properties"]
    out = _call(client, "layoff_totals", state="Texas", after="2024-01-01", before="2024-12-31")
    assert out["structuredContent"]["workers"] == 270


def test_the_app_can_start_twice(data):
    """A session manager runs only once; the module-level app starts per test."""
    from warn_v2.api import app

    for _ in range(2):
        with TestClient(app) as c:
            assert not _call(c, "data_freshness").get("isError")


def test_unknown_argument_is_refused(client, data):
    """The SDK drops unknown arguments: city="Austin" would have returned
    national totals."""
    out = _call(client, "layoff_totals", city="Austin")
    assert out["isError"] is True
    assert "city" in out["content"][0]["text"]


def test_bad_filter_is_explained_to_the_model(client, data):
    out = _call(client, "search_notices", state="Ontario")
    assert out["isError"] is True
    assert "Unknown state" in out["content"][0]["text"]


@pytest.mark.parametrize(("tool", "args", "said"), [
    ("search_notices", {"employer": "ab\0c"}, "NUL"), ("get_notice", {"notice_id": "a\0"}, "NUL"),
    ("layoff_totals", {"min_workers": 3_000_000_000}, "min_workers"),
])
def test_values_postgres_cannot_take_are_explained(client, data, tool, args, said):
    """SQLite accepts these; on Postgres they failed without saying why."""
    out = _call(client, tool, **args)
    assert out["isError"] is True
    assert said in out["content"][0]["text"]


def test_internal_company_fields_are_never_returned(client, data, monkeypatch):
    """Every company column that CompanyOut leaves out holds a marker; no tool
    may return one, or even its name, to anyone, an enterprise key included."""
    acme = data.query(Company).filter_by(name="Acme").one()
    hidden = {
        c.key for c in Company.__mapper__.column_attrs
        if c.key not in CompanyOut.model_fields and c.columns[0].type.python_type in (str, int)
    }
    assert PROVIDER_FIELDS <= hidden
    markers = {}
    for i, key in enumerate(sorted(hidden)):
        column = Company.__mapper__.columns[key]
        markers[key] = 918_273_000 + i if column.type.python_type is int else f"LEAK-{i:02d}"
        setattr(acme, key, markers[key])
    user = User(email="e@example.com", password_hash=auth.hash_password("correct-horse-battery"),
                role="enterprise", email_verified_at=datetime.now(UTC))
    data.add(user)
    data.flush()
    _key, raw = api_keys.create_key(data, user)
    data.commit()

    # The key works: the REST API does give this user a hidden field.
    key = {"X-API-Key": raw}
    monkeypatch.setattr(ratelimit, "ENABLED", True)
    limits = _rpc(client, "tools/list", headers=key).headers
    assert int(limits["X-RateLimit-Daily-Remaining"]) < int(limits["X-RateLimit-Daily-Limit"])
    assert client.get(f"/api/companies/{acme.id}", headers=key).json()["unique_id"]

    calls = [
        ("search_notices", {"employer": "acme"}), ("get_notice", {"notice_id": "a1"}),
        ("company_history", {"name": "acme"}), ("company_history", {"company_id": acme.id}),
        ("layoff_totals", {"group_by": "company"}), ("data_freshness", {}),
    ]
    assert {name for name, _ in calls} == set(query_tools.TOOLS)
    for headers in (None, key):
        for name, args in calls:
            out = _call(client, name, headers, **args)
            assert not out.get("isError"), out
            text = json.dumps(out)
            for field, marker in markers.items():
                assert str(marker) not in text, f"{name} leaked {field}"
            for field in PROVIDER_FIELDS:
                assert f'"{field}"' not in text
    schemas = _rpc(client, "tools/list").text
    assert not [f for f in PROVIDER_FIELDS if f'"{f}"' in schemas]


def test_rate_limit_and_metrics_apply(client, data, monkeypatch):
    def calls():
        return mcp_server.TOOL_CALLS.labels(tool="data_freshness", outcome="ok")._value.get()

    monkeypatch.setattr(ratelimit, "ENABLED", True)
    monkeypatch.setattr(ratelimit, "_minute_limiter", ratelimit.SlidingWindowLimiter())
    monkeypatch.setitem(ratelimit.PER_MINUTE, "anon", 1)
    before = calls()
    _call(client, "data_freshness")
    assert calls() == before + 1
    limited = _rpc(client, "tools/list")
    assert limited.status_code == 429
    assert "Retry-After" in limited.headers


def test_only_post_is_served(client, data):
    assert client.get("/mcp", headers=HEADERS).status_code == 405


def test_registry_entry_matches_the_server():
    entry = json.loads((Path(__file__).parents[1] / "server.json").read_text())
    assert entry["version"] == mcp_server.VERSION
    assert entry["remotes"] == [{"type": "streamable-http", "url": "https://warnindex.com/mcp"}]
    assert len(entry["description"]) <= 100
    icon = entry["icons"][0]
    shown = mcp_server.build_server().icons[0]
    assert (icon["src"], icon["sizes"]) == (shown.src, shown.sizes)
    # Served from frontend/public at the site root.
    png = (Path(__file__).parents[1] / "frontend/public" / icon["src"].split("/")[-1]).read_bytes()
    assert "x".join(str(int.from_bytes(png[i:i + 4])) for i in (16, 20)) == icon["sizes"][0]


def test_llms_txt(client):
    resp = client.get("/llms.txt")
    assert resp.headers["content-type"].startswith("text/plain")
    assert resp.text.startswith("# WARN Index\n\n> ")
    assert "https://warnindex.com/mcp)" in resp.text
    assert "\\" not in resp.text


def test_employer_finds_notices_filed_under_a_site_name(db):
    # Oregon files Intel's layoffs as "Aloha Facility" (#642).
    from warn_v2.api.filters import apply_notice_filters

    intel, other = Company(name="Intel Corporation"), Company(name="Aloha Foods")
    db.add_all([intel, other])
    db.flush()
    site = Company(name="Century Blvd., Hillsboro", canonical_company_id=intel.id)
    # Merged away: its own name no longer says whose notice it is.
    gone = Company(name="Intel Cafe", canonical_company_id=other.id)
    db.add_all([site, gone])
    db.flush()
    _notice(db, "filed", "INTEL CORP", workers=1)
    _notice(db, "linked", "Aloha Facility", intel, workers=10)
    _notice(db, "merged", "Century Blvd., Hillsboro", site, workers=100)
    _notice(db, "cafe", "Canteen 7", gone, workers=1000)
    _notice(db, "foods", "Aloha Foods", other, workers=10000)
    db.commit()

    assert query_tools.layoff_totals(db, employer="intel").workers == 111
    ids = set(db.scalars(apply_notice_filters(select(Notice.notice_id), employer="intel")))
    assert ids == {"filed", "linked", "merged"}
