"""evidence vectors

Revision ID: b83d5f0c2a19
Revises: 674c71f87d97
Create Date: 2027-01-01 12:00:00

The vector extension needs a superuser, so w_homelab installs it
(clusters/prod/apps/warn-v2/postgres-database.yaml). Where it is already there,
the statement below does nothing and needs no special rights.
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import HALFVEC

# revision identifiers, used by Alembic.
revision: str = 'b83d5f0c2a19'
down_revision: str | None = '674c71f87d97'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute('CREATE EXTENSION IF NOT EXISTS vector')
    op.create_table(
        'evidence_vectors',
        sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column('article_id', sa.BigInteger(), nullable=True),
        sa.Column('passage_id', sa.BigInteger(), nullable=True),
        sa.Column('embedding', HALFVEC(768), nullable=False),
        sa.CheckConstraint('(article_id IS NULL) <> (passage_id IS NULL)',
                           name='ck_evidence_vectors_one_source'),
        sa.ForeignKeyConstraint(['article_id'], ['company_articles.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['passage_id'], ['evidence_passages.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('article_id'),
        sa.UniqueConstraint('passage_id'),
    )
    # A letter that kept somebody's first name. The daily job reads it again, by
    # the rule that now drops such sentences.
    op.execute("DELETE FROM evidence_passages "
               "WHERE notice_id = 'f09009985c8563d2ec24330b7c91282c'")


def downgrade() -> None:
    op.drop_table('evidence_vectors')
