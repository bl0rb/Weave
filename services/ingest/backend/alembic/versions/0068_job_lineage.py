"""Document lineage identity: jobs.lineage_id, unique per version

Revision ID: 0068_job_lineage
Revises: 0067_integrity_constraints

Every version of a document carries the id of its chain's first version as
`lineage_id` (sent to Knowledge in `document.released` contract v2), and
(lineage_id, document_version) is unique, so a lineage has exactly one head.

Backfill from the existing previous_job_id chains. Only an unambiguous result
is written; the upgrade aborts before any change, listing the rows, when
- a chain has no first version (cycle, or a predecessor that does not
  exist), or
- two versions of one lineage carry the same document_version (a forked
  chain: no unique head).
Such rows need a targeted manual correction (docs/betrieb.md section 6.3);
nothing is repaired automatically. Afterwards the identity is fixed: deleting
an old version (previous_job_id SET NULL) no longer changes it.
"""

from collections import defaultdict

from alembic import op
import sqlalchemy as sa


revision = '0068_job_lineage'
down_revision = '0067_integrity_constraints'
branch_labels = None
depends_on = None

_jobs = sa.table(
    'jobs',
    sa.column('id', sa.String),
    sa.column('previous_job_id', sa.String),
    sa.column('document_version', sa.Integer),
    sa.column('lineage_id', sa.String),
)
_SAMPLES = 5


def _lineages(rows) -> tuple[dict[str, str], list[str]]:
    """job id -> first version's id, plus the ids no first version reaches."""
    children = defaultdict(list)
    roots = []
    for job_id, previous_job_id, _version in rows:
        if previous_job_id is None:
            roots.append(job_id)
        else:
            children[previous_job_id].append(job_id)
    lineage = {}
    for root in roots:
        stack = [root]
        while stack:
            current = stack.pop()
            lineage[current] = root
            stack.extend(children.get(current, ()))
    unreachable = sorted(job_id for job_id, _previous, _version in rows if job_id not in lineage)
    return lineage, unreachable


def upgrade() -> None:
    bind = op.get_bind()
    rows = bind.execute(sa.select(_jobs.c.id, _jobs.c.previous_job_id, _jobs.c.document_version)).all()
    lineage, cyclic = _lineages(rows)
    forks = defaultdict(list)
    for job_id, _previous, version in rows:
        if job_id in lineage:
            forks[(lineage[job_id], version)].append(job_id)
    forked = sorted((key, ids) for key, ids in forks.items() if len(ids) > 1)
    problems = []
    if cyclic:
        problems.append(f'{len(cyclic)} job(s) without a first version in their chain (e.g. {cyclic[:_SAMPLES]!r})')
    if forked:
        sample = [f'{root}: v{version} {sorted(ids)!r}' for (root, version), ids in forked[:_SAMPLES]]
        problems.append(f'{len(forked)} version(s) occupied by several jobs of one lineage (e.g. {sample!r})')
    if problems:
        raise RuntimeError(
            '0068_job_lineage: the document lineage is ambiguous: ' + '; '.join(problems)
            + '. Nothing was changed. Correct these chains (docs/betrieb.md section 6.3), then run the upgrade again.'
        )

    op.add_column('jobs', sa.Column('lineage_id', sa.String(36), nullable=True))
    by_root = defaultdict(list)
    for job_id, root in lineage.items():
        by_root[root].append(job_id)
    for root, ids in by_root.items():
        for start in range(0, len(ids), 500):
            bind.execute(
                sa.update(_jobs).where(_jobs.c.id.in_(ids[start:start + 500])).values(lineage_id=root)
            )
    with op.batch_alter_table('jobs') as batch:
        batch.alter_column('lineage_id', existing_type=sa.String(36), nullable=False)
        batch.create_unique_constraint('uq_jobs_lineage_version', ['lineage_id', 'document_version'])


def downgrade() -> None:
    with op.batch_alter_table('jobs') as batch:
        batch.drop_constraint('uq_jobs_lineage_version', type_='unique')
        batch.drop_column('lineage_id')
