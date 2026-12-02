"""add notices.effective_date_estimated

Revision ID: d4a8e3cd4520
Revises: f6caebe15322
Create Date: 2026-12-01 14:10:58.733398

Existing rows are marked when effective_date equals the estimate we impute
(notice_date + the state's notice period, rules frozen here as of this
revision). A real source date that falls exactly on that day is marked too;
there is no way to tell the two apart for rows stored before this column.
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'd4a8e3cd4520'
down_revision: str | None = 'f6caebe15322'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "notices",
        sa.Column(
            "effective_date_estimated", sa.Boolean(), nullable=False,
            server_default="false",
        ),
    )
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute(
        """
        UPDATE notices
        SET effective_date_estimated = true
        WHERE notice_date IS NOT NULL
          AND effective_date = notice_date + CASE
              WHEN state = 'NY' AND notice_date >= DATE '2009-02-01' THEN 90
              WHEN state = 'NJ' AND notice_date >= DATE '2023-04-10' THEN 90
              WHEN state = 'ME' AND notice_date >= DATE '2019-09-19' THEN 90
              WHEN state = 'NE' AND notice_date >= DATE '2026-07-18' THEN 90
              ELSE 60
          END
        """
    )


def downgrade() -> None:
    op.drop_column("notices", "effective_date_estimated")
