"""Download and store per-notice PDFs; enrich notices with extracted fields.

For each notice with a ``raw_notice_url`` and no ``pdf_path``:
  1. Fetch the PDF.
  2. Save it under ``pdf_dir/{state}/{notice_id}.pdf``.
  3. Extract available fields (layoff_count, effective_date, address, city, zip,
     occupations).
  4. Apply extracted data back to the notice using fill-in / update semantics.

Usage::

    warn-v2 download-pdfs --state AK
    warn-v2 download-pdfs --state CT --limit 200
    warn-v2 download-pdfs --dry-run
"""
from __future__ import annotations

import logging
from pathlib import Path

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from warn_v2.db.models import Notice, NoticeOccupation
from warn_v2.db.session import session_scope
from warn_v2.pdf_extract import extract_warn_fields
from warn_v2.pipeline.storage import enrich_notice_location
from warn_v2.scrapers.registry import all_states, get_scraper

log = logging.getLogger(__name__)

_BATCH_COMMIT = 50

_UA = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) warn-v2/0.1"
    )
}


def _pdf_states() -> frozenset[str]:
    """Return the set of state codes whose raw_notice_url is a direct PDF link.

    States where raw_notice_url is an HTML intermediary page (e.g. GA, which
    uses a GravityView entry page) are excluded — they have a dedicated
    state-specific enricher (e.g. enrich_ga) that handles both field extraction
    and PDF download.
    """
    result = set()
    for code in all_states():
        try:
            scraper = get_scraper(code)
            if getattr(scraper, "raw_notice_url_is_pdf", True):
                result.add(code)
        except Exception:
            result.add(code)  # unknown → include by default
    return frozenset(result)


def download_pdfs(
    state: str | None = None,
    *,
    limit: int | None = None,
    dry_run: bool = False,
    pdf_dir: Path = Path("/var/pdfs"),
) -> dict[str, int]:
    """Download and enrich PDFs for notices that have ``raw_notice_url`` but no ``pdf_path``.

    Only processes states where ``raw_notice_url`` is a direct PDF link
    (``scraper.raw_notice_url_is_pdf is True``).  States like GA, whose
    ``raw_notice_url`` points to an HTML intermediary page, are skipped here
    and handled by their own enricher (e.g. ``warn-v2 enrich-ga``).

    Returns ``{"fetched": N, "enriched": N, "skipped": N, "errors": N}``.
    """
    stats = {"fetched": 0, "enriched": 0, "skipped": 0, "errors": 0}

    # Determine which states to process.
    if state is not None:
        target_state = state.upper()
        scraper = get_scraper(target_state)
        if not getattr(scraper, "raw_notice_url_is_pdf", True):
            log.warning(
                "download-pdfs: %s raw_notice_url is not a direct PDF link "
                "(raw_notice_url_is_pdf=False) — use the state-specific enricher instead",
                target_state,
            )
            return stats
        state_filter: frozenset[str] = frozenset([target_state])
    else:
        state_filter = _pdf_states()
        log.info(
            "download-pdfs: limiting to %d PDF-bearing states: %s",
            len(state_filter),
            ", ".join(sorted(state_filter)),
        )

    stmt = (
        select(Notice)
        .where(
            Notice.raw_notice_url.isnot(None),
            Notice.pdf_path.is_(None),
            Notice.state.in_(state_filter),
        )
        .order_by(Notice.notice_date.desc().nullslast())
    )
    if limit is not None:
        stmt = stmt.limit(limit)

    with session_scope() as session:
        notices = session.scalars(stmt).all()
        log.info(
            "download-pdfs: %d notice(s) to process%s",
            len(notices),
            f" [state={state.upper()}]" if state else "",
        )

        pending_commit = 0
        for notice in notices:
            # Isolate each notice in a SAVEPOINT so an unexpected error rolls
            # back only that notice, leaving the in-flight batch intact, then
            # log and carry on. Without this a single poison row aborts the
            # whole job (and every nightly retry) — e.g. a location ZIP-promotion
            # hitting uq_locations_state_city_zip.
            try:
                with session.begin_nested():
                    result = _process_one(
                        session, notice, pdf_dir=pdf_dir, dry_run=dry_run
                    )
            except Exception:
                log.exception(
                    "download-pdfs: unexpected error on %s %s — skipping",
                    notice.state, notice.notice_id[:8],
                )
                result = "errors"
            stats[result] += 1
            if result in ("fetched", "enriched"):
                pending_commit += 1
                if pending_commit >= _BATCH_COMMIT:
                    if not dry_run:
                        session.commit()
                    pending_commit = 0

        if pending_commit and not dry_run:
            session.commit()

    log.info(
        "download-pdfs done: fetched=%d enriched=%d skipped=%d errors=%d",
        stats["fetched"], stats["enriched"], stats["skipped"], stats["errors"],
    )
    return stats


def prune_non_pdf(
    state: str | None = None,
    *,
    dry_run: bool = False,
    pdf_dir: Path = Path("/var/pdfs"),
) -> dict[str, int]:
    """Remove stored files that are not actually PDFs and clear their pdf_path.

    Earlier versions of ``download_pdfs`` stored any 200 response — including
    HTML detail/error pages — as ``{notice_id}.pdf``. This scans every notice
    with a ``pdf_path``, magic-byte checks the file, and deletes non-PDFs so the
    notice becomes eligible for a correct re-fetch (or none, now that non-PDF
    states are excluded).

    Returns ``{"checked": N, "pruned": N, "missing": N, "kept": N}``.
    """
    stats = {"checked": 0, "pruned": 0, "missing": 0, "kept": 0}

    stmt = select(Notice).where(Notice.pdf_path.isnot(None))
    if state is not None:
        stmt = stmt.where(Notice.state == state.upper())

    with session_scope() as session:
        pending_commit = 0
        for notice in session.scalars(stmt):
            stats["checked"] += 1
            if notice.pdf_path is None:
                continue
            abs_path = pdf_dir / notice.pdf_path
            try:
                magic = abs_path.open("rb").read(4)
            except OSError:
                # File vanished from the PVC — clear the dangling reference.
                log.warning(
                    "%s %s: stored file %s missing — clearing pdf_path",
                    notice.state, notice.notice_id[:8], notice.pdf_path,
                )
                stats["missing"] += 1
                if not dry_run:
                    notice.pdf_path = None
                    pending_commit += 1
                continue

            if magic == b"%PDF":
                stats["kept"] += 1
                continue

            log.info(
                "%s %s: %s is not a PDF (magic %r) — pruning",
                notice.state, notice.notice_id[:8], notice.pdf_path, magic,
            )
            stats["pruned"] += 1
            if not dry_run:
                abs_path.unlink(missing_ok=True)
                notice.pdf_path = None
                pending_commit += 1

            if pending_commit >= _BATCH_COMMIT:
                session.commit()
                pending_commit = 0

        if pending_commit:
            session.commit()

    log.info(
        "prune-non-pdf done: checked=%d pruned=%d missing=%d kept=%d",
        stats["checked"], stats["pruned"], stats["missing"], stats["kept"],
    )
    return stats


def re_extract(
    state: str | None = None,
    *,
    limit: int | None = None,
    dry_run: bool = False,
    pdf_dir: Path = Path("/var/pdfs"),
) -> dict[str, int]:
    """Re-run field extraction over already-stored PDFs (no network).

    ``download_pdfs`` extracts fields only once, at download time — PDFs stored
    before extractor improvements (e.g. the OCR fallback) keep whatever was
    extracted back then. This re-reads every stored PDF with the current
    extractor and applies fields via the same fill-in/update semantics.

    Returns ``{"considered": N, "enriched": N, "missing": N, "errors": N}``.
    """
    stats = {"considered": 0, "enriched": 0, "missing": 0, "errors": 0}

    stmt = select(Notice).where(Notice.pdf_path.isnot(None))
    if state is not None:
        stmt = stmt.where(Notice.state == state.upper())
    stmt = stmt.order_by(Notice.notice_date.desc().nullslast())
    if limit is not None:
        stmt = stmt.limit(limit)

    with session_scope() as session:
        pending_commit = 0
        for notice in session.scalars(stmt):
            stats["considered"] += 1
            if notice.pdf_path is None:
                continue
            abs_path = pdf_dir / notice.pdf_path
            try:
                pdf_bytes = abs_path.read_bytes()
            except OSError:
                log.warning(
                    "%s %s: stored file %s missing — skipping (run --prune-non-pdf)",
                    notice.state, notice.notice_id[:8], notice.pdf_path,
                )
                stats["missing"] += 1
                continue

            try:
                fields = extract_warn_fields(pdf_bytes, notice.state)
            except Exception as e:
                log.warning(
                    "%s %s: extraction failed: %s", notice.state, notice.notice_id[:8], e
                )
                stats["errors"] += 1
                continue

            # Dry run: count PDFs with extractable fields (apply would no-op).
            if fields and (dry_run or _apply_fields(session, notice, fields, dry_run=False)):
                stats["enriched"] += 1
                log.info(
                    "%s %s: re-extracted%s",
                    notice.state, notice.notice_id[:8], _format_enriched(fields),
                )
                if not dry_run:
                    pending_commit += 1
                    if pending_commit >= _BATCH_COMMIT:
                        session.commit()
                        pending_commit = 0

        if pending_commit:
            session.commit()

    log.info(
        "re-extract done: considered=%d enriched=%d missing=%d errors=%d",
        stats["considered"], stats["enriched"], stats["missing"], stats["errors"],
    )
    return stats


def _follows_landing_page(state: str) -> bool:
    """Whether this state's raw_notice_url may be an HTML notice page that
    links the PDF (scraper attribute ``pdf_via_landing_page``)."""
    try:
        return bool(getattr(get_scraper(state), "pdf_via_landing_page", False))
    except Exception:
        return False


def _landing_pdf_url(html: bytes, page_url: str) -> str | None:
    """The one PDF a notice landing page links from its article body, or None
    when it links none or several (ambiguous: don't guess)."""
    from urllib.parse import urljoin, urlparse

    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    body = soup.find("article") or soup.find("main") or soup
    urls = {
        urljoin(page_url, str(a["href"]))
        for a in body.find_all("a", href=True)
        if urlparse(str(a["href"])).path.lower().endswith(".pdf")
    }
    return urls.pop() if len(urls) == 1 else None


def _process_one(
    session: Session, notice: Notice, *, pdf_dir: Path, dry_run: bool
) -> str:
    """Fetch, store, and enrich one notice's PDF. Returns result key for stats."""
    url = notice.raw_notice_url
    if not url:
        return "skipped"

    try:
        r = httpx.get(url, headers=_UA, timeout=30, follow_redirects=True)
        r.raise_for_status()
        pdf_bytes = r.content
    except httpx.HTTPError as e:
        log.warning("%s %s: fetch failed: %s", notice.state, notice.notice_id[:8], e)
        return "errors"

    content_type = r.headers.get("content-type", "")
    is_pdf = "pdf" in content_type.lower() or pdf_bytes[:4] == b"%PDF"
    if not is_pdf and _follows_landing_page(notice.state):
        pdf_url = _landing_pdf_url(pdf_bytes, str(r.url))
        if pdf_url is not None:
            try:
                r = httpx.get(pdf_url, headers=_UA, timeout=30, follow_redirects=True)
                r.raise_for_status()
                pdf_bytes = r.content
            except httpx.HTTPError as e:
                log.warning("%s %s: fetch failed: %s", notice.state, notice.notice_id[:8], e)
                return "errors"
            content_type = r.headers.get("content-type", "")
            is_pdf = "pdf" in content_type.lower() or pdf_bytes[:4] == b"%PDF"
    if not is_pdf:
        log.warning(
            "%s %s: not a PDF (content-type %r) — not storing",
            notice.state, notice.notice_id[:8], content_type,
        )
        return "errors"

    rel_path = Path(notice.state.lower()) / f"{notice.notice_id}.pdf"
    abs_path = pdf_dir / rel_path

    if not dry_run:
        state_dir = abs_path.parent
        # Guard against a legacy bug where an earlier run wrote a PDF directly to
        # the state-directory path (e.g. /var/pdfs/wi) instead of into it.  That
        # file blocks mkdir even with exist_ok=True because exist_ok only suppresses
        # the error when the *existing path is already a directory*, not when it is
        # a regular file.  Log loudly and skip rather than crashing the whole job.
        if state_dir.exists() and not state_dir.is_dir():
            log.error(
                "%s %s: storage dir path %s exists but is not a directory — "
                "remove the stale file from the PDF PVC to unblock this state",
                notice.state, notice.notice_id[:8], state_dir,
            )
            return "errors"
        state_dir.mkdir(parents=True, exist_ok=True)
        abs_path.write_bytes(pdf_bytes)
        notice.pdf_path = str(rel_path)

    log.debug(
        "%s %s: stored %dKB at %s",
        notice.state, notice.notice_id[:8], len(pdf_bytes) // 1024, rel_path,
    )

    fields = extract_warn_fields(pdf_bytes, notice.state)
    enriched = _apply_fields(session, notice, fields, dry_run=dry_run)

    log.info(
        "%s %s: fetched %dKB%s",
        notice.state,
        notice.notice_id[:8],
        len(pdf_bytes) // 1024,
        _format_enriched(fields) if fields else "",
    )

    return "enriched" if enriched else "fetched"


def _apply_fields(
    session: Session, notice: Notice, fields: dict, *, dry_run: bool
) -> bool:
    """Apply PDF-extracted fields to a notice. Returns True if any change was made."""
    if not fields or dry_run:
        return False

    changed = False

    # address: fill-in only (don't overwrite an existing value)
    if not notice.address and fields.get("address"):
        notice.address = fields["address"]
        changed = True

    # layoff_count: fill-in only, never replace the number the state published. The
    # one read from the letter is often a misread, or the total over several sites
    # that the state lists one by one (#603).
    new_count = fields.get("layoff_count")
    if new_count is not None and notice.layoff_count is None:
        notice.layoff_count = new_count
        changed = True

    # effective_date: update if NULL or our notice-period estimate
    new_date = fields.get("effective_date")
    if new_date is not None:
        if notice.effective_date is None or notice.effective_date_estimated:
            notice.effective_date = new_date
            notice.effective_date_estimated = False
            changed = True

    # location: create/upgrade using extracted city/zip
    if fields.get("city") or fields.get("zip"):
        loc_changed = enrich_notice_location(
            session,
            notice,
            city=fields.get("city"),
            zip_=fields.get("zip"),
            address=notice.address,
        )
        if loc_changed:
            changed = True

    # occupations: replace-on-re-extract (the PDF is authoritative), but an
    # extraction miss never clears rows a previous parse found.
    new_occs = fields.get("occupations")
    if new_occs:
        existing = {(o.job_title, o.count) for o in notice.occupations}
        if existing != set(new_occs):
            if notice.occupations:
                # Delete-then-flush: a title kept across a re-extract would
                # otherwise INSERT before the orphaned row's DELETE and trip
                # the (notice_id, job_title) unique constraint.
                notice.occupations.clear()
                session.flush()
            notice.occupations = [
                NoticeOccupation(job_title=title, count=count)
                for title, count in new_occs
            ]
            changed = True

    return changed


def _format_enriched(fields: dict) -> str:
    parts = []
    if "layoff_count" in fields:
        parts.append(f"layoff_count={fields['layoff_count']}")
    if "effective_date" in fields:
        parts.append(f"effective_date={fields['effective_date']}")
    if "address" in fields:
        parts.append("address=<set>")
    if "zip" in fields:
        parts.append(f"zip={fields['zip']}")
    if "occupations" in fields:
        parts.append(f"occupations={len(fields['occupations'])}")
    return " [" + ", ".join(parts) + "]" if parts else ""
