"""Per-route SEO metadata for the (otherwise client-rendered) SPA.

The frontend is a pure client-side Vite/React app served as a static
``index.html`` by FastAPI. Crawlers that execute JS (Googlebot) render the body
fine, but social/link unfurlers and per-page indexing rely on a correct
``<title>``, description, canonical URL, OpenGraph tags, and JSON-LD in the
HTML *as served*. Rather than adopt SSR, we substitute those head tags into the
served ``index.html`` based on the request path (see ``SPAStaticFiles`` in
``warn_v2.api``).

This module defines no routes and takes its DB session as an argument, so
it's trivially unit-testable.
"""
from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import date
from html import escape
from typing import TYPE_CHECKING, Any

from warn_v2.api.timeline import TTLCache
from warn_v2.states import state_name

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

DEFAULT_TITLE = "WARN Index — Free US WARN Layoff Tracker & Database"
DEFAULT_DESCRIPTION = (
    "The free national WARN layoff tracker and database. Track, search, and map "
    "Worker Adjustment and Retraining Notification (WARN) layoffs and plant "
    "closures across all available US states, updated daily."
)


def site_base_url() -> str:
    """Canonical origin for absolute URLs (canonical/OG/sitemap), no trailing slash."""
    return os.getenv("SITE_BASE_URL", "https://warnindex.com").rstrip("/")


# The site-wide share card in frontend/public/ (regenerate with
# `python -m warn_v2.scripts.render_brand_images`).
DEFAULT_IMAGE = "/og-image.png"


@dataclass(frozen=True)
class PageMeta:
    title: str
    description: str
    path: str  # canonical path, leading slash, no host
    image: str = DEFAULT_IMAGE  # 1200x630 og:image path, no host
    json_ld: dict[str, Any] | list[dict[str, Any]] | None = None
    fallback_html: str | None = None
    status: int = 200  # HTTP status the SPA shell is served with
    noindex: bool = False

    @property
    def canonical(self) -> str:
        return site_base_url() + self.path


# Static content pages (Phase 3) get their meta from this table. Keyed by path.
_CONTENT_PAGES: dict[str, tuple[str, str]] = {
    "/about": (
        "About WARN Index — Free US Layoff Tracker & Database",
        "About WARN Index: a free, nationwide, daily-updated US layoff tracker and "
        "standardized WARN database aggregating notices from all available state "
        "labor agencies.",
    ),
    "/warn-act": (
        "What is the WARN Act? Guide to Worker Adjustment and Retraining Notification — WARN Index",
        "A plain-English guide to the federal Worker Adjustment and Retraining "
        "Notification (WARN) Act: covered employers, 60-day notice requirements, "
        "and state mini-WARN laws.",
    ),
    "/mini-warn-laws": (
        "State Mini-WARN Act Guide — California, New York, New Jersey — WARN Index",
        "A comprehensive guide to state mini-WARN layoff laws: California Cal-WARN, "
        "New York 90-day rules, New Jersey mandatory severance pay, Illinois, and "
        "state-by-state statutory thresholds.",
    ),
    "/methodology": (
        "Methodology & Data Sources — WARN Layoff Database — WARN Index",
        "How the WARN Index layoff database scrapes 50+ state labor agencies, "
        "standardizes employer records, and geocodes WARN layoffs.",
    ),
    "/how-its-built": (
        "How WARN Index Is Built: Scrapers, Models and Checks — WARN Index",
        "How WARN Index turns 48 state and DC layoff lists into one dataset: finding and "
        "repairing broken scrapers, testing the repeat-layoff model, and checking AI output.",
    ),
    "/faq": (
        "FAQ — WARN Layoff Database & Tracker — WARN Index",
        "Frequently asked questions about Worker Adjustment and Retraining "
        "Notification (WARN) filings, state coverage, and using the WARN Index "
        "layoff database.",
    ),
    "/cited-by": (
        "Press Kit & Citation Guide — Layoff Data for Journalists — WARN Index",
        "Citation formats (BibTeX, APA, MLA), newsroom fast facts, and bulk dataset "
        "access for journalists and economic researchers citing WARN Index.",
    ),
    "/donate": (
        "Donate — Support the Free WARN Layoff Tracker — WARN Index",
        "WARN Index is free and open source, with no ads and no paywall. Support "
        "the daily WARN layoff tracker with a Bitcoin, Ethereum, or Litecoin donation.",
    ),
    "/social": (
        "Social — WARN Index",
        "Follow WARN Index on LinkedIn, Bluesky, and X for US layoff data, new "
        "features, and reports.",
    ),
    "/api-docs": (
        "WARN Dataset & API — Layoff Database Access — WARN Index",
        "Access the complete WARN dataset and layoff database via public REST "
        "API or bulk CSV and JSON downloads. Historical Worker Adjustment and "
        "Retraining Notification records.",
    ),
    "/privacy": (
        "Privacy Policy — WARN Index",
        "How WARN Index collects, uses, and protects your information. No ads "
        "and no sale of personal data.",
    ),
}


# Top-level app views (client-rendered lists/maps). Bespoke titles for
# per-page indexing and link unfurls; the sitemap already advertises these
# paths (see routes/seo.py `_APP_PAGES`).
_APP_PAGES_META: dict[str, tuple[str, str]] = {
    "/notices": (
        "WARN Layoffs & Filings — Search Layoff Database — WARN Index",
        "Search and filter the complete WARN layoff database by state, "
        "employer, industry, and date. Download CSV/JSON records from our "
        "nationwide WARN tracker.",
    ),
    "/radar": (
        "Upcoming Layoffs Calendar — WARN Radar — WARN Index",
        "A calendar of upcoming US layoffs and plant closures from WARN notices, "
        "by the day they take effect. Filter by state, industry, and size.",
    ),
    "/ask": (
        "Ask About US Layoffs — Answers With Sources — WARN Index",
        "Ask a question about US layoffs and plant closures in plain words. An AI "
        "model answers from WARN notices, company reports and headlines, with links.",
    ),
    "/companies": (
        "Companies & Corporate Families — WARN Layoff Database — WARN Index",
        "Track the employers behind US WARN layoffs, de-duplicated and enriched "
        "into corporate families with total workers affected across all subsidiaries.",
    ),
    "/map": (
        "WARN Layoff Map — Interactive US WARN Tracker — WARN Index",
        "Interactive map of US WARN layoffs and plant-closure notices across "
        "all available states, filterable by state, industry, and date.",
    ),
    "/stats": (
        "WARN Layoff Statistics & Trends — WARN Index Tracker",
        "Historical trends and charts of US WARN layoffs by state, industry "
        "sector, and employer from our nationwide layoff database.",
    ),
    "/outlook": (
        "US Layoff Outlook — Forecast & Industry Scorecards — WARN Index",
        "What is changing in US layoffs and what may come next: a weekly national "
        "summary, a six-month forecast and a scorecard for every industry, from WARN notices.",
    ),
}


# Every other page the client router (frontend/src/router.tsx) serves. Paths
# outside these and the parametrised routes get the SPA with a 404 status, so
# crawlers don't index an unlimited space of soft-404s.
_OTHER_SPA_ROUTES = frozenset({
    "/", "/states", "/status", "/timelapse", "/terms", "/reports",
})
# Pages that moved for good, answered with a 301.
MOVED = {"/reports": "/outlook"}
# Account/admin views: real pages, but nothing a search engine should index.
_PRIVATE_ROUTES = frozenset({"/login", "/signup", "/alerts", "/account"})


def _not_found(path: str) -> PageMeta:
    return PageMeta(
        "Page not found — WARN Index",
        "This page doesn't exist. Search WARN layoff notices by state, employer, "
        "or date on WARN Index.",
        path,
        status=404,
        noindex=True,
    )


def content_page_paths() -> list[str]:
    """Paths of the static content pages — for sitemap + footer generation."""
    return sorted(_CONTENT_PAGES)


# Profiles that belong to WARN Index. Listing them as sameAs lets search
# engines tie these profiles to the site.
ORG_PROFILES = (
    "https://www.linkedin.com/company/warn-index/",
    "https://huggingface.co/warn-index",
    "https://www.kaggle.com/warnindex",
    "https://bsky.app/profile/warnindex.com",
    "https://x.com/warnindex",
)

# The full weekly snapshot, mirrored (warn-v2 export-public-mirror).
DATASET_MIRRORS = (
    "https://huggingface.co/datasets/warn-index/us-warn-layoffs",
    "https://www.kaggle.com/datasets/warnindex/us-warn-act-layoff-notices-1989-2026",
)


def _organization(base: str) -> dict[str, Any]:
    return {
        "@type": "Organization",
        "name": "WARN Index",
        "url": base,
        "logo": f"{base}/apple-touch-icon.png",
        "sameAs": list(ORG_PROFILES),
    }


def _dataset_json_ld() -> dict[str, Any]:
    base = site_base_url()
    return {
        "@context": "https://schema.org",
        "@type": "Dataset",
        "name": "WARN Index — US WARN Act Layoff Dataset",
        "description": DEFAULT_DESCRIPTION,
        "url": f"{base}/api-docs",
        "sameAs": list(DATASET_MIRRORS),
        "keywords": [
            "WARN layoffs",
            "WARN layoff tracker",
            "WARN Database",
            "WARN Dataset",
            "WARN tracker",
            "Layoff database",
            "Worker Adjustment and Retraining Notification",
        ],
        "creator": _organization(base),
        "distribution": [
            {
                "@type": "DataDownload",
                "encodingFormat": "text/csv",
                "contentUrl": f"{base}/api/notices/export?format=csv",
            },
            {
                "@type": "DataDownload",
                "encodingFormat": "application/json",
                "contentUrl": f"{base}/api/notices/export?format=json",
            },
            {
                # The full weekly snapshot; the exports above are row-capped.
                "@type": "DataDownload",
                "encodingFormat": "application/vnd.apache.parquet",
                "contentUrl": (
                    "https://huggingface.co/datasets/warn-index/us-warn-layoffs"
                    "/resolve/main/warn_dataset.parquet"
                ),
            },
        ],
        "isAccessibleForFree": True,
        "license": "https://creativecommons.org/licenses/by/4.0/",
        # Zenodo concept DOI (newest archived snapshot), for Dataset Search.
        "identifier": "https://doi.org/10.5281/zenodo.23902958",
        "spatialCoverage": {
            "@type": "Place",
            "name": "United States",
        },
    }


def _website_json_ld() -> dict[str, Any]:
    base = site_base_url()
    return {
        "@context": "https://schema.org",
        "@type": "WebSite",
        "name": "WARN Index",
        "url": base,
        "description": DEFAULT_DESCRIPTION,
        "potentialAction": {
            "@type": "SearchAction",
            "target": f"{base}/notices?employer={{search_term_string}}",
            "query-input": "required name=search_term_string",
        },
        "publisher": _organization(base),
    }


def _faq_json_ld(is_warn_act: bool = False) -> dict[str, Any]:
    if is_warn_act:
        questions = [
            (
                "What is the Worker Adjustment and Retraining Notification (WARN) Act?",
                "The Worker Adjustment and Retraining Notification (WARN) Act is a US federal law "
                "that requires employers with 100 or more full-time employees to give at least "
                "60 calendar days advance written notice before a plant closing or mass layoff.",
            ),
            (
                "Who has to give notice?",
                "The federal WARN Act generally applies to employers with 100 or more "
                "full-time employees. Notice is triggered by a plant closing (50+ employees) "
                "or mass layoff (500+ employees, or 50-499 if they make up at least one third "
                "of active workforce).",
            ),
            (
                "What are state mini-WARN laws?",
                "Many states have their own WARN-style laws with lower thresholds, longer notice "
                "periods, or broader coverage (e.g. California, New York, New Jersey, Illinois).",
            ),
        ]
    else:
        questions = [
            (
                "What is a WARN notice?",
                "A legally required advance notice that an employer files with state labor "
                "agencies before a covered plant closing or mass layoff.",
            ),
            (
                "How does the WARN layoff tracker work?",
                "We scrape state labor agency listings daily, normalizing and deduplicating "
                "filings into a unified nationwide layoff database.",
            ),
            (
                "Which states are covered?",
                "All available US states and the District of Columbia.",
            ),
            (
                "Can I download the WARN dataset or use an API?",
                "Yes. The complete dataset is available via public REST API and bulk "
                "CSV/JSON downloads.",
            ),
            (
                "Is WARN Index free?",
                "Yes. Browsing, email alerts, API keys, and the full dataset download "
                "are free. The data is licensed CC BY 4.0: use it with attribution. "
                "The source code is open source under the GNU AGPL-3.0.",
            ),
        ]

    return {
        "@context": "https://schema.org",
        "@type": "FAQPage",
        "mainEntity": [
            {
                "@type": "Question",
                "name": q,
                "acceptedAnswer": {"@type": "Answer", "text": a},
            }
            for q, a in questions
        ],
    }


def _mini_warn_faq_json_ld() -> dict[str, Any]:
    questions = [
        (
            "Does a state mini-WARN law replace the federal WARN Act?",
            "No. State mini-WARN laws operate concurrently with federal law. When an employer "
            "is subject to both federal and state statutes, the employer must comply with "
            "whichever law provides greater protection to workers.",
        ),
        (
            "Which states require 90 days advance notice instead of 60 days?",
            "New York, New Jersey, Maine, and Nebraska require 90 calendar days of advance notice "
            "before a covered plant closure or mass layoff takes effect, compared to the "
            "60-day federal baseline.",
        ),
        (
            "Which states require mandatory severance pay for laid-off workers?",
            "New Jersey mandates one week of severance pay per full year of employment, "
            "plus a 4-week penalty for notice failures. Maine mandates one week of severance "
            "pay per year of service for workers affected by covered facility closures "
            "or relocations.",
        ),
        (
            "How does California Cal-WARN differ from the federal WARN Act?",
            "California Cal-WARN applies to employers with 75+ employees (including part-time) "
            "and triggers upon a layoff of 50+ workers within 30 days without needing to "
            "satisfy the federal 33% workforce threshold.",
        ),
    ]
    return {
        "@context": "https://schema.org",
        "@type": "FAQPage",
        "mainEntity": [
            {
                "@type": "Question",
                "name": q,
                "acceptedAnswer": {"@type": "Answer", "text": a},
            }
            for q, a in questions
        ],
    }


def _mini_warn_article_json_ld() -> dict[str, Any]:
    base = site_base_url()
    return {
        "@context": "https://schema.org",
        "@type": "TechArticle",
        "headline": "State Mini-WARN Act Laws: Complete 50-State Guide & Comparison",
        "description": (
            "A comprehensive guide comparing federal WARN Act requirements against state "
            "mini-WARN statutes in California, New York, New Jersey, Illinois, and more."
        ),
        "url": f"{base}/mini-warn-laws",
        "author": _organization(base),
        "publisher": _organization(base),
    }


def _breadcrumb_json_ld(crumbs: list[tuple[str, str]]) -> dict[str, Any]:
    base = site_base_url()
    return {
        "@context": "https://schema.org",
        "@type": "BreadcrumbList",
        "itemListElement": [
            {
                "@type": "ListItem",
                "position": i + 1,
                "name": name,
                "item": base + path if path.startswith("/") else path,
            }
            for i, (name, path) in enumerate(crumbs)
        ],
    }


# Default sort of each paginated list in the SPA (frontend/src/router.tsx),
# and the search params that turn it into some other view.
_LIST_DEFAULT_SORT = {"/notices": "notice_date", "/companies": "layoff_total"}
_LIST_VIEW_PARAMS = frozenset({
    "state", "employer", "closure_category", "industry", "subsector", "min_layoffs",
    "min_county_pct",
    "after", "before", "view", "enriched", "unique_id",
})


def page_from_query(path: str, query_string: bytes) -> int:
    """The page of a paginated list a request asks for, else 1.

    A filter or a non-default sort makes the view something other than the
    plain list, so it stays on the unpaginated canonical. Anything else in
    the query (a tracking parameter) doesn't change what is shown."""
    from urllib.parse import parse_qs

    default_sort = _LIST_DEFAULT_SORT.get(path.rstrip("/"))
    if default_sort is None:
        return 1
    params = parse_qs(query_string.decode("latin-1"))
    if (
        _LIST_VIEW_PARAMS & set(params)
        or params.get("sort_by", [default_sort]) != [default_sort]
        or params.get("sort_dir", ["desc"]) != ["desc"]
    ):
        return 1
    try:
        # Capped so a huge number becomes an out-of-range page, not a DB error.
        return min(max(1, int(params.get("page", ["1"])[0])), 10**6)
    except ValueError:
        return 1


def page_meta_for_path(path: str, db: Session | None = None, page: int = 1) -> PageMeta:
    """Resolve a request path to its SEO metadata and JSON-LD structured data.

    ``page`` (see :func:`page_from_query`) selects a page of the two paginated
    lists, ``/notices`` and ``/companies``; other paths ignore it.

    Falls back to site defaults for any path without bespoke metadata (e.g.
    ``/login``) — those still get a correct canonical URL. If a DB session is
    passed, dynamic titles/descriptions are resolved for company and notice
    detail pages.
    """
    # Normalise: strip query/fragment and a trailing slash (except root).
    path = path.split("?", 1)[0].split("#", 1)[0]
    if len(path) > 1:
        path = path.rstrip("/")
    if not path:
        path = "/"

    if path == "/":
        return PageMeta(
            DEFAULT_TITLE,
            DEFAULT_DESCRIPTION,
            "/",
            json_ld=[_website_json_ld(), _dataset_json_ld()],
            fallback_html=_home_body(db),
        )

    if path == "/status":
        return PageMeta(
            "Scraper status — WARN Index",
            "Live status of WARN Index's state scrapers: which jurisdictions "
            "are operational and when each last successfully updated.",
            "/status",
            json_ld=_breadcrumb_json_ld([("Home", "/"), ("Status", "/status")]),
        )

    if path == "/states":
        return PageMeta(
            "WARN Layoffs by State — State WARN Tracker — WARN Index",
            "Browse Worker Adjustment and Retraining Notification (WARN) layoffs "
            "and closure notices by US state. Totals, trends, and the latest "
            "filings for each jurisdiction.",
            "/states",
            json_ld=_breadcrumb_json_ld([("Home", "/"), ("States", "/states")]),
            fallback_html=_states_list(),
        )

    if path == "/api-docs":
        content = _CONTENT_PAGES["/api-docs"]
        return PageMeta(
            content[0],
            content[1],
            "/api-docs",
            json_ld=[
                _dataset_json_ld(),
                _breadcrumb_json_ld([("Home", "/"), ("Data & API", "/api-docs")]),
            ],
        )

    if path == "/faq":
        content = _CONTENT_PAGES["/faq"]
        return PageMeta(
            content[0],
            content[1],
            "/faq",
            json_ld=[
                _faq_json_ld(is_warn_act=False),
                _breadcrumb_json_ld([("Home", "/"), ("FAQ", "/faq")]),
            ],
        )

    if path == "/warn-act":
        content = _CONTENT_PAGES["/warn-act"]
        return PageMeta(
            content[0],
            content[1],
            "/warn-act",
            json_ld=[
                _faq_json_ld(is_warn_act=True),
                _breadcrumb_json_ld([("Home", "/"), ("What is the WARN Act?", "/warn-act")]),
            ],
        )

    if path == "/mini-warn-laws":
        content = _CONTENT_PAGES["/mini-warn-laws"]
        return PageMeta(
            content[0],
            content[1],
            "/mini-warn-laws",
            json_ld=[
                _mini_warn_article_json_ld(),
                _mini_warn_faq_json_ld(),
                _breadcrumb_json_ld([
                    ("Home", "/"),
                    ("What is the WARN Act?", "/warn-act"),
                    ("State Mini-WARN Laws", "/mini-warn-laws"),
                ]),
            ],
        )

    if path == "/cited-by":
        content = _CONTENT_PAGES["/cited-by"]
        return PageMeta(
            content[0],
            content[1],
            "/cited-by",
            json_ld=[
                _dataset_json_ld(),
                _breadcrumb_json_ld([("Home", "/"), ("Press Kit & Citation Guide", "/cited-by")]),
            ],
        )

    m = re.fullmatch(r"/states/([A-Za-z]{2})", path)
    if m:
        code = m.group(1).upper()
        name = state_name(code)
        if not name:
            return _not_found(path)
        return PageMeta(
            f"{name} WARN Layoffs & Notices — WARN Index Tracker",
            f"Worker Adjustment and Retraining Notification (WARN) layoffs "
            f"and plant-closure notices in {name}: latest filings, affected-worker "
            f"totals, top employers, and trends.",
            f"/states/{code}",
            image=f"/og/states/{code}.png",
            json_ld=_breadcrumb_json_ld([
                ("Home", "/"),
                ("States", "/states"),
                (name, f"/states/{code}"),
            ]),
            fallback_html=_state_body(code, name, db),
        )

    m = re.fullmatch(r"/reports/industry/([^/]+)", path)
    if m:
        from warn_v2.companies.naics import SECTOR_NAME

        sector = m.group(1)
        if sector not in SECTOR_NAME:
            return _not_found(path)
        return PageMeta(
            f"{SECTOR_NAME[sector]} Layoffs — Weekly Industry Report — WARN Index",
            f"Weekly WARN layoff scorecard for {SECTOR_NAME[sector]} (NAICS {sector}): "
            f"notice and affected-worker trends, top states, and recent filings.",
            path,
            json_ld=_breadcrumb_json_ld([
                ("Home", "/"),
                ("Outlook", "/outlook"),
                (SECTOR_NAME[sector], path),
            ]),
        )

    m = re.fullmatch(r"/companies/(\d+)", path)
    if m:
        return _company_meta(int(m.group(1)), db)

    m = re.fullmatch(r"/notices/([^/]+)", path)
    if m:
        return _notice_meta(m.group(1), db)

    if path in _LIST_PAGES:
        return _list_meta(path, page, db)

    matched_content = _CONTENT_PAGES.get(path) or _APP_PAGES_META.get(path)
    if matched_content:
        crumbs = [("Home", "/")]
        title_clean = matched_content[0].split(" — ")[0]
        crumbs.append((title_clean, path))
        return PageMeta(
            matched_content[0],
            matched_content[1],
            path,
            json_ld=_breadcrumb_json_ld(crumbs),
        )

    if path in _PRIVATE_ROUTES or path == "/admin" or path.startswith("/admin/"):
        return PageMeta(DEFAULT_TITLE, DEFAULT_DESCRIPTION, path, noindex=True)
    if path in _OTHER_SPA_ROUTES:
        return PageMeta(DEFAULT_TITLE, DEFAULT_DESCRIPTION, path)
    return _not_found(path)


def _fmt_day(d: date) -> str:
    return f"{d:%B} {d.day}, {d.year}"


# --- Crawler-visible body content --------------------------------------------
#
# The served HTML used to carry only an <h1>, the description and a nav, the
# same ~50 words on every one of ~150k pages, with no links between notices,
# companies and states. Search engines treat that as thin content and could
# only discover detail pages through the sitemap. These helpers render the
# page's actual facts and cross-links as plain HTML inside #root; React's
# createRoot() replaces it on load, so the app itself is unchanged.

_LINK = 'style="color:#0284c7"'
_LIST = 'style="line-height:1.7;padding-left:1.25rem;margin:0 0 1.5rem"'
_H2 = 'style="font-size:1.2rem;font-weight:600;margin:1.5rem 0 0.5rem"'
_STATE_NOTICES = 100
_STATE_EMPLOYERS = 25
_COMPANY_NOTICES = 100
_COMPANY_SITES = 20
_HOME_NOTICES = 25
# Rows per page of /notices and /companies. Matches PAGE_SIZE in the SPA's
# routes/notices.tsx and routes/companies.tsx, and the order below matches
# their default sort, so ?page=N shows the same rows before and after React
# loads.
_PAGE_SIZE = 50


def _a(href: str, text: str) -> str:
    return f'<a href="{escape(href, quote=True)}" {_LINK}>{escape(text)}</a>'


def _external(url: str | None, text: str) -> str | None:
    # Only http(s): these come from scraped state pages.
    if not url or not url.lower().startswith(("http://", "https://")):
        return None
    return (
        f'<a href="{escape(url, quote=True)}" rel="nofollow noopener" {_LINK}>'
        f"{escape(text)}</a>"
    )


def _place(n: Any) -> str:
    city = n.location.city if n.location is not None else None
    return f"{city}, {n.state}" if city else (state_name(n.state) or n.state)


def _notice_list(notices: list[Any]) -> str:
    items = []
    for n in notices:
        bits = [_place(n)]
        if n.layoff_count:
            bits.append(f"{n.layoff_count:,} workers")
        if n.notice_date:
            bits.append(_fmt_day(n.notice_date))
        items.append(
            f"<li>{_a(f'/notices/{n.notice_id}', n.employer)}: {escape(' · '.join(bits))}</li>"
        )
    return f"<ul {_LIST}>{''.join(items)}</ul>"


def _counts(notices: int, workers: int) -> str:
    text = f"{notices:,} notice{'s' if notices != 1 else ''}"
    return f"{text} · {workers:,} workers" if workers else text


def _company_list(rows: list[Any]) -> str:
    """``rows``: (company id, name, notices, workers[, latest notice date])."""
    items = []
    for cid, name, notices, workers, *rest in rows:
        if not notices:
            continue  # nothing to show: its page is noindexed
        text = _counts(notices, workers)
        if rest and rest[0]:
            text += f" · latest {_fmt_day(rest[0])}"
        items.append(f"<li>{_a(f'/companies/{cid}', name)}: {escape(text)}</li>")
    return f"<ul {_LIST}>{''.join(items)}</ul>"


_ranking_cache: TTLCache[list[tuple]] = TTLCache(max_entries=1)


def clear_ranking_cache() -> None:
    _ranking_cache.clear()


def _largest_companies(
    db: Session, limit: int, offset: int = 0, where: Any = None
) -> tuple[int, list[Any]]:
    """One page of canonical companies, most workers affected first, and how
    many there are in all (unfiltered) or how many came back (with ``where``).
    The companies API's default order (routes/companies.py), so the list
    matches what the SPA shows. Unfiltered, that includes companies with no
    visible notice, at the very end; ``where`` (a notice filter) keeps only
    companies with a matching notice."""
    from sqlalchemy import func, select

    from warn_v2.api.routes.companies import company_totals
    from warn_v2.db.models import Company

    totals = company_totals(where)
    workers = func.coalesce(totals.c.layoff_total, 0)
    stmt = (
        select(Company.id, Company.name, func.coalesce(totals.c.notices, 0), workers)
        .join(totals, totals.c.cid == Company.id, isouter=where is None)
        .where(Company.canonical_company_id.is_(None))
        .order_by(workers.desc(), Company.name, Company.id)
    )
    if where is not None:
        # A filtered top-N: nobody pages it, so the count is just the rows.
        rows = [tuple(r) for r in db.execute(stmt.offset(offset).limit(limit)).all()]
        return len(rows), rows
    # The unfiltered ranking is the same for all ~900 pages of /companies and
    # costs a pass over every notice (~140 ms on prod, #494), so it is ranked
    # once per TTL and each page is a slice of it.
    ranked = _ranking_cache.get_or_compute(
        "all", lambda: [tuple(r) for r in db.execute(stmt).all()]
    )
    return len(ranked), ranked[offset:offset + limit]


def _pager(path: str, page: int, last: int) -> str:
    """Links to other pages of a list: the neighbours, every 10th page of the
    current hundred and every 100th overall, so any page is three links from
    page 1 however long the list grows."""
    if last <= 1:
        return ""
    block = page // 100 * 100
    wanted = {1, last, *range(page - 5, page + 6), *range(block, block + 101, 10),
              *range(100, last + 1, 100)}
    links = [
        f"<strong>{p}</strong>" if p == page
        else _a(path if p == 1 else f"{path}?page={p}", str(p))
        for p in sorted(p for p in wanted if 1 <= p <= last)
    ]
    return f'<p style="line-height:1.8">Page {page} of {last:,}: {" · ".join(links)}</p>'


def _notices_page(db: Session, page: int) -> tuple[int, str]:
    from sqlalchemy import func, select
    from sqlalchemy.orm import selectinload

    from warn_v2.db.models import Notice

    visible = Notice.is_superseded.is_(False)
    total = db.scalar(select(func.count()).select_from(Notice).where(visible)) or 0
    rows = list(db.scalars(
        select(Notice)
        .options(selectinload(Notice.location))
        .where(visible)
        # The notices API's default order (routes/notices.py).
        .order_by(Notice.notice_date.desc().nullslast(), Notice.scraped_at.desc(),
                  Notice.notice_id)
        .offset((page - 1) * _PAGE_SIZE)
        .limit(_PAGE_SIZE)
    ))
    return total, f"<h2 {_H2}>WARN notices, newest first</h2>" + _notice_list(rows)


def _companies_page(db: Session, page: int) -> tuple[int, str]:
    total, rows = _largest_companies(db, _PAGE_SIZE, (page - 1) * _PAGE_SIZE)
    return total, f"<h2 {_H2}>Employers by workers affected</h2>" + _company_list(rows)


_LIST_PAGES = {"/notices": _notices_page, "/companies": _companies_page}


def _list_meta(path: str, page: int, db: Session | None) -> PageMeta:
    """/notices and /companies: one page of the list, with links to its rows
    and to the other pages, so crawlers can walk to every detail page. Page 2
    onwards is its own canonical URL (``?page=N``)."""
    title, desc = _APP_PAGES_META[path]
    name = title.split(" — ")[0]
    body = None
    if db is not None:
        try:
            total, body = _LIST_PAGES[path](db, page)
        except Exception:
            logger.exception("list page %s?page=%s failed", path, page)
            body = None
        else:
            last = -(-total // _PAGE_SIZE)
            if page > max(last, 1):
                return _not_found(f"{path}?page={page}")
            body += _pager(path, page, last)
    if page > 1:
        title = f"{name} — Page {page} — WARN Index"
        desc = f"Page {page}. {desc}"
    return PageMeta(
        title,
        desc,
        path if page == 1 else f"{path}?page={page}",
        json_ld=_breadcrumb_json_ld([("Home", "/"), (name, path)]),
        fallback_html=body,
        # Without its rows a later page can't be told from one past the end.
        noindex=page > 1 and body is None,
    )


def _recent(db: Session, limit: int, **where: Any) -> list[Any]:
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload

    from warn_v2.db.models import Notice

    stmt = (
        select(Notice)
        .options(selectinload(Notice.location))
        .where(Notice.is_superseded.is_(False))
        .order_by(Notice.notice_date.desc().nullslast(), Notice.notice_id)
        .limit(limit)
    )
    if "state" in where:
        stmt = stmt.where(Notice.state == where["state"])
    if "company_ids" in where:
        stmt = stmt.where(Notice.company_id.in_(where["company_ids"]))
    return list(db.scalars(stmt))


def _states_list() -> str:
    from warn_v2.states import STATE_NAMES

    links = " · ".join(_a(f"/states/{c}", STATE_NAMES[c]) for c in sorted(STATE_NAMES))
    return f'<h2 {_H2}>WARN layoffs by state</h2><p style="line-height:1.8">{links}</p>'


def _home_body(db: Session | None) -> str | None:
    body = ""
    if db is not None:
        try:
            latest = _recent(db, _HOME_NOTICES)
        except Exception:
            latest = []
        if latest:
            body += f"<h2 {_H2}>Latest WARN notices</h2>" + _notice_list(latest)
    return body + _states_list()


def _state_body(code: str, name: str, db: Session | None) -> str | None:
    if db is None:
        return None
    try:
        latest = _recent(db, _STATE_NOTICES, state=code)
    except Exception:
        return None
    body = f"<h2 {_H2}>Latest WARN notices in {escape(name)}</h2>"
    body += _notice_list(latest) if latest else f"<p>No {escape(name)} notices yet.</p>"
    body += (
        f"<p>{_a(f'/notices?state={code}', f'Search every {name} notice')} · "
        f"{_a(f'/states/{code}/feed.rss', 'RSS feed')}</p>"
    )
    try:
        from warn_v2.db.models import Notice

        _, employers = _largest_companies(db, _STATE_EMPLOYERS, where=Notice.state == code)
    except Exception:
        employers = []
    if employers:
        body += (
            f"<h2 {_H2}>Employers with the most workers affected in {escape(name)}</h2>"
            + _company_list(employers)
        )
    return body


def _company_meta(cid: int, db: Session | None) -> PageMeta:
    """Company detail. A merged duplicate canonicalises to the company it was
    merged into, and its copy describes that company's whole history, which
    is what the page shows. Without a DB (or on a DB error) the page is
    served with a generic title rather than a false 404."""
    from sqlalchemy import distinct, func, or_, select

    from warn_v2.db.models import Company, Notice

    comp = canon = None
    stats = None
    if db is not None:
        try:
            comp = db.get(Company, cid)
            if comp is not None:
                canon_id = comp.canonical_company_id or comp.id
                canon = comp if canon_id == comp.id else db.get(Company, canon_id)
                members = select(Company.id).where(
                    or_(Company.id == canon_id, Company.canonical_company_id == canon_id)
                )
                stats = db.execute(
                    select(
                        func.count(),
                        func.sum(Notice.counted_layoffs),
                        func.count(distinct(Notice.state)),
                        func.min(Notice.notice_date),
                        func.max(Notice.notice_date),
                    ).where(Notice.company_id.in_(members), Notice.is_superseded.is_(False))
                ).one()
        except Exception:
            comp = canon = stats = None
        else:
            if comp is None:
                return _not_found(f"/companies/{cid}")

    if canon is None or stats is None:
        name = f"Company #{cid}"
        return PageMeta(
            f"{name} Layoffs & WARN Notices — WARN Index",
            f"Worker Adjustment and Retraining Notification (WARN) filings, plant "
            f"closures, and layoff history for {name}.",
            f"/companies/{cid}",
        )

    # The page's own name (as the client titles it too), with the history and
    # canonical URL of the company it was merged into.
    name = comp.name if comp is not None else canon.name
    path = f"/companies/{canon.id}"
    body = _safe(_company_body, db, canon, name) if stats[0] else None
    n, workers, n_states, first, last = stats
    if n:
        parts = [f"{name}: {n:,} WARN layoff notice{'s' if n != 1 else ''}"]
        if first:
            parts.append(f" since {first.year}")
        if workers:
            parts.append(f", affecting {workers:,} workers")
        parts.append(f" in {n_states} state{'s' if n_states != 1 else ''}.")
        if last:
            parts.append(f" Latest filing {_fmt_day(last)}.")
        desc = "".join(parts)
    else:
        desc = f"WARN layoff notice history for {name}."
    return PageMeta(
        f"{name} Layoffs & WARN Notices — WARN Index",
        desc,
        path,
        json_ld=_breadcrumb_json_ld([
            ("Home", "/"),
            ("Companies", "/companies"),
            (name, path),
        ]),
        # A company whose every notice was superseded has nothing to show.
        noindex=not n,
        fallback_html=body,
    )


def _company_body(db: Session, canon: Any, name: str) -> str | None:
    """Everything the site knows about one employer: a summary in words, its
    layoffs by year and place, its filings, its corporate family and other
    names, and other employers nearby and in its industry. A company with a
    single notice would otherwise repeat that notice's page; the last two
    sections are what only this page has."""
    from collections import Counter

    from sqlalchemy import or_, select

    from warn_v2.api.routes.companies import (
        company_related,
        list_company_family,
        list_company_members,
    )
    from warn_v2.companies.naics import industry_trusted
    from warn_v2.db.models import Company, Location, Notice

    member_ids = list(db.scalars(select(Company.id).where(
        or_(Company.id == canon.id, Company.canonical_company_id == canon.id)
    )))
    filings = _recent(db, _COMPANY_NOTICES, company_ids=member_ids)
    if not filings:
        return None
    # Light rows for every filing, not just the latest shown: a few thousand
    # at most for the largest employers.
    rows = db.execute(
        select(Notice.notice_id, Notice.notice_date, Notice.state, Notice.layoff_count,
               Notice.counted_layoffs,
               Notice.closure_category, Location.city)
        .outerjoin(Location, Notice.location_id == Location.id)
        .where(Notice.company_id.in_(member_ids), Notice.is_superseded.is_(False))
    ).all()

    def place(r: Any) -> str:
        return f"{r.city}, {r.state}" if r.city else (state_name(r.state) or r.state)

    def tally(key: Any) -> dict[Any, list[int]]:
        out: dict[Any, list[int]] = {}
        for r in rows:
            k = key(r)
            if k is not None:
                bucket = out.setdefault(k, [0, 0])
                bucket[0] += 1
                bucket[1] += r.counted_layoffs or 0
        return out

    n = len(rows)
    workers = sum(r.counted_layoffs or 0 for r in rows)
    by_year = tally(lambda r: r.notice_date.year if r.notice_date else None)
    by_state = tally(lambda r: r.state)
    sites = Counter(place(r) for r in rows)

    # --- Summary, in sentences ---
    if n == 1:
        only = rows[0]
        text = (
            f"{escape(name)} has one WARN notice on record, "
            f"for its site in {escape(place(only))}"
        )
        if only.notice_date:
            text += f", filed on {_fmt_day(only.notice_date)}"
        if only.layoff_count:
            text += f" and covering {only.layoff_count:,} workers"
        summary = [text + "."]
    else:
        text = f"{escape(name)} has filed {n:,} WARN notices"
        if len(by_year) > 1:
            text += f" between {min(by_year)} and {max(by_year)}"
        elif by_year:
            text += f" in {min(by_year)}"
        text += (
            f", for {len(sites):,} location{'s' if len(sites) != 1 else ''}"
            f" in {len(by_state)} state{'s' if len(by_state) != 1 else ''}"
        )
        if workers:
            text += f", covering {workers:,} workers in total"
        summary = [text + "."]
        largest = max(rows, key=lambda r: (r.layoff_count or 0, r.notice_id))
        if largest.layoff_count:
            link = _a(f"/notices/{largest.notice_id}",
                      f"{largest.layoff_count:,} workers in {place(largest)}")
            when = f" on {_fmt_day(largest.notice_date)}" if largest.notice_date else ""
            summary.append(f"Its largest single filing was {link}{when}.")
    closures = sum(1 for r in rows if r.closure_category == "Closure")
    if closures:
        summary.append(
            "The notice was for a site closure." if n == 1
            else f"{closures:,} of the notices {'was' if closures == 1 else 'were'} "
                 "for a site closure."
        )
    if canon.naics_desc and industry_trusted(canon.enrichment_confidence):
        code = f" (NAICS {escape(canon.naics_code)})" if canon.naics_code else ""
        summary.append(f"Industry: {escape(canon.naics_desc)}{code}.")
    site = _external(canon.website, re.sub(r"^https?://(www\.)?|/$", "", canon.website or ""))
    if site:
        summary.append(f"Website: {site}.")
    body = f'<p style="line-height:1.6;margin:0 0 1.5rem">{" ".join(summary)}</p>'

    # --- By year and by place ---
    if len(by_year) > 1:
        years = "".join(
            f"<li>{year}: {escape(_counts(*by_year[year]))}</li>" for year in sorted(by_year)
        )
        body += f"<h2 {_H2}>{escape(name)} layoffs by year</h2><ul {_LIST}>{years}</ul>"
    states = "".join(
        f"<li>{_a(f'/states/{st}', state_name(st) or st)}: {escape(_counts(*by_state[st]))}</li>"
        for st in sorted(by_state, key=lambda st: (-by_state[st][1], -by_state[st][0], st))
    )
    body += f"<h2 {_H2}>Where {escape(name)} has laid off workers</h2><ul {_LIST}>{states}</ul>"
    if len(sites) > 1:
        top = sites.most_common(_COMPANY_SITES)
        body += "<p>Sites: " + escape(" · ".join(
            f"{where} ({count})" if count > 1 else where for where, count in top
        ))
        if len(sites) > len(top):
            body += f" and {len(sites) - len(top):,} more"
        body += ".</p>"

    # --- Filings ---
    body += f"<h2 {_H2}>WARN notices filed by {escape(name)}</h2>" + _notice_list(filings)
    if n > len(filings):
        body += f"<p>Showing the latest {len(filings)} of {n:,} notices.</p>"

    # --- Corporate family and other names ---
    family = [m for m in list_company_family(canon.id, db) if not m.is_self]
    if family:
        body += f"<h2 {_H2}>Companies in the same corporate family</h2>" + _company_list(
            [(m.company_id, m.name, m.notice_count, m.layoff_total) for m in family]
        )
    # Minus this page's own name: a merged duplicate is one of the aliases.
    aliases = [m for m in list_company_members(canon.id, db) if m.name != name]
    if aliases:
        body += f"<h2 {_H2}>Also filed as</h2><p>" + escape(
            " · ".join(m.name for m in aliases[:_COMPANY_SITES])
        ) + "</p>"

    # --- Other employers nearby and in the same industry ---
    related = company_related(db, canon)

    def others(heading: str, companies: list[Any]) -> str:
        if not companies:
            return ""
        return f"<h2 {_H2}>{escape(heading)}</h2>" + _company_list([
            (c.company_id, c.name, c.notice_count, c.layoff_total, c.last_notice)
            for c in companies
        ])

    body += others(f"Other employers with WARN notices in {related.place}", related.nearby)
    body += others(
        f"Other {related.industry} employers with layoffs in "
        f"{state_name(related.state or '') or related.state}",
        related.same_industry,
    )
    return body


def _notice_meta(nid: str, db: Session | None) -> PageMeta:
    """Notice detail: employer, place, date and size in the title and
    description, so each of ~100k pages reads as its own document. A
    superseded notice (a duplicate of a later filing) is noindexed."""
    from warn_v2.db.models import Notice

    path = f"/notices/{nid}"
    notc = None
    if db is not None:
        try:
            notc = db.get(Notice, nid)
            city = notc.location.city if notc is not None and notc.location else None
        except Exception:
            db = notc = None
        else:
            if notc is None:
                return _not_found(path)

    if notc is None:
        return PageMeta(
            "WARN Layoff Notice Filing — WARN Index",
            "Worker Adjustment and Retraining Notification (WARN) advance notice "
            "filing details from official state labor records.",
            path,
        )

    st = notc.state
    place = f"{city}, {st}" if city else (state_name(st) or st)
    when = f" ({notc.notice_date:%b %Y})" if notc.notice_date else ""
    if notc.layoff_count:
        title = f"{notc.employer} Layoffs: {notc.layoff_count:,} Workers in {place}{when}"
    else:
        title = f"{notc.employer} WARN Notice in {place}{when}"
    desc = f"{notc.employer} filed a WARN notice in {place}"
    if notc.notice_date:
        desc += f" on {_fmt_day(notc.notice_date)}"
    details = []
    if notc.layoff_count:
        details.append(f"{notc.layoff_count:,} workers affected")
    if notc.closure_type:
        details.append(notc.closure_type.strip().lower())
    if notc.effective_date:
        est = " (estimated)" if notc.effective_date_estimated else ""
        details.append(f"effective {_fmt_day(notc.effective_date)}{est}")
    desc += (": " + ", ".join(details) + ".") if details else "."
    return PageMeta(
        f"{title} — WARN Index",
        desc,
        path,
        image=f"/og/notices/{nid}.png",
        json_ld=_breadcrumb_json_ld([
            ("Home", "/"),
            ("Notices", "/notices"),
            (f"{notc.employer} ({st})", path),
        ]),
        noindex=notc.is_superseded,
        fallback_html=_safe(_notice_body, notc, place),
    )


def _safe(render: Any, *args: Any) -> str | None:
    """Body content is an extra: a DB hiccup while building it drops the
    content, never the page (the head tags are already resolved)."""
    try:
        return render(*args)
    except Exception:
        logger.exception("SEO body %s failed", getattr(render, "__name__", render))
        return None


def _notice_body(n: Any, place: str) -> str:
    employer = (
        _a(f"/companies/{n.company.canonical_company_id or n.company.id}", n.employer)
        if n.company is not None
        else escape(n.employer)
    )
    st_name = state_name(n.state) or n.state
    rows = [("Employer", employer)]
    rows.append(("Location", f"{escape(place)} ({_a(f'/states/{n.state}', st_name)})"))
    if n.address:
        rows.append(("Address as filed", escape(n.address)))
    if n.layoff_count:
        rows.append(("Workers affected", f"{n.layoff_count:,}"))
    if n.event_id and n.event_id != n.notice_id and not n.is_superseded:
        earlier = _a(f"/notices/{n.event_id}", "earlier notice")
        if n.counted_layoffs is None:
            added = ""
        elif n.counted_layoffs == 0:
            added = "No additional workers: "
        else:
            word = "worker" if n.counted_layoffs == 1 else "workers"
            added = f"{n.counted_layoffs:,} additional {word}: "
        rows.append(("Counted in totals",
                     f"{added}this filing restates an {earlier} for the same layoff"))
    if n.closure_type:
        rows.append(("Type", escape(n.closure_type.strip())))
    if n.notice_date:
        rows.append(("Notice date", _fmt_day(n.notice_date)))
    if n.effective_date:
        est = " (estimated)" if n.effective_date_estimated else ""
        rows.append(("Effective date", _fmt_day(n.effective_date) + est))
    sources = [
        x for x in (
            _external(n.raw_notice_url, "Original notice"),
            _external(n.source_url, "State agency listing"),
        ) if x
    ]
    if sources:
        rows.append(("Source", " · ".join(sources)))
    dl = "".join(
        f'<dt style="font-weight:600">{label}</dt><dd style="margin:0 0 0.5rem">{value}</dd>'
        for label, value in rows
    )
    return (
        f"<h2 {_H2}>Notice details</h2><dl style=\"margin:0 0 1.5rem\">{dl}</dl>"
        f"<p>{_a(f'/states/{n.state}', f'More WARN layoffs in {st_name}')}</p>"
    )


def _head_tags(meta: PageMeta) -> str:
    """The block of canonical/OG/Twitter/JSON-LD tags injected before </head>."""
    t = escape(meta.title, quote=True)
    d = escape(meta.description, quote=True)
    url = escape(meta.canonical, quote=True)
    base = escape(site_base_url(), quote=True)
    feed = base + "/feed.rss"
    image = base + escape(meta.image, quote=True)
    tags = [
        # A noindexed page shouldn't also nominate itself as canonical.
        '    <meta name="robots" content="noindex" />'
        if meta.noindex
        else f'    <link rel="canonical" href="{url}" />',
        '    <meta property="og:site_name" content="WARN Index" />',
        '    <meta property="og:type" content="website" />',
        f'    <meta property="og:title" content="{t}" />',
        f'    <meta property="og:description" content="{d}" />',
        f'    <meta property="og:url" content="{url}" />',
        f'    <meta property="og:image" content="{image}" />',
        '    <meta property="og:image:width" content="1200" />',
        '    <meta property="og:image:height" content="630" />',
        '    <meta name="twitter:card" content="summary_large_image" />',
        f'    <meta name="twitter:title" content="{t}" />',
        f'    <meta name="twitter:description" content="{d}" />',
        f'    <meta name="twitter:image" content="{image}" />',
        (
            '    <link rel="alternate" type="application/rss+xml" '
            f'title="WARN Index — latest notices" href="{feed}" />'
        ),
    ]
    if meta.json_ld:
        ld_payload = meta.json_ld
        ld_str = json.dumps(ld_payload, indent=2, ensure_ascii=False).replace("</", "<\\/")
        tags.append(f'    <script type="application/ld+json">\n{ld_str}\n    </script>')
    return "\n" + "\n".join(tags)


def render_index(base_html: str, meta: PageMeta) -> str:
    """Return ``base_html`` with its title/description overridden for ``meta``
    and the canonical/OG/Twitter/JSON-LD tags injected before ``</head>``.
    Also injects a lightweight semantic fallback inside ``<div id="root">``
    so crawlers receive meaningful HTML content even without executing JS.
    """
    title = escape(meta.title)
    desc = escape(meta.description, quote=True)

    html = re.sub(
        r"<title>.*?</title>",
        lambda _m: f"<title>{title}</title>",
        base_html,
        count=1,
        flags=re.DOTALL,
    )
    html = re.sub(
        r'(<meta\s+name="description"\s+content=")[^"]*(")',
        lambda m: m.group(1) + desc + m.group(2),
        html,
        count=1,
    )
    if "</head>" in html:
        html = html.replace("</head>", _head_tags(meta) + "\n  </head>", 1)

    # Provide crawler/no-JS semantic body fallback within root container
    h1_text = escape(meta.title)
    p_text = escape(meta.description)
    fallback = (
        '<div id="root">'
        '<main style="max-width:48rem;margin:2rem auto;'
        'padding:1rem;font-family:system-ui,sans-serif">'
        f'<h1 style="font-size:1.75rem;font-weight:700;margin-bottom:0.75rem">{h1_text}</h1>'
        '<p style="color:#475569;font-size:1.1rem;line-height:1.6;'
        f'margin-bottom:1.5rem">{p_text}</p>'
        f"{meta.fallback_html or ''}"
        '<nav style="display:flex;gap:1rem;font-size:0.875rem">'
        '<a href="/" style="color:#0284c7">Home</a>'
        '<a href="/notices" style="color:#0284c7">Notices</a>'
        '<a href="/companies" style="color:#0284c7">Companies</a>'
        '<a href="/states" style="color:#0284c7">States</a>'
        '<a href="/api-docs" style="color:#0284c7">Data &amp; API</a>'
        '</nav>'
        '</main>'
        '</div>'
    )
    html = re.sub(
        r'<div id=["\']?root["\']?>.*?</div>',
        lambda _m: fallback,
        html,
        count=1,
        flags=re.DOTALL,
    )
    return html
