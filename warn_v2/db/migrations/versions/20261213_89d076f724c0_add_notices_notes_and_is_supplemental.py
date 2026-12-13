"""add notices notes and is_supplemental

Revision ID: 89d076f724c0
Revises: 67f3ec99510d
Create Date: 2026-12-13 12:12:32.846443

Before this revision the IL parser stored a supplemental filing's marker and
free text in closure_type ("Supplemental notice: <SUPP INFORMATION>"), because
NoticeRow.extra is not persisted. The data step moves those rows to the new
columns: notes = the text after the prefix, is_supplemental = true, and
closure_type / closure_category = the derived type (Closure if the text says
clos/shut, unless temporary or a sale's closing date; else Layoff). That rule is a SQL copy of
warn_v2.closure.supplemental_closure_type, frozen here; the two must agree
(tests/test_supplemental_migration.py checks both on real strings).

The SQL is portable (LIKE, LOWER, SUBSTR, TRIM, NULLIF), so it runs on SQLite
as well as Postgres. Downgrade rebuilds the old closure_type text from notes;
closure_category keeps the derived value (best effort).
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = '89d076f724c0'
down_revision: str | None = '67f3ec99510d'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Text after "Supplemental notice: " (21 characters).
_SUPP_TEXT = "SUBSTR(closure_type, 22)"
# SQL copy of warn_v2.closure.supplemental_closure_type.
# Frozen copy of warn_v2.closure._SUPP_NOT_CLOSURE at the time of writing.
_NOT_CLOSURE = ("temporar", "sale clos", "disclos", "enclos", "shuttl")
_LOW = f"LOWER({_SUPP_TEXT})"
_DERIVED_TYPE = (
    "CASE WHEN "
    + " OR ".join(f"{_LOW} LIKE '%{x}%'" for x in _NOT_CLOSURE)
    + " THEN 'Layoff' "
    f"WHEN {_LOW} LIKE '%clos%' OR {_LOW} LIKE '%shut%' "
    "THEN 'Closure' ELSE 'Layoff' END"
)

UPGRADE_DATA_SQL = f"""
UPDATE notices
SET is_supplemental = true,
    notes = NULLIF(TRIM({_SUPP_TEXT}), ''),
    closure_type = {_DERIVED_TYPE},
    closure_category = {_DERIVED_TYPE}
WHERE state = 'IL' AND closure_type LIKE 'Supplemental notice%'
"""

DOWNGRADE_DATA_SQL = """
UPDATE notices
SET closure_type = CASE
    WHEN notes IS NULL THEN 'Supplemental notice'
    ELSE SUBSTR('Supplemental notice' || ': ' || notes, 1, 500)
END
WHERE is_supplemental = true
"""


def upgrade() -> None:
    op.add_column('notices', sa.Column('notes', sa.Text(), nullable=True))
    op.add_column(
        'notices',
        sa.Column('is_supplemental', sa.Boolean(), server_default='false', nullable=False),
    )
    op.create_index(
        op.f('ix_notices_is_supplemental'), 'notices', ['is_supplemental'], unique=False
    )
    op.execute(UPGRADE_DATA_SQL)


def downgrade() -> None:
    op.execute(DOWNGRADE_DATA_SQL)
    op.drop_index(op.f('ix_notices_is_supplemental'), table_name='notices')
    op.drop_column('notices', 'is_supplemental')
    op.drop_column('notices', 'notes')
