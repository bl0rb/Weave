"""Binary objects in PostgreSQL chunks instead of blob columns and files.

Revision ID: 0043_stored_objects
Revises: 0042_job_claims

Originals and imported artifacts move into stored_objects /
stored_object_chunks (app/services/object_store.py); jobs.result_path goes
away with the on-disk result files (a cache of jobs.result_markdown).

Existing bytes are carried over: every
jobs.upload_content and job_artifacts.content becomes one stored object
(backend 'db', 4 MiB chunks, the same layout object_store.put_bytes
writes) before the blob columns are dropped. Frozen copy of that layout,
migrations do not import app code. The downgrade refuses to run while
stored objects exist: it cannot put them back and would drop them.
"""

import hashlib
import uuid
from datetime import datetime, timezone

from alembic import op
import sqlalchemy as sa

revision = '0043_stored_objects'
down_revision = '0042_job_claims'
branch_labels = None
depends_on = None

_CHUNK_BYTES = 4 * 1024 * 1024

_objects = sa.table(
    'stored_objects',
    sa.column('id', sa.String), sa.column('sha256', sa.String), sa.column('size_bytes', sa.BigInteger),
    sa.column('content_type', sa.String), sa.column('backend', sa.String), sa.column('storage_key', sa.String),
    sa.column('chunk_bytes', sa.Integer), sa.column('created_at', sa.DateTime(timezone=True)),
)
_chunks = sa.table(
    'stored_object_chunks', sa.column('object_id', sa.String), sa.column('seq', sa.Integer),
    sa.column('data', sa.LargeBinary),
)
_jobs = sa.table(
    'jobs', sa.column('id', sa.String), sa.column('upload_content', sa.LargeBinary),
    sa.column('upload_mime_type', sa.String), sa.column('upload_object_id', sa.String),
)
_artifacts = sa.table(
    'job_artifacts', sa.column('id', sa.String), sa.column('content', sa.LargeBinary),
    sa.column('content_type', sa.String), sa.column('object_id', sa.String),
)


def _store(conn, data: bytes, content_type: str | None) -> str:
    object_id = str(uuid.uuid4())
    conn.execute(sa.insert(_objects).values(
        id=object_id, sha256=hashlib.sha256(data).hexdigest(), size_bytes=len(data), content_type=content_type,
        backend='db', storage_key=None, chunk_bytes=_CHUNK_BYTES, created_at=datetime.now(timezone.utc),
    ))
    for seq, offset in enumerate(range(0, len(data), _CHUNK_BYTES)):
        conn.execute(sa.insert(_chunks).values(object_id=object_id, seq=seq, data=data[offset:offset + _CHUNK_BYTES]))
    return object_id


def _carry_over(conn) -> None:
    """One row at a time: a blob is never held twice in memory."""
    job_ids = conn.execute(sa.select(_jobs.c.id).where(_jobs.c.upload_content.is_not(None))).scalars().all()
    for job_id in job_ids:
        row = conn.execute(
            sa.select(_jobs.c.upload_content, _jobs.c.upload_mime_type).where(_jobs.c.id == job_id)
        ).one()
        object_id = _store(conn, bytes(row.upload_content), row.upload_mime_type)
        conn.execute(sa.update(_jobs).where(_jobs.c.id == job_id).values(upload_object_id=object_id))
    for artifact_id in conn.execute(sa.select(_artifacts.c.id)).scalars().all():
        row = conn.execute(
            sa.select(_artifacts.c.content, _artifacts.c.content_type).where(_artifacts.c.id == artifact_id)
        ).one()
        object_id = _store(conn, bytes(row.content), row.content_type)
        conn.execute(sa.update(_artifacts).where(_artifacts.c.id == artifact_id).values(object_id=object_id))


def upgrade() -> None:
    op.create_table(
        'stored_objects',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('sha256', sa.String(64), nullable=False),
        sa.Column('size_bytes', sa.BigInteger(), nullable=False),
        sa.Column('content_type', sa.String(128), nullable=True),
        sa.Column('backend', sa.String(8), nullable=False, server_default='db'),
        sa.Column('storage_key', sa.String(1024), nullable=True),
        sa.Column('chunk_bytes', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index('ix_stored_objects_sha256', 'stored_objects', ['sha256'])
    op.create_table(
        'stored_object_chunks',
        sa.Column(
            'object_id', sa.String(36),
            sa.ForeignKey('stored_objects.id', ondelete='CASCADE'), primary_key=True,
        ),
        sa.Column('seq', sa.Integer(), primary_key=True),
        sa.Column('data', sa.LargeBinary(), nullable=False),
    )
    if op.get_bind().dialect.name == 'postgresql':
        # PDFs and images are already compressed: skip TOAST compression.
        op.execute('ALTER TABLE stored_object_chunks ALTER COLUMN data SET STORAGE EXTERNAL')

    with op.batch_alter_table('jobs') as batch:
        batch.add_column(sa.Column('upload_object_id', sa.String(36), nullable=True))
        batch.create_foreign_key('fk_jobs_upload_object_id', 'stored_objects', ['upload_object_id'], ['id'])
        batch.create_index('ix_jobs_upload_object_id', ['upload_object_id'])
    with op.batch_alter_table('job_artifacts') as batch:
        batch.add_column(sa.Column('object_id', sa.String(36), nullable=True))

    _carry_over(op.get_bind())

    with op.batch_alter_table('jobs') as batch:
        batch.drop_column('upload_content')
        batch.drop_column('result_path')
    with op.batch_alter_table('job_artifacts') as batch:
        batch.alter_column('object_id', existing_type=sa.String(36), nullable=False)
        batch.create_foreign_key('fk_job_artifacts_object_id', 'stored_objects', ['object_id'], ['id'])
        batch.create_index('ix_job_artifacts_object_id', ['object_id'])
        batch.drop_column('content')


def downgrade() -> None:
    stored = op.get_bind().execute(sa.text('SELECT COUNT(*) FROM stored_objects')).scalar()
    if stored:
        raise RuntimeError(
            f'{stored} stored objects (originals, artifacts, markdown) exist; downgrading below '
            '0043_stored_objects would drop them. Restore a backup taken before the upgrade instead.'
        )
    with op.batch_alter_table('job_artifacts') as batch:
        batch.add_column(sa.Column('content', sa.LargeBinary(), nullable=True))
        batch.drop_index('ix_job_artifacts_object_id')
        batch.drop_constraint('fk_job_artifacts_object_id', type_='foreignkey')
        batch.drop_column('object_id')

    with op.batch_alter_table('jobs') as batch:
        batch.add_column(sa.Column('result_path', sa.String(1024), nullable=True))
        batch.add_column(sa.Column('upload_content', sa.LargeBinary(), nullable=True))
        batch.drop_index('ix_jobs_upload_object_id')
        batch.drop_constraint('fk_jobs_upload_object_id', type_='foreignkey')
        batch.drop_column('upload_object_id')

    op.drop_table('stored_object_chunks')
    op.drop_index('ix_stored_objects_sha256', table_name='stored_objects')
    op.drop_table('stored_objects')
