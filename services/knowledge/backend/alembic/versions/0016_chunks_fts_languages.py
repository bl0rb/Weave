"""Fulltext indexes on chunks for German and English word stems

Revision ID: 0016_chunks_fts_languages
Revises: 0015_document_metadata
Create Date: 2026-12-16

For Weave-Retrieval's `SearchRequest.language` (contracts/chunk-store.md).
Expression indexes instead of stored columns like `chunks.tsv`: adding a stored
generated column rewrites the table and all its indexes, the HNSW index
included, with no reader allowed in meanwhile.

Building them takes a while (docs/betrieb.md 3.7) and blocks writes to `chunks`
until done: index tasks and withdrawals wait, searches go on. Hence
- outside the migration transaction. alembic/env.py runs all revisions in one,
  so 0015's locks on `documents` and `collections` would otherwise keep searches
  waiting too. And Postgres finishes a build whose pod was restarted by its
  liveness probe, instead of rolling it back and starting over every time.
- not CONCURRENTLY: that waits for every older statement, also for a replica
  waiting for this migration's advisory lock, which is a deadlock.
- IF NOT EXISTS: an operator may build them CONCURRENTLY beforehand. An
  unfinished one of those is INVALID, never used by a search, and replaced here.
"""

from alembic import op
import sqlalchemy as sa


revision = '0016_chunks_fts_languages'
down_revision = '0015_document_metadata'
branch_labels = None
depends_on = None

_INDEXES = {'ix_chunks_fts_german': 'german', 'ix_chunks_fts_english': 'english'}


def upgrade() -> None:
    # SQLite has no fulltext configurations, as in 0001_init.
    if op.get_bind().dialect.name != 'postgresql':
        return
    with op.get_context().autocommit_block():
        for name, config in _INDEXES.items():
            valid = op.get_bind().execute(
                sa.text('SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(:name)'), {'name': name}
            ).scalar()
            if valid is False:
                op.execute(f'DROP INDEX {name}')
            op.execute(f"CREATE INDEX IF NOT EXISTS {name} ON chunks USING GIN (to_tsvector('{config}', text))")


def downgrade() -> None:
    if op.get_bind().dialect.name != 'postgresql':
        return
    for name in _INDEXES:
        op.execute(f'DROP INDEX IF EXISTS {name}')
