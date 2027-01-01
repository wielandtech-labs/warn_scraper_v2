"""evidence passages from letters

Revision ID: 674c71f87d97
Revises: fa565a0f27bf
Create Date: 2027-01-01 00:42:51.540503

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = '674c71f87d97'
down_revision: str | None = 'fa565a0f27bf'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column('evidence_passages', sa.Column('notice_id', sa.String(length=64), nullable=True))
    op.alter_column('evidence_passages', 'article_id',
                    existing_type=sa.BigInteger(), nullable=True)
    op.create_foreign_key('evidence_passages_notice_id_fkey', 'evidence_passages', 'notices',
                          ['notice_id'], ['notice_id'], ondelete='CASCADE')
    op.create_unique_constraint('uq_evidence_passages_notice_position', 'evidence_passages',
                                ['notice_id', 'position'])
    op.create_check_constraint('ck_evidence_passages_one_source', 'evidence_passages',
                               '(article_id IS NULL) <> (notice_id IS NULL)')


def downgrade() -> None:
    op.execute('DELETE FROM evidence_passages WHERE article_id IS NULL')
    op.drop_constraint('ck_evidence_passages_one_source', 'evidence_passages', type_='check')
    op.drop_column('evidence_passages', 'notice_id')  # with its two constraints
    op.alter_column('evidence_passages', 'article_id',
                    existing_type=sa.BigInteger(), nullable=False)
