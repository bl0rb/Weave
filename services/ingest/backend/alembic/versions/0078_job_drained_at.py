"""add drained_at to jobs (rollout losses are not crashes)

Revision ID: 0078_job_drained_at
Revises: 0077_webhook_delivery_lease

On a warm shutdown (rollout, scale-in, drain) the Celery master stamps
jobs.drained_at on the process_job jobs it is still running. Should the
grace run out and the job be lost, the reaper requeues it without counting
a recovery (recovery_count is for crashes); the next claim clears the
stamp. One nullable column without a default: a catalog-only change on
PostgreSQL. The downgrade drops it.
"""

import sqlalchemy as sa
from alembic import op

revision = '0078_job_drained_at'
down_revision = '0077_webhook_delivery_lease'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('jobs', sa.Column('drained_at', sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column('jobs', 'drained_at')
