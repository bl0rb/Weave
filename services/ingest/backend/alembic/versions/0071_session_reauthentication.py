"""sessions.reauthenticated_at: OIDC step-up before backup export/import

Revision ID: 0071_session_reauthentication
Revises: 0070_keda_status_grant

An admin without a local password proves a
new sign-in at the identity provider before a backup export or restore. The
verified `auth_time` of that re-authentication is stored on the session it
was started from. The column starts NULL: no existing session carries the
proof, nothing is backfilled.
"""

from alembic import op
import sqlalchemy as sa


revision = '0071_session_reauthentication'
down_revision = '0070_keda_status_grant'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('sessions', sa.Column('reauthenticated_at', sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column('sessions', 'reauthenticated_at')
