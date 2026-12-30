"""Tests for the social alert bot (warn_v2.social) and `warn-v2 post-alerts`."""
from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
import respx
from click.testing import CliRunner
from sqlalchemy import select

from warn_v2 import cli
from warn_v2.db.models import Company, Location, Notice, NoticeSocialPost
from warn_v2.social import bluesky, format, run
from warn_v2.social.candidates import ENRICHMENT_WAIT, select_candidates

NOW = datetime(2026, 10, 16, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _no_social_env(monkeypatch: pytest.MonkeyPatch):
    for var in (
        "BLUESKY_HANDLE", "BLUESKY_APP_PASSWORD", "DISCORD_WEBHOOK_URL", "SLACK_WEBHOOK_URL"
    ):
        monkeypatch.delenv(var, raising=False)
    # Rendering the real card is covered in test_og_cards; keep these fast.
    monkeypatch.setattr(run, "notice_card_png", lambda notice: b"png")


def _notice(
    nid: str,
    count: int | None = 500,
    *,
    filed: date = date(2026, 10, 14),
    scraped: datetime = NOW - timedelta(hours=3),
    **kw,
) -> Notice:
    return Notice(
        notice_id=nid,
        state="WA",
        employer=kw.pop("employer", "Acme Corp"),
        notice_date=filed,
        layoff_count=count,
        scraped_at=scraped,
        source_url="https://example.com",
        **kw,
    )


def _ids(db, platform="bluesky", min_layoffs=250, limit=10):
    return [
        n.notice_id
        for n in select_candidates(
            db, now=NOW, platform=platform, min_layoffs=min_layoffs, limit=limit
        )
    ]


# ----- candidate selection -----

def test_candidates_filter_and_order(db):
    db.add_all(
        [
            _notice("big", 1200),
            _notice("mid", 300),
            _notice("small", 100),
            _notice("nocount", None),
            _notice("superseded", 900, is_superseded=True),
            _notice("nonwarn", 900, closure_category="Non-WARN"),
            _notice("stale-scrape", 900, scraped=NOW - timedelta(hours=49)),
            # A backfill: found today, but filed years ago.
            _notice("backfill", 5000, filed=date(2019, 3, 1)),
        ]
    )
    db.commit()
    assert _ids(db) == ["big", "mid"]
    assert _ids(db, limit=1) == ["big"]


def test_candidates_are_per_platform(db):
    db.add(_notice("n1"))
    db.add(NoticeSocialPost(notice_id="n1", platform="bluesky", posted_at=NOW))
    db.commit()
    assert _ids(db, "bluesky") == []
    assert _ids(db, "discord") == ["n1"]


def test_candidates_wait_for_first_enrichment_attempt(db):
    fresh = NOW - timedelta(hours=3)
    db.add_all(
        [
            # Not attempted yet, scraped 3h ago: held for the enricher.
            _notice("held", 900, company=Company(name="Held Co")),
            _notice("missed", 800, company=Company(name="Miss Co", provider_attempted_at=fresh)),
            _notice("hit", 700, company=Company(name="Hit Co", enriched_at=fresh)),
            _notice("nocompany", 600),
            # Never attempted, but past the wait: posted without an industry.
            _notice(
                "waited", 500, company=Company(name="Slow Co"),
                scraped=NOW - ENRICHMENT_WAIT - timedelta(hours=1),
            ),
        ]
    )
    db.commit()
    assert _ids(db) == ["missed", "hit", "nocompany", "waited"]


def test_candidates_skip_the_wait_when_an_industry_is_already_known(db):
    canon = Company(name="Acme Inc", naics_code="493110")
    db.add(canon)
    db.flush()
    db.add_all(
        [
            # The filing itself carried a NAICS code.
            _notice("sourced", 900, company=Company(name="Src Co", naics_code="311999")),
            # A merged name variant, unattempted, whose canonical has a code.
            _notice(
                "variant", 800,
                company=Company(name="Acme - Plant 2", canonical_company_id=canon.id),
            ),
        ]
    )
    db.commit()
    notices = select_candidates(db, now=NOW, platform="bluesky", min_layoffs=250, limit=10)
    assert [n.notice_id for n in notices] == ["sourced", "variant"]
    assert format.industry(notices[1]) == "Warehousing and Storage"


def test_candidates_still_wait_when_the_canonical_label_is_untrusted(db):
    # The canonical's code is a low-confidence guess the post would drop, so it
    # is no reason to skip waiting for the variant's own enrichment attempt.
    canon = Company(name="Acme Inc", naics_code="523991",
                    enrichment_confidence=Decimal("0.90"), enriched_at=NOW)
    db.add(canon)
    db.flush()
    db.add(_notice("variant", 800,
                   company=Company(name="Acme - Plant 2", canonical_company_id=canon.id)))
    db.commit()
    assert _ids(db) == []


# ----- post text -----

def test_render_post_industry_line():
    n = _notice("abc", 1350, closure_category="Layoff")
    n.company = Company(name="Acme", naics_code="493110", naics_desc="General Warehousing")
    lines = format.render_post(n).splitlines()
    assert lines[lines.index("• Action: Mass layoff") + 1] == "• Industry: General Warehousing"

    n.company = Company(name="Acme", naics_code="311999")  # code only: subsector name
    assert "• Industry: Food Manufacturing" in format.render_post(n)

    n.company = Company(name="Acme", naics_code="31")  # sector only
    assert "• Industry: Manufacturing" in format.render_post(n)

    n.company = Company(name="Acme")  # attempted, nothing found
    assert "Industry" not in format.render_post(n)


def test_industry_only_when_trusted():
    n = _notice("abc", 500)

    def label(**kw):
        n.company = Company(name="Acme", naics_code="711110", naics_desc="Theater Companies", **kw)
        return format.industry(n)

    assert label(enrichment_confidence=Decimal("1.00")) == "Theater Companies"
    assert label() == "Theater Companies"  # code from the filing, never enriched
    # A fuzzy match: e.g. a casino show tagged "Grantmaking Foundations".
    assert label(enrichment_confidence=Decimal("0.90")) is None

    n.company = Company(name="Acme", naics_code="999990",
                        naics_desc="Unclassified Establishments",
                        enrichment_confidence=Decimal("1.00"))
    assert format.industry(n) is None


def test_industry_falls_back_to_a_trusted_canonical():
    n = _notice("abc", 500)
    canon = Company(name="Acme Inc", naics_code="493110", naics_desc="General Warehousing",
                    enrichment_confidence=Decimal("1.00"))
    # The variant's own label is a low-confidence guess; the canonical's is exact.
    n.company = Company(name="Acme - Plant 2", naics_code="523991",
                        naics_desc="Trust, Fiduciary, and Custody Activities",
                        enrichment_confidence=Decimal("0.90"))
    n.company.canonical = canon
    assert format.industry(n) == "General Warehousing"


def test_render_post_with_industry_stays_under_limit():
    n = _notice("abc", 1350, employer="Very Long Employer Name " * 20)
    n.company = Company(name="x", naics_code="541611",
                        naics_desc="Administrative Management and General "
                        "Management Consulting Services " * 2)
    text = format.render_post(n, format.BLUESKY_HASHTAGS)
    assert len(text) <= format.MAX_POST_CHARS
    assert "• Industry: Administrative Management" in text


def test_industry_truncation_breaks_on_word_boundary():
    n = _notice("abc", 100)
    long_desc = ("Radio and Television Broadcasting and Wireless "
                 "Communications Equipment Manufacturing")
    n.company = Company(name="x", naics_code="334220", naics_desc=long_desc)
    text = format.render_post(n)
    assert "Communicatio…" not in text
    assert "• Industry: Radio and Television Broadcasting and Wireless…" in text


def test_render_post_format():
    n = _notice("abc", 1350, closure_category="Layoff", effective_date=date(2026, 12, 13))
    n.location = Location(city="Seattle", state="WA")
    text = format.render_post(n)
    assert text.splitlines()[0] == "🚨 WARN notice: Acme Corp (WA)"
    assert "• Workers affected: 1,350" in text
    assert "• Action: Mass layoff" in text
    assert "• Location: Seattle, WA" in text
    assert "• Effective: Dec 13, 2026" in text
    assert text.endswith("https://warnindex.com/notices/abc")


def test_render_post_closure_label():
    text = format.render_post(_notice("abc", 40, closure_category="Closure"))
    assert "• Action: Facility closure" in text


def test_render_post_marks_estimated_effective_date():
    n = _notice("abc", 40, effective_date=date(2027, 2, 14))
    assert "• Effective: Feb 14, 2027\n" in format.render_post(n)
    n.effective_date_estimated = True
    assert "• Effective: Feb 14, 2027 (est.)\n" in format.render_post(n)


def test_render_post_fallbacks():
    text = format.render_post(_notice("abc", None))
    assert "Workers affected: Not published" in text
    assert "Action:" not in text  # uncategorized: no line, never a guessed layoff
    assert "Location: Washington" in text
    assert "Effective: Pending" in text


def test_render_post_truncates_long_employer_to_limit():
    text = format.render_post(_notice("a" * 32, 300, employer="Very Long Employer " * 30))
    assert len(text) <= format.MAX_POST_CHARS
    assert "…" in text.splitlines()[0]
    assert text.endswith("/notices/" + "a" * 32)  # the link survives


# ----- bluesky -----

def test_link_facet_uses_utf8_byte_offsets():
    url = "https://warnindex.com/notices/x"
    text = f"🚨 é\n{url}"
    facet = bluesky.link_facet(text, url)
    raw = text.encode("utf-8")
    start, end = facet["index"]["byteStart"], facet["index"]["byteEnd"]
    assert raw[start:end].decode() == url
    assert start == len("🚨 é\n".encode())


@respx.mock
def test_bluesky_client_logs_in_once_and_posts(monkeypatch):
    monkeypatch.setenv("BLUESKY_HANDLE", "warnindex.bsky.social")
    monkeypatch.setenv("BLUESKY_APP_PASSWORD", "app-pw")
    base = "https://bsky.social/xrpc/"
    login = respx.post(base + "com.atproto.server.createSession").mock(
        return_value=httpx.Response(200, json={"accessJwt": "jwt", "did": "did:plc:x"})
    )
    blob = {"$type": "blob", "ref": {"$link": "b"}, "mimeType": "image/png", "size": 3}
    upload = respx.post(base + "com.atproto.repo.uploadBlob").mock(
        return_value=httpx.Response(200, json={"blob": blob})
    )
    create = respx.post(base + "com.atproto.repo.createRecord").mock(
        return_value=httpx.Response(200, json={"uri": "at://did:plc:x/post/1", "cid": "c"})
    )
    client = bluesky.BlueskyClient(httpx.Client())
    thumb = client.upload_png(b"png")
    url = "https://warnindex.com/notices/n"
    record = bluesky.build_record(f"hi\n{url}", url, "t", "d", thumb, NOW)
    assert client.post(record) == "at://did:plc:x/post/1"

    assert login.call_count == 1
    assert upload.calls[0].request.headers["Authorization"] == "Bearer jwt"
    assert upload.calls[0].request.headers["Content-Type"] == "image/png"
    sent = json.loads(create.calls[0].request.content)
    assert sent["repo"] == "did:plc:x"
    assert sent["record"]["createdAt"] == "2026-10-16T12:00:00Z"
    assert sent["record"]["embed"]["external"]["thumb"] == blob


# ----- run_alerts -----

@respx.mock
def test_run_posts_records_and_does_not_repost(db, monkeypatch):
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://discord.test/hook")
    hook = respx.post("https://discord.test/hook").mock(return_value=httpx.Response(204))
    db.add_all([_notice("n1", 800), _notice("n2", 400)])
    db.commit()

    kw = dict(now=NOW, platforms=["discord"], min_layoffs=250, max_posts=5, dry_run=False)
    assert run.run_alerts(db, http=httpx.Client(), **kw) == {"discord": 2}
    assert json.loads(hook.calls[0].request.content)["content"].startswith("🚨")
    rows = db.scalars(select(NoticeSocialPost).order_by(NoticeSocialPost.notice_id)).all()
    assert [(r.notice_id, r.platform) for r in rows] == [("n1", "discord"), ("n2", "discord")]

    assert run.run_alerts(db, http=httpx.Client(), **kw) == {"discord": 0}
    assert hook.call_count == 2


@respx.mock
@pytest.mark.parametrize("verified", [True, False])
def test_run_posts_the_county_share_only_when_verified(db, monkeypatch, verified):
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://discord.test/hook")
    monkeypatch.setattr(run, "postable_share", lambda db, notice: 3.0 if verified else None)
    hook = respx.post("https://discord.test/hook").mock(return_value=httpx.Response(204))
    db.add(_notice("n1", 300))
    db.commit()
    run.run_alerts(
        db, now=NOW, platforms=["discord"], min_layoffs=250, max_posts=5, dry_run=False,
        http=httpx.Client(),
    )
    text = json.loads(hook.calls[0].request.content)["content"]
    assert ("Share of jobs in the county: 3.0%" in text) is verified


@respx.mock
def test_run_stops_platform_on_first_failure(db, monkeypatch):
    monkeypatch.setenv("SLACK_WEBHOOK_URL", "https://slack.test/hook")
    hook = respx.post("https://slack.test/hook").mock(return_value=httpx.Response(500))
    db.add_all([_notice("n1", 800), _notice("n2", 400)])
    db.commit()
    summary = run.run_alerts(
        db, now=NOW, platforms=["slack"], min_layoffs=250, max_posts=5, dry_run=False,
        http=httpx.Client(),
    )
    assert summary == {"slack": 0}
    assert hook.call_count == 1
    assert db.scalars(select(NoticeSocialPost)).all() == []


@respx.mock
def test_run_skips_a_rejected_notice_and_keeps_going(db, monkeypatch, caplog):
    secret = "https://discord.test/api/webhooks/1/SECRET-TOKEN"
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", secret)
    # The first (largest) notice's post is rejected; the next one goes out.
    hook = respx.post(secret).mock(
        side_effect=[httpx.Response(400), httpx.Response(204)]
    )
    db.add_all([_notice("n1", 800), _notice("n2", 400)])
    db.commit()
    summary = run.run_alerts(
        db, now=NOW, platforms=["discord"], min_layoffs=250, max_posts=5, dry_run=False,
        http=httpx.Client(),
    )
    assert summary == {"discord": 1} and hook.call_count == 2
    assert [r.notice_id for r in db.scalars(select(NoticeSocialPost))] == ["n2"]
    assert "SECRET-TOKEN" not in caplog.text  # the webhook URL is the credential
    assert "rejected n1 (HTTP 400)" in caplog.text


def test_run_skips_unconfigured_platforms(db):
    db.add(_notice("n1"))
    db.commit()
    summary = run.run_alerts(
        db, now=NOW, platforms=["bluesky"], min_layoffs=250, max_posts=5, dry_run=False
    )
    assert summary == {"bluesky": 0}


# ----- CLI -----

def test_cli_dry_run_writes_nothing(db, monkeypatch):
    monkeypatch.setattr(run, "select_candidates", lambda *a, **kw: [_notice("n1")])
    result = CliRunner().invoke(cli.main, ["post-alerts", "--dry-run", "--platform", "bluesky"])
    assert result.exit_code == 0, result.output
    assert "bluesky=1 (dry run)" in result.output
    assert db.scalars(select(NoticeSocialPost)).all() == []


def test_cli_rejects_unknown_platform():
    result = CliRunner().invoke(cli.main, ["post-alerts", "--platform", "myspace"])
    assert result.exit_code != 0
    assert "unknown platform" in result.output


# ----- hashtags -----

def test_render_post_hashtags_sit_above_the_link():
    n = _notice("abc", 1350)
    text = format.render_post(n, format.BLUESKY_HASHTAGS)
    lines = text.splitlines()
    assert lines[-2] == "#layoffs #WARNAct"
    assert lines[-1] == "https://warnindex.com/notices/abc"
    assert "#" not in format.render_post(n)  # webhooks get no hashtags


def test_render_post_with_hashtags_stays_under_limit():
    n = _notice("a" * 32, 300, employer="Very Long Employer " * 30)
    text = format.render_post(n, format.BLUESKY_HASHTAGS)
    assert len(text) <= format.MAX_POST_CHARS
    assert text.endswith("/notices/" + "a" * 32)
    assert "#layoffs #WARNAct" in text


def test_build_record_marks_hashtags_with_tag_facets():
    n = _notice("abc", 1350, employer="Store #layoffsville")
    url = "https://warnindex.com/notices/abc"
    text = format.render_post(n, format.BLUESKY_HASHTAGS)
    record = bluesky.build_record(text, url, "t", "d", None, NOW)
    raw = text.encode("utf-8")
    tags = [f for f in record["facets"]
            if f["features"][0]["$type"] == "app.bsky.richtext.facet#tag"]
    assert [f["features"][0]["tag"] for f in tags] == ["layoffs", "WARNAct"]
    tag_line_start = len(text[: text.rindex("#layoffs #WARNAct")].encode("utf-8"))
    for f in tags:
        s, e = f["index"]["byteStart"], f["index"]["byteEnd"]
        assert s >= tag_line_start  # never inside the employer name
        assert raw[s:e].decode() == "#" + f["features"][0]["tag"]
    assert record["facets"][-1]["features"][0]["$type"] == "app.bsky.richtext.facet#link"
