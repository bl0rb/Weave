"""documents.status: CHECK allow-list in the stored form

Revision ID: 0011_document_status_check
Revises: 0010_collection_chat_only

0001_init's comment promised "VARCHAR + CHECK", but SQLAlchemy creates no
CHECK for a non-native Enum unless asked. The ORM (here and in
Weave-Retrieval) persists member names ('PENDING', 'INDEXED', ...), while
the server default was the lower-case value 'pending' -- a row that got it
could not be read back.

Existing rows are checked first: the lower-case spelling of a member is
rewritten to its name (unambiguous, lossless); any other value or NULL
aborts the upgrade before any change. Then the server default becomes
'PENDING' and ck_documents_status is added.
"""

from alembic import op
import sqlalchemy as sa


revision = '0011_document_status_check'
down_revision = '0010_collection_chat_only'
branch_labels = None
depends_on = None

# Frozen copy of app/models/models.py DocumentStatus member names.
_STATUSES = ('PENDING', 'INDEXED', 'BLOCKED', 'SUPERSEDED', 'FAILED')


def _condition(values) -> str:
    return f"status IN ({', '.join(repr(value) for value in values)})"


def upgrade() -> None:
    conn = op.get_bind()
    accepted = (*_STATUSES, *(status.lower() for status in _STATUSES))
    where = f'status IS NULL OR NOT ({_condition(accepted)})'
    count = conn.execute(sa.text(f'SELECT COUNT(*) FROM documents WHERE {where}')).scalar()
    if count:
        values = conn.execute(sa.text(f'SELECT DISTINCT status FROM documents WHERE {where} LIMIT 5')).scalars().all()
        raise RuntimeError(
            f'0011_document_status_check: {count} documents have a status outside {list(_STATUSES)} '
            f'({values!r}); nothing was changed. Correct or remove them, then run the upgrade again.'
        )
    for status in _STATUSES:
        conn.execute(sa.text('UPDATE documents SET status = :name WHERE status = :value'),
                     {'name': status, 'value': status.lower()})
    with op.batch_alter_table('documents') as batch:
        batch.alter_column('status', server_default='PENDING')
        batch.create_check_constraint('ck_documents_status', _condition(_STATUSES))


def downgrade() -> None:
    with op.batch_alter_table('documents') as batch:
        batch.drop_constraint('ck_documents_status', type_='check')
        batch.alter_column('status', server_default='pending')
