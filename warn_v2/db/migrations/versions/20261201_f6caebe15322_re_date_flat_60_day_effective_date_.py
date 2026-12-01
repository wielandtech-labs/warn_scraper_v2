"""re-date flat 60-day effective_date estimates in longer-notice states

Revision ID: f6caebe15322
Revises: 05232523ed3e
Create Date: 2026-12-01 11:59:42.941807


Rows imputed before warn_v2/notice_period.py carry notice_date + 60 even in
states whose mini-WARN law requires 90 days. Move them to + 90. The rules are
frozen here as of this revision, not imported, so later edits to
notice_period.py don't change what this migration did.

A real source date that falls exactly 60 days out can't be told apart from the
estimate and moves too; in prod NY's +60 count was ~40x its neighbours'
(2026-12-01), so nearly all are estimates.
"""
from __future__ import annotations

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'f6caebe15322'
down_revision: str | None = '05232523ed3e'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


# state -> first notice_date the 90-day period applies to
_RULES = {
    "NY": "2009-02-01",
    "NJ": "2023-04-10",
    "ME": "2019-09-19",
    "NE": "2026-07-18",
}


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    for state, since in _RULES.items():
        op.execute(
            f"""
            UPDATE notices
            SET effective_date = notice_date + 90
            WHERE state = '{state}'
              AND notice_date >= DATE '{since}'
              AND effective_date = notice_date + 60
            """
        )


def downgrade() -> None:
    # Not reversible: after the upgrade, a moved estimate looks the same as a
    # real date 90 days out.
    pass
