"""Search GDELT's index of online news (https://www.gdeltproject.org).

Free to use and republish with attribution (the notice page carries it).
The API asks for at most one request every 5 seconds, but on 2026-12-29 it
refused about 70% of ours at any spacing from 8 to 35 seconds. So a refusal
says little about our pace: ask again a few times, slowly, rather than wait long.
"""
from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date

import httpx

from warn_v2.news.web import HEADERS, parse_date

logger = logging.getLogger(__name__)

URL = "https://api.gdeltproject.org/api/v2/doc/doc"
SPACING_S = 10.0
BACKOFF_S = (0.0, 5.0, 10.0, 15.0, 20.0)  # on top of SPACING_S
MAX_RECORDS = 50
_TERMS = (
    '(layoffs OR layoff OR closing OR closure OR closes OR shutdown OR relocation OR '
    'relocating OR bankruptcy OR restructuring OR acquisition OR expansion OR "job cuts" '
    'OR "new facility")'
)


class Throttled(Exception):
    """GDELT refused the search or failed; ask again on a later run."""


@dataclass(frozen=True)
class Article:
    url: str
    title: str
    source_name: str
    source: str  # 'news' | 'company' | 'sec'
    published_on: date
    topic: str | None = None  # known from the source; else read from the title


class Gdelt:
    def __init__(
        self,
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._client = client or httpx.Client(timeout=40, headers=HEADERS)
        self._sleep = sleep
        self._last = float("-inf")

    def search(self, names: Iterable[str], start: date, end: date) -> list[Article]:
        """English-language articles naming the company and a reason word."""
        phrases = [f'"{n}"' for n in names]
        who = phrases[0] if len(phrases) == 1 else f"({' OR '.join(phrases)})"
        params = {
            "query": f"{who} {_TERMS} sourcelang:english",
            "mode": "artlist",
            "format": "json",
            "maxrecords": str(MAX_RECORDS),
            "sort": "hybridrel",
            "startdatetime": f"{start:%Y%m%d}000000",
            "enddatetime": f"{end:%Y%m%d}235959",
        }
        for backoff in (*BACKOFF_S, None):
            self._sleep(max(0.0, self._last + SPACING_S - time.monotonic()))
            try:
                resp = self._client.get(URL, params=params)
                if resp.status_code == 200:
                    return self._parse(resp)
                why = f"HTTP {resp.status_code}"
            except httpx.HTTPError as exc:
                why = type(exc).__name__
            finally:
                self._last = time.monotonic()
            if backoff is None:
                raise Throttled(why)
            self._sleep(backoff)
        raise AssertionError("unreachable")

    def _parse(self, resp: httpx.Response) -> list[Article]:
        try:
            rows = resp.json().get("articles", [])
        except ValueError:
            # A query it won't run comes back as 200 with a sentence of text
            # ("The specified phrase is too short."). Asking again won't help.
            logger.warning("gdelt rejected a query: %s", resp.text.strip()[:200])
            return []
        found = []
        for row in rows:
            seen = parse_date(row.get("seendate"))
            title = clean_title(row.get("title") or "")
            if seen and title and row.get("url"):
                found.append(Article(row["url"], title, row.get("domain") or "", "news", seen))
        return found


def clean_title(title: str) -> str:
    """GDELT puts spaces around punctuation: "Monroe Co . announces layoffs , closure"."""
    s = re.sub(r"\s+", " ", title).strip()
    s = re.sub(r" ([,.;:!?%)])", r"\1", s)
    return re.sub(r"([($]) ", r"\1", s)
