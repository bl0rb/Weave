"""users.oidc_validated_at: credentials of OIDC accounts expire with the IdP check

Revision ID: 0069_identity_revalidation
Revises: 0068_job_lineage

Sessions last a fixed 12 hours, and an OIDC account's
session, personal API tokens and chat identity are honoured only within 12
hours of its last successful login at the identity provider. The column
starts NULL for every account: existing OIDC accounts have to sign in again
once after the upgrade (hard cut, no transition period); local accounts are
not affected by it.
"""

from alembic import op
import sqlalchemy as sa


revision = '0069_identity_revalidation'
down_revision = '0068_job_lineage'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('users', sa.Column('oidc_validated_at', sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column('users', 'oidc_validated_at')
