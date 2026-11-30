"""index company naics prefixes

Revision ID: 05232523ed3e
Revises: 037d3f99f083
Create Date: 2026-11-29 19:48:17.172199

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = '05232523ed3e'
down_revision: str | None = '037d3f99f083'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Autogenerate's drop_index lines for the trigram and is_superseded
    # indexes were removed (see the README in this directory).
    op.create_index(
        'ix_companies_naics_sector',
        'companies',
        [sa.literal_column('substr(naics_code, 1, 2)')],
        unique=False,
    )
    op.create_index(
        'ix_companies_naics_subsector',
        'companies',
        [sa.literal_column('substr(naics_code, 1, 3)')],
        unique=False,
    )
    # The point of these indexes is the statistics ANALYZE keeps on their
    # expressions. A new index has none until the table is next analyzed,
    # and autovacuum only does that once enough rows have changed.
    if op.get_bind().dialect.name == "postgresql":
        op.execute("ANALYZE companies")


def downgrade() -> None:
    op.drop_index('ix_companies_naics_subsector', table_name='companies')
    op.drop_index('ix_companies_naics_sector', table_name='companies')
