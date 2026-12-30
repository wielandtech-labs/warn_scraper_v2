"""check the rejected stories again

The model was given the filed name and the notices, and rejected a good share
of the news about an employer's other sites.

Revision ID: c4a7e2915d08
Revises: b83d5f0c6e17
Create Date: 2026-12-30 18:00:00.000000

"""
from __future__ import annotations

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'c4a7e2915d08'
down_revision: str | None = 'b83d5f0c6e17'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("UPDATE company_articles SET fits = NULL WHERE fits IS FALSE")


def downgrade() -> None:
    pass
