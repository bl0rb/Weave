"""document tags: job_tags from the frontmatter, delivered to Knowledge

Revision ID: 0084_document_tags
Revises: 0083_identity_search_settings

job_tags become the single source of a document's tags: the snapshot stamps
them (app/services/publications.canonical_snapshot) and document.metadata
carries them to Knowledge (app/services/document_freshness.metadata_payload).

- Backfill: the `tags` in a job's result_markdown frontmatter (written by the
  pipeline, possibly changed in the portal editor since) are added to its
  job_tags, cut to the column width like every writer (models.clip_tag_name)
  and in their spelling. A converted document edited by hand gets exactly
  the frontmatter's tags: a tag removed there stays removed. For a result
  offloaded to the object store (result_markdown NULL) the frontmatter of its
  release payload counts.
- knowledge_metadata_updates: a delivery for the current release of every
  document that is not withdrawn (same conditions as 0082), so Knowledge
  receives the tags without indexing again. Due after _DELIVERY_DELAY, so
  that a worker of the previous version, which sends no tags, does not use
  them up during the upgrade. Existing rows are kept as they are.

downgrade: nothing to undo (the added job_tags rows stay, deliveries are
harmless). sqlite-compatible on purpose, same discipline as 0081.
"""

import json
import logging
import uuid
from datetime import datetime, timedelta, timezone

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
_DELIVERY_DELAY = timedelta(minutes=30)

logger = logging.getLogger('alembic.runtime.migration')

_jobs = sa.table(
    'jobs', *(sa.column(name) for name in ('id', 'lineage_id', 'document_version', 'result_markdown')),
    sa.column('processing_info', sa.JSON),
)
_releases = sa.table('document_releases', sa.column('job_id'), sa.column('payload', sa.JSON))
_tags = sa.table('tags', sa.column('id'), sa.column('name'))
_job_tags = sa.table('job_tags', sa.column('job_id'), sa.column('tag_id'))


def _clip(name: str) -> str:
    return name.replace('\0', '').encode('utf-8', 'ignore').decode()[:_TAG_NAME_MAX_CHARS].strip()


def _tags_value(frontmatter) -> list[str] | None:
    """The `tags` of a frontmatter (a list of strings or one comma-separated
    string), cut to the column width; [] without the key, None if unusable."""
    if not isinstance(frontmatter, dict):
        return None
    value = frontmatter.get('tags', [])
    if isinstance(value, str):
        value = value.split(',')
    if not isinstance(value, list):
        return None
    names = (_clip(item) for item in value if isinstance(item, str))
    return list(dict.fromkeys(name for name in names if name))


def _markdown_tags(job_id: str, markdown: str) -> list[str] | None:
    if not markdown.startswith('---\n'):
        return None
    end = markdown.find('\n---\n', 4)
    if end < 0:
        return None
    try:
        frontmatter = yaml.safe_load(markdown[4:end + 1])
    except Exception as exc:
        logger.warning('0084_document_tags: frontmatter of job %s is not readable (%s)', job_id, type(exc).__name__)
        return None
    return _tags_value(frontmatter)


def _edited_conversion(info) -> bool:
    if isinstance(info, str):
        info = json.loads(info)
    if not isinstance(info, dict) or not (info.get('editor') or info.get('portal_edit')):
        return False
    options = info.get('settings')
    return not (isinstance(options, dict) and options.get('mode') == 'import')


def _documents_with_tags(conn):
    info_text = sa.cast(_jobs.c.processing_info, sa.Text)
    last_id = ''
    while True:
        rows = conn.execute(
            sa.select(_jobs.c.id, _jobs.c.result_markdown, _jobs.c.processing_info)
            .where(_jobs.c.id > last_id, sa.or_(
                _jobs.c.result_markdown.like('%tags:%'),
                info_text.like('%"editor"%'),
                info_text.like('%"portal_edit"%'),
            ))
            .order_by(_jobs.c.id)
            .limit(_BATCH)
        ).all()
        if not rows:
            return
        last_id = rows[-1].id
        offloaded = [row.id for row in rows if row.result_markdown is None]
        payloads = dict(conn.execute(
            sa.select(_releases.c.job_id, _releases.c.payload).where(_releases.c.job_id.in_(offloaded))
        ).all()) if offloaded else {}
        found = []
        for job_id, markdown, info in rows:
            if markdown is not None:
                names = _markdown_tags(job_id, markdown)
            else:
                payload = payloads.get(job_id)
                names = _tags_value(payload.get('frontmatter')) if isinstance(payload, dict) else None
            if names is not None:
                found.append((job_id, names, info))
        yield found


def _create_tags(conn) -> None:
    known = set(conn.scalars(sa.select(_tags.c.name)))
    for found in _documents_with_tags(conn):
        for name in dict.fromkeys(name for _, names, _ in found for name in names):
            if name not in known:
                conn.execute(postgresql.insert(_tags).values(id=str(uuid.uuid4()), name=name).on_conflict_do_nothing())
                known.add(name)


def _backfill_job_tags(conn) -> None:
    tag_ids = dict(conn.execute(sa.select(_tags.c.name, _tags.c.id)).all())
    insert = {'postgresql': postgresql.insert, 'sqlite': sqlite.insert}[conn.dialect.name]
    for found in _documents_with_tags(conn):
        links = set(conn.execute(
            sa.select(_job_tags.c.job_id, _job_tags.c.tag_id)
            .where(_job_tags.c.job_id.in_([job_id for job_id, _, _ in found]))
        ).all())
        missing = list(dict.fromkeys(name for _, names, _ in found for name in names if name not in tag_ids))
        if missing:
            conn.execute(
                insert(_tags).on_conflict_do_nothing(), [{'id': str(uuid.uuid4()), 'name': name} for name in missing],
            )
            tag_ids.update(conn.execute(sa.select(_tags.c.name, _tags.c.id).where(_tags.c.name.in_(missing))).all())
        replaced, new_links = [], []
        for job_id, names, info in found:
            if _edited_conversion(info):
                replaced.append(job_id)
                links = {link for link in links if link[0] != job_id}
            for name in names:
                link = (job_id, tag_ids[name])
                if link not in links:
                    links.add(link)
                    new_links.append({'job_id': job_id, 'tag_id': tag_ids[name]})
        if replaced:
            conn.execute(sa.delete(_job_tags).where(_job_tags.c.job_id.in_(replaced)))
        if new_links:
            conn.execute(insert(_job_tags).on_conflict_do_nothing(), new_links)


def _queue_metadata_updates(conn) -> None:
    # Same conditions as 0082: the current release of every document.
    withdrawals = sa.table('knowledge_withdrawals', sa.column('job_id'))
    updates = sa.table(
        'knowledge_metadata_updates',
        sa.column('job_id'), sa.column('attempts'), sa.column('requested_at', sa.DateTime(timezone=True)),
        sa.column('next_attempt_at', sa.DateTime(timezone=True)),
    )
    newer, newer_release = _jobs.alias('newer'), _releases.alias('newer_release')
    started = datetime.now(timezone.utc)
    now = sa.literal(started, sa.DateTime(timezone=True))
    due = sa.literal(started + _DELIVERY_DELAY, sa.DateTime(timezone=True))
    insert = {'postgresql': postgresql.insert, 'sqlite': sqlite.insert}[conn.dialect.name](updates)
    conn.execute(insert.from_select(
        ['job_id', 'attempts', 'requested_at', 'next_attempt_at'],
        sa.select(_jobs.c.id, sa.literal(0), now, due)
        .join(_releases, _releases.c.job_id == _jobs.c.id)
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
    if conn.dialect.name == 'postgresql':
        with op.get_context().autocommit_block():
            _create_tags(conn)
    _backfill_job_tags(conn)
    _queue_metadata_updates(conn)


def downgrade() -> None:
    pass
