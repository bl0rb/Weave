"""Read grants of Weave-Retrieval's role: contract tables only

Revision ID: 0014_retrieval_read_grants
Revises: 0013_registry_sync_state

`weave_retrieval_ro` (ADR-0005, fixed name) used to read every table of
this database through a default privilege on the schema -- internal tables
included. Since the per-service database roles the tables belong to the
service role weave_knowledge and no default privilege applies; this grants
SELECT on exactly the read models of contracts/chunk-store.md. A future
table that becomes part of the contract needs its own GRANT in its own
migration. Nothing happens where the role does not exist (SQLite tests, a
database without Weave-Retrieval). Same list as
deploy/postgres-init/01-create-databases.sh and the Helm db-bootstrap job.
"""

from alembic import op


revision = '0014_retrieval_read_grants'
down_revision = '0013_registry_sync_state'
branch_labels = None
depends_on = None

RETRIEVAL_ROLE = 'weave_retrieval_ro'
CONTRACT_TABLES = ('collections', 'documents', 'chunks', 'knowledge_memory', 'knowledge_cards')


def _role_exists(bind) -> bool:
    return bind.exec_driver_sql(
        'SELECT 1 FROM pg_roles WHERE rolname = %(role)s', {'role': RETRIEVAL_ROLE}
    ).scalar() is not None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != 'postgresql' or not _role_exists(bind):
        return
    op.execute(f'GRANT USAGE ON SCHEMA public TO {RETRIEVAL_ROLE}')
    op.execute(f'GRANT SELECT ON {", ".join(CONTRACT_TABLES)} TO {RETRIEVAL_ROLE}')


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != 'postgresql' or not _role_exists(bind):
        return
    op.execute(f'REVOKE SELECT ON {", ".join(CONTRACT_TABLES)} FROM {RETRIEVAL_ROLE}')
