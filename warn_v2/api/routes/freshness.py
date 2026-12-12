"""Routes: /freshness — per-state stale-scraper signals.

Read by the daily heal task (.claude/commands/heal-scraper.md) to pick which
states to inspect even when their scrapes report ``ok``.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from warn_v2.api.deps import get_db
from warn_v2.api.schemas import StateFreshnessOut
from warn_v2.observability.freshness import compute_freshness

router = APIRouter(prefix="/freshness", tags=["scraper-runs"])

# Fetch errors are public here; keep them to a one-line hint.
_ERROR_MAX = 200


@router.get("", response_model=list[StateFreshnessOut])
def freshness(db: Session = Depends(get_db)) -> list[StateFreshnessOut]:
    """One record per state, flagged (silent or drift) states first."""
    return [
        StateFreshnessOut(**rec.to_dict(error_max=_ERROR_MAX)) for rec in compute_freshness(db)
    ]
