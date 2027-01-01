"""Tests for cross-origin access to the public data API (warn_v2.api.cors)."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from warn_v2.api.cors import PUBLIC_PREFIXES

ORIGIN = {"Origin": "https://example.org"}


@pytest.fixture()
def client(db):
    from warn_v2.api import app
    from warn_v2.api.deps import get_db

    app.dependency_overrides[get_db] = lambda: db
    yield TestClient(app)
    app.dependency_overrides.clear()


def test_public_data_is_readable_from_any_origin_without_credentials(client):
    resp = client.get("/api/notices", headers=ORIGIN)
    assert resp.status_code == 200
    assert resp.headers["access-control-allow-origin"] == "*"
    assert resp.headers["access-control-expose-headers"] == "Retry-After"
    assert "access-control-allow-credentials" not in resp.headers


def test_errors_carry_the_header_too(client):
    resp = client.get("/api/notices?limit=0", headers=ORIGIN)
    assert resp.status_code == 422
    assert resp.headers["access-control-allow-origin"] == "*"


@pytest.mark.parametrize("path", ["/api/auth/me", "/api/keys", "/api/usage",
                                  "/api/admin/logo-queue", "/healthz"])
def test_account_and_internal_routes_stay_same_origin(client, path):
    assert "access-control-allow-origin" not in client.get(path, headers=ORIGIN).headers


def test_preflight_allows_get_only_and_no_api_key(client):
    def preflight(**extra):
        return client.options("/api/notices", headers={**ORIGIN, **extra})

    assert preflight(**{"Access-Control-Request-Method": "GET"}).status_code == 200
    assert preflight(**{"Access-Control-Request-Method": "DELETE"}).status_code == 400
    assert preflight(**{"Access-Control-Request-Method": "GET",
                        "Access-Control-Request-Headers": "x-api-key"}).status_code == 400


def test_every_listed_prefix_exists(client):
    paths = client.get("/openapi.json").json()["paths"]
    for prefix in PUBLIC_PREFIXES:
        assert any(p == prefix or p.startswith(prefix + "/") for p in paths), prefix
