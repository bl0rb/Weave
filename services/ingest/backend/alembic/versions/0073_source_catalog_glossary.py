"""add glossary_entries / collection_glossary_selections (Quellenkatalog › Glossar)

Revision ID: 0073_source_catalog_glossary
Revises: 0072_user_advanced_options

An installation-wide glossary of internal abbreviations: users propose
entries, admins approve them, and each knowledge space selects approved
entries with an optional meaning of its own. glossary_entries first:
collection_glossary_selections.entry_id references it. No unique index on
the term: one abbreviation may carry several approved meanings (duplicate
term + meaning pairs are rejected in app/api/glossary.py). sqlite-compatible
on purpose (plain op.create_table), same discipline as 0062.
"""

import sqlalchemy as sa
from alembic import op

revision = '0073_source_catalog_glossary'
down_revision = '0072_user_advanced_options'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'glossary_entries',
        sa.Column('id', sa.String(length=36), primary_key=True),
        sa.Column('term', sa.String(length=64), nullable=False),
        sa.Column('meaning', sa.Text(), nullable=False),
        sa.Column('note', sa.Text(), nullable=False, server_default=''),
        sa.Column('status', sa.String(length=16), nullable=False, server_default='proposed'),
        sa.Column('proposed_by_id', sa.String(length=36), sa.ForeignKey('users.id', ondelete='SET NULL'), nullable=True),
        sa.Column('reviewed_by_id', sa.String(length=36), sa.ForeignKey('users.id', ondelete='SET NULL'), nullable=True),
        sa.Column('reviewed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("status IN ('proposed', 'approved', 'rejected')", name='ck_glossary_entries_status'),
    )
    op.create_index('ix_glossary_entries_status', 'glossary_entries', ['status'])
    op.create_index('ix_glossary_entries_proposed_by_id', 'glossary_entries', ['proposed_by_id'])
    op.create_table(
        'collection_glossary_selections',
        sa.Column('id', sa.String(length=36), primary_key=True),
        sa.Column('collection_id', sa.String(length=36), sa.ForeignKey('collections.id', ondelete='CASCADE'), nullable=False),
        sa.Column('entry_id', sa.String(length=36), sa.ForeignKey('glossary_entries.id', ondelete='CASCADE'), nullable=False),
        sa.Column('override_meaning', sa.Text(), nullable=True),
        sa.Column('updated_by_id', sa.String(length=36), sa.ForeignKey('users.id', ondelete='SET NULL'), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint('collection_id', 'entry_id', name='uq_collection_glossary_selections_collection_entry'),
    )
    op.create_index('ix_collection_glossary_selections_entry_id', 'collection_glossary_selections', ['entry_id'])


def downgrade() -> None:
    op.drop_index('ix_collection_glossary_selections_entry_id', table_name='collection_glossary_selections')
    op.drop_table('collection_glossary_selections')
    op.drop_index('ix_glossary_entries_proposed_by_id', table_name='glossary_entries')
    op.drop_index('ix_glossary_entries_status', table_name='glossary_entries')
    op.drop_table('glossary_entries')
