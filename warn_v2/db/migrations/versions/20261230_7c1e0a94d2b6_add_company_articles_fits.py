"""add company_articles.fits

Revision ID: 7c1e0a94d2b6
Revises: ed5d4a7542c9
Create Date: 2026-12-30 05:30:00.000000

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = '7c1e0a94d2b6'
down_revision: str | None = 'ed5d4a7542c9'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column('company_articles', sa.Column('fits', sa.Boolean(), nullable=True))


def downgrade() -> None:
    op.drop_column('company_articles', 'fits')
