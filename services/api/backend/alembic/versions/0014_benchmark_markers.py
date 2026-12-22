"""benchmark markers

Revision ID: 0014_benchmark_markers
Revises: 0013_quality_event_export
"""

from alembic import op
import sqlalchemy as sa


revision = '0014_benchmark_markers'
down_revision = '0013_quality_event_export'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('messages', sa.Column('benchmark_run_id', sa.String(length=200), nullable=True))
    op.add_column('messages', sa.Column('benchmark_query_id', sa.String(length=200), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('messages') as batch:
        batch.drop_column('benchmark_query_id')
        batch.drop_column('benchmark_run_id')
