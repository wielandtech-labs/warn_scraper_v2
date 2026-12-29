"""Fetch public web pages: robots.txt respected, public hosts only, size capped."""
from __future__ import annotations

import re
import time
from datetime import UTC, date, datetime
from typing import Any
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx
from bs4 import BeautifulSoup
from dateutil import parser as dateparser  # type: ignore[import-untyped]

from warn_v2.api.logo_fetch import _host_is_public

AGENT = "WARNIndexNewsBot"
HEADERS = {"User-Agent": f"{AGENT}/1.0 (+https://warnindex.com/about)"}
MAX_BYTES = 1_500_000
MAX_REDIRECTS = 4
DEADLINE_S = 30.0  # whole body; the client's timeout only limits each read
_ERRORS = (httpx.HTTPError, httpx.InvalidURL, ValueError)


class Web:
    """One run's fetcher: a shared client and a robots.txt cache."""

    def __init__(self, client: httpx.Client | None = None) -> None:
        self._client = client or httpx.Client(
            timeout=10, headers=HEADERS, follow_redirects=False
        )
        self._robots: dict[str, RobotFileParser] = {}

    def get(self, url: str) -> tuple[str, str] | None:
        """(body, final url) of a 200 response, or None for anything else."""
        try:
            got = self._get(url, check_robots=True)
        except _ERRORS:
            return None
        return (got[1], got[2]) if got is not None and got[0] == 200 else None

    def _get(self, url: str, check_robots: bool) -> tuple[int, str, str] | None:
        """(status, body, final url). Redirects are followed by hand so that
        every hop is checked for a public host and robots.txt."""
        for _ in range(MAX_REDIRECTS + 1):
            parts = urlsplit(url)
            if parts.scheme not in ("http", "https") or not parts.hostname:
                return None
            if not _host_is_public(parts.hostname):
                return None
            if check_robots and not self._allowed(url):
                return None
            with self._client.stream("GET", url) as resp:
                if resp.is_redirect and resp.headers.get("location"):
                    url = urljoin(url, resp.headers["location"])
                    continue
                body = bytearray()
                deadline = time.monotonic() + DEADLINE_S
                for chunk in resp.iter_bytes():
                    body += chunk
                    if len(body) >= MAX_BYTES or time.monotonic() > deadline:
                        break
                return resp.status_code, body.decode(resp.encoding or "utf-8", "replace"), url
        return None

    def _allowed(self, url: str) -> bool:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        robots = self._robots.get(origin)
        if robots is None:
            robots = RobotFileParser()
            try:
                got = self._get(f"{origin}/robots.txt", check_robots=False)
            except _ERRORS:
                got = None
            # RFC 9309: no robots.txt (4xx) allows everything, a server that
            # can't answer allows nothing.
            if got is None or got[0] >= 500:
                robots.parse(["User-agent: *", "Disallow: /"])
            elif got[0] == 200:
                robots.parse(got[1].splitlines())
            else:
                robots.parse([])
            self._robots[origin] = robots
        return robots.can_fetch(AGENT, url)


def parse_date(raw: str | None) -> date | None:
    if not raw:
        return None
    try:
        # A default without today's month and day, so "2026" can't pass as today.
        parsed = dateparser.parse(raw.strip(), default=datetime(1900, 1, 1))
    except (ValueError, OverflowError):
        return None
    if parsed.year < 1990:
        return None
    return (parsed.astimezone(UTC) if parsed.tzinfo else parsed).date()


_URL_DATE = re.compile(r"/(20\d\d)[/-](\d{1,2})[/-](\d{1,2})(?:[/-]|$)")


def url_date(url: str) -> date | None:
    m = _URL_DATE.search(urlsplit(url).path)
    try:
        return date(*map(int, m.groups())) if m else None
    except ValueError:
        return None


def page_text(html: str) -> str:
    soup = BeautifulSoup(html, "lxml")
    for tag in soup(["script", "style", "noscript", "nav", "footer"]):
        tag.decompose()
    return soup.get_text(" ", strip=True)


def published_date(html: str) -> date | None:
    """When an article says it was published: meta tags, JSON-LD, then <time>."""
    soup = BeautifulSoup(html, "lxml")
    metas: tuple[dict[str, Any], ...] = (
        {"property": "article:published_time"},
        {"itemprop": "datePublished"},
        {"name": re.compile(r"^(date|pubdate|publish-?date|dc\.date(\.issued)?)$", re.I)},
    )
    for attrs in metas:
        tag = soup.find("meta", attrs=attrs)
        found = parse_date(str(tag.get("content") or "")) if tag else None
        if found:
            return found
    for script in soup.find_all("script", type="application/ld+json"):
        m = re.search(r'"datePublished"\s*:\s*"([^"]*)"', script.string or "")
        found = parse_date(m.group(1)) if m else None
        if found:
            return found
    tag = soup.find("time", attrs={"datetime": True})
    return parse_date(str(tag["datetime"])) if tag else None
