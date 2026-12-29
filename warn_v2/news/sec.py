"""Find a public company's own reports to the SEC about closing, cutting or failing.

A company must file a Form 8-K within days of a major event, and the filing
index says which kind by item number, so nothing is guessed from a headline.
Free public API, no key (https://www.sec.gov/search-filings/edgar-application-programming-interfaces).
Only current filers are listed; most employers are private and have none.
"""
from __future__ import annotations

import time
from collections import defaultdict
from collections.abc import Callable, Sequence
from datetime import date
from typing import Any

import httpx

from warn_v2.companies.normalize import website_domain
from warn_v2.news.article import Article
from warn_v2.news.relevance import contains, norm, search_names
from warn_v2.news.web import HEADERS, Web, page_text, parse_date

TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik:010d}.json"
SPACING_S = 0.2  # SEC allows 10 requests a second

# 8-K item -> (topic, what the SEC calls it, shortened). First match wins.
ITEMS = {
    "1.03": ("bankruptcy", "bankruptcy or receivership"),
    "2.05": ("restructuring", "costs of closing sites or cutting jobs"),
    "2.01": ("merger", "completed a purchase or sale of a business"),
}


class SecUnavailable(Exception):
    """SEC did not answer; ask again on a later run."""


class Sec:
    def __init__(
        self,
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._client = client or httpx.Client(
            timeout=20, headers=HEADERS, follow_redirects=True
        )
        self._sleep = sleep
        self._filers: dict[str, set[tuple[int, str]]] | None = None

    def _json(self, url: str) -> Any:
        self._sleep(SPACING_S)
        try:
            resp = self._client.get(url)
            resp.raise_for_status()
            return resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise SecUnavailable(f"{url}: {exc}") from exc

    def filer(self, name: str) -> tuple[int, str] | None:
        """(CIK, name) of the one filer with exactly this normalized name."""
        if self._filers is None:
            filers: dict[str, set[tuple[int, str]]] = defaultdict(set)
            for row in self._json(TICKERS_URL).values():
                for key in search_names(row["title"]):
                    filers[key].add((int(row["cik_str"]), row["title"]))
            self._filers = filers
        matches = self._filers.get(name, set())
        return next(iter(matches)) if len(matches) == 1 else None

    def find_filings(
        self, web: Web, name: str, parents: Sequence[str | None], website: str | None,
        start: date, end: date,
    ) -> list[Article]:
        """8-Ks of the company, or of a parent, that report a relevant item.

        A parent's filing counts only if it names this company, unless both
        carry the same brand ("Stryker Employment Company" / "Stryker Corp").
        """
        own = search_names(name)
        if not own:
            return []
        filers: dict[tuple[int, str], bool] = {}  # filer -> must name the company
        parent_names = [n for p in parents if p for n in search_names(p)]
        # A one-word name may be a namesake's, so something else must agree.
        label = website_domain(website).split(".")[-2:][0]
        if " " in own[0] or label == own[0] or own[0] in parent_names:
            if filer := self.filer(own[0]):
                filers[filer] = False
        for parent in parent_names:
            if filer := self.filer(parent):
                same_brand = any(parent in search_names(name, p) for p in parents)
                filers.setdefault(filer, not same_brand)

        found = []
        for (cik, title), must_name in filers.items():
            for filing in self._filings(cik, title, start, end):
                if must_name:
                    page = web.get(filing.url)
                    if page is None or not contains(norm(page_text(page[0])), own[0]):
                        continue
                found.append(filing)
        return found

    def _filings(self, cik: int, title: str, start: date, end: date) -> list[Article]:
        recent = self._json(SUBMISSIONS_URL.format(cik=cik))["filings"]["recent"]
        out = []
        for form, filed, items, accession, doc in zip(
            recent["form"], recent["filingDate"], recent["items"],
            recent["accessionNumber"], recent["primaryDocument"], strict=True,
        ):
            day = parse_date(filed)
            if form not in ("8-K", "8-K/A") or day is None or not start <= day <= end:
                continue
            item = next((i for i in ITEMS if i in items.split(",")), None)
            if item is None or not doc:
                continue
            url = (f"https://www.sec.gov/Archives/edgar/data/{cik}/"
                   f"{accession.replace('-', '')}/{doc}")
            topic, what = ITEMS[item]
            out.append(Article(url, f"{title}: {what}", "SEC filing 8-K", "sec", day, topic))
        return out
