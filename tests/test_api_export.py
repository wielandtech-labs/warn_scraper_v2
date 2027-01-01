"""Tests for /api/notices/export and /api/companies/export."""
from __future__ import annotations

import csv
import io
import json
from datetime import date
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event

from warn_v2 import auth
from warn_v2.api.routes import exports
from warn_v2.db.models import Company, Notice, User

PASSWORD = "correct-horse-battery"


@pytest.fixture()
def api_client(db):
    from warn_v2.api import app
    from warn_v2.api.deps import get_db

    def _override():
        yield db

    app.dependency_overrides[get_db] = _override
    client = TestClient(app, base_url="https://testserver", raise_server_exceptions=True)
    yield client
    app.dependency_overrides.clear()


def _user(db, email, role="free"):
    u = User(email=email, password_hash=auth.hash_password(PASSWORD), role=role)
    db.add(u)
    db.flush()
    return u


def _login(api_client, email):
    assert api_client.post(
        "/api/auth/login", json={"email": email, "password": PASSWORD}
    ).status_code == 200


def _notice(db, employer="Acme Inc", state="CA", notice_date=date(2026, 1, 1),
            company=None, **kw):
    n = Notice(
        notice_id=f"x_{state}_{employer[:8]}_{notice_date}",
        state=state, employer=employer, notice_date=notice_date,
        company_id=company.id if company else None, **kw,
    )
    db.add(n)
    db.flush()
    return n


def _rows(text):
    return list(csv.reader(io.StringIO(text)))


def test_notices_export_csv(api_client, db):
    _notice(db, employer="Acme Inc", state="CA", layoff_count=100)
    _notice(db, employer="Texas Co", state="TX", notice_date=date(2026, 2, 1))
    db.commit()

    resp = api_client.get("/api/notices/export")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/csv")
    assert "attachment" in resp.headers["content-disposition"]
    rows = _rows(resp.text)
    assert rows[0][:3] == ["notice_id", "state", "employer"]
    assert rows[0][-9:] == [
        "effective_date_estimated", "is_supplemental", "notes",
        "is_amendment", "event_id", "counted_layoffs",
        "county_employment", "county_employment_year", "county_impact_pct",
    ]
    assert len(rows) == 3  # header + 2 notices
    assert "company_unique_id" not in rows[0]  # enriched columns hidden for anon


def test_notices_export_json_and_state_filter(api_client, db):
    _notice(db, employer="Acme Inc", state="CA")
    _notice(db, employer="Texas Co", state="TX", notice_date=date(2026, 2, 1))
    db.commit()

    body = api_client.get("/api/notices/export?format=json&state=TX").json()
    assert isinstance(body, list)
    assert len(body) == 1
    assert body[0]["employer"] == "Texas Co"
    assert "company_unique_id" not in body[0]


def test_notices_export_excludes_superseded(api_client, db):
    _notice(db, employer="Active Co")
    sup = _notice(db, employer="Old Co", notice_date=date(2026, 1, 2))
    sup.is_superseded = True
    db.commit()

    rows = _rows(api_client.get("/api/notices/export").text)
    employers = {r[2] for r in rows[1:]}
    assert employers == {"Active Co"}


def test_notices_export_paid_includes_enriched_columns_but_no_unique_ids(api_client, db):
    c = Company(name="Acme Inc", unique_id="123456789", parent_company_name="Acme Holdings",
                employee_count=500)
    db.add(c)
    db.flush()
    _notice(db, employer="Acme Inc", company=c)
    _user(db, "p@example.com", role="paid")
    db.commit()
    _login(api_client, "p@example.com")

    body = api_client.get("/api/notices/export?format=json").json()
    assert body[0]["parent_company_name"] == "Acme Holdings"
    assert body[0]["employee_count"] == 500
    assert "company_unique_id" not in body[0]  # unique ids are enterprise-only


@pytest.mark.parametrize("role", ["enterprise", "admin"])
def test_notices_export_enterprise_includes_unique_ids(api_client, db, role):
    c = Company(name="Acme Inc", unique_id="123456789", parent_company_name="Acme Holdings")
    db.add(c)
    db.flush()
    _notice(db, employer="Acme Inc", company=c)
    _user(db, "e@example.com", role=role)
    db.commit()
    _login(api_client, "e@example.com")

    body = api_client.get("/api/notices/export?format=json").json()
    assert body[0]["company_unique_id"] == "123456789"
    assert body[0]["parent_company_name"] == "Acme Holdings"


def test_notices_export_respects_free_cap(api_client, db, monkeypatch):
    monkeypatch.setattr(exports, "FREE_EXPORT_CAP", 1)
    _notice(db, employer="A Co", notice_date=date(2026, 1, 1))
    _notice(db, employer="B Co", notice_date=date(2026, 2, 1))
    db.commit()

    rows = _rows(api_client.get("/api/notices/export").text)
    assert len(rows) == 2  # header + 1 capped row


def test_companies_export_csv_with_layoff_total(api_client, db):
    c = Company(name="Acme Inc")
    db.add(c)
    db.flush()
    _notice(db, employer="Acme Inc", company=c, layoff_count=100)
    db.commit()

    rows = _rows(api_client.get("/api/companies/export").text)
    assert rows[0][0] == "id"
    assert "layoff_total" in rows[0]
    assert "unique_id" not in rows[0]  # enriched hidden for anon
    lt_idx = rows[0].index("layoff_total")
    assert rows[1][lt_idx] == "100"


def test_companies_export_enterprise_includes_unique_ids_paid_does_not(api_client, db):
    db.add(Company(name="Acme Inc", unique_id="123456789", parent_unique_id="987654321",
                   hq_address="1 Acme Way"))
    _user(db, "p@example.com", role="paid")
    _user(db, "a@example.com", role="admin")
    db.commit()

    _login(api_client, "p@example.com")
    body = api_client.get("/api/companies/export?format=json").json()
    assert body[0]["hq_address"] == "1 Acme Way"
    assert "unique_id" not in body[0]
    assert "parent_unique_id" not in body[0]

    _login(api_client, "a@example.com")
    body = api_client.get("/api/companies/export?format=json").json()
    assert body[0]["unique_id"] == "123456789"
    assert body[0]["parent_unique_id"] == "987654321"


def test_notices_export_invalid_format_rejected(api_client, db):
    db.commit()
    assert api_client.get("/api/notices/export?format=xml").status_code == 422


def test_export_route_not_shadowed_by_notice_id(api_client, db):
    """/api/notices/export must hit the export route, not /notices/{id}='export'."""
    db.commit()
    assert api_client.get("/api/notices/export").status_code == 200


def test_notices_export_industry_and_geocoded_filters(api_client, db):
    """Filters that join Company/Location must compose with the export query's
    own outer joins (company_joined/location_joined) instead of double-joining."""
    from warn_v2.db.models import Location

    loc = Location(city="Oakland", county="Alameda", state="CA", zip="94607",
                   lat=37.8044, lon=-122.2711)
    db.add(loc)
    db.flush()
    mfg = Company(name="Factory Co", naics_code="336111")
    db.add(mfg)
    db.flush()
    n = _notice(db, employer="Factory Co", company=mfg)
    n.location_id = loc.id
    _notice(db, employer="No Industry Co", notice_date=date(2026, 2, 1))
    db.commit()

    body = api_client.get("/api/notices/export?format=json&industry=31-33").json()
    assert [r["employer"] for r in body] == ["Factory Co"]
    assert body[0]["naics_code"] == "336111"

    body = api_client.get("/api/notices/export?format=json&geocoded_only=true").json()
    assert [r["employer"] for r in body] == ["Factory Co"]
    assert body[0]["city"] == "Oakland"

    both = api_client.get(
        "/api/notices/export?format=json&industry=31-33&geocoded_only=true"
    ).json()
    assert len(both) == 1


def test_notices_export_json_is_streamed_and_valid(api_client, db):
    """The JSON export is assembled incrementally — the full body must still
    parse as one well-formed array (brackets/commas emitted correctly)."""
    for i in range(3):
        _notice(db, employer=f"Co {i}", notice_date=date(2026, 1, i + 1))
    db.commit()

    resp = api_client.get("/api/notices/export?format=json")
    assert resp.headers["content-type"].startswith("application/json")
    body = json.loads(resp.text)
    assert len(body) == 3

    empty = json.loads(api_client.get("/api/notices/export?format=json&state=ZZ").text)
    assert empty == []


def test_exports_blank_unverified_industry(api_client, db):
    exact = Company(name="Exact Co", naics_code="334111", naics_desc="Computers",
                    sic_code="3571", sic_desc="Computers", enrichment_confidence=Decimal("1.00"))
    fuzzy = Company(name="Fuzzy Co", naics_code="813211", naics_desc="Grantmaking",
                    sic_code="6732", sic_desc="Trusts", enrichment_confidence=Decimal("0.80"))
    db.add_all([exact, fuzzy])
    db.flush()
    _notice(db, employer="Exact Co", company=exact)
    _notice(db, employer="Fuzzy Co", company=fuzzy)
    db.commit()

    notices = {r["employer"]: r for r in api_client.get("/api/notices/export?format=json").json()}
    assert notices["Exact Co"]["naics_code"] == "334111"
    assert notices["Fuzzy Co"]["naics_code"] is None
    assert notices["Fuzzy Co"]["naics_desc"] is None

    companies = {r["name"]: r for r in api_client.get("/api/companies/export?format=json").json()}
    assert companies["Exact Co"]["sic_code"] == "3571"
    fuzzy_row = companies["Fuzzy Co"]
    assert [fuzzy_row[k] for k in ("naics_code", "naics_desc", "sic_code", "sic_desc")] == [
        None, None, None, None,
    ]


def test_notices_export_supplemental_filter_and_columns(api_client, db):
    _notice(db, employer="Supp Co", state="IL", is_supplemental=True,
            notes="Company to lay off 16 additional workers on 7/11/26")
    _notice(db, employer="Plain Co", state="IL", notice_date=date(2026, 2, 1))
    db.commit()

    rows = api_client.get("/api/notices/export?format=json&supplemental=only").json()
    assert [(r["employer"], r["is_supplemental"], r["notes"]) for r in rows] == [
        ("Supp Co", True, "Company to lay off 16 additional workers on 7/11/26")]
    rows = api_client.get("/api/notices/export?format=json&supplemental=exclude").json()
    assert [r["employer"] for r in rows] == ["Plain Co"]
    assert len(api_client.get("/api/notices/export?format=json").json()) == 2


def test_export_carries_the_county_share(api_client, db):
    n = _notice(db, employer="Mill", layoff_count=100)
    n.county_employment, n.county_employment_year = 3_000, 2025
    _notice(db, employer="Nowhere", layoff_count=100, notice_date=date(2026, 1, 1))
    db.commit()
    rows = api_client.get("/api/notices/export?format=json").json()
    assert {
        r["employer"]: (r["county_employment"], r["county_employment_year"], r["county_impact_pct"])
        for r in rows
    } == {"Mill": (3_000, 2025, 3.3333), "Nowhere": (None, None, None)}


def test_event_columns_come_after_paid_tier_columns(api_client, db):
    # Positions a paid script reads by index (parent_company_name...) don't move.
    _notice(db, employer="Acme Inc")
    _user(db, "p2@example.com", role="paid")
    db.commit()
    _login(api_client, "p2@example.com")

    header = _rows(api_client.get("/api/notices/export").text)[0]
    assert header[-9:] == [
        "parent_company_name", "global_ultimate_name", "employee_count",
        "is_amendment", "event_id", "counted_layoffs",
        "county_employment", "county_employment_year", "county_impact_pct",
    ]


def test_exports_use_a_server_side_cursor(api_client, db):
    """Regression (#190): exports loaded every row before sending the first byte
    and OOMKilled the API pod."""
    _notice(db)
    db.commit()
    seen = []

    def record(state):
        if state.is_select:
            seen.append((str(state.statement), state.execution_options.get("yield_per")))

    event.listen(db, "do_orm_execute", record)
    try:
        for path in ("notices", "companies"):
            seen.clear()
            assert api_client.get(f"/api/{path}/export").status_code == 200
            table = [y for sql, y in seen if f"FROM {path}" in sql]
            assert table and all(table), f"{path} export is not streamed: {seen}"
    finally:
        event.remove(db, "do_orm_execute", record)


@pytest.mark.parametrize("lead", ["=", "+", "-", "@", "\t", "\r"])
def test_csv_export_neutralizes_formula_cells(api_client, db, lead):
    """#542: free text starting with a formula character gets a leading quote."""
    _notice(db, employer=f"{lead}SUM(A1)", notes=f"{lead}cmd", layoff_count=-5)
    db.commit()

    rows = _rows(api_client.get("/api/notices/export").text)
    row = dict(zip(rows[0], rows[1], strict=True))
    assert row["employer"] == f"'{lead}SUM(A1)"
    assert row["notes"] == f"'{lead}cmd"
    assert row["layoff_count"] == "-5"  # a real number is not text


def test_json_export_keeps_formula_text_unchanged(api_client, db):
    """#542: only CSV is neutralized."""
    _notice(db, employer="=SUM(A1)")
    db.commit()

    data = api_client.get("/api/notices/export?format=json").json()
    assert data[0]["employer"] == "=SUM(A1)"


def test_notices_export_uses_the_canonical_company_name(api_client, db):
    """Merged spelling variants share one name. The export and the weekly dataset
    listed Meta twice (feat/dataset-canonical-names-api-filters)."""
    meta = Company(name="Meta Platforms, Inc.")
    db.add(meta)
    db.flush()
    variant = Company(name="Meta Platforms, Inc", canonical_company_id=meta.id)
    db.add(variant)
    db.flush()
    _notice(db, employer="Meta A", company=meta)
    _notice(db, employer="Meta B", company=variant)
    _notice(db, employer="Unmatched")
    db.commit()

    body = api_client.get("/api/notices/export?format=json").json()
    assert {r["employer"]: r["company_name"] for r in body} == {
        "Meta A": "Meta Platforms, Inc.", "Meta B": "Meta Platforms, Inc.", "Unmatched": None,
    }


@pytest.mark.parametrize("path", ["/api/notices", "/api/notices/export?format=json"])
def test_effective_date_filter(api_client, db, path):
    _notice(db, employer="Early", effective_date=date(2027, 1, 1))
    _notice(db, employer="Middle", effective_date=date(2027, 1, 15))
    _notice(db, employer="Late", effective_date=date(2027, 2, 1))
    _notice(db, employer="Undated")
    db.commit()

    def employers(**params):
        body = api_client.get(path, params={"format": "json", **params}).json()
        return {r["employer"] for r in (body["items"] if isinstance(body, dict) else body)}

    assert employers(effective_after="2027-01-15") == {"Middle", "Late"}
    assert employers(effective_before="2027-01-15") == {"Early", "Middle"}
    assert employers(effective_after="2027-01-02", effective_before="2027-01-31") == {"Middle"}
