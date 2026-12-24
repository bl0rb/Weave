"""quality export identity

Revision ID: 0015_quality_export_identity
Revises: 0014_benchmark_markers
"""

from alembic import op
import sqlalchemy as sa


revision = '0015_quality_export_identity'
down_revision = '0014_benchmark_markers'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('messages', sa.Column('quality_export_tenant_id', sa.String(length=200), nullable=True))
    op.add_column('messages', sa.Column('quality_export_installation_id', sa.String(length=200), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('messages') as batch:
        batch.drop_column('quality_export_installation_id')
        batch.drop_column('quality_export_tenant_id')
