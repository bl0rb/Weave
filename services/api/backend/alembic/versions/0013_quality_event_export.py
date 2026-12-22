"""quality event export

Revision ID: 0013_quality_event_export
Revises: 0012_search_statistics
"""

from alembic import op
import sqlalchemy as sa


revision = '0013_quality_event_export'
down_revision = '0012_search_statistics'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('messages', sa.Column('answer_id', sa.Uuid(as_uuid=True), nullable=True))
    op.add_column('messages', sa.Column('feedback_revision', sa.Integer(), nullable=False, server_default='0'))
    op.add_column('messages', sa.Column('quality_exported_at', sa.DateTime(timezone=True), nullable=True))
    op.create_index('ix_messages_answer_id', 'messages', ['answer_id'], unique=True)

    op.create_table(
        'quality_event_outbox',
        sa.Column('event_id', sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column('answer_id', sa.Uuid(as_uuid=True), nullable=False),
        sa.Column('event_name', sa.String(length=64), nullable=False),
        sa.Column('payload', sa.JSON(), nullable=False),
        sa.Column('status', sa.String(length=16), nullable=False, server_default='pending'),
        sa.Column('attempts', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('next_attempt_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('last_error', sa.String(length=500), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('delivered_at', sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index('ix_quality_event_outbox_answer_id', 'quality_event_outbox', ['answer_id'])
    op.create_index(
        'ix_quality_event_outbox_status_next_attempt_at', 'quality_event_outbox', ['status', 'next_attempt_at']
    )


def downgrade() -> None:
    op.drop_table('quality_event_outbox')
    op.drop_index('ix_messages_answer_id', table_name='messages')
    with op.batch_alter_table('messages') as batch:
        batch.drop_column('quality_exported_at')
        batch.drop_column('feedback_revision')
        batch.drop_column('answer_id')
