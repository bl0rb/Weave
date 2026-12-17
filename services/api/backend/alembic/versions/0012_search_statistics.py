"""search statistics (ADR 0013)

Revision ID: 0012_search_statistics
Revises: 0011_technical_principals

Four new tables, nothing existing changes. See app/models/models.py for what
they hold; the rows live for 30 days.
"""

from alembic import op
import sqlalchemy as sa


revision = '0012_search_statistics'
down_revision = '0011_technical_principals'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'search_events',
        sa.Column('id', sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column('day', sa.Date(), nullable=False),
        sa.Column('identity_id', sa.Uuid(as_uuid=True), nullable=True),
        sa.Column('identity_name', sa.String(length=255), nullable=True),
        sa.Column('caller_tag', sa.String(length=64), nullable=True),
        sa.Column('status', sa.String(length=16), nullable=False),
        sa.Column('degraded', sa.String(length=32), nullable=True),
        sa.Column('duration_ms', sa.Integer(), nullable=False),
        sa.Column('result_count', sa.Integer(), nullable=False),
        sa.Column('question', sa.String(length=120), nullable=True),
    )
    op.create_index('ix_search_events_day', 'search_events', ['day'])
    op.create_table(
        'search_event_spaces',
        sa.Column(
            'event_id', sa.Uuid(as_uuid=True), sa.ForeignKey('search_events.id', ondelete='CASCADE'), primary_key=True
        ),
        sa.Column('collection', sa.String(length=255), primary_key=True),
    )
    op.create_index('ix_search_event_spaces_collection', 'search_event_spaces', ['collection'])
    op.create_table(
        'search_event_hits',
        sa.Column(
            'event_id', sa.Uuid(as_uuid=True), sa.ForeignKey('search_events.id', ondelete='CASCADE'), primary_key=True
        ),
        sa.Column('rank', sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column('collection', sa.String(length=255), nullable=False),
        sa.Column('lineage_id', sa.String(length=36), nullable=False),
        sa.Column('score_basis', sa.String(length=8), nullable=True),
        sa.Column('score_bucket', sa.Integer(), nullable=True),
        sa.Column('rating', sa.String(length=16), nullable=True),
    )
    op.create_table(
        'search_space_persons',
        sa.Column('collection', sa.String(length=255), primary_key=True),
        sa.Column('person_tag', sa.String(length=64), primary_key=True),
        sa.Column('last_day', sa.Date(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table('search_space_persons')
    op.drop_table('search_event_hits')
    op.drop_table('search_event_spaces')
    op.drop_table('search_events')
