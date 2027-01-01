"""notice letter facts

Revision ID: 2380360ac2a0
Revises: d9f3a60b7c21
Create Date: 2026-12-31 23:28:04.380454

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = '2380360ac2a0'
down_revision: str | None = 'd9f3a60b7c21'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table('notice_letter_facts',
    sa.Column('notice_id', sa.String(length=64), nullable=False),
    sa.Column('model', sa.String(length=64), nullable=False),
    sa.Column('version', sa.String(length=16), nullable=False),
    sa.Column('read_at', sa.DateTime(timezone=True), server_default=sa.text('now()'),
              nullable=False),
    sa.Column('facts', sa.Text(), nullable=False),
    sa.Column('applied', sa.Text(), nullable=True),
    sa.Column('applied_at', sa.DateTime(timezone=True), nullable=True),
    sa.ForeignKeyConstraint(['notice_id'], ['notices.notice_id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('notice_id')
    )


def downgrade() -> None:
    op.drop_table('notice_letter_facts')
