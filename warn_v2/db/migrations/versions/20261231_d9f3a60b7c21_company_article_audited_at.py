"""company_articles.audited_at

Revision ID: d9f3a60b7c21
Revises: c4a7e2915d08
Create Date: 2026-12-31 18:30:00.000000

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'd9f3a60b7c21'
down_revision: str | None = 'c4a7e2915d08'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("company_articles",
                  sa.Column("audited_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("company_articles", "audited_at")
