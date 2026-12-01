"""collections.chat_only: "Nur im Chat" switch mirrored from the registry

Revision ID: 0010_collection_chat_only
Revises: 0009_reindex_state
Create Date: 2026-12-01

Part of the shared read model (contracts/chunk-store.md, Tabelle
`collections`): Weave-Ingest owns the flag, this service mirrors it and
Weave-Retrieval leaves such spaces out of GET /api/v1/collections unless
the caller serves the chat itself (`include_chat_only=true`).
"""

from alembic import op
import sqlalchemy as sa


revision = '0010_collection_chat_only'
down_revision = '0009_reindex_state'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('collections', sa.Column('chat_only', sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    op.drop_column('collections', 'chat_only')
