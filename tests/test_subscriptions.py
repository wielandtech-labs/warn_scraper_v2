"""Tests for email-alert subscriptions: signup, double opt-in, and digests."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from warn_v2.api.seo import site_base_url
from warn_v2.db.models import Notice, Subscription, SubscriptionNotice
from warn_v2.notifications.digest import render_digest, run_digest

EPOCH = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture()
def sent(monkeypatch):
    """Capture outbound emails instead of sending. Returns the captured list."""
    box: list[dict] = []

    def _fake(to, subject, text_body, html_body=None, **kwargs):
        box.append({"to": to, "subject": subject, "text": text_body, "html": html_body})

    monkeypatch.setattr("warn_v2.api.routes.subscriptions.send_email", _fake)
    monkeypatch.setattr("warn_v2.notifications.digest.send_email", _fake)
    return box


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


def _notice(db, employer="Acme Inc", state="CA", scraped_at=None, **kw):
    n = Notice(
        notice_id=kw.pop("notice_id", f"sub_{employer[:8]}_{state}_{scraped_at}"),
        state=state,
        employer=employer,
        notice_date=kw.pop("notice_date", None),
        scraped_at=scraped_at,
        **kw,
    )
    db.add(n)
    db.flush()
    return n


def _sub(db, email="me@example.com", confirmed=True, last_notified_at=EPOCH, **kw):
    suffix = kw.pop("suffix", email)
    s = Subscription(
        email=email,
        confirm_token=f"c-{suffix}",
        unsubscribe_token=f"u-{suffix}",
        manage_token=f"m-{suffix}",
        confirmed_at=EPOCH if confirmed else None,
        last_notified_at=last_notified_at if confirmed else None,
        **kw,
    )
    db.add(s)
    db.flush()
    return s


# --- signup + double opt-in ------------------------------------------------

def test_create_subscription_sends_confirmation(api_client, db, sent):
    resp = api_client.post("/api/subscriptions", json={"email": "Me@Example.com", "state": "ca"})
    assert resp.status_code == 200
    assert resp.json()["status"] == "pending"
    db.commit()

    sub = db.scalar(select(Subscription))
    assert sub.email == "me@example.com"  # normalized
    assert sub.state == "CA"
    assert sub.confirmed_at is None  # unconfirmed until the link is clicked
    assert len(sent) == 1
    assert sub.confirm_token in sent[0]["text"]


@pytest.mark.parametrize("path", ["/api/subscriptions", "/api/subscriptions/manage-link"])
def test_overlong_email_never_reaches_the_regex(api_client, db, sent, monkeypatch, path):
    """Regression (w_homelab#2933): the length is checked before the email regex."""
    regex = MagicMock()
    monkeypatch.setattr("warn_v2.api.routes.subscriptions._EMAIL_RE", regex)
    assert api_client.post(path, json={"email": "a@" + "." * 400 + "@"}).status_code == 422
    regex.match.assert_not_called()


def test_invalid_email_rejected(api_client, db, sent):
    assert api_client.post("/api/subscriptions", json={"email": "not-an-email"}).status_code == 422
    assert sent == []


def test_confirm_activates_subscription(api_client, db, sent):
    api_client.post("/api/subscriptions", json={"email": "me@example.com"})
    db.commit()
    sub = db.scalar(select(Subscription))

    resp = api_client.get(f"/api/subscriptions/confirm?token={sub.confirm_token}")
    assert resp.status_code == 200
    assert "confirmed" in resp.text.lower()
    db.refresh(sub)
    assert sub.confirmed_at is not None
    assert sub.last_notified_at is not None  # watermark set so only future notices send


def test_confirm_bad_token_is_friendly(api_client, db):
    db.commit()
    resp = api_client.get("/api/subscriptions/confirm?token=nope")
    assert resp.status_code == 200
    assert "invalid" in resp.text.lower()


def test_unsubscribe_deletes_row(api_client, db, sent):
    api_client.post("/api/subscriptions", json={"email": "me@example.com"})
    db.commit()
    sub = db.scalar(select(Subscription))

    resp = api_client.get(f"/api/subscriptions/unsubscribe?token={sub.unsubscribe_token}")
    assert resp.status_code == 200
    assert db.scalar(select(Subscription)) is None


# --- digest ----------------------------------------------------------------

def test_digest_emails_new_matching_notices(db, sent):
    _sub(db, email="me@example.com", state="CA")
    _notice(db, employer="Acme Inc", state="CA", scraped_at=EPOCH + timedelta(days=1))
    _notice(db, employer="Texas Co", state="TX", scraped_at=EPOCH + timedelta(days=1))
    db.commit()

    summary = run_digest(db, EPOCH + timedelta(days=2))
    assert summary == {
        "subscriptions": 1,
        "emailed": 1,
        "notices": 1,
        "failed": 0,
        "not_due": 0,
    }
    assert len(sent) == 1
    assert "Acme Inc" in sent[0]["text"]
    assert "Texas Co" not in sent[0]["text"]  # state filter excluded it


def test_digest_advances_watermark_no_resend(db, sent):
    _sub(db, email="me@example.com")
    _notice(db, employer="Acme Inc", scraped_at=EPOCH + timedelta(days=1))
    db.commit()

    run_digest(db, EPOCH + timedelta(days=2))
    assert len(sent) == 1
    # Second run with no newer notices sends nothing.
    summary = run_digest(db, EPOCH + timedelta(days=3))
    assert summary["emailed"] == 0
    assert len(sent) == 1


def test_digest_skips_backfilled_historical_notices(db, sent):
    # A backfill scrapes old filings now: fresh scraped_at, old notice_date.
    now = EPOCH + timedelta(days=2)
    _sub(db, email="me@example.com")
    _notice(db, employer="Recent Co", scraped_at=EPOCH + timedelta(days=1),
            notice_date=(now - timedelta(days=30)).date())
    _notice(db, employer="Ancient Co", scraped_at=EPOCH + timedelta(days=1),
            notice_date=(now - timedelta(days=730)).date())
    db.commit()

    summary = run_digest(db, now)
    assert summary["notices"] == 1
    assert "Recent Co" in sent[0]["text"]
    assert "Ancient Co" not in sent[0]["text"]


def test_digest_sends_nothing_when_only_historical_notices(db, sent):
    now = EPOCH + timedelta(days=2)
    _sub(db, email="me@example.com")
    _notice(db, employer="Ancient Co", scraped_at=EPOCH + timedelta(days=1),
            notice_date=(now - timedelta(days=200)).date())
    db.commit()

    summary = run_digest(db, now)
    assert summary["emailed"] == 0
    assert sent == []


def test_digest_skips_unconfirmed_and_superseded(db, sent):
    _sub(db, email="unconfirmed@example.com", confirmed=False, suffix="unconf")
    _sub(db, email="confirmed@example.com", confirmed=True, suffix="conf")
    _notice(db, employer="Active Co", scraped_at=EPOCH + timedelta(days=1))
    sup = _notice(db, employer="Old Co", scraped_at=EPOCH + timedelta(days=1),
                  notice_id="sup1")
    sup.is_superseded = True
    db.commit()

    summary = run_digest(db, EPOCH + timedelta(days=2))
    assert summary["emailed"] == 1  # only the confirmed subscriber
    assert sent[0]["to"] == "confirmed@example.com"
    assert "Active Co" in sent[0]["text"]
    assert "Old Co" not in sent[0]["text"]


def test_digest_html_escapes_untrusted_fields(db):
    # Scraped employer names and user-supplied filter text must not become
    # live markup in the HTML alternative.
    sub = _sub(db, email="me@example.com", employer_query="<b>Evil & Co</b>")
    notice = _notice(
        db, employer="<img src=x onerror=alert(1)> & Sons",
        scraped_at=EPOCH + timedelta(days=1), notice_id="esc1",
    )

    _subject, text, html = render_digest(sub, [notice])
    assert "<img src=x" not in html  # the payload stays text (the brand mark is our own img)
    assert "&lt;img src=x onerror=alert(1)&gt; &amp; Sons" in html
    assert "&lt;b&gt;Evil &amp; Co&lt;/b&gt;" in html
    # The plain-text alternative is not HTML and stays raw.
    assert "<img src=x onerror=alert(1)> & Sons" in text


def test_digest_isolates_send_failures(db, monkeypatch):
    _sub(db, email="good1@example.com", suffix="g1")
    _sub(db, email="bad@example.com", suffix="bad")
    _sub(db, email="good2@example.com", suffix="g2")
    _notice(db, employer="Acme Inc", scraped_at=EPOCH + timedelta(days=1))
    db.commit()

    calls: list[str] = []

    def _flaky(to, subject, text_body, html_body=None, **kwargs):
        calls.append(to)
        if to == "bad@example.com":
            raise RuntimeError("smtp boom")

    monkeypatch.setattr("warn_v2.notifications.digest.send_email", _flaky)
    summary = run_digest(db, EPOCH + timedelta(days=2))
    assert summary["emailed"] == 2
    assert summary["failed"] == 1
    assert set(calls) == {"good1@example.com", "bad@example.com", "good2@example.com"}
    # The good subscribers' watermarks advanced; the failed one's did not.
    # (SQLite returns naive datetimes, so compare tz-stripped.)
    bad = db.scalar(select(Subscription).where(Subscription.email == "bad@example.com"))
    assert bad.last_notified_at.replace(tzinfo=None) == EPOCH.replace(tzinfo=None)


def test_digest_filters_on_size_and_category(db, sent):
    _sub(db, email="big@example.com", min_layoffs=100, suffix="big")
    _sub(db, email="closures@example.com", closure_category="Closure", suffix="clo")
    _notice(db, employer="Big Co", scraped_at=EPOCH + timedelta(days=1),
            notice_id="big1", layoff_count=250, closure_category="Layoff")
    _notice(db, employer="Small Co", scraped_at=EPOCH + timedelta(days=1),
            notice_id="small1", layoff_count=10, closure_category="Closure")
    # No reported headcount: never matches a size threshold (NULL fails >=).
    _notice(db, employer="Unknown Co", scraped_at=EPOCH + timedelta(days=1),
            notice_id="none1", closure_category="Closure")
    db.commit()

    run_digest(db, EPOCH + timedelta(days=2))
    by_to = {m["to"]: m["text"] for m in sent}
    assert "Big Co" in by_to["big@example.com"]
    assert "Small Co" not in by_to["big@example.com"]
    assert "Unknown Co" not in by_to["big@example.com"]
    assert "Small Co" in by_to["closures@example.com"]
    assert "Unknown Co" in by_to["closures@example.com"]
    assert "Big Co" not in by_to["closures@example.com"]


def test_digest_filters_on_subsector(db, sent):
    from warn_v2.db.models import Company

    company = Company(name="Bakery Co", naics_code="311811")
    db.add(company)
    db.flush()
    _sub(db, email="food@example.com", industry="31-33", subsector="311", suffix="food")
    matching = _notice(db, employer="Bakery Co", scraped_at=EPOCH + timedelta(days=1),
                       notice_id="sub1")
    matching.company_id = company.id
    # Same sector, different subsector — excluded by the narrower filter.
    other = Company(name="Chip Co", naics_code="334413")
    db.add(other)
    db.flush()
    off = _notice(db, employer="Chip Co", scraped_at=EPOCH + timedelta(days=1),
                  notice_id="sub2")
    off.company_id = other.id
    db.commit()

    run_digest(db, EPOCH + timedelta(days=2))
    assert "Bakery Co" in sent[0]["text"]
    assert "Chip Co" not in sent[0]["text"]


def test_weekly_subscription_waits_a_week(db, sent):
    _sub(db, email="weekly@example.com", frequency="weekly", suffix="wk")
    _notice(db, employer="Acme Inc", scraped_at=EPOCH + timedelta(days=1))
    db.commit()

    summary = run_digest(db, EPOCH + timedelta(days=2))
    assert (summary["emailed"], summary["not_due"]) == (0, 1)
    assert sent == []

    summary = run_digest(db, EPOCH + timedelta(days=8))
    assert (summary["emailed"], summary["not_due"]) == (1, 0)
    assert "Acme Inc" in sent[0]["text"]


# --- rich HTML rendering ----------------------------------------------------

def test_digest_cta_deep_links_filters(db):
    sub = _sub(db, email="me@example.com", state="CA", industry="31-33",
               employer_query="acme co", subsector="311", min_layoffs=100,
               closure_category="Closure")
    notice = _notice(db, state="CA", scraped_at=EPOCH + timedelta(days=1))

    _subject, _text, html = render_digest(sub, [notice])
    assert "/notices?" in html
    assert "state=CA" in html
    assert "industry=31-33" in html
    assert "employer=acme+co" in html
    # Every filter has to travel, or "View all matching notices" shows a wider
    # list than the alert the reader subscribed to.
    assert "subsector=311" in html
    assert "min_layoffs=100" in html
    assert "closure_category=Closure" in html

    plain = _sub(db, email="all@example.com", suffix="all")
    _subject, _text, html = render_digest(plain, [notice])
    # No filters → bare list link (the URL lands in an escaped href).
    assert "/notices?" not in html


def test_digest_summary_and_rows(db):
    sub = _sub(db, email="me@example.com")
    counted = _notice(db, employer="Acme Inc", state="CA",
                      scraped_at=EPOCH + timedelta(days=1), notice_id="rich1",
                      notice_date=datetime(2026, 6, 3, tzinfo=UTC).date(),
                      layoff_count=250, closure_category="Closure")
    # No date, count, or category — those fragments must be omitted entirely.
    bare = _notice(db, employer="Mystery Co", state="CA",
                   scraped_at=EPOCH + timedelta(days=1), notice_id="rich2")

    _subject, _text, html = render_digest(sub, [counted, bare])
    assert "2 new layoff notices" in html
    assert "250 workers affected" in html
    assert "California" in html  # full state name, not the code
    assert "Jun 3, 2026" in html
    assert "CLOSURE" in html  # category badge
    assert f"/notices/{counted.notice_id}" in html
    assert f"/notices/{bare.notice_id}" in html
    assert "None" not in html  # missing fields are omitted, not rendered


def test_digest_scope_label_and_manage_link(db):
    sub = _sub(db, email="me@example.com", state="CA", subsector="311",
               min_layoffs=100, closure_category="Closure")
    notice = _notice(db, state="CA", scraped_at=EPOCH + timedelta(days=1))

    subject, text, html = render_digest(sub, [notice])
    assert "California, Food Manufacturing, closures, 100+ affected" in subject
    # The management link uses manage_token, never the unsubscribe token that
    # mail providers fetch on their own.
    assert f"/alerts?token={sub.manage_token}" in html
    assert f"/alerts?token={sub.manage_token}" in text
    assert f"/alerts?token={sub.unsubscribe_token}" not in html


def test_digest_truncation_note_only_at_cap(db):
    from warn_v2.notifications.digest import _MAX_PER_DIGEST

    sub = _sub(db, email="me@example.com")
    notices = [
        _notice(db, employer=f"Co {i}", scraped_at=EPOCH + timedelta(days=1),
                notice_id=f"cap{i}")
        for i in range(_MAX_PER_DIGEST)
    ]

    _subject, _text, html = render_digest(sub, notices)
    assert "there may be more" in html
    _subject, _text, html = render_digest(sub, notices[:-1])
    assert "there may be more" not in html


def test_fmt_date_windows_safe():
    from datetime import date

    from warn_v2.notifications.templates import fmt_date

    assert fmt_date(date(2026, 6, 3)) == "Jun 3, 2026"  # no leading zero
    assert fmt_date(None) == ""


def test_send_email_sets_list_unsubscribe_headers():
    from warn_v2.notifications.email import _build_message

    msg = _build_message("from@x.com", "to@x.com", "s", "t", "<p>h</p>",
                         "https://x.com/unsub?token=abc")
    assert msg["List-Unsubscribe"] == "<https://x.com/unsub?token=abc>"
    assert msg["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"

    plain = _build_message("from@x.com", "to@x.com", "s", "t")
    assert "List-Unsubscribe" not in plain
    assert "List-Unsubscribe-Post" not in plain


def test_one_click_unsubscribe_post(api_client, db, sent):
    api_client.post("/api/subscriptions", json={"email": "me@example.com"})
    db.commit()
    sub = db.scalar(select(Subscription))

    resp = api_client.post(f"/api/subscriptions/unsubscribe?token={sub.unsubscribe_token}")
    assert resp.status_code == 200
    assert db.scalar(select(Subscription)) is None
    # Bad tokens still 200 so validity doesn't leak.
    assert api_client.post("/api/subscriptions/unsubscribe?token=nope").status_code == 200


def test_confirmation_email_uses_shell(api_client, db, sent):
    api_client.post("/api/subscriptions", json={"email": "me@example.com"})
    db.commit()
    sub = db.scalar(select(Subscription))

    html = sent[0]["html"]
    assert "Layoff notices" in html  # brand wordmark header
    confirm_url = f"/api/subscriptions/confirm?token={sub.confirm_token}"
    assert f'href="{site_base_url()}{confirm_url}"' in html


def test_write_preview_html(db):
    """Env-gated: WRITE_EMAIL_PREVIEW=<dir> pytest -k preview → digest_preview.html."""
    import os

    out_dir = os.environ.get("WRITE_EMAIL_PREVIEW")
    if not out_dir:
        pytest.skip("set WRITE_EMAIL_PREVIEW=<dir> to write the preview file")

    from pathlib import Path

    sub = _sub(db, email="preview@example.com", state="CA")
    samples = [
        _notice(db, employer="Acme Manufacturing LLC", state="CA",
                scraped_at=EPOCH, notice_id="pv1",
                notice_date=datetime(2026, 6, 30, tzinfo=UTC).date(),
                layoff_count=1250, closure_category="Closure"),
        _notice(db, employer="Globex & Sons", state="CA", scraped_at=EPOCH,
                notice_id="pv2", notice_date=datetime(2026, 6, 28, tzinfo=UTC).date(),
                layoff_count=87, closure_category="Layoff"),
        _notice(db, employer="Initech (Regional HQ)", state="CA", scraped_at=EPOCH,
                notice_id="pv3", layoff_count=460),
        _notice(db, employer="Undated Widgets Inc", state="CA", scraped_at=EPOCH,
                notice_id="pv4", closure_category="Layoff"),
        _notice(db, employer="Tiny Startup <html> Test & Co", state="CA",
                scraped_at=EPOCH, notice_id="pv5",
                notice_date=datetime(2026, 6, 25, tzinfo=UTC).date()),
    ]
    _subject, _text, html = render_digest(sub, samples)
    out = Path(out_dir) / "digest_preview.html"
    out.write_text(html, encoding="utf-8")


def test_email_not_configured_surfaces_503(api_client, db, monkeypatch):
    from warn_v2.notifications.email import EmailNotConfigured

    def _raise(*a, **k):
        raise EmailNotConfigured("nope")

    monkeypatch.setattr("warn_v2.api.routes.subscriptions.send_email", _raise)
    resp = api_client.post("/api/subscriptions", json={"email": "me@example.com"})
    assert resp.status_code == 503
    db.rollback()
    assert db.scalar(select(Subscription)) is None  # rolled back, no orphan row


def test_digest_badges_only_closures_and_non_warn(db):
    """Like the site, plain layoffs are unbadged; Closure and Non-WARN are."""
    sub = _sub(db, email="badges@example.com")
    notices = [
        _notice(db, employer="Closing Co", notice_id="b1", closure_category="Closure"),
        _notice(db, employer="Event Co", notice_id="b2", closure_category="Non-WARN"),
        _notice(db, employer="Layoff Co", notice_id="b3", closure_category="Layoff"),
        _notice(db, employer="Zero Co", notice_id="b4", layoff_count=0),
    ]
    _subject, _text, html = render_digest(sub, notices)
    assert "CLOSURE" in html
    assert "NON-WARN" in html
    assert "LAYOFF" not in html
    # A reported zero is a figure, not a blank.
    assert ">0</span><br>" in html


# --- high-impact (share of jobs in the county) --------------------------------------

DAY = timedelta(days=1)


@pytest.fixture()
def doubted(monkeypatch) -> set[str]:
    """Notice ids whose county can't be verified; every other one can."""
    ids: set[str] = set()
    monkeypatch.setattr(
        "warn_v2.notifications.digest.share_doubt",
        lambda db, n: "county not verified" if n.notice_id in ids else None,
    )
    return ids


def _impact(db, nid, pct, state="NE", at=EPOCH + DAY, **kw):
    """A notice affecting ``pct`` percent of a 10,000-job county."""
    return _notice(db, employer=f"Co {nid}", state=state, scraped_at=at, notice_id=nid,
                   layoff_count=int(pct * 100), county_employment=10_000,
                   county_employment_year=2025, **kw)


def test_high_impact_alert_filters_on_share_and_state(db, sent, doubted):
    _sub(db, email="us@example.com", min_county_pct=1.0)
    _sub(db, email="ne@example.com", min_county_pct=1.0, state="NE")
    _impact(db, "ne-big", 3.6)
    _impact(db, "ne-small", 0.5)
    _impact(db, "ks-big", 2, state="KS")
    _notice(db, employer="No County Co", state="NE", scraped_at=EPOCH + DAY, layoff_count=5_000)
    db.commit()

    run_digest(db, EPOCH + 2 * DAY)
    by_to = {m["to"]: m for m in sent}
    us, ne = by_to["us@example.com"], by_to["ne@example.com"]
    assert "Co ne-big" in us["text"] and "Co ks-big" in us["text"]
    assert "Co ne-big" in ne["text"] and "Co ks-big" not in ne["text"]
    for mail in (us, ne):
        assert "Co ne-small" not in mail["text"] and "No County Co" not in mail["text"]
        assert "(360 affected, 3.6% of jobs in the county)" in mail["text"]
        assert "3.6% of jobs in the county" in mail["html"]
    assert "Nebraska, 1%+ of jobs in the county" in ne["subject"]
    assert "min_county_pct=1" in ne["html"]  # "View all matching notices"


def test_unverified_share_is_labelled_or_dropped_when_implausible(db, sent, doubted):
    doubted |= {"doubt", "wild"}
    _sub(db, email="impact@example.com", min_county_pct=1.0)
    _sub(db, email="all@example.com")
    _impact(db, "doubt", 5)
    _impact(db, "wild", 58.8)
    _impact(db, "real", 30)
    db.commit()

    run_digest(db, EPOCH + 2 * DAY)
    text = {m["to"]: m["text"] for m in sent}
    assert "5.0% of jobs in the county, county not confirmed" in text["impact@example.com"]
    assert "30.0% of jobs in the county)" in text["impact@example.com"]
    assert "Co wild" not in text["impact@example.com"]
    # An ordinary alert still lists the notice, just without the figure.
    assert "Co wild" in text["all@example.com"]
    assert "58.8%" not in text["all@example.com"]


def test_high_impact_alert_catches_a_county_that_arrives_late(db, sent, doubted):
    """Geocoding can fill the county after the digest that covered the notice."""
    _sub(db, email="me@example.com", min_county_pct=1.0)
    late = _impact(db, "late", 5)
    late.county_employment = None
    _impact(db, "first", 5)
    db.commit()

    run_digest(db, EPOCH + 2 * DAY)
    assert "Co first" in sent[0]["text"] and "Co late" not in sent[0]["text"]
    late.county_employment = 10_000
    db.commit()
    run_digest(db, EPOCH + 3 * DAY)
    assert "Co late" in sent[1]["text"] and "Co first" not in sent[1]["text"]
    assert run_digest(db, EPOCH + 4 * DAY)["emailed"] == 0
    assert len(db.scalars(select(SubscriptionNotice)).all()) == 2


def test_high_impact_alert_ignores_notices_from_before_it_began(db, sent, doubted):
    _sub(db, email="me@example.com", min_county_pct=1.0)
    _impact(db, "before", 5, at=EPOCH - DAY)
    db.commit()
    assert run_digest(db, EPOCH + DAY)["emailed"] == 0


def test_ordinary_alert_does_not_look_back(db, sent):
    _sub(db, email="me@example.com", last_notified_at=EPOCH + 3 * DAY)
    _notice(db, scraped_at=EPOCH + DAY)
    db.commit()
    assert run_digest(db, EPOCH + 4 * DAY)["emailed"] == 0


def test_narrowing_an_alert_to_high_impact_does_not_resend(db, sent, doubted):
    sub = _sub(db, email="me@example.com")
    _impact(db, "seen", 5)
    db.commit()
    assert run_digest(db, EPOCH + 2 * DAY)["emailed"] == 1
    sub.min_county_pct = 1.0
    db.commit()
    assert run_digest(db, EPOCH + 3 * DAY)["emailed"] == 0
