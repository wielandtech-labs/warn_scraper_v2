"""Cross-origin reads of the public data API.

Any site's JavaScript may GET the anonymous data endpoints. No credentials:
browsers withhold a response fetched with our session cookie, so another site
only ever sees what an anonymous caller sees. Account and admin routes are not
listed, and API keys are not an allowed header (a key in a web page is public).
"""
from __future__ import annotations

from starlette.middleware.cors import CORSMiddleware
from starlette.types import ASGIApp, Receive, Scope, Send

PUBLIC_PREFIXES = tuple(
    f"/api/{name}"
    for name in (
        "notices", "companies", "freshness", "stats", "radar", "reports",
        "map-pins", "map-places", "search", "scraper-runs",
    )
)


def _is_public(path: str) -> bool:
    return any(path == p or path.startswith(p + "/") for p in PUBLIC_PREFIXES)


class PublicCORSMiddleware:
    """Starlette's CORSMiddleware, on the public data paths only."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self.cors = CORSMiddleware(
            app, allow_origins=["*"], allow_methods=["GET"], expose_headers=["Retry-After"]
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        public = scope["type"] == "http" and _is_public(scope["path"])
        await (self.cors if public else self.app)(scope, receive, send)
