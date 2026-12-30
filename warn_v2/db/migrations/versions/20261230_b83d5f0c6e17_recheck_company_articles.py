"""check the first vetted stories again

The first question to the model rejected every expansion and most purchases by
the employer. Only a few hundred stories had been checked with it.

Revision ID: b83d5f0c6e17
Revises: 7c1e0a94d2b6
Create Date: 2026-12-30 08:30:00.000000

"""
from __future__ import annotations

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'b83d5f0c6e17'
down_revision: str | None = '7c1e0a94d2b6'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("UPDATE company_articles SET fits = NULL WHERE fits IS NOT NULL")


def downgrade() -> None:
    pass
