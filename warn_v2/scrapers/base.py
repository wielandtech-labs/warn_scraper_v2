"""Scraper plugin contract.

Splitting `fetch()` (raw bytes from the live source) from `parse()` (pure function
on bytes) is the central V2 design choice — it lets the validator save raw inputs
that can later be replayed against a repaired parser when a site reformats.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Protocol, runtime_checkable


class ScrapeFailed(Exception):
    """Raised by fetch() when the source can't be retrieved."""


class NotModified(Exception):
    """Raised by fetch() when the source is unchanged since the last run.

    Signals the runner to record a ``not_modified`` run (a success) and skip
    parse/validate/store. Raised by ``http_cache.conditional_get`` on a 304 or
    a byte-identical body.
    """


class ParseFailed(Exception):
    """Raised by parse() when the raw bytes can't be interpreted."""


@dataclass(slots=True)
class NoticeRow:
    """One WARN notice as produced by a scraper, before storage normalization."""

    state: str
    employer: str
    notice_date: date | None = None
    effective_date: date | None = None
    layoff_count: int | None = None
    closure_type: str | None = None
    city: str | None = None
    county: str | None = None
    zip: str | None = None
    address: str | None = None
    naics_code: str | None = None
    source_url: str | None = None
    raw_notice_url: str | None = None
    # Corrected worksite city for the *location* only, when ``city`` must keep a
    # legacy (wrong) value because it is hashed into notice_id (NY).
    location_city: str | None = None
    # Source free text about the notice (stored in notices.notes).
    notes: str | None = None
    # A supplemental filing adding workers to an earlier notice (IL).
    is_supplemental: bool = False
    # The source marks this filing as an update, extension or supplement of an
    # earlier notice for the same layoff (OH, WV); see warn_v2.pipeline.events.
    is_amendment: bool = False
    extra: dict[str, str] = field(default_factory=dict)


@runtime_checkable
class StateScraper(Protocol):
    """Per-state scraper plugin.

    Implementations live in `warn_v2.scrapers.states.{state_abbr_lower}` and
    register themselves via `warn_v2.scrapers.registry.register`.
    """

    state: str
    source_url: str
    expected_row_range: tuple[int, int]
    required_fields: frozenset[str]
    #: True  → raw_notice_url is a direct PDF link (download_pdfs handles it).
    #: False → raw_notice_url is an HTML intermediary page that requires a
    #:         state-specific enricher (e.g. GA → enrich_ga, which must find
    #:         the PDF link embedded in the page).  download_pdfs skips these.
    raw_notice_url_is_pdf: bool

    def fetch(self) -> bytes:
        """Retrieve the live source. Raise ScrapeFailed on network errors."""
        ...

    def parse(self, raw: bytes) -> list[NoticeRow]:
        """Pure function from raw bytes to notices. Raise ParseFailed on failure."""
        ...


@runtime_checkable
class DetailSkipping(Protocol):
    """Optional scraper hook: skip re-fetching per-notice detail pages.

    Scrapers whose fetch() downloads one detail page per notice (the JobLink
    family) implement this so the runner can pass in the detail URLs whose
    data is already fully stored. fetch() then only downloads detail pages for
    new/incomplete notices; parse() stays a pure function on the (smaller)
    bundle, and the COALESCE upsert keeps previously stored values.
    """

    def set_skip_detail_urls(self, urls: set[str]) -> None:
        """Replace the skip set for the next fetch(). Called before every run."""
        ...
