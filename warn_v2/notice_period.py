"""Minimum WARN notice period per state, for estimating a missing effective_date.

When a source omits the layoff/closure date we store notice_date + the
minimum lawful notice period as an estimate. Federal WARN sets 60 days; a few
state mini-WARN laws require more, from the date each rule took effect.

States with a *shorter* period (IA 30, VT 45/30) keep 60: the federal
60 days still binds any employer federal WARN covers, and the notice can't
tell us which law the filer fell under.

Source of the periods: frontend/src/lib/stateWarnLaws.ts (the /mini-warn-laws
guide). Keep the two in step.
"""
from __future__ import annotations

from datetime import date, timedelta

FEDERAL_NOTICE_DAYS = 60

# state -> (law in effect from, minimum notice days). Notices filed before the
# date get the federal 60.
_LONGER_STATE_PERIODS: dict[str, tuple[date, int]] = {
    "NY": (date(2009, 2, 1), 90),   # NY WARN, Lab. Law § 860-b
    "NJ": (date(2023, 4, 10), 90),  # 2023 amendments to N.J.S.A. 34:21-2
    "ME": (date(2019, 9, 19), 90),  # P.L. 2019 c. 118, 26 M.R.S. § 625-B
    "NE": (date(2026, 7, 18), 90),  # Neb. Rev. Stat. §§ 48-4001 to 48-4006
}
LONGER_PERIOD_STATES = frozenset(_LONGER_STATE_PERIODS)


def notice_period_days(state: str | None, notice_date: date) -> int:
    """Minimum notice days owed for a notice filed in *state* on *notice_date*."""
    rule = _LONGER_STATE_PERIODS.get((state or "").upper())
    if rule is not None and notice_date >= rule[0]:
        return rule[1]
    return FEDERAL_NOTICE_DAYS


def estimated_effective_date(state: str | None, notice_date: date) -> date:
    """The effective_date we impute when the source gives none."""
    return notice_date + timedelta(days=notice_period_days(state, notice_date))


def is_estimated_effective_date(
    state: str | None, notice_date: date | None, effective_date: date | None
) -> bool:
    """True when *effective_date* looks like our imputed estimate.

    Also matches the flat 60-day estimate that rows imputed before the
    per-state rule still carry.
    """
    if notice_date is None or effective_date is None:
        return False
    return effective_date in (
        estimated_effective_date(state, notice_date),
        notice_date + timedelta(days=FEDERAL_NOTICE_DAYS),
    )
