"""conversations.chat_channel and users.oidc_validated_at

Revision ID: 0010_chat_channel_identity
Revises: 0009_message_feedback

- conversations.chat_channel: a thread with any turn
  in the Weave chat is never readable or continuable with an API token.
  Every existing thread counts as a chat thread (server default true): the
  channel of old turns is unknown, and "Nur im Chat" content must not reach
  integrations.
- users.oidc_validated_at: a direct-OIDC account's credentials are
  honoured only within 12 hours of its last OIDC login; NULL until then.
- Direct-OIDC accounts lose the teams their IdP groups were matched to by
  name (no rights from matching display names): team/teams are cleared.
"""

from alembic import op
import sqlalchemy as sa


revision = '0010_chat_channel_identity'
down_revision = '0009_message_feedback'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        'conversations',
        sa.Column('chat_channel', sa.Boolean(), server_default=sa.true(), nullable=False),
    )
    op.add_column('users', sa.Column('oidc_validated_at', sa.DateTime(timezone=True), nullable=True))
    op.execute(
        "UPDATE users SET team = NULL, teams = NULL "
        "WHERE oidc_subject IS NOT NULL AND oidc_subject NOT LIKE 'weave-ingest:%'"
    )


def downgrade() -> None:
    op.drop_column('users', 'oidc_validated_at')
    op.drop_column('conversations', 'chat_channel')
