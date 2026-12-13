"""add lease and due time to webhook_deliveries

Revision ID: 0077_webhook_delivery_lease
Revises: 0076_collection_invites

deliver_webhook now claims a row with a lease (lease_token, lease_until),
the same way deliver_release does, and records when the next send is due
(next_attempt_at). The publication tick's housekeeping re-sends pending
rows whose queue message was lost and expires rows older than
webhook_pending_max_age_seconds. Three nullable columns and one index,
nothing else: existing rows stay pending without a lease, and the
reconciler picks them up after the deployment. The downgrade drops them.
"""

import sqlalchemy as sa
from alembic import op

revision = '0077_webhook_delivery_lease'
down_revision = '0076_collection_invites'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Plain nullable columns without a default: a catalog-only change on
    # PostgreSQL, no table rewrite.
    op.add_column('webhook_deliveries', sa.Column('next_attempt_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column('webhook_deliveries', sa.Column('lease_token', sa.String(length=36), nullable=True))
    op.add_column('webhook_deliveries', sa.Column('lease_until', sa.DateTime(timezone=True), nullable=True))
    op.create_index(
        'ix_webhook_deliveries_status_next_attempt_at', 'webhook_deliveries', ['status', 'next_attempt_at']
    )


def downgrade() -> None:
    op.drop_index('ix_webhook_deliveries_status_next_attempt_at', table_name='webhook_deliveries')
    op.drop_column('webhook_deliveries', 'lease_until')
    op.drop_column('webhook_deliveries', 'lease_token')
    op.drop_column('webhook_deliveries', 'next_attempt_at')
