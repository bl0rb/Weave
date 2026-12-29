"""quality_signals, review_tasks: no answer excerpt from several knowledge spaces

Revision ID: 0086_shared_answer_excerpts
Revises: 0085_retrieval_provider_managed
"""

import sqlalchemy as sa
from alembic import op

revision = '0086_shared_answer_excerpts'
down_revision = '0085_retrieval_provider_managed'
branch_labels = None
depends_on = None

_signals = sa.table(
    'quality_signals', sa.column('id'), sa.column('signal_key'), sa.column('kind'), sa.column('collection_id'),
    sa.column('job_id'), sa.column('task_id'), sa.column('payload', sa.JSON),
)
_collections = sa.table('collections', sa.column('id'), sa.column('slug'))
_tasks = sa.table('review_tasks', sa.column('id'), sa.column('kind'), sa.column('details', sa.JSON))


def _named_spaces(payload: dict) -> set[str]:
    return set(payload.get('collections') or []) | {
        source['collection'] for source in payload.get('sources') or [] if source.get('collection')
    }


def _cites_no_space(payload: dict, placed_job_ids: set[str]) -> bool:
    return any(
        not source.get('collection') and source.get('source_job_id') not in placed_job_ids
        for source in payload.get('sources') or []
    )


def upgrade() -> None:
    conn = op.get_bind()
    spaces: dict[str, set[str]] = {}
    placed: dict[str, set[str]] = {}
    for signal_key, slug, job_id in conn.execute(
        sa.select(_signals.c.signal_key, _collections.c.slug, _signals.c.job_id)
        .join(_collections, _collections.c.id == _signals.c.collection_id)
        .where(_signals.c.kind == 'feedback')
    ):
        spaces.setdefault(signal_key.split('|', 1)[0], set()).add(slug)
        if job_id is not None:
            placed.setdefault(signal_key.split('|', 1)[0], set()).add(job_id)
    kept: dict[str, set[str]] = {}
    for signal_id in conn.scalars(sa.select(_signals.c.id).where(_signals.c.kind == 'feedback')).all():
        signal_key, task_id, payload = conn.execute(
            sa.select(_signals.c.signal_key, _signals.c.task_id, _signals.c.payload).where(_signals.c.id == signal_id)
        ).one()
        if not isinstance(payload, dict) or not payload.get('answer_excerpt'):
            continue
        base_key = signal_key.split('|', 1)[0]
        if (
            len(spaces.get(base_key, set()) | _named_spaces(payload)) > 1
            or _cites_no_space(payload, placed.get(base_key, set()))
        ):
            conn.execute(
                _signals.update().where(_signals.c.id == signal_id).values(payload={**payload, 'answer_excerpt': None})
            )
        elif task_id is not None:
            kept.setdefault(task_id, set()).add(payload['answer_excerpt'])
    for task_id in conn.scalars(sa.select(_tasks.c.id).where(_tasks.c.kind == 'answer_feedback')).all():
        details = conn.scalar(sa.select(_tasks.c.details).where(_tasks.c.id == task_id))
        samples = details.get('samples') if isinstance(details, dict) else None
        if not isinstance(samples, list):
            continue
        redacted = [
            {**sample, 'answer_excerpt': None}
            if isinstance(sample, dict) and sample.get('answer_excerpt') not in kept.get(task_id, set()) else sample
            for sample in samples
        ]
        if redacted != samples:
            conn.execute(_tasks.update().where(_tasks.c.id == task_id).values(details={**details, 'samples': redacted}))


def downgrade() -> None:
    pass
