"""search settings per technical identity

Revision ID: 0083_identity_search_settings
Revises: 0082_classification

All three apply to Weave-API only (contracts/technical-identities.md, v3):

- technical_identities.search_defaults: values POST /v1/search uses for fields
  the caller does not send. '{}' (also for an identity restored from an older
  backup archive) = none, so existing identities search as before.
- technical_identities.rate_limit_per_minute: NULL = the limit every caller has
  (RATE_LIMIT_PER_MINUTE of Weave-API).
- technical_identities.log_search_questions: whether questions without hits may
  be stored. Off.

sqlite-compatible on purpose, same discipline as 0081.
"""

import sqlalchemy as sa
from alembic import op

revision = '0083_identity_search_settings'
down_revision = '0082_classification'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table('technical_identities') as batch:
        batch.add_column(sa.Column('search_defaults', sa.JSON(), server_default='{}', nullable=False))
        batch.add_column(sa.Column('rate_limit_per_minute', sa.Integer(), nullable=True))
        batch.add_column(sa.Column('log_search_questions', sa.Boolean(), server_default='0', nullable=False))
        batch.create_check_constraint(
            'ck_technical_identities_rate_limit_per_minute', 'rate_limit_per_minute BETWEEN 1 AND 6000'
        )


def downgrade() -> None:
    identities = sa.table(
        'technical_identities', sa.column('search_defaults', sa.JSON), sa.column('revoked_at', sa.DateTime)
    )
    live = sa.select(identities.c.search_defaults).where(identities.c.revoked_at.is_(None))
    for defaults in op.get_bind().execute(live).scalars():
        # 'confidential' limits nothing.
        if ((defaults or {}).get('filters') or {}).get('max_classification') in ('public', 'internal'):
            # The previous release knows no such limit: the identity would
            # find more than it was meant to.
            raise RuntimeError(
                'technical identities with a max_classification limit exist; remove it or revoke them before downgrading'
            )
    with op.batch_alter_table('technical_identities') as batch:
        batch.drop_constraint('ck_technical_identities_rate_limit_per_minute', type_='check')
        batch.drop_column('log_search_questions')
        batch.drop_column('rate_limit_per_minute')
        batch.drop_column('search_defaults')
