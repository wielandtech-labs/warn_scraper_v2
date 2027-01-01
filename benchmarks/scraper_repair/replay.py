"""Serve saved HTTP responses to httpx, for scrapers whose bug is in fetch().

    from incident.replay import replay
    with replay() as requested:
        raw = get_scraper("XX").fetch()
    print(requested)   # every URL the scraper asked for

``responses.json`` next to this file maps URL -> saved file. A URL ending in
``*`` stands for everything that starts with it. Any other URL answers 404, as
the real site would for a file that isn't there. Only httpx is covered.
"""
from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from urllib.parse import unquote_plus

import httpx

try:
    from warn_v2.scrapers.http_cache import bypass
except ImportError:  # the older tasks' code has no download cache yet
    bypass = nullcontext

_HERE = Path(__file__).parent


def load_responses(folder: Path = _HERE) -> dict[str, bytes]:
    index = json.loads((folder / "responses.json").read_text())
    return {url: (folder / name).read_bytes() for url, name in index.items()}


def _key(url: str) -> str:
    """One spelling per address: percent-escapes and parameter order don't matter."""
    u = httpx.URL(url)
    query = "&".join(sorted(unquote_plus(u.query.decode()).split("&")))
    return f"{u.scheme}://{u.host}{u.path}" + (f"?{query}" if query else "")


def _find(pages: dict[str, bytes], url: str) -> bytes | None:
    key = _key(url)
    for known, body in pages.items():
        if not known.endswith("*") and _key(known) == key:
            return body
    for known, body in pages.items():
        if known.endswith("*") and key.startswith(_key(known[:-1])):
            return body
    return None


@contextmanager
def replay(responses: dict[str, bytes] | None = None) -> Iterator[list[str]]:
    pages = load_responses() if responses is None else responses
    requested: list[str] = []

    def handle(_transport: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requested.append(url)
        body = _find(pages, url)
        if body is not None:
            return httpx.Response(200, content=body, request=request)
        return httpx.Response(404, content=b"not found", request=request)

    original = httpx.HTTPTransport.handle_request
    httpx.HTTPTransport.handle_request = handle  # type: ignore[method-assign]
    try:
        with bypass():  # no database here to cache downloads in
            yield requested
    finally:
        httpx.HTTPTransport.handle_request = original  # type: ignore[method-assign]
