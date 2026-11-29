"""index notices in list order

Revision ID: 037d3f99f083
Revises: 76abfc5360ac
Create Date: 2026-11-29 17:49:21.778480

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = '037d3f99f083'
down_revision: str | None = '76abfc5360ac'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Autogenerate also proposed dropping the trigram and is_superseded
    # indexes (they exist only in migrations, not in the models); those lines
    # were removed. Postgres only, like the model's ddl_if: SQLite has no
    # NULLS LAST in an index.
    if op.get_bind().dialect.name != "postgresql":
        return
    op.create_index(
        'ix_notices_newest_first',
        'notices',
        [
            sa.literal_column('notice_date DESC NULLS LAST'),
            sa.literal_column('scraped_at DESC'),
            'notice_id',
        ],
        unique=False,
    )


def downgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    op.drop_index('ix_notices_newest_first', table_name='notices')
