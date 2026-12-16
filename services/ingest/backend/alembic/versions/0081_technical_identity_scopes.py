"""technical identities: scopes, allowed bots, and authorship of uploads

Revision ID: 0081_technical_identity_scopes
Revises: 0080_collection_llm_access

- technical_identities.scopes: which APIs the identity may use ('search',
  'chat', 'documents:read', 'documents:write'). NOT NULL with the server
  default ["search"], so every existing identity -- and one restored from an
  older backup archive without the column -- keeps exactly what it could do
  before: search, nothing else.
- technical_identities.allowed_bots: the bots it may chat with; default [].
- jobs.technical_identity_id: the identity that uploaded a document.
  jobs.owner_id stays NULL for those, because it references `users` and an
  identity is no user account.

sqlite-compatible on purpose (batch_alter_table with a named constraint for
the jobs foreign key), same discipline as 0063 / 0075.
"""

import sqlalchemy as sa
from alembic import op

revision = '0081_technical_identity_scopes'
down_revision = '0080_collection_llm_access'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        'technical_identities', sa.Column('allowed_bots', sa.JSON(), server_default='[]', nullable=False)
    )
    op.add_column(
        'technical_identities', sa.Column('scopes', sa.JSON(), server_default='["search"]', nullable=False)
    )
    with op.batch_alter_table('jobs') as batch:
        batch.add_column(sa.Column('technical_identity_id', sa.String(length=36), nullable=True))
        batch.create_foreign_key(
            'fk_jobs_technical_identity_id', 'technical_identities', ['technical_identity_id'], ['id'],
            ondelete='SET NULL',
        )
        batch.create_index('ix_jobs_technical_identity_id', ['technical_identity_id'])


def downgrade() -> None:
    identities = sa.table('technical_identities', sa.column('scopes', sa.JSON))
    for scopes in op.get_bind().execute(sa.select(identities.c.scopes)).scalars():
        if 'search' not in (scopes or []):
            # The previous release knows no scopes: every identity may
            # search there, so dropping the column would widen access.
            raise RuntimeError(
                "technical identities without the 'search' scope exist; grant it to them before downgrading"
            )
    with op.batch_alter_table('jobs') as batch:
        batch.drop_index('ix_jobs_technical_identity_id')
        batch.drop_constraint('fk_jobs_technical_identity_id', type_='foreignkey')
        batch.drop_column('technical_identity_id')
    with op.batch_alter_table('technical_identities') as batch:
        batch.drop_column('scopes')
        batch.drop_column('allowed_bots')
