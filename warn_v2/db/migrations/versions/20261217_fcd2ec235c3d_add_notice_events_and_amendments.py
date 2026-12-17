"""add notice events and amendments

Revision ID: fcd2ec235c3d
Revises: 89d076f724c0
Create Date: 2026-12-17 10:59:32.962978

Adds the columns for event grouping (warn_v2.pipeline.events): is_amendment,
event_id and counted_layoffs. The data step makes every notice its own event
(counted_layoffs = layoff_count), so totals don't change until the first
grouping pass. Every scrape regroups its state, and scrape-all regroups all
states at the end of each run.
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'fcd2ec235c3d'
down_revision: str | None = '89d076f724c0'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        'notices',
        sa.Column('is_amendment', sa.Boolean(), server_default='false', nullable=False),
    )
    op.add_column('notices', sa.Column('event_id', sa.String(length=64), nullable=True))
    op.add_column('notices', sa.Column('counted_layoffs', sa.Integer(), nullable=True))
    op.create_index(op.f('ix_notices_event_id'), 'notices', ['event_id'], unique=False)
    op.execute("UPDATE notices SET event_id = notice_id, counted_layoffs = layoff_count")


def downgrade() -> None:
    op.drop_index(op.f('ix_notices_event_id'), table_name='notices')
    op.drop_column('notices', 'counted_layoffs')
    op.drop_column('notices', 'event_id')
    op.drop_column('notices', 'is_amendment')
