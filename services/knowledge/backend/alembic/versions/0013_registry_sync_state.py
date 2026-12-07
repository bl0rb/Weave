"""registry_sync_state: order of collection registry syncs

Revision ID: 0013_registry_sync_state
Revises: 0012_document_lineage

One row (id=1) holding the database-clock start time of the registry sync
whose result the `collections` mirror holds. app/services/collection_sync.py
applies a sync only if it started later (compare-and-set on this row), so
two overlapping syncs can no longer restore a revoked grant.
"""

from alembic import op
import sqlalchemy as sa


revision = '0013_registry_sync_state'
down_revision = '0012_document_lineage'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'registry_sync_state',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('started_at', sa.DateTime(timezone=True), nullable=True),
    )
    op.execute('INSERT INTO registry_sync_state (id, started_at) VALUES (1, NULL)')


def downgrade() -> None:
    op.drop_table('registry_sync_state')
