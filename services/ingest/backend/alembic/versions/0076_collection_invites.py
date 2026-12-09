"""add collection_invites + collection_join_requests (invitation links)

Revision ID: 0076_collection_invites
Revises: 0075_mcp_client_certificates

Owners of a knowledge space create reusable invitation links; whoever
holds one asks to join with the link's role, and only an owner's explicit
approval adds the grant. collection_invites stores sha256(token) only. The
role columns allow member and reader, never owner: owner rights are given
by hand. Two new tables and nothing else, so the downgrade simply drops
them (pending requests and links are lost; grants already approved stay).
"""

import sqlalchemy as sa
from alembic import op

revision = '0076_collection_invites'
down_revision = '0075_mcp_client_certificates'
branch_labels = None
depends_on = None


def _role(name: str) -> sa.Enum:
    return sa.Enum('owner', 'member', 'reader', name=name, native_enum=False, validate_strings=True)


def upgrade() -> None:
    op.create_table(
        'collection_invites',
        sa.Column('id', sa.String(length=36), primary_key=True),
        sa.Column(
            'collection_id', sa.String(length=36), sa.ForeignKey('collections.id', ondelete='CASCADE'), nullable=False
        ),
        sa.Column('token_hash', sa.String(length=64), nullable=False),
        sa.Column('role', _role('collection_invite_role'), nullable=False),
        sa.Column('created_by_id', sa.String(length=36), sa.ForeignKey('users.id', ondelete='SET NULL'), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("role IN ('member', 'reader')", name='ck_collection_invites_role'),
    )
    op.create_index('ix_collection_invites_collection_id', 'collection_invites', ['collection_id'])
    op.create_index('ix_collection_invites_token_hash', 'collection_invites', ['token_hash'], unique=True)
    op.create_index('ix_collection_invites_created_by_id', 'collection_invites', ['created_by_id'])

    op.create_table(
        'collection_join_requests',
        sa.Column('id', sa.String(length=36), primary_key=True),
        sa.Column(
            'collection_id', sa.String(length=36), sa.ForeignKey('collections.id', ondelete='CASCADE'), nullable=False
        ),
        sa.Column('user_id', sa.String(length=36), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
        sa.Column(
            'invite_id', sa.String(length=36), sa.ForeignKey('collection_invites.id', ondelete='SET NULL'), nullable=True
        ),
        sa.Column('role', _role('collection_join_request_role'), nullable=False),
        sa.Column(
            'status',
            sa.Enum(
                'pending', 'approved', 'rejected',
                name='collection_join_request_status', native_enum=False, validate_strings=True,
            ),
            nullable=False,
        ),
        sa.Column('registered_via_invite', sa.Boolean(), nullable=False, server_default='0'),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('decided_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('decided_by_id', sa.String(length=36), sa.ForeignKey('users.id', ondelete='SET NULL'), nullable=True),
        sa.UniqueConstraint('collection_id', 'user_id', name='uq_collection_join_requests_user'),
        sa.CheckConstraint("role IN ('member', 'reader')", name='ck_collection_join_requests_role'),
        sa.CheckConstraint(
            "status IN ('pending', 'approved', 'rejected')", name='ck_collection_join_requests_status'
        ),
    )
    op.create_index('ix_collection_join_requests_collection_id', 'collection_join_requests', ['collection_id'])
    op.create_index('ix_collection_join_requests_user_id', 'collection_join_requests', ['user_id'])
    op.create_index('ix_collection_join_requests_invite_id', 'collection_join_requests', ['invite_id'])


def downgrade() -> None:
    op.drop_index('ix_collection_join_requests_invite_id', table_name='collection_join_requests')
    op.drop_index('ix_collection_join_requests_user_id', table_name='collection_join_requests')
    op.drop_index('ix_collection_join_requests_collection_id', table_name='collection_join_requests')
    op.drop_table('collection_join_requests')
    op.drop_index('ix_collection_invites_created_by_id', table_name='collection_invites')
    op.drop_index('ix_collection_invites_token_hash', table_name='collection_invites')
    op.drop_index('ix_collection_invites_collection_id', table_name='collection_invites')
    op.drop_table('collection_invites')
