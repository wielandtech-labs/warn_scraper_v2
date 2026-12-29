"""Find relevant press releases and news posts on a company's own website."""
from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import date
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup
from lxml import etree

from warn_v2.companies.normalize import website_domain
from warn_v2.news.article import Article
from warn_v2.news.relevance import classify, contains, names_brand, norm
from warn_v2.news.web import Web, page_text, parse_date, published_date, url_date

MAX_LISTINGS = 3  # feeds and newsroom pages read per company
MAX_UNDATED = 6  # articles opened only to learn their date
MIN_TITLE = 20  # shorter link texts are menus ("Acquisitions", "Expansion")

# The last path segment of a newsroom page, best first. Matching the segment
# whole keeps out single articles and "/newport-news-shipbuilding".
_LISTING = [
    re.compile(p)
    for p in (
        r"^press(-?(releases?|room|cent(er|re)))?(-page)?$",
        r"^(news-?room|media-?(room|cent(er|re))|in-the-news)$",
        r"^(company-|latest-)?news(-?(and|&)-?(events|media|insights|press))?(-releases?)?$",
        r"^(media|blog|announcements)$",
    )
]


def belongs_to(domain: str, homepage: str, names: Sequence[str]) -> bool:
    """Whether a stored website is really this company's: enrichment sometimes
    matches a namesake or an unrelated organisation (issue #564)."""
    label = re.sub(r"[^a-z0-9]", "", domain.split(".")[-2])
    text = norm(page_text(homepage))
    for name in names:
        squashed = name.replace(" ", "")
        if len(label) >= 3 and (squashed.startswith(label) or label.startswith(squashed)):
            return True
        if contains(text, name):
            return True
    return False


def find_articles(
    web: Web, website: str | None, names: Sequence[str], start: date, end: date
) -> list[Article]:
    domain = website_domain(website)
    if not domain:
        return []
    home = web.get(f"https://{domain}/") or web.get(f"https://www.{domain}/")
    if home is None or not belongs_to(domain, home[0], names):
        return []

    # url -> (title, date if known)
    links: dict[str, tuple[str, date | None]] = {}
    queue = _feeds(*home, domain) + _listings(*home, domain)
    seen: set[str] = set()
    while queue and len(seen) < MAX_LISTINGS:
        url = queue.pop(0)
        if url in seen:
            continue
        seen.add(url)
        page = web.get(url)
        if page is None:
            continue
        items = _feed_items(page[0])
        if not items:
            items = _page_links(*page)
        for link, title, day in items:
            if _same_site(link, domain) and classify(title) and names_brand(title, names, domain):
                links.setdefault(link, (title, day or url_date(link)))

    found = []
    opened = 0
    for link, (title, day) in links.items():
        if day is None and opened < MAX_UNDATED:
            opened += 1
            page = web.get(link)
            day = published_date(page[0]) if page else None
        if day is not None and start <= day <= end:
            found.append(Article(link, title, domain, "company", day))
    return found


def _same_site(url: str, domain: str) -> bool:
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and (
        host == domain or host.endswith("." + domain)
    )


def _join(base: str, href: str) -> str:
    try:
        return urljoin(base, href.strip()).split("#")[0]
    except ValueError:  # e.g. an unbalanced IPv6 bracket
        return ""


def _feeds(html: str, base: str, domain: str) -> list[str]:
    soup = BeautifulSoup(html, "lxml")
    out = []
    for tag in soup.find_all("link", type=re.compile(r"(rss|atom)\+xml"), href=True):
        url = _join(base, str(tag["href"]))
        if _same_site(url, domain) and "comments" not in url:
            out.append(url)
    return out[:1]


def _listings(html: str, base: str, domain: str) -> list[str]:
    ranked: dict[str, int] = {}
    for a in BeautifulSoup(html, "lxml").find_all("a", href=True):
        url = _join(base, str(a["href"]))
        if not _same_site(url, domain):
            continue
        parts = urlsplit(url)
        segment = re.sub(r"\.\w+$", "", parts.path.rstrip("/").split("/")[-1].lower())
        if not segment and (parts.hostname or "").split(".")[0] in ("news", "newsroom", "press"):
            segment = "newsroom"
        rank = next((i for i, p in enumerate(_LISTING) if p.match(segment)), None)
        if rank is not None:
            ranked.setdefault(url, rank)
    return sorted(ranked, key=lambda u: ranked[u])


def _feed_items(body: str) -> list[tuple[str, str, date | None]]:
    """RSS or Atom entries as (link, title, date); [] when it isn't a feed."""
    if not re.search(r"<(rss|feed|rdf:RDF)\b", body[:2000]):
        return []
    parser = etree.XMLParser(resolve_entities=False, no_network=True, recover=True)
    root = etree.fromstring(body.encode(), parser)
    if root is None:
        return []
    items = []
    for item in root.iter("{*}item", "{*}entry"):
        title = " ".join((item.findtext("{*}title") or "").split())
        link = (item.findtext("{*}link") or "").strip()
        if not link:  # Atom
            tag = item.find("{*}link")
            link = tag.get("href", "") if tag is not None else ""
        raw = next(
            (t for k in ("pubDate", "published", "date", "updated")
             if (t := item.findtext("{*}" + k))),
            None,
        )
        if title and link:
            items.append((link, title, parse_date(raw)))
    return items


def _page_links(html: str, base: str) -> list[tuple[str, str, date | None]]:
    out: list[tuple[str, str, date | None]] = []
    for a in BeautifulSoup(html, "lxml").find_all("a", href=True):
        # A card's link wraps date, headline and teaser: take its heading.
        heading = a.find(re.compile(r"^h[1-6]$"))
        title = " ".join((heading or a).get_text(" ").split())
        if MIN_TITLE <= len(title) <= 250:
            out.append((_join(base, str(a["href"])), title, None))
    return out
