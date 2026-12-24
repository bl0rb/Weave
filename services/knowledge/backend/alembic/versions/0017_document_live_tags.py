"""Live tags of documents

Revision ID: 0017_document_live_tags
Revises: 0016_chunks_fts_languages
Create Date: 2026-12-21

Part of the shared read model (contracts/chunk-store.md). Weave-Ingest owns a
document's tags and sends them with `document.released` and
`document.metadata`; `documents.live_tags` keeps that value so an index run
does not replace it with the snapshot's. NULL = no live value yet, the snapshot
applies as before. Weave-Ingest's migration 0084 queues a `document.metadata`
for every current release, so nothing is filled in here.
"""

from alembic import op
import sqlalchemy as sa


revision = '0017_document_live_tags'
down_revision = '0016_chunks_fts_languages'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('documents', sa.Column('live_tags', sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column('documents', 'live_tags')
