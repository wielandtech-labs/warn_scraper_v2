"""Normalize freeform WARN closure-type text into filterable categories.

State sources record the layoff-vs-closure distinction inconsistently: most pass
the raw column value through verbatim ("Closure", "Plant Closure", "Layoff",
codes like "CL"/"WR"/"lo"), a few normalize it, and many leave it null. To make
``closure_type`` filterable we batch every value into one of two canonical
buckets — ``"Closure"`` or ``"Layoff"`` — or ``None`` when the value is blank,
unrecognized, or ambiguously names both.

This is the single source of truth, imported by the storage upsert, the GA
enricher, and the backfill migration.
"""
from __future__ import annotations

import re

CLOSURE = "Closure"
LAYOFF = "Layoff"

# Whole-word codes used by a few sources (e.g. IN "lo"/"cl", WI "CL"/"WR").
_CLOSURE_CODE_RE = re.compile(r"\bcl\b")
_LAYOFF_CODE_RE = re.compile(r"\b(?:lo|wr)\b")


def normalize_closure_category(raw: str | None) -> str | None:
    """Bucket a raw closure-type string into ``"Closure"``, ``"Layoff"``, or None.

    Returns ``None`` for blank/unrecognized input and for values that name both
    a closure and a layoff (e.g. "Layoff and Closure"), which can't be cleanly
    assigned to a single bucket.
    """
    if not raw:
        return None
    s = raw.strip().lower()
    if not s:
        return None

    # "clos" covers closure / closing / permanent closures; "shut" covers IL's
    # "Shutdown" / "Shut Down".
    has_clos = "clos" in s or "shut" in s or bool(_CLOSURE_CODE_RE.search(s))
    has_layoff = (
        "layoff" in s
        or "lay off" in s
        or "lay-off" in s
        or "reduction" in s
        or "in force" in s  # IL's truncated "Red in Force"
        or "rif" in s
        or "downsiz" in s
        or "furlough" in s
        or bool(_LAYOFF_CODE_RE.search(s))
    )

    if has_clos and not has_layoff:
        return CLOSURE
    if has_layoff and not has_clos:
        return LAYOFF
    return None


def supplemental_closure_type(info: str | None) -> str:
    """Event type for a supplemental filing (IL), from its free-text description.

    A supplemental notice adds workers to an earlier notice, so it is a
    ``"Layoff"`` unless the text says the site is closing (``"clos"`` /
    ``"shut"``, but not "temporar…" or "sale clos…"; the same substrings
    ``normalize_closure_category`` treats as a closure; its bare "CL" code is
    left out because this text is prose).
    "Company will permanently close on 12/31/26 and lay off 11 additional
    workers" is a Closure here, where ``normalize_closure_category`` calls it
    ambiguous.

    The migration that converted stored rows (``…_add_notices_notes_and_is_supplemental``)
    has a SQL copy of this rule; keep the two in sync
    (``tests/test_supplemental_migration.py`` checks they agree).
    """
    s = (info or "").lower()
    if any(x in s for x in _SUPP_NOT_CLOSURE):
        return LAYOFF
    return CLOSURE if "clos" in s or "shut" in s else LAYOFF


# Text that contains "clos"/"shut" without meaning a site closing: a temporary
# closure (furloughs), a sale's closing date (seen in prod 2026-12), and words
# that merely contain the letters. Plain substrings so the migration's SQL
# LIKE copy can match exactly.
_SUPP_NOT_CLOSURE = ("temporar", "sale clos", "disclos", "enclos", "shuttl")


def closure_label(category: str | None) -> str:
    """Reader-facing name for a ``closure_category`` (share cards, social posts).
    Uncategorized notices stay a neutral "WARN notice", never a guessed layoff."""
    return {CLOSURE: "Facility closure", LAYOFF: "Mass layoff"}.get(category or "", "WARN notice")
