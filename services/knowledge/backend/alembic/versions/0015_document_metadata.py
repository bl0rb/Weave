"""Classification, review dates and validity of documents

Revision ID: 0015_document_metadata
Revises: 0014_retrieval_read_grants
Create Date: 2026-12-16

Part of the shared read model (contracts/chunk-store.md). Weave-Ingest owns
all of it: `collections.classification` comes with the registry sync, the
document's classification and review dates with `document.released` and
`document.metadata` -- Weave-Ingest's migration 0082 queues the latter once
for every current release, so nothing is filled in here.

`valid_from`/`valid_until` are derived from the stored frontmatter, for
existing rows right here: no document has to be indexed again.
"""

from alembic import op
import sqlalchemy as sa

from app.services.validity import validity_period


revision = '0015_document_metadata'
down_revision = '0014_retrieval_read_grants'
branch_labels = None
depends_on = None

_DATES = ('last_reviewed_at', 'review_due_at', 'valid_from', 'valid_until')
_documents = sa.table(
    'documents',
    sa.column('id', sa.Uuid),
    sa.column('frontmatter', sa.JSON),
    sa.column('valid_from', sa.DateTime(timezone=True)),
    sa.column('valid_until', sa.DateTime(timezone=True)),
)


def upgrade() -> None:
    op.add_column(
        'collections', sa.Column('classification', sa.String(16), nullable=False, server_default='internal')
    )
    op.add_column('documents', sa.Column('classification', sa.String(16), nullable=True))
    for name in _DATES:
        op.add_column('documents', sa.Column(name, sa.DateTime(timezone=True), nullable=True))

    bind = op.get_bind()
    rows = bind.execute(
        sa.select(_documents.c.id, _documents.c.frontmatter)
        # Only narrows the rows down; the parser decides.
        .where(sa.cast(_documents.c.frontmatter, sa.Text).like('%"valid_%'))
    ).all()
    for row in rows:
        if not isinstance(row.frontmatter, dict):
            continue
        valid_from, valid_until = validity_period(row.frontmatter)
        if valid_from or valid_until:
            bind.execute(
                sa.update(_documents).where(_documents.c.id == row.id)
                .values(valid_from=valid_from, valid_until=valid_until)
            )


def downgrade() -> None:
    for name in (*_DATES, 'classification'):
        op.drop_column('documents', name)
    op.drop_column('collections', 'classification')
