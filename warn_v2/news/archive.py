"""Headlines from GDELT's article lists (https://www.gdeltproject.org).

GDELT publishes every article it sees as free bulk files, back to January 2020:
one a minute, though most minutes have none. Free to use and republish with
attribution (the notice page carries it). Its search API holds the same data but
refuses most requests.

A day is a 100-200 MB download. We keep two files of it:
- all/: every English headline once (about 18 MB), so that a day is never
  downloaded twice;
- the topical ones, those classify() gives a topic (under 1 MB), which are
  matched again on every run: a notice filed today is explained by stories from
  years before it. After adding a topic, raise EDITION and every day is filtered
  again from its full list. The old file serves until then.
"""
from __future__ import annotations

import gzip
import json
import logging
import os
import zlib
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import httpx

from warn_v2.news.relevance import classify, clean_title, story_key
from warn_v2.news.web import HEADERS

logger = logging.getLogger(__name__)

URL = "https://data.gdeltproject.org/gdeltv3/gal/{day:%Y%m%d}{hour:02d}{minute:02d}00.gal.json.gz"
FIRST_DAY = date(2020, 1, 1)
# Raise when classify() starts to keep more. 1: no strikes or tariffs.
EDITION = 2
WORKERS = 6
TRIES = 3
# A recent day without a single file is GDELT running late, not a gap.
LATE = timedelta(days=7)
# GDELT has real gaps (June 20 and July 1, 2025 have no files). This file exists, so
# if it is missing too, the files have moved and no day can be called empty.
KNOWN = (date(2024, 6, 6), 0, 1)


class Unavailable(Exception):
    """GDELT failed to serve a file; the day is tried again on a later run."""


@dataclass(frozen=True)
class Headline:
    url: str
    title: str
    desc: str
    domain: str
    day: date


class Archive:
    def __init__(self, folder: Path, client: httpx.Client | None = None) -> None:
        self._folder = folder
        self._client = client or httpx.Client(timeout=30, headers=HEADERS)

    def _path(self, day: date) -> Path:
        return self._folder / f"{day:%Y}" / f"{day:%Y%m%d}.v{EDITION}.jsonl.gz"

    def _stored(self, day: date) -> list[Path]:
        """The day's files of any edition, newest first."""
        old = [p for p in (self._folder / f"{day:%Y}").glob(f"{day:%Y%m%d}.*gz")
               if p != self._path(day)]
        return [p for p in [self._path(day), *sorted(old, reverse=True)] if p.exists()]

    def _all(self, day: date) -> Path:
        return self._folder / "all" / f"{day:%Y}" / f"{day:%Y%m%d}.jsonl.gz"

    def has(self, day: date) -> bool:
        return self._path(day).exists() and self._all(day).exists()

    def missing(self, first: date, last: date) -> list[date]:
        """Days not stored in this edition yet, newest first."""
        days = ((last - timedelta(days=n)) for n in range((last - first).days + 1))
        return [d for d in days if not self.has(d)]

    def fetch(self, day: date, today: date) -> list[Headline]:
        """One day's topical headlines, from its full list. That comes from GDELT
        the first time."""
        if not self._all(day).exists():
            _write(self._all(day), self._download(day, today))
        return [h for h in _read(self._all(day), day) if classify(h.title) is not None]

    def _download(self, day: date, today: date) -> list[Headline]:
        kept: dict[str, Headline] = {}
        files = 0
        minutes = [(h, m) for h in range(24) for m in range(60)]
        with ThreadPoolExecutor(WORKERS) as pool:
            # A batch at a time, so that only a few files are in memory at once.
            for i in range(0, len(minutes), 60):
                batch = minutes[i : i + 60]
                for body in pool.map(lambda hm: self._file(day, *hm), batch):
                    if body is None:
                        continue
                    files += 1
                    for h in _english(body, day):
                        # Wire stories run on dozens of sites under one headline.
                        kept.setdefault(story_key(h.title), h)
        if not files and today - day <= LATE:
            raise Unavailable(f"no files for {day} yet")
        if not files and self._file(*KNOWN) is None:
            raise Unavailable("a file known to exist is gone; did GDELT move them?")
        return list(kept.values())

    def save(self, day: date, headlines: list[Headline]) -> None:
        _write(self._path(day), headlines)
        for old in self._stored(day)[1:]:
            old.unlink(missing_ok=True)

    def _file(self, day: date, hour: int, minute: int) -> bytes | None:
        url = URL.format(day=day, hour=hour, minute=minute)
        why = ""
        for _ in range(TRIES):
            try:
                resp = self._client.get(url)
            except httpx.HTTPError as exc:
                why = type(exc).__name__
                continue
            if resp.status_code == 404:
                return None
            if resp.status_code == 200:
                return resp.content
            why = f"HTTP {resp.status_code}"
        raise Unavailable(f"{url}: {why}")

    def read(self, day: date) -> Iterator[Headline]:
        # Another run may replace an old edition between listing and opening it.
        for path in [*self._stored(day), self._path(day)]:
            try:
                yield from _read(path, day)
            except FileNotFoundError:
                continue
            return


def _write(path: Path, headlines: list[Headline]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with gzip.open(tmp, "wt", compresslevel=6, encoding="utf-8") as out:
        for h in headlines:
            row = {"url": h.url, "title": h.title, "desc": h.desc, "domain": h.domain}
            out.write(json.dumps(row, ensure_ascii=False) + "\n")
    os.replace(tmp, path)


def _read(path: Path, day: date) -> Iterator[Headline]:
    with gzip.open(path, "rt", encoding="utf-8") as rows:
        for line in rows:
            r = json.loads(line)
            yield Headline(r["url"], r["title"], r["desc"], r["domain"], day)


def _english(body: bytes, day: date) -> Iterator[Headline]:
    try:
        lines = gzip.decompress(body).splitlines()
    except (OSError, EOFError, zlib.error) as exc:
        logger.warning("skipping a damaged GDELT file: %s", exc)
        return
    for line in lines:
        try:
            row: Any = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or row.get("lang") != "en":
            continue
        title, url = clean_title(str(row.get("title") or "")), str(row.get("url") or "")
        if url and title:
            yield Headline(
                url, title, str(row.get("desc") or "")[:500], str(row.get("domain") or ""), day)
