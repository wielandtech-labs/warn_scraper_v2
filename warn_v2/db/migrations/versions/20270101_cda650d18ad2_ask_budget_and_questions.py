"""ask budget and questions

Revision ID: cda650d18ad2
Revises: b83d5f0c2a19
Create Date: 2027-01-01 13:13:29.401796

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'cda650d18ad2'
down_revision: str | None = 'b83d5f0c2a19'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table('ask_budget',
        sa.Column('day', sa.Date(), nullable=False),
        sa.Column('microusd', sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint('day'),
    )
    op.create_table('ask_questions',
        sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column('asked_at', sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column('provider', sa.String(length=32), nullable=False),
        sa.Column('model', sa.String(length=64), nullable=False),
        sa.Column('outcome', sa.String(length=32), nullable=False),
        sa.Column('requests', sa.Integer(), nullable=False),
        sa.Column('input_tokens', sa.Integer(), nullable=False),
        sa.Column('cache_write_tokens', sa.Integer(), nullable=False),
        sa.Column('cache_read_tokens', sa.Integer(), nullable=False),
        sa.Column('output_tokens', sa.Integer(), nullable=False),
        sa.Column('microusd', sa.BigInteger(), nullable=False),
        sa.Column('milliseconds', sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint('id'),
    )


def downgrade() -> None:
    op.drop_table('ask_questions')
    op.drop_table('ask_budget')
