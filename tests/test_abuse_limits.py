"""Login throttling and per-recipient mail budgets (w_homelab#1518, #1626).

Every limiter here gets a controllable clock, so cooldowns are tested by
advancing time rather than sleeping.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from warn_v2 import auth
from warn_v2.api import ratelimit
from warn_v2.api.routes import auth as auth_routes
from warn_v2.db.models import Subscription, User

PASSWORD = "correct-horse-battery"
EMAIL = "victim@example.com"


class FakeClock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture()
def clock(monkeypatch):
    fake = FakeClock()
    limiter = ratelimit.SlidingWindowLimiter
    monkeypatch.setattr(ratelimit, "mail_ip_limiter", limiter(window=600, clock=fake))
    monkeypatch.setattr(
        ratelimit,
        "_recipient_cooldown",
        limiter(window=ratelimit.RECIPIENT_COOLDOWN_SECONDS, clock=fake),
    )
    monkeypatch.setattr(ratelimit, "_recipient_daily", limiter(window=86400, clock=fake))
    monkeypatch.setattr(auth_routes, "_login_email_limiter", limiter(window=900, clock=fake))
    monkeypatch.setattr(auth_routes, "_login_ip_limiter", limiter(window=60, clock=fake))
    return fake


@pytest.fixture()
def sent(monkeypatch):
    box: list[dict] = []

    def _fake(to, subject, text_body, html_body=None, **kwargs):
        box.append({"to": to, "subject": subject})

    monkeypatch.setattr("warn_v2.api.routes.subscriptions.send_email", _fake)
    monkeypatch.setattr("warn_v2.api.routes.auth.send_email", _fake)
    return box


@pytest.fixture()
def api_client(db, monkeypatch, clock, sent):
    from warn_v2.api import app
    from warn_v2.api.deps import get_db

    monkeypatch.setenv("SIGNUP_ENABLED", "1")

    def _override():
        yield db

    app.dependency_overrides[get_db] = _override
    client = TestClient(app, base_url="https://testserver", raise_server_exceptions=True)
    yield client
    app.dependency_overrides.clear()


def _user(db, email: str = EMAIL) -> User:
    u = User(email=email, password_hash=auth.hash_password(PASSWORD), role="free")
    db.add(u)
    db.commit()
    return u


def _login(client, email: str, password: str = "wrong-password-123"):
    return client.post("/api/auth/login", json={"email": email, "password": password})


# --- login -------------------------------------------------------------------

def test_sixth_rapid_login_for_one_email_is_429(api_client, db, clock):
    _user(db)
    for _ in range(auth_routes.LOGIN_EMAIL_LIMIT):
        assert _login(api_client, EMAIL).status_code == 401
    # The right password doesn't help once the address is throttled, and case
    # or whitespace doesn't make a fresh bucket.
    resp = _login(api_client, f" {EMAIL.upper()} ", PASSWORD)
    assert resp.status_code == 429
    assert "Retry-After" in resp.headers

    # Another account from the same IP is unaffected.
    _user(db, "other@example.com")
    assert _login(api_client, "other@example.com", PASSWORD).status_code == 200

    clock.advance(901)
    assert _login(api_client, EMAIL, PASSWORD).status_code == 200


def test_throttled_login_skips_the_password_hash(api_client, db, clock, monkeypatch):
    _user(db)
    for _ in range(auth_routes.LOGIN_EMAIL_LIMIT):
        _login(api_client, EMAIL)

    def _boom(*args, **kwargs):
        raise AssertionError("authenticate() ran for a throttled login")

    monkeypatch.setattr(auth, "authenticate", _boom)
    assert _login(api_client, EMAIL).status_code == 429


def test_login_per_ip_backstop(api_client, db, clock):
    for i in range(auth_routes.LOGIN_IP_LIMIT):
        assert _login(api_client, f"u{i}@example.com").status_code == 401
    assert _login(api_client, "fresh@example.com").status_code == 429
    clock.advance(61)
    assert _login(api_client, "fresh@example.com").status_code == 401


# --- subscriptions -----------------------------------------------------------

def _subscribe(client, email: str = EMAIL, **filters):
    resp = client.post("/api/subscriptions", json={"email": email, **filters})
    assert resp.status_code == 200, resp.text
    return resp


def test_repeat_subscription_email_within_cooldown_is_not_sent(api_client, db, clock, sent):
    first = _subscribe(api_client, state="CA")
    second = _subscribe(api_client, state="CA")
    assert first.json() == second.json()  # same answer: nothing to enumerate
    assert len(sent) == 1

    clock.advance(ratelimit.RECIPIENT_COOLDOWN_SECONDS + 1)
    _subscribe(api_client, state="CA")
    assert len(sent) == 2


def test_repeat_manage_link_within_cooldown_is_not_sent(api_client, db, clock, sent):
    _subscribe(api_client, state="CA")
    sent.clear()
    for _ in range(3):
        resp = api_client.post("/api/subscriptions/manage-link", json={"email": EMAIL})
        assert resp.status_code == 200
    assert len(sent) == 1

    clock.advance(ratelimit.RECIPIENT_COOLDOWN_SECONDS + 1)
    api_client.post("/api/subscriptions/manage-link", json={"email": EMAIL})
    assert len(sent) == 2


def test_distinct_alerts_stop_mailing_at_the_daily_cap(api_client, db, clock, sent):
    for i in range(ratelimit.RECIPIENT_DAILY_LIMIT + 3):
        _subscribe(api_client, min_layoffs=i + 1)
    assert len(sent) == ratelimit.RECIPIENT_DAILY_LIMIT
    # The alerts are still saved; only the mail was skipped.
    rows = db.scalars(select(Subscription).where(Subscription.email == EMAIL)).all()
    assert len(rows) == ratelimit.RECIPIENT_DAILY_LIMIT + 3

    clock.advance(86401)
    _subscribe(api_client, min_layoffs=999)
    assert len(sent) == ratelimit.RECIPIENT_DAILY_LIMIT + 1


def test_subscription_endpoints_per_ip_backstop(api_client, db, clock, sent):
    for i in range(ratelimit.MAIL_IP_LIMIT):
        _subscribe(api_client, email=f"r{i}@example.com")
    resp = api_client.post("/api/subscriptions/manage-link", json={"email": "x@example.com"})
    assert resp.status_code == 429
    assert "Retry-After" in resp.headers


def test_resend_confirmation_is_429_within_cooldown(api_client, db, clock, sent):
    _subscribe(api_client, state="CA")
    sub = db.scalars(select(Subscription)).one()
    url = f"/api/subscriptions/manage/{sub.id}/resend-confirmation?token={sub.manage_token}"
    assert api_client.post(url).json()["status"] == "sent"
    assert api_client.post(url).status_code == 429
    assert len(sent) == 2


# --- signup / forgot (#1626 item 1) -----------------------------------------

def test_repeat_reset_mail_within_cooldown_is_not_sent(api_client, db, clock, sent):
    _user(db)
    for _ in range(3):
        resp = api_client.post("/api/auth/forgot", json={"email": EMAIL})
        assert resp.status_code == 200
    assert len(sent) == 1

    clock.advance(ratelimit.RECIPIENT_COOLDOWN_SECONDS + 1)
    api_client.post("/api/auth/forgot", json={"email": EMAIL})
    assert len(sent) == 2


def test_reset_mail_capped_per_address_per_day(api_client, db, clock, sent):
    _user(db)
    for _ in range(ratelimit.RECIPIENT_DAILY_LIMIT + 3):
        assert api_client.post("/api/auth/forgot", json={"email": EMAIL}).status_code == 200
        clock.advance(ratelimit.RECIPIENT_COOLDOWN_SECONDS + 1)
    assert len(sent) == ratelimit.RECIPIENT_DAILY_LIMIT


def test_daily_cap_is_shared_across_endpoints(api_client, db, clock, sent):
    _user(db)
    for _ in range(ratelimit.RECIPIENT_DAILY_LIMIT):
        api_client.post("/api/auth/forgot", json={"email": EMAIL})
        clock.advance(ratelimit.RECIPIENT_COOLDOWN_SECONDS + 1)
    sent.clear()
    _subscribe(api_client, state="CA")  # a third party can't top the budget up elsewhere
    assert sent == []


def test_signup_over_budget_sends_nothing_and_creates_nothing(api_client, db, clock, sent):
    new = "new@example.com"
    for _ in range(ratelimit.RECIPIENT_DAILY_LIMIT):
        _subscribe(api_client, email=new, min_layoffs=len(sent) + 1)
    sent.clear()
    resp = api_client.post("/api/auth/signup", json={"email": new, "password": PASSWORD})
    assert resp.status_code == 200
    assert resp.json()["message"] == auth_routes._PENDING_MSG
    assert sent == []
    assert db.scalar(select(User).where(User.email == new)) is None
