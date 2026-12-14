"""add job_id to worker_log_entries (one job's log lines across pods)

Revision ID: 0079_worker_log_job_id
Revises: 0078_job_drained_at

The worker log capture (app/workers/log_capture.py) stamps the job a record
belongs to, so GET /api/v1/auth/admin/worker-logs?job_id=... shows one job's
lines from every pod it ran on, a reclaim on another worker included. One
nullable column without a default plus an index: existing rows keep NULL.
The table is capped by WORKER_LOG_RETENTION_MAX_ROWS (20 000 by default),
so building the index takes moments. The downgrade drops index and column
(batch mode for SQLite).
"""

import sqlalchemy as sa
from alembic import op

revision = '0079_worker_log_job_id'
down_revision = '0078_job_drained_at'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('worker_log_entries', sa.Column('job_id', sa.String(length=64), nullable=True))
    op.create_index('ix_worker_log_entries_job_id', 'worker_log_entries', ['job_id'])


def downgrade() -> None:
    op.drop_index('ix_worker_log_entries_job_id', table_name='worker_log_entries')
    with op.batch_alter_table('worker_log_entries') as batch_op:
        batch_op.drop_column('job_id')
