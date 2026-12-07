"""Read grant of the KEDA scaler role: jobs.status only

Revision ID: 0070_keda_status_grant
Revises: 0069_identity_revalidation

The KEDA postgresql trigger of the Helm chart (autoscaling.ingestWorker,
engine keda) counts running jobs with
`SELECT count(*) FROM jobs WHERE status = 'RUNNING'`. It used to log in as
the role that owns every Ingest table. Since the per-service database roles it logs in as
`weave_keda_ro`, which the Helm db-bootstrap job creates only when KEDA is
switched on; this grants SELECT on the one column that query reads and
nothing else. Nothing happens where the role does not exist (SQLite, Compose,
Helm without KEDA).
"""

from alembic import op


revision = '0070_keda_status_grant'
down_revision = '0069_identity_revalidation'
branch_labels = None
depends_on = None

KEDA_ROLE = 'weave_keda_ro'


def _role_exists(bind) -> bool:
    return bind.exec_driver_sql(
        'SELECT 1 FROM pg_roles WHERE rolname = %(role)s', {'role': KEDA_ROLE}
    ).scalar() is not None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != 'postgresql' or not _role_exists(bind):
        return
    op.execute(f'GRANT USAGE ON SCHEMA public TO {KEDA_ROLE}')
    op.execute(f'GRANT SELECT (status) ON jobs TO {KEDA_ROLE}')


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != 'postgresql' or not _role_exists(bind):
        return
    op.execute(f'REVOKE SELECT (status) ON jobs FROM {KEDA_ROLE}')
