"""document tags: job_tags from the frontmatter, delivered to Knowledge

Revision ID: 0084_document_tags
Revises: 0083_identity_search_settings

job_tags become the single source of a document's tags: the snapshot stamps
them (app/services/publications.canonical_snapshot) and document.metadata
carries them to Knowledge (app/services/document_freshness.metadata_payload).

- Backfill: the `tags` in a job's result_markdown frontmatter (written by the
  pipeline, possibly changed in the portal editor since) are added to its
  job_tags, cut to the column width like every writer (models.clip_tag_name)
  and in their spelling. Only inline Markdown: a result offloaded to the
  object store (result_markdown NULL) is not read here.
- knowledge_metadata_updates: a delivery for the current release of every
  document that is not withdrawn (same conditions as 0082), so Knowledge
  receives the tags without indexing again. Existing rows are kept as they
  are.

downgrade: nothing to undo (the added job_tags rows stay, deliveries are
harmless). sqlite-compatible on purpose, same discipline as 0081.
"""

import uuid
from datetime import datetime, timezone

import sqlalchemy as sa
import yaml
from alembic import op
from sqlalchemy.dialects import postgresql, sqlite

revision = '0084_document_tags'
down_revision = '0083_identity_search_settings'
branch_labels = None
depends_on = None

# models.TAG_NAME_MAX_CHARS / clip_tag_name, frozen here.
_TAG_NAME_MAX_CHARS = 64
_BATCH = 500

_jobs = sa.table(
    'jobs', *(sa.column(name) for name in ('id', 'lineage_id', 'document_version', 'result_markdown'))
)
_tags = sa.table('tags', sa.column('id'), sa.column('name'))
_job_tags = sa.table('job_tags', sa.column('job_id'), sa.column('tag_id'))


def _frontmatter_tags(markdown: str | None) -> list[str]:
    """The frontmatter's `tags` (a list of strings or one comma-separated
    string), cut to the column width; [] for anything else."""
    if not markdown or not markdown.startswith('---\n'):
        return []
    end = markdown.find('\n---\n', 4)
    if end < 0:
        return []
    try:
        frontmatter = yaml.safe_load(markdown[4:end + 1])
    except (yaml.YAMLError, ValueError, RecursionError):
        return []
    value = frontmatter.get('tags') if isinstance(frontmatter, dict) else None
    if isinstance(value, str):
        value = value.split(',')
    if not isinstance(value, list):
        return []
    names = (item[:_TAG_NAME_MAX_CHARS].strip() for item in value if isinstance(item, str))
    return list(dict.fromkeys(name for name in names if name))


def _backfill_job_tags(conn) -> None:
    tag_ids = dict(conn.execute(sa.select(_tags.c.name, _tags.c.id)).all())
    last_id = ''
    while True:
        rows = conn.execute(
            sa.select(_jobs.c.id, _jobs.c.result_markdown)
            .where(_jobs.c.id > last_id, _jobs.c.result_markdown.like('%tags:%'))
            .order_by(_jobs.c.id)
            .limit(_BATCH)
        ).all()
        if not rows:
            return
        last_id = rows[-1].id
        links = set(conn.execute(
            sa.select(_job_tags.c.job_id, _job_tags.c.tag_id).where(_job_tags.c.job_id.in_([row.id for row in rows]))
        ).all())
        new_tags, new_links = [], []
        for job_id, markdown in rows:
            for name in _frontmatter_tags(markdown):
                if name not in tag_ids:
                    tag_ids[name] = str(uuid.uuid4())
                    new_tags.append({'id': tag_ids[name], 'name': name})
                link = (job_id, tag_ids[name])
                if link not in links:
                    links.add(link)
                    new_links.append({'job_id': job_id, 'tag_id': tag_ids[name]})
        if new_tags:
            conn.execute(_tags.insert(), new_tags)
        if new_links:
            conn.execute(_job_tags.insert(), new_links)


def _queue_metadata_updates(conn) -> None:
    # Same conditions as 0082: the current release of every document.
    releases = sa.table('document_releases', sa.column('job_id'))
    withdrawals = sa.table('knowledge_withdrawals', sa.column('job_id'))
    updates = sa.table(
        'knowledge_metadata_updates',
        sa.column('job_id'), sa.column('attempts'), sa.column('requested_at', sa.DateTime(timezone=True)),
    )
    newer, newer_release = _jobs.alias('newer'), releases.alias('newer_release')
    now = sa.literal(datetime.now(timezone.utc), sa.DateTime(timezone=True))
    insert = {'postgresql': postgresql.insert, 'sqlite': sqlite.insert}[conn.dialect.name](updates)
    conn.execute(insert.from_select(
        ['job_id', 'attempts', 'requested_at'],
        sa.select(_jobs.c.id, sa.literal(0), now)
        .join(releases, releases.c.job_id == _jobs.c.id)
        .where(
            ~sa.exists().where(withdrawals.c.job_id == _jobs.c.id),
            ~sa.exists().where(
                newer.c.lineage_id == _jobs.c.lineage_id,
                newer.c.document_version > _jobs.c.document_version,
                newer_release.c.job_id == newer.c.id,
            ),
        ),
    ).on_conflict_do_nothing(index_elements=['job_id']))


def upgrade() -> None:
    conn = op.get_bind()
    _backfill_job_tags(conn)
    _queue_metadata_updates(conn)


def downgrade() -> None:
    pass
