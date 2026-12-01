"""per-space "Nur im Chat" switch

Revision ID: 0066_collection_chat_only
Revises: 0065_api_sources

- collections.chat_only: the space's content is answered only in the Weave
  chat (and by agents the chat delegates to), never through the search
  API, the OpenAI-compatible API, MCP or the tool REST API. Default off;
  carried to Knowledge (and so to Weave-Retrieval) by the registry sync.

sqlite-compatible on purpose, same discipline as 0064.
"""

import sqlalchemy as sa
from alembic import op

revision = '0066_collection_chat_only'
down_revision = '0065_api_sources'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('collections', sa.Column('chat_only', sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    with op.batch_alter_table('collections') as batch:
        batch.drop_column('chat_only')
