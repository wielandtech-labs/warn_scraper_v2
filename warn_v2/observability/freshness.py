"""Stale-scraper detection: statistical silence and source drift.

A scraper that reads the wrong source never fails: it keeps reporting ``ok`` or
``not_modified`` while the state publishes elsewhere (2026-12-12: KY, RI, IL,
NM, MI and WI froze for 3-8 weeks this way). Two complementary signals catch it:

**Silence** (high-volume states). ``last_new_seen`` is the newest ``scraped_at``
among non-superseded notices dated within the past 365 days. ``scraped_at`` is
set on insert only (``warn_v2.pipeline.storage`` never updates it on conflict),
so it is first-seen time: NY's posting lag doesn't matter, and a backfill of
old years can't reset it. The baseline ``n`` counts notices dated in the 365
days *before the state's newest notice_date*, so a frozen stretch doesn't
shrink its own baseline. Treating arrivals as Poisson with rate
``min(n, 104)/365`` per day, ``p_silence = exp(-rate * age_days)`` is the
probability of seeing no new notice for that long by chance; ``silent`` is
``p_silence < 0.01``. Low-volume states (n < ~10) essentially never trip it.
The cap is there because notices arrive in batches: see
``MAX_POSTINGS_PER_YEAR``.

**Drift** (any state, including low-volume ones). ``check_sources`` fetches each
state's human landing page after the nightly scrape and stores its final URL
(after redirects) and its sorted set of data-file links in ``source_checks``.
When either changes, ``changed_at`` is stamped and ``added_links`` records what
appeared. ``drift`` means the page changed after we last gained a notice and at
least 36h ago, so a nightly scrape has had its chance to pick the change up.
Link sets also change legitimately (a new monthly file), so drift is an input
for the heal agent, not an alert.

Both feed ``/api/freshness``, ``warn-v2 freshness`` and the Prometheus
collector.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from urllib.parse import parse_qsl, urldefrag, urlencode, urljoin, urlparse

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.orm import Session

from warn_v2.db.models import Notice, SourceCheck

log = logging.getLogger(__name__)

BASELINE_DAYS = 365
# Heal-targeting threshold. The WarnStateSilent alert uses a stricter 0.001.
SILENCE_THRESHOLD = 0.01
# Notices are not independent arrivals: a state posts them in batches. CA files
# ~1,480 a year but posts about twice a week, so at the raw rate (4 a day) two
# quiet days looked impossible and it paged between ordinary postings
# (2026-12-26). No state is assumed to post more than twice a week, which puts
# the 0.01 threshold at no less than 16 quiet days and the alert's 0.001 at 24.
# A fixed cap, not a per-state count of distinct scraped_at days: bulk loads and
# past freezes collapse that history (KY had 2 such days in the 111 before it
# froze), so the measured rate would have missed the freezes this is here for.
MAX_POSTINGS_PER_YEAR = 104
# A page change counts as drift once a nightly scrape has had a chance at it.
DRIFT_SETTLE = timedelta(hours=36)
# check-sources runs right after scrape-all, so a new file ingested the same
# night lands minutes *before* its page change is stamped. A new notice this
# close to the change counts as the scraper having picked it up.
SAME_RUN_SLACK = timedelta(hours=12)
# The old heal-scraper rule, kept for low-volume states the Poisson test can't
# resolve: flag after max(60d, 3x the typical gap).
GAP_FLOOR_DAYS = 60
GAP_MULTIPLE = 3
# Cache-busting query params, ignored when comparing link sets.
_VOLATILE_PARAMS = frozenset({"v", "ver", "version", "_", "t", "ts", "timestamp", "cb", "rev"})
# compute_freshness inputs change once a night; Prometheus and the API poll.
_CACHE_TTL = timedelta(minutes=5)
DATA_EXTENSIONS = (".pdf", ".xlsx", ".xls", ".csv")
FETCH_TIMEOUT = 30.0
FETCH_WORKERS = 6
# Several state WAFs reject non-browser clients (see nm.py, ms.py).
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
_ERROR_MAX = 500  # stored; the public API truncates further


# --------------------------------------------------------------------------
# Silence + drift computation (DB reads only, no network)
# --------------------------------------------------------------------------


@dataclass(slots=True)
class StateFreshness:
    state: str
    newest_notice_date: date | None
    last_new_seen: datetime | None
    age_days: float | None
    baseline_n: int
    p_silence: float
    silent: bool
    source_changed_at: datetime | None = None
    source_final_url: str | None = None
    added_links: list[str] = field(default_factory=list)
    last_check_error: str | None = None
    drift: bool = False

    @property
    def flagged(self) -> bool:
        return self.silent or self.drift

    def to_dict(self, error_max: int | None = None) -> dict[str, Any]:
        err = self.last_check_error
        if err is not None and error_max is not None and len(err) > error_max:
            err = err[: error_max - 1] + "…"
        return {
            "state": self.state,
            "newest_notice_date": _iso(self.newest_notice_date),
            "last_new_seen": _iso(self.last_new_seen),
            "age_days": None if self.age_days is None else round(self.age_days, 1),
            "baseline_n": self.baseline_n,
            "p_silence": self.p_silence,
            "silent": self.silent,
            "source_changed_at": _iso(self.source_changed_at),
            "source_final_url": self.source_final_url,
            "added_links": self.added_links,
            "last_check_error": err,
            "drift": self.drift,
        }


def _iso(v: date | datetime | None) -> str | None:
    return None if v is None else v.isoformat()


def _utc(ts: datetime | None) -> datetime | None:
    # Postgres returns tz-aware datetimes; SQLite returns naive UTC ones.
    if ts is None or ts.tzinfo is not None:
        return ts
    return ts.replace(tzinfo=UTC)


def silence_probability(baseline_n: int, age_days: float) -> float:
    """Poisson P(no posting in ``age_days``) for a state with ``baseline_n``
    notices per year, assuming at most ``MAX_POSTINGS_PER_YEAR`` postings."""
    postings = min(baseline_n, MAX_POSTINGS_PER_YEAR)
    return math.exp(-(postings / BASELINE_DAYS) * max(age_days, 0.0))


def _past_gap_floor(baseline_n: int, age_days: float | None) -> bool:
    if age_days is None:
        return False
    return age_days > max(GAP_FLOOR_DAYS, GAP_MULTIPLE * BASELINE_DAYS / max(baseline_n, 1))


def is_drift(
    changed_at: datetime | None, last_new_seen: datetime | None, now: datetime
) -> bool:
    if changed_at is None:
        return False
    if last_new_seen is not None and changed_at - SAME_RUN_SLACK <= last_new_seen:
        return False
    return now - changed_at > DRIFT_SETTLE


_cache: tuple[datetime, list[StateFreshness]] | None = None


def cached_freshness(session: Session) -> list[StateFreshness]:
    """compute_freshness, memoized for a few minutes (Prometheus + public API)."""
    global _cache
    now = datetime.now(UTC)
    if _cache is None or now - _cache[0] > _CACHE_TTL:
        _cache = (now, compute_freshness(session, now))
    return _cache[1]


def compute_freshness(session: Session, now: datetime | None = None) -> list[StateFreshness]:
    """Per-state silence/drift records, flagged states first.

    Three queries regardless of state count: one grouped pass over notices for
    newest date + first-seen time, one grouped count for the baselines, and
    the (one row per state) source_checks table.
    """
    now = now or datetime.now(UTC)
    year_ago = now.date() - timedelta(days=BASELINE_DAYS)
    live = Notice.is_superseded.is_(False)

    rows = session.execute(
        select(
            Notice.state,
            func.max(Notice.notice_date),
            func.max(case((Notice.notice_date >= year_ago, Notice.scraped_at))),
        )
        .where(live)
        .group_by(Notice.state)
    ).all()
    newest: dict[str, date | None] = {}
    seen: dict[str, datetime | None] = {}
    for state, nd, sa in rows:
        newest[state] = nd
        seen[state] = _utc(sa)

    # Anchor each baseline on the newest notice_date, clamped to today so one
    # future-dated typo can't slide the window past every real notice.
    anchor = {st: min(nd, now.date()) for st, nd in newest.items() if nd is not None}
    windows = [
        and_(
            Notice.state == state,
            Notice.notice_date >= nd - timedelta(days=BASELINE_DAYS),
            Notice.notice_date < nd,
        )
        for state, nd in anchor.items()
    ]
    baseline: dict[str, int] = {}
    if windows:
        baseline = dict(
            session.execute(
                select(Notice.state, func.count())
                .where(live, or_(*windows))
                .group_by(Notice.state)
            ).all()
        )

    checks = {c.state: c for c in session.scalars(select(SourceCheck))}

    out: list[StateFreshness] = []
    for state in sorted(set(newest) | set(checks)):
        nd = newest.get(state)
        last_seen = seen.get(state)
        if last_seen is None and nd is not None:
            # Nothing dated within a year: fall back to the newest notice date.
            last_seen = datetime.combine(nd, time.min, tzinfo=UTC)
        age = None if last_seen is None else max((now - last_seen).total_seconds(), 0) / 86400
        n = int(baseline.get(state, 0))
        p = 1.0 if age is None else silence_probability(n, age)
        rec = StateFreshness(
            state=state,
            newest_notice_date=nd,
            last_new_seen=last_seen,
            age_days=age,
            baseline_n=n,
            p_silence=p,
            silent=p < SILENCE_THRESHOLD or _past_gap_floor(n, age),
        )
        check = checks.get(state)
        if check is not None:
            rec.source_changed_at = _utc(check.changed_at)
            rec.source_final_url = check.final_url
            rec.added_links = json.loads(check.added_links) if check.added_links else []
            rec.last_check_error = check.last_error
            rec.drift = is_drift(rec.source_changed_at, last_seen, now)
        out.append(rec)

    out.sort(key=lambda r: (not r.flagged, r.p_silence, r.state))
    return out


# --------------------------------------------------------------------------
# Source checks (network fetch, then pure extraction + diff)
# --------------------------------------------------------------------------


@dataclass(slots=True)
class PageSnapshot:
    final_url: str
    links: list[str]


def landing_url_for(scraper: Any) -> str:
    """The human landing page to watch: ``landing_url`` if the scraper sets one
    (its ``source_url`` is a data file or API), else ``source_url``."""
    # Read the class attribute: several fetch()es reassign self.source_url to
    # the file they found (NM, NC, DC, LA, TX), which would make the watched
    # page depend on that night's scrape.
    return (
        getattr(scraper, "landing_url", None)
        or getattr(type(scraper), "source_url", None)
        or scraper.source_url
    )


def extract_data_links(html: str, base_url: str) -> list[str]:
    """Sorted, de-duplicated absolute URLs of data files linked from ``html``.

    A data file is a link whose URL *path* ends in .pdf/.xlsx/.xls/.csv, or
    that passes such a path in a query parameter (a document-viewer link).
    Query strings are kept (and compared); fragments are dropped.
    """
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "lxml")
    base_tag = soup.find("base", href=True)
    base = urljoin(base_url, str(base_tag["href"]).strip()) if base_tag else base_url
    out: set[str] = set()
    for tag in soup.find_all(["a", "area"], href=True):
        href = str(tag["href"]).strip()
        if not href or href.lower().startswith(("javascript:", "mailto:", "tel:")):
            continue
        url = urldefrag(urljoin(base, href)).url
        if _is_data_url(url):
            out.add(_strip_volatile(url))
    return sorted(out)


def _strip_volatile(url: str) -> str:
    parts = urlparse(url)
    if not parts.query:
        return url
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    kept = [(k, v) for k, v in pairs if k.lower() not in _VOLATILE_PARAMS]
    if len(kept) == len(pairs):
        return url  # leave the original encoding alone
    return parts._replace(query=urlencode(kept)).geturl()


def _is_data_url(url: str) -> bool:
    parts = urlparse(url)
    if parts.path.lower().endswith(DATA_EXTENSIONS):
        return True
    # Document viewers wrap the file in a query parameter: IL's SharePoint
    # archive links WopiFrame.aspx?SourceUrl=/.../Nov_2026_Monthly_WARN_Report.xlsx.
    return any(
        urlparse(v).path.lower().endswith(DATA_EXTENSIONS)
        for _, v in parse_qsl(parts.query)
    )


def fetch_landing(url: str) -> PageSnapshot:
    """GET ``url`` (following redirects) and extract its data links.

    Raises on transport errors and any status other than 200 (a 202 is a WAF
    challenge page, not the landing page).
    """
    import httpx

    with httpx.stream(
        "GET",
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "text/html,*/*;q=0.8"},
        timeout=FETCH_TIMEOUT,
        follow_redirects=True,
    ) as r:
        if r.status_code != 200:
            raise RuntimeError(f"HTTP {r.status_code} from {r.url}")
        final = str(r.url)
        if "html" not in r.headers.get("content-type", "").lower():
            # A data file (ND/LA PDF, TX xlsx): only a redirect is visible.
            return PageSnapshot(final_url=final, links=[])
        r.read()
        return PageSnapshot(final_url=final, links=extract_data_links(r.text, final))


def _links_hash(links: list[str]) -> str:
    return hashlib.sha256("\n".join(links).encode()).hexdigest()


def apply_check(
    row: SourceCheck | None,
    state: str,
    landing_url: str,
    snapshot: PageSnapshot | None,
    error: str | None,
    now: datetime,
) -> SourceCheck:
    """Fold one check result into the state's stored snapshot.

    - fetch failed (``error``): record it, keep everything else;
    - no stored snapshot yet, or the watched ``landing_url`` itself changed
      (our config, e.g. a year-templated URL): store a baseline, not a change;
    - final URL or link set differs: stamp ``changed_at`` and record the links
      that appeared since the previous snapshot.

    A page that suddenly has no data links where it had some is treated as a
    failed fetch: that is what bot-challenge and error pages served with a 200
    look like, and recording it would flap ``changed_at``.
    """
    if row is None:
        row = SourceCheck(state=state, landing_url=landing_url, checked_at=now)
    row.checked_at = now
    prev_links: list[str] = json.loads(row.links) if row.links else []

    if error is None and snapshot is not None and not snapshot.links and prev_links:
        error = f"page has no data links (was {len(prev_links)}); bot challenge or outage?"
    if error is not None or snapshot is None:
        row.last_error = (error or "no snapshot")[:_ERROR_MAX]
        return row

    new_hash = _links_hash(snapshot.links)
    if row.links_hash is None or row.landing_url != landing_url:
        row.changed_at = None
        row.added_links = None
    elif row.final_url != snapshot.final_url or row.links_hash != new_hash:
        row.changed_at = now
        prev = set(prev_links)
        row.added_links = json.dumps([u for u in snapshot.links if u not in prev])
    row.landing_url = landing_url
    row.final_url = snapshot.final_url
    row.links = json.dumps(snapshot.links)
    row.links_hash = new_hash
    row.last_error = None
    return row


def check_sources(
    session: Session,
    states: Iterable[str] | None = None,
    fetch: Callable[[str], PageSnapshot] = fetch_landing,
    now: datetime | None = None,
) -> list[SourceCheck]:
    """Check each state's landing page and update ``source_checks``.

    Fetches run concurrently (a few at a time); DB writes are sequential.
    Per-state failures are recorded in ``last_error`` and never raised.
    """
    from warn_v2.scrapers.registry import all_states, get_scraper

    now = now or datetime.now(UTC)
    targets = [s.upper() for s in states] if states else all_states()
    urls = {s: landing_url_for(get_scraper(s)) for s in targets}

    def _one(state: str) -> tuple[str, PageSnapshot | None, str | None]:
        try:
            return state, fetch(urls[state]), None
        except Exception as e:  # any failure just leaves the state unchecked
            return state, None, f"{type(e).__name__}: {e}"

    with ThreadPoolExecutor(max_workers=FETCH_WORKERS) as pool:
        results = list(pool.map(_one, targets))

    rows: list[SourceCheck] = []
    for state, snapshot, error in results:
        row = apply_check(session.get(SourceCheck, state), state, urls[state], snapshot, error, now)
        session.add(row)
        rows.append(row)
        if error:
            log.info("source check %s: %s", state, error)
        elif row.changed_at == now:
            log.warning("source check %s: landing page changed (added %s)", state, row.added_links)
    session.commit()
    return rows
