"""add users.advanced_options_enabled

Revision ID: 0072_user_advanced_options
Revises: 0071_session_reauthentication

Personal "Enable Advanced Options" preference, set by each user on their own
account (PATCH /auth/me). When true, the portal's profile selectors list every
processing profile /paddle/capabilities returns instead of the curated
regular list. A UI preference only: it grants no access, the server accepts
the same profiles either way.

NOT NULL with server_default '0' (as role_from_oidc in 0048): existing rows
start disabled, and restoring an older backup archive that lacks the column
still inserts. sqlite-compatible on purpose (plain op.add_column), see
0033_user_locale's docstring.
"""

from alembic import op
import sqlalchemy as sa


revision = '0072_user_advanced_options'
down_revision = '0071_session_reauthentication'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('users', sa.Column('advanced_options_enabled', sa.Boolean(), nullable=False, server_default='0'))


def downgrade() -> None:
    op.drop_column('users', 'advanced_options_enabled')
