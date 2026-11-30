"""reindex_state: lock and progress of the bulk re-embedding run

Revision ID: 0009_reindex_state
Revises: 0008_knowledge_cards
Create Date: 2026-11-30

Internal to Weave-Knowledge (not part of the shared read model in
contracts/chunk-store.md): one row, claimed by POST /api/v1/internal/reindex
and advanced by the reindex_all task, see app/services/reindex_runs.py.
"""

from alembic import op
import sqlalchemy as sa


revision = '0009_reindex_state'
down_revision = '0008_knowledge_cards'
branch_labels = None
depends_on = None


def upgrade() -> None:
    table = op.create_table(
        'reindex_state',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('run_id', sa.String(length=36), nullable=True),
        sa.Column('only_stale', sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column('model', sa.String(length=255), nullable=True),
        sa.Column('requested_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('started_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('heartbeat_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('finished_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('total', sa.Integer(), nullable=False, server_default=sa.text('0')),
        sa.Column('processed', sa.Integer(), nullable=False, server_default=sa.text('0')),
        sa.Column('failed', sa.Integer(), nullable=False, server_default=sa.text('0')),
        sa.Column('failed_ids', sa.JSON(), nullable=True),
        sa.Column('error', sa.Text(), nullable=True),
        sa.Column('full_fingerprint', sa.String(length=1024), nullable=True),
    )
    op.bulk_insert(table, [{'id': 1}])


def downgrade() -> None:
    op.drop_table('reindex_state')
