"""add collection_llm_access (LLM access per knowledge space, ADR 0011)

Revision ID: 0080_collection_llm_access
Revises: 0079_worker_log_job_id

New table only, and deliberately empty: a space without a row has no LLM
access, so no existing space is approved for the global LLM by the upgrade.
The chat answers from a space again once an admin approved it or its owner
entered an own access. The downgrade drops the table with every approval and
stored key.
"""

import sqlalchemy as sa
from alembic import op

revision = '0080_collection_llm_access'
down_revision = '0079_worker_log_job_id'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'collection_llm_access',
        sa.Column('collection_id', sa.String(36), sa.ForeignKey('collections.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('enabled', sa.Boolean(), server_default='0', nullable=False),
        sa.Column('base_url', sa.String(1024), server_default='', nullable=False),
        sa.Column('model', sa.String(255), server_default='', nullable=False),
        sa.Column('api_key_encrypted', sa.Text(), nullable=True),
        sa.Column('timeout_seconds', sa.Float(), server_default='60', nullable=False),
        sa.Column('temperature', sa.Float(), nullable=True),
        sa.Column('global_status', sa.String(16), server_default='none', nullable=False),
        sa.Column('requested_by_id', sa.String(36), sa.ForeignKey('users.id', ondelete='SET NULL'), nullable=True),
        sa.Column('requested_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('request_note', sa.Text(), nullable=True),
        sa.Column('decided_by_id', sa.String(36), sa.ForeignKey('users.id', ondelete='SET NULL'), nullable=True),
        sa.Column('decided_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('decision_note', sa.Text(), nullable=True),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table('collection_llm_access')
