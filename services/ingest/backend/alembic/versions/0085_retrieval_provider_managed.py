"""retrieval_provider_config.managed, users.oidc_assignment_pending

Revision ID: 0085_retrieval_provider_managed
Revises: 0084_document_tags
"""

import sqlalchemy as sa
from alembic import op

revision = '0085_retrieval_provider_managed'
down_revision = '0084_document_tags'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('users', sa.Column('oidc_assignment_pending', sa.Boolean(), nullable=False, server_default='0'))
    with op.batch_alter_table('retrieval_provider_config') as batch:
        batch.add_column(sa.Column('managed', sa.Boolean(), server_default='0', nullable=False))
    config = sa.table(
        'retrieval_provider_config',
        sa.column('managed', sa.Boolean),
        *(sa.column(name, sa.String) for name in (
            'updated_by_id', 'embedding_provider', 'embedding_base_url', 'embedding_model', 'embedding_api_key_encrypted',
            'rerank_provider', 'rerank_base_url', 'rerank_model', 'rerank_api_key_encrypted',
        )),
    )
    op.execute(
        config.update()
        .where(sa.or_(
            config.c.updated_by_id.is_not(None),
            config.c.embedding_api_key_encrypted.is_not(None),
            config.c.rerank_api_key_encrypted.is_not(None),
            config.c.embedding_provider != 'fake',
            config.c.embedding_base_url != '',
            config.c.embedding_model != 'fake-embed',
            config.c.rerank_provider != 'none',
            config.c.rerank_base_url != '',
            config.c.rerank_model != '',
        ))
        .values(managed=True)
    )


def downgrade() -> None:
    with op.batch_alter_table('retrieval_provider_config') as batch:
        batch.drop_column('managed')
    op.drop_column('users', 'oidc_assignment_pending')
