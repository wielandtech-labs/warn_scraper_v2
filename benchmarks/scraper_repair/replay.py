"""Serve saved HTTP responses to httpx, for scrapers whose bug is in fetch().

    from incident.replay import replay
    with replay() as requested:
        raw = get_scraper("XX").fetch()
    print(requested)   # every URL the scraper asked for

``responses.json`` next to this file maps URL -> saved file. Any other URL
answers 404, as the real site would for a file that isn't there.
"""
from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import httpx

from warn_v2.scrapers.http_cache import bypass

_HERE = Path(__file__).parent


def load_responses(folder: Path = _HERE) -> dict[str, bytes]:
    index = json.loads((folder / "responses.json").read_text())
    return {url: (folder / name).read_bytes() for url, name in index.items()}


@contextmanager
def replay(responses: dict[str, bytes] | None = None) -> Iterator[list[str]]:
    pages = {str(httpx.URL(u)): body for u, body in (responses or load_responses()).items()}
    requested: list[str] = []

    def handle(_transport: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requested.append(url)
        if url in pages:
            return httpx.Response(200, content=pages[url], request=request)
        return httpx.Response(404, content=b"not found", request=request)

    original = httpx.HTTPTransport.handle_request
    httpx.HTTPTransport.handle_request = handle  # type: ignore[method-assign]
    try:
        with bypass():  # no database here to cache downloads in
            yield requested
    finally:
        httpx.HTTPTransport.handle_request = original  # type: ignore[method-assign]
