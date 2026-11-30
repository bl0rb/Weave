"""API sources (REST/JSON connections)

Revision ID: 0065_api_sources
Revises: 0064_memory_cards

- import_sources.api_config: non-secret connection details of an API source
  (api-key header name, login request, OAuth token URL, connection-test
  request, preset id). NULL for Confluence and website connections.
- import_sources.auth_type widened to VARCHAR(32): it was created as a
  non-native Enum of the two Confluence values (VARCHAR(11)), too short for
  the new 'oauth2_client'.

sqlite-compatible on purpose (batch_alter_table), same discipline as 0064,
so tests/test_migrations.py can drive it.
"""

import sqlalchemy as sa
from alembic import op

revision = '0065_api_sources'
down_revision = '0064_memory_cards'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table('import_sources') as batch_op:
        batch_op.add_column(sa.Column('api_config', sa.JSON(), nullable=True))
        batch_op.alter_column(
            'auth_type', existing_type=sa.String(length=11), type_=sa.String(length=32), existing_nullable=False,
        )


def downgrade() -> None:
    # The previous release knows neither kind 'api' nor the API auth types
    # (loading such a row raises, and narrowing back to 11 characters would
    # truncate -- Postgres: fail on -- 'oauth2_client'); every API
    # connection must be removed first, explicitly.
    api_sources = op.get_bind().execute(sa.text(
        "SELECT COUNT(*) FROM import_sources WHERE kind = 'api' "
        "OR auth_type IN ('api_key', 'token_login', 'oauth2_client')"
    )).scalar()
    if api_sources:
        raise RuntimeError(
            f'{api_sources} import source(s) are API connections; delete all API connections '
            '(and with them their syncs and runs) before downgrading below 0065_api_sources'
        )
    with op.batch_alter_table('import_sources') as batch_op:
        batch_op.alter_column(
            'auth_type', existing_type=sa.String(length=32), type_=sa.String(length=11), existing_nullable=False,
        )
        batch_op.drop_column('api_config')
