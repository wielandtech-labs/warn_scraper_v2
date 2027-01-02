"""Routes: /reliability — our targets and how we do against them (see /status)."""
from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from warn_v2.api.deps import get_db
from warn_v2.api.schemas import ReliabilityOut, ReliabilityTarget
from warn_v2.observability import reliability

router = APIRouter(prefix="/reliability", tags=["scraper-runs"])


@router.get("", response_model=ReliabilityOut)
def targets(db: Session = Depends(get_db)) -> ReliabilityOut:
    """Each target with its value over the last 28 days, as shares from 0 to 1."""
    values = reliability.measure(db)
    return ReliabilityOut(
        window_days=reliability.WINDOW_DAYS,
        targets=[
            ReliabilityTarget(name=name, target=target, value=values[name])
            for name, target in reliability.TARGETS.items()
        ],
    )
