"""Document lineage: documents.lineage_id, one live version per lineage

Revision ID: 0012_document_lineage
Revises: 0011_document_status_check

`lineage_id` is Weave-Ingest's lineage identity of a document (the id of its
chain's first version, `document.released` contract v2). At most one version
per (knowledge space, lineage) is INDEXED -- enforced by the partial unique
index uq_documents_live_lineage.

Existing rows: the identity is derived from the stored previous_job_id chain,
and only where that is unambiguous. A predecessor in another knowledge space
ends the chain (Weave-Ingest cut such chains in its 0039 and never creates
them since). The upgrade aborts before any change, listing the rows, when
- a job id is not a UUID, or two rows differ only in its spelling,
- a chain refers to a predecessor this service never received (an unreleased
  or withdrawn version: only Weave-Ingest knows the first version), or is
  cyclic,
- one version number occurs twice in a lineage of one space.
Those rows need the targeted manual correction in docs/betrieb.md section 6.3;
nothing is repaired automatically.

Then, per (space, lineage), several INDEXED versions -- the defect this
revision closes -- leave only the highest version INDEXED; the lower ones
become SUPERSEDED with their chunks deleted, exactly what indexing the newer
version does. Unambiguous: versions are distinct and the newest released
version is the one Weave-Ingest shows as current. Optional S3 Vectors copies
of those chunks are removed by `python -m app.cli s3vectors sync --prune`.
Job ids are stored in their canonical lower-case form.
"""

import uuid
from collections import defaultdict

from alembic import op
import sqlalchemy as sa


revision = '0012_document_lineage'
down_revision = '0011_document_status_check'
branch_labels = None
depends_on = None

_documents = sa.table(
    'documents',
    sa.column('id', sa.Uuid),
    sa.column('source_job_id', sa.String),
    sa.column('previous_job_id', sa.String),
    sa.column('collection_slug', sa.String),
    sa.column('document_version', sa.Integer),
    sa.column('status', sa.String),
    sa.column('chunk_count', sa.Integer),
    sa.column('lineage_id', sa.String),
)
_chunks = sa.table('chunks', sa.column('document_id', sa.Uuid))
_LIVE_WHERE = "status = 'INDEXED'"
_SAMPLES = 5
_MAX_STEPS = 10_000


def _canonical(value):
    if value is None:
        return None
    try:
        return str(uuid.UUID(str(value)))
    except ValueError:
        return False


def _plan(rows):
    """Return (problems, lineage by row id, canonical ids by row id)."""
    problems = []
    invalid = sorted(str(row.source_job_id) for row in rows
                     if not _canonical(row.source_job_id) or _canonical(row.previous_job_id) is False)
    if invalid:
        problems.append(f'{len(invalid)} document(s) with a job id that is not a UUID (e.g. {invalid[:_SAMPLES]!r})')
        return problems, {}, {}
    canonical = {row.id: (_canonical(row.source_job_id), _canonical(row.previous_job_id)) for row in rows}
    by_job = {}
    clashes = []
    for row in rows:
        job_id = canonical[row.id][0]
        if job_id in by_job:
            clashes.append(job_id)
        by_job[job_id] = row
    if clashes:
        problems.append(f'{len(clashes)} job id(s) stored in several spellings (e.g. {sorted(clashes)[:_SAMPLES]!r})')
        return problems, {}, {}

    lineage = {}
    dangling, cyclic = [], []
    for row in rows:
        current, steps = row, 0
        while True:
            previous_id = canonical[current.id][1]
            if previous_id is None:
                lineage[row.id] = canonical[current.id][0]
                break
            previous = by_job.get(previous_id)
            if previous is None:
                dangling.append(canonical[row.id][0])
                break
            if previous.collection_slug != current.collection_slug:
                lineage[row.id] = canonical[current.id][0]
                break
            current, steps = previous, steps + 1
            if steps > _MAX_STEPS or current.id == row.id:
                cyclic.append(canonical[row.id][0])
                break
    if dangling:
        problems.append(
            f'{len(dangling)} document(s) whose version chain refers to a version this service never received '
            f'(e.g. {sorted(dangling)[:_SAMPLES]!r})'
        )
    if cyclic:
        problems.append(f'{len(cyclic)} document(s) in a cyclic version chain (e.g. {sorted(cyclic)[:_SAMPLES]!r})')

    versions = defaultdict(list)
    for row in rows:
        if row.id in lineage:
            versions[(row.collection_slug, lineage[row.id], row.document_version)].append(canonical[row.id][0])
    forked = sorted(sorted(ids) for ids in versions.values() if len(ids) > 1)
    if forked:
        problems.append(f'{len(forked)} version(s) held by several documents of one lineage (e.g. {forked[:_SAMPLES]!r})')
    return problems, lineage, canonical


def upgrade() -> None:
    bind = op.get_bind()
    rows = bind.execute(sa.select(
        _documents.c.id, _documents.c.source_job_id, _documents.c.previous_job_id,
        _documents.c.collection_slug, _documents.c.document_version, _documents.c.status,
    )).all()
    problems, lineage, canonical = _plan(rows)
    if problems:
        raise RuntimeError(
            '0012_document_lineage: the document lineage is ambiguous: ' + '; '.join(problems)
            + '. Nothing was changed. Correct these documents (docs/betrieb.md section 6.3), then run the upgrade again.'
        )

    with op.batch_alter_table('documents') as batch:
        batch.add_column(sa.Column('lineage_id', sa.String(36), nullable=True))
    for row in rows:
        job_id, previous_id = canonical[row.id]
        bind.execute(
            sa.update(_documents).where(_documents.c.id == row.id)
            .values(lineage_id=lineage[row.id], source_job_id=job_id, previous_job_id=previous_id)
        )

    live = defaultdict(list)
    for row in rows:
        if row.status == 'INDEXED':
            live[(row.collection_slug, lineage[row.id])].append(row)
    for versions in live.values():
        versions.sort(key=lambda row: row.document_version)
        for older in versions[:-1]:
            bind.execute(sa.delete(_chunks).where(_chunks.c.document_id == older.id))
            bind.execute(
                sa.update(_documents).where(_documents.c.id == older.id)
                .values(status='SUPERSEDED', chunk_count=0)
            )

    with op.batch_alter_table('documents') as batch:
        batch.alter_column('lineage_id', existing_type=sa.String(36), nullable=False)
        batch.create_index('ix_documents_lineage_id', ['lineage_id'])
    op.create_index(
        'uq_documents_live_lineage', 'documents',
        ['lineage_id', sa.text("coalesce(collection_slug, '')")], unique=True,
        postgresql_where=sa.text(_LIVE_WHERE), sqlite_where=sa.text(_LIVE_WHERE),
    )


def downgrade() -> None:
    op.drop_index('uq_documents_live_lineage', table_name='documents')
    with op.batch_alter_table('documents') as batch:
        batch.drop_index('ix_documents_lineage_id')
        batch.drop_column('lineage_id')
