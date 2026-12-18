"""add notice event overrides

Revision ID: 0dcd7e8fe908
Revises: fcd2ec235c3d
Create Date: 2026-12-18 12:43:47.209253

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = '0dcd7e8fe908'
down_revision: str | None = 'fcd2ec235c3d'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table('notice_event_overrides',
    sa.Column('notice_id', sa.String(length=64), nullable=False),
    sa.Column('action', sa.String(length=16), nullable=False),
    sa.Column('target_notice_id', sa.String(length=64), nullable=True),
    sa.Column('decided_by', sa.BigInteger(), nullable=True),
    sa.Column('decided_at', sa.DateTime(timezone=True), server_default=sa.text('now()'),
              nullable=False),
    sa.Column('note', sa.Text(), nullable=True),
    sa.ForeignKeyConstraint(['decided_by'], ['users.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['notice_id'], ['notices.notice_id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['target_notice_id'], ['notices.notice_id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('notice_id')
    )
    op.create_index(op.f('ix_notice_event_overrides_target_notice_id'),
                    'notice_event_overrides', ['target_notice_id'], unique=False)


def downgrade() -> None:
    op.drop_index(op.f('ix_notice_event_overrides_target_notice_id'),
                  table_name='notice_event_overrides')
    op.drop_table('notice_event_overrides')
