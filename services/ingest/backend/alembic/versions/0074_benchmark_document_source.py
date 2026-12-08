"""benchmark_runs: source document and adoption (Profilvergleich)

Revision ID: 0074_benchmark_document_source
Revises: 0073_source_catalog_glossary

The profile comparison runs per document again: one run processes a
document's stored upload with three profiles (variant jobs linked by
jobs.benchmark_run_id, as before), and the user adopts one variant into
the document (app/api/portal_benchmark.py).

- source_job_id: the compared document. A plain indexed String(36) WITHOUT a
  foreign key on purpose: jobs.benchmark_run_id already references
  benchmark_runs, and a reverse FK would make jobs <-> benchmark_runs a cycle
  the backup engine cannot order (app/services/backup.py only handles
  self-referential FKs). Deleting the document deletes its runs and their
  variant jobs explicitly (routes._withdraw_and_delete_job).
- source_markdown_sha256: the canonical snapshot hash the run started from.
- adopted_job_id / adopted_at / adopted_by_id: which variant was adopted, when
  and by whom. adopted_job_id stays a plain String(36) for the same cycle
  reason; the adopted variant job is kept, the other two are deleted.

sqlite-compatible on purpose (batch_alter_table for the FK column), same
discipline as 0063.
"""

import sqlalchemy as sa
from alembic import op

revision = '0074_benchmark_document_source'
down_revision = '0073_source_catalog_glossary'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table('benchmark_runs') as batch:
        batch.add_column(sa.Column('source_job_id', sa.String(length=36), nullable=True))
        batch.add_column(sa.Column('source_markdown_sha256', sa.String(length=64), nullable=True))
        batch.add_column(sa.Column('adopted_job_id', sa.String(length=36), nullable=True))
        batch.add_column(sa.Column('adopted_at', sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column('adopted_by_id', sa.String(length=36), nullable=True))
        batch.create_foreign_key(
            'fk_benchmark_runs_adopted_by_id', 'users', ['adopted_by_id'], ['id'], ondelete='SET NULL'
        )
    op.create_index('ix_benchmark_runs_source_job_id', 'benchmark_runs', ['source_job_id'])


def downgrade() -> None:
    op.drop_index('ix_benchmark_runs_source_job_id', table_name='benchmark_runs')
    with op.batch_alter_table('benchmark_runs') as batch:
        batch.drop_constraint('fk_benchmark_runs_adopted_by_id', type_='foreignkey')
        batch.drop_column('adopted_by_id')
        batch.drop_column('adopted_at')
        batch.drop_column('adopted_job_id')
        batch.drop_column('source_markdown_sha256')
        batch.drop_column('source_job_id')
