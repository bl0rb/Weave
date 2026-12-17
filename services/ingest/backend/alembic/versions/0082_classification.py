"""classification per knowledge space and document, document metadata outbox

Revision ID: 0082_classification
Revises: 0081_technical_identity_scopes

- collections.classification: who the content may be told to ('public' =
  customers, 'internal', 'confidential'). Existing spaces -- and one restored
  from an older backup archive without the column -- start as 'internal'.
  Unrelated to collections.visibility.
- jobs.classification: exception for one document; NULL = the space's value.
- knowledge_metadata_updates: outbox of the document.metadata event
  (contracts/events/document.metadata.md). One row for every current released
  document that is not withdrawn, so its review dates reach Knowledge without
  indexing it again. The publication tick delivers them, newest change first.

sqlite-compatible on purpose, same discipline as 0081.
"""

from datetime import datetime, timezone

import sqlalchemy as sa
from alembic import op

revision = '0082_classification'
down_revision = '0081_technical_identity_scopes'
branch_labels = None
depends_on = None

_ALLOWED = "classification IN ('public', 'internal', 'confidential')"


def upgrade() -> None:
    with op.batch_alter_table('collections') as batch:
        batch.add_column(sa.Column('classification', sa.String(16), server_default='internal', nullable=False))
        batch.create_check_constraint('ck_collections_classification', _ALLOWED)
    with op.batch_alter_table('jobs') as batch:
        batch.add_column(sa.Column('classification', sa.String(16), nullable=True))
        batch.create_check_constraint('ck_jobs_classification', _ALLOWED)
    op.create_table(
        'knowledge_metadata_updates',
        sa.Column('job_id', sa.String(36), primary_key=True),
        sa.Column('requested_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('attempts', sa.Integer(), server_default='0', nullable=False),
        sa.Column('error_message', sa.Text(), nullable=True),
        sa.Column('next_attempt_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('lease_token', sa.String(36), nullable=True),
        sa.Column('lease_until', sa.DateTime(timezone=True), nullable=True),
    )

    # Same conditions as document_freshness.queue_metadata_update.
    jobs = sa.table('jobs', *(sa.column(name) for name in ('id', 'lineage_id', 'document_version')))
    releases = sa.table('document_releases', sa.column('job_id'))
    withdrawals = sa.table('knowledge_withdrawals', sa.column('job_id'))
    updates = sa.table(
        'knowledge_metadata_updates', sa.column('job_id'), sa.column('requested_at', sa.DateTime(timezone=True))
    )
    newer, newer_release = jobs.alias('newer'), releases.alias('newer_release')
    now = sa.literal(datetime.now(timezone.utc), sa.DateTime(timezone=True))
    op.execute(updates.insert().from_select(
        ['job_id', 'requested_at'],
        sa.select(jobs.c.id, now)
        .join(releases, releases.c.job_id == jobs.c.id)
        .where(
            ~sa.exists().where(withdrawals.c.job_id == jobs.c.id),
            ~sa.exists().where(
                newer.c.lineage_id == jobs.c.lineage_id,
                newer.c.document_version > jobs.c.document_version,
                newer_release.c.job_id == newer.c.id,
            ),
        ),
    ))


def downgrade() -> None:
    op.drop_table('knowledge_metadata_updates')
    with op.batch_alter_table('jobs') as batch:
        batch.drop_constraint('ck_jobs_classification', type_='check')
        batch.drop_column('classification')
    with op.batch_alter_table('collections') as batch:
        batch.drop_constraint('ck_collections_classification', type_='check')
        batch.drop_column('classification')
