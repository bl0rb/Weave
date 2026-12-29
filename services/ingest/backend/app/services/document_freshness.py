"""Review dates of released documents ('Prüfung & Aktualität').

Per document version (Job): `review_due_at` (when the content is due for a
review), `last_reviewed_at` / `last_reviewed_by_id`; per knowledge space:
`Collection.review_interval_days` (NULL = no periodic review). Migration
0063_document_freshness.

Writers:
- `apply_release_review`: called by every path that creates a
  DocumentRelease (app/api/portal.py's release_portal_document -- which the
  editor, auto-release and re-ingest go through -- and the bulk release).
  A new version counts as reviewed: last_reviewed_at/by = now/releaser;
  review_due_at = the frontmatter's `review_due` (ISO date,
  contracts/frontmatter.schema.json) or now + the space's interval, else
  NULL. Older versions of the chain lose their due date and their active
  `review_due` tasks are closed (done) -- only the current version is ever
  due.
- `set_review_due` / `confirm_review`: the portal endpoints PUT
  /documents/{id}/review and POST /documents/{id}/review/confirm
  (app/api/document_freshness.py).
- `run_review_tick`: the document_review_tick
  (app/workers/freshness_tasks.py). For every *current released version*
  (released, not withdrawn, no newer released version in its lineage) due
  within `document_review_lead_days` it keeps exactly one active
  `review_due` Prüfaufgabe (cluster_key `review_due:<job_id>`, details
  `{review_due_at, overdue, last_reviewed_at}`) via
  app/services/quality_tasks.ensure_task, and emits the webhook event
  `document.review_due` (contracts/events/document.review_due.md) once per
  task creation. A task dismissed by hand is not reopened for the same due
  date ('Erledigt' in the inbox confirms the review instead, see
  app/api/review_tasks.py); active tasks of documents that are no longer
  due are dismissed.
- `queue_metadata_update`: every writer above queues the `document.metadata`
  event for Knowledge in its own transaction; so do `set_classification`
  and `set_tags` (the tags of the lineage, job_tags), the other values it
  carries. `document.released` carries the same
  `metadata_payload`, but an older Knowledge accepts a release and ignores
  these fields. The event of its own waits until Knowledge knows them, so a
  release loses nothing while services are being upgraded.
- `has_newer_release`: the review writers refuse superseded versions (409).

`version_markdown` is the Markdown of one version as the portal shows it
(release snapshot with relative image links, else the canonical snapshot) --
shared by the diff endpoint and the change feed.
"""

from __future__ import annotations

import logging
import uuid
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import and_, delete, literal, or_, select, text, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.orm import Session, aliased

from app.core.config import settings
from app.models.models import (
    REVIEW_TASK_ACTIVE_STATUSES,
    REVIEW_TASK_CLOSED_STATUSES,
    Collection,
    DocumentRelease,
    ImportRun,
    ImportRunStatus,
    Job,
    JobStatus,
    KnowledgeMetadataUpdate,
    KnowledgeWithdrawal,
    ReviewTask,
    ReviewTaskKind,
    ReviewTaskStatus,
    Tag,
    User,
    job_tags,
)
from app.services import quality_tasks
from app.services.publications import PublicationValidationError, canonical_snapshot, restore_relative_image_urls
from app.services.webhooks import RELEASE_REFUSALS

logger = logging.getLogger(__name__)

REVIEW_DUE_KIND = ReviewTaskKind.REVIEW_DUE.value
_NEW_VERSION_NOTE = 'Neue Version freigegeben'
_CONFIRMED_NOTE = 'Als geprüft bestätigt'
_NOT_DUE_NOTE = 'Prüfung nicht mehr fällig'
_MAX_DUE_PER_TICK = 2000


def _now() -> datetime:
    return datetime.now(timezone.utc)


def aware(value: datetime | None) -> datetime | None:
    """sqlite hands DateTime(timezone=True) back naive; every write is UTC."""
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def due_at_from_date(value: date) -> datetime:
    """A review date means 'due from the start of that day' (UTC)."""
    return datetime(value.year, value.month, value.day, tzinfo=timezone.utc)


def parse_review_due(value) -> datetime | None:
    """The frontmatter's `review_due`: an ISO date (YAML dates arrive as
    'YYYY-MM-DD' strings after publications._json_compatible) or an ISO
    date-time. Anything else is ignored (logged), never a release error."""
    if isinstance(value, datetime):
        return aware(value)
    if isinstance(value, date):
        return due_at_from_date(value)
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    try:
        return due_at_from_date(date.fromisoformat(text))
    except ValueError:
        pass
    try:
        return aware(datetime.fromisoformat(text.replace('Z', '+00:00')))
    except ValueError:
        logger.info('ignoring invalid frontmatter review_due %r', text[:40])
        return None


def interval_due(collection: Collection | None, now: datetime) -> datetime | None:
    days = collection.review_interval_days if collection is not None else None
    return now + timedelta(days=days) if days else None


def ancestors(db: Session, job: Job) -> list[Job]:
    """Older versions of `job`'s lineage, newest first."""
    return list(db.scalars(
        select(Job)
        .where(Job.lineage_id == job.lineage_id, Job.document_version < job.document_version)
        .order_by(Job.document_version.desc())
    ))


def has_newer_version(db: Session, job: Job) -> bool:
    """`job` is not the head of its lineage: a later version exists,
    released or not. Only the head may be released or edited."""
    return db.scalar(
        select(Job.id)
        .where(Job.lineage_id == job.lineage_id, Job.document_version > job.document_version)
        .limit(1)
    ) is not None


def has_newer_release(db: Session, job: Job) -> bool:
    """A later version of `job`'s lineage has a release: `job` is superseded
    (Knowledge retires it) and is never delivered again. Same rule as the
    SQL `newer_release_exists`."""
    return db.scalar(
        select(DocumentRelease.id)
        .join(Job, Job.id == DocumentRelease.job_id)
        .where(Job.lineage_id == job.lineage_id, Job.document_version > job.document_version)
        .limit(1)
    ) is not None


def apply_release_review(
    db: Session, job: Job, collection: Collection | None, frontmatter: dict | None, user_id: str | None,
    now: datetime | None = None,
) -> None:
    """Release hook (see module docstring). Flushes nothing itself; the
    caller's commit stores it together with the DocumentRelease and its
    `queue_metadata_update`."""
    now = now or _now()
    explicit = parse_review_due((frontmatter or {}).get('review_due'))
    job.review_due_at = explicit or interval_due(collection, now)
    job.last_reviewed_at = now
    job.last_reviewed_by_id = user_id
    for older in ancestors(db, job):
        older.review_due_at = None
        quality_tasks.close_active_tasks(
            db, kind=REVIEW_DUE_KIND, job_id=older.id, status=ReviewTaskStatus.DONE.value,
            user_id=user_id, note=_NEW_VERSION_NOTE,
        )


def review_info(db: Session, job: Job, now: datetime | None = None) -> dict | None:
    """The detail view's `review` block; None when the version has neither
    a due date nor a recorded review."""
    if job.review_due_at is None and job.last_reviewed_at is None:
        return None
    now = now or _now()
    reviewer = db.get(User, job.last_reviewed_by_id) if job.last_reviewed_by_id else None
    due = aware(job.review_due_at)
    return {
        'review_due_at': due,
        'last_reviewed_at': aware(job.last_reviewed_at),
        'last_reviewed_by': reviewer.username if reviewer is not None else None,
        'overdue': due is not None and due <= now,
    }


def metadata_payload(job: Job) -> dict:
    """The values Knowledge keeps next to a document without indexing it
    again (contracts/events/document.metadata.md), read when an event is
    sent. Never who reviewed it."""
    reviewed, due = aware(job.last_reviewed_at), aware(job.review_due_at)
    return {
        'classification': job.classification,
        'last_reviewed_at': reviewed.isoformat() if reviewed else None,
        'review_due_at': due.isoformat() if due else None,
        'tags': sorted(tag.name for tag in job.tags),
    }


_UPSERT = {'postgresql': postgresql.insert, 'sqlite': sqlite.insert}


def queue_metadata_update(db: Session, *conditions) -> None:
    """Queue `document.metadata` for the released, not withdrawn versions
    matching `conditions` (on Job); the caller commits it together with the
    change. A superseded version counts only if it was delivered: Knowledge
    keeps it searchable while a newer one fails to index."""
    update_row = KnowledgeMetadataUpdate
    insert = _UPSERT[db.get_bind().dialect.name](update_row).from_select(
        ['job_id', 'attempts', 'requested_at'],
        select(Job.id, literal(0), literal(_now(), update_row.requested_at.type))
        .join(DocumentRelease, DocumentRelease.job_id == Job.id)
        .where(
            ~withdrawn_exists(),
            or_(DocumentRelease.status == 'sent', ~newer_release_exists()),
            *conditions,
        ),
    )
    # The lease stays: a delivery in flight still sends the old values, and
    # the next one must not overtake it.
    db.execute(insert.on_conflict_do_update(
        index_elements=['job_id'],
        set_={
            'attempts': insert.excluded.attempts, 'requested_at': insert.excluded.requested_at,
            'error_message': None, 'next_attempt_at': None,
        },
    ))


def set_classification(db: Session, job: Job, value: str | None) -> None:
    """PUT /documents/{id}/classification: the exception of the whole
    lineage, so it also holds for a draft that is released later."""
    # One change per lineage at a time: the UPDATE below also reaches a
    # version committed after the SELECT, which is then locked last instead of
    # first. Two changes could deadlock over that.
    if db.get_bind().dialect.name == 'postgresql':
        db.execute(
            text('SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))'),
            {'key': f'classification:{job.lineage_id}'},
        )
    # Newest first, the order a release locks in. Also makes a version being
    # added right now visible to the UPDATE (_inherited_classification).
    db.execute(
        select(Job.id).where(Job.lineage_id == job.lineage_id)
        .order_by(Job.document_version.desc()).with_for_update()
    ).all()
    db.execute(
        update(Job).where(Job.lineage_id == job.lineage_id)
        # Not a change of the documents themselves.
        .values(classification=value, updated_at=Job.updated_at)
        .execution_options(synchronize_session=False)
    )
    queue_metadata_update(db, Job.lineage_id == job.lineage_id)


def _tag_ids(db: Session, names: list[str]) -> list[str]:
    """Ids of the Tag rows named `names`, creating the missing ones. Safe
    against a concurrent transaction creating the same name: the insert
    skips it (waiting for that transaction on PostgreSQL), the select after
    it then finds the committed row. In name order: two changes that create
    the same names in another order would otherwise deadlock."""
    if not names:
        return []
    statement = _UPSERT[db.get_bind().dialect.name](Tag).values(
        [{'id': str(uuid.uuid4()), 'name': name} for name in sorted(names)]
    )
    db.execute(statement.on_conflict_do_nothing(index_elements=['name']))
    ids = dict(db.execute(select(Tag.name, Tag.id).where(Tag.name.in_(names))).all())
    return [ids[name] for name in names]


def lock_tags(db: Session, lineage_id: str) -> None:
    """The lock set_tags takes first (PostgreSQL; held until the end of the
    transaction, taking it again is free). A caller that locks a version row
    before it calls set_tags (the portal editor) takes this one before that
    row lock, so the two cannot deadlock."""
    if db.get_bind().dialect.name == 'postgresql':
        db.execute(
            text('SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))'),
            {'key': f'tags:{lineage_id}'},
        )


def set_tags(db: Session, job: Job, tags: list[str]) -> None:
    """PUT /documents/{id}/tags and the portal editor: replace the tags of
    the whole lineage (already normalized, see models.normalize_tags), so
    they also hold for a draft that is released later. job_tags is the
    single source of the tags Knowledge receives (metadata_payload) and the
    snapshot stamps (publications.canonical_snapshot)."""
    names = list(dict.fromkeys(tags))
    # Pending tag changes of this session must not be flushed over the rows
    # written below.
    db.flush()
    # Same locking as set_classification: one change per lineage at a time,
    # then the lineage newest first. A version being added right now holds
    # the lock models.inherited_tags takes on its predecessor, so it is
    # either read by that version or found by the statements below.
    lock_tags(db, job.lineage_id)
    db.execute(
        select(Job.id).where(Job.lineage_id == job.lineage_id)
        .order_by(Job.document_version.desc()).with_for_update()
    ).all()
    job_ids = list(db.scalars(select(Job.id).where(Job.lineage_id == job.lineage_id)))
    tag_ids = _tag_ids(db, names)
    # Only job_tags changes: jobs.updated_at stays (not a change of the
    # documents themselves).
    db.execute(delete(job_tags).where(job_tags.c.job_id.in_(job_ids)))
    if tag_ids:
        db.execute(job_tags.insert(), [
            {'job_id': job_id, 'tag_id': tag_id} for job_id in job_ids for tag_id in tag_ids
        ])
    # The rows changed behind the ORM: loaded collections are read again.
    for obj in list(db.identity_map.values()):
        if isinstance(obj, Job) and obj.id in job_ids:
            db.expire(obj, ['tags'])
        elif isinstance(obj, Tag):
            db.expire(obj, ['jobs'])
    queue_metadata_update(db, Job.lineage_id == job.lineage_id)


def set_review_due(db: Session, job: Job, value: date | None) -> None:
    """PUT /documents/{id}/review: set or clear the due date. The tick
    opens/dismisses the matching task on its next run."""
    job.review_due_at = due_at_from_date(value) if value is not None else None
    queue_metadata_update(db, Job.id == job.id)


def confirm_review(
    db: Session, job: Job, collection: Collection | None, user: User, explicit: date | None = None,
    now: datetime | None = None,
) -> int:
    """POST /documents/{id}/review/confirm: reviewed now by `user`; next due
    date = `explicit`, else now + interval, else NULL. Closes the version's
    active review_due tasks (done); returns how many."""
    now = now or _now()
    job.last_reviewed_at = now
    job.last_reviewed_by_id = user.id
    job.review_due_at = due_at_from_date(explicit) if explicit is not None else interval_due(collection, now)
    queue_metadata_update(db, Job.id == job.id)
    return quality_tasks.close_active_tasks(
        db, kind=REVIEW_DUE_KIND, job_id=job.id, status=ReviewTaskStatus.DONE.value,
        user_id=user.id, note=_CONFIRMED_NOTE,
    )


# --- current released versions (SQL) ----------------------------------------


def newer_release_exists():
    """Correlated EXISTS: a later version of Job's lineage has a release
    (then Job is no longer the version in the chat). SQL form of
    has_newer_release."""
    newer = aliased(Job)
    newer_release = aliased(DocumentRelease)  # never correlated with the outer query's release
    return (
        select(newer.id)
        .join(newer_release, newer_release.job_id == newer.id)
        .where(newer.lineage_id == Job.lineage_id, newer.document_version > Job.document_version)
        .exists()
    )


def reset_release_error(release: DocumentRelease, user_id: str | None) -> None:
    if release.error_message not in RELEASE_REFUSALS:
        release.error_message = None
    elif user_id is not None:
        release.owner_id = user_id


def newer_version_exists():
    """Correlated EXISTS: Job is not the head of its lineage. SQL form of
    has_newer_version."""
    newer = aliased(Job)
    return (
        select(newer.id)
        .where(newer.lineage_id == Job.lineage_id, newer.document_version > Job.document_version)
        .exists()
    )


def awaiting_review_conditions() -> tuple:
    return (
        Job.status == JobStatus.FINISHED,
        DocumentRelease.id.is_(None),
        or_(ImportRun.id.is_(None), ImportRun.status == ImportRunStatus.FINISHED),
        ~newer_version_exists(),
    )


def withdrawn_exists():
    return select(KnowledgeWithdrawal.job_id).where(KnowledgeWithdrawal.job_id == Job.id).exists()


def in_chat_conditions() -> list:
    """WHERE parts for 'released version that is searched in chat': delivered
    to Knowledge, not withdrawn and not replaced by a later released version
    (Knowledge's 'superseded'). The query must already (outer) join
    DocumentRelease on Job. Shared by the portal's `in_chat` and the admin
    statistics."""
    return [
        DocumentRelease.status == 'sent',
        ~newer_release_exists(),
        ~withdrawn_exists(),
    ]


def failed_condition():
    return or_(Job.status == JobStatus.FAILED, and_(DocumentRelease.status == 'failed', ~newer_release_exists()))


def review_due_conditions(now: datetime) -> list:
    """WHERE parts for 'current released version due by `now`'; the query
    must already (outer) join DocumentRelease on Job (portal list)."""
    return [
        DocumentRelease.id.is_not(None),
        Job.review_due_at.is_not(None),
        Job.review_due_at <= now,
        ~newer_release_exists(),
        ~withdrawn_exists(),
    ]


def version_markdown(db: Session, job: Job, collection: Collection | None) -> str:
    """Markdown of one version as the portal shows it: the release snapshot
    (image links made relative again, so two releases' differing absolute
    URLs are no diff noise) or the canonical snapshot, falling back to the
    raw result for a version that cannot be canonicalised."""
    release = db.scalar(select(DocumentRelease).where(DocumentRelease.job_id == job.id))
    if release is not None:
        return restore_relative_image_urls(release.markdown_snapshot or '', release.id)
    if collection is not None:
        try:
            return canonical_snapshot(db, job, collection)[0]
        except PublicationValidationError:
            pass
    return job.result_markdown or ''


# --- tick ---------------------------------------------------------------------


def _task_title(job: Job) -> str:
    return f'Prüfung fällig: „{job.original_filename}“'


def _details(job: Job, now: datetime) -> dict:
    due = aware(job.review_due_at)
    return {
        'review_due_at': due.isoformat() if due else None,
        'overdue': due is not None and due <= now,
        'last_reviewed_at': aware(job.last_reviewed_at).isoformat() if job.last_reviewed_at else None,
    }


def _closed_for_same_date(db: Session, collection_id: str, job: Job) -> bool:
    """A review_due task for this exact due date was already closed by hand
    (dismissed, 'Verwerfen'): do not nag again for that date. Tasks the
    tick dismissed itself because the date moved away (`_NOT_DUE_NOTE`,
    no resolver) do not count: when that date becomes current again, a new
    task is opened. ('Erledigt' on the inbox confirms the review --
    app/api/review_tasks.py -- which moves the due date on.)"""
    due = aware(job.review_due_at)
    closed = db.execute(
        select(ReviewTask.details, ReviewTask.resolved_by_id, ReviewTask.resolution_note).where(
            ReviewTask.collection_id == collection_id,
            ReviewTask.kind == REVIEW_DUE_KIND,
            ReviewTask.cluster_key == f'review_due:{job.id}',
            ReviewTask.status.in_(REVIEW_TASK_CLOSED_STATUSES),
        )
    ).all()
    return any(
        isinstance(details, dict) and details.get('review_due_at') == due.isoformat()
        and not (resolved_by_id is None and note == _NOT_DUE_NOTE)
        for details, resolved_by_id, note in closed
    )


def _due_conditions(horizon: datetime) -> list:
    """WHERE parts on Job: a released, current, not withdrawn version due by
    `horizon` (the tick's selection)."""
    return [
        select(DocumentRelease.id).where(DocumentRelease.job_id == Job.id).exists(),
        Job.review_due_at.is_not(None),
        Job.review_due_at <= horizon,
        Job.benchmark_run_id.is_(None),
        ~newer_release_exists(),
        ~withdrawn_exists(),
    ]


# details key recording when the task's reminder webhook was dispatched.
WEBHOOK_SENT_KEY = 'webhook_sent_at'


def run_review_tick(db: Session, now: datetime | None = None) -> dict:
    """One pass (see module docstring). Commits. Returns counts plus the
    `(job_id, collection_id)` pairs whose task was created -- the caller
    emits the webhook for those after the commit."""
    now = now or _now()
    horizon = now + timedelta(days=max(settings.document_review_lead_days, 0))
    quality_tasks.lock_review_tasks(db)
    jobs = db.scalars(
        select(Job)
        .where(*_due_conditions(horizon))
        .order_by(Job.review_due_at, Job.id)
        .limit(_MAX_DUE_PER_TICK)
    ).all()
    created: list[tuple[str, str]] = []
    updated = 0
    due_job_ids: set[str] = set()
    for job in jobs:
        collection = quality_tasks.collection_for_job(db, job)
        if collection is None:
            continue
        due_job_ids.add(job.id)
        details = _details(job, now)
        cluster_key = f'review_due:{job.id}'
        task = quality_tasks.find_active_task(
            db, collection_id=collection.id, kind=REVIEW_DUE_KIND, cluster_key=cluster_key
        )
        if task is None:
            if _closed_for_same_date(db, collection.id, job):
                continue
            task, _created = quality_tasks.ensure_task(
                db, collection_id=collection.id, kind=REVIEW_DUE_KIND, cluster_key=cluster_key,
                title=_task_title(job), job_id=job.id, details=details, seen_at=now,
            )
            created.append((job.id, collection.id))
            continue
        previous = task.details if isinstance(task.details, dict) else {}
        if WEBHOOK_SENT_KEY in previous:
            details = {**details, WEBHOOK_SENT_KEY: previous[WEBHOOK_SENT_KEY]}
        if task.details != details:
            task.details = details
            updated += 1
    stale = [
        task for task in db.scalars(
            select(ReviewTask).where(
                ReviewTask.kind == REVIEW_DUE_KIND, ReviewTask.status.in_(REVIEW_TASK_ACTIVE_STATUSES)
            )
        ).all()
        if task.job_id not in due_job_ids
    ]
    if len(jobs) >= _MAX_DUE_PER_TICK:
        # The due query was capped: a job beyond the cap is still due, its
        # task must not be dismissed (it is picked up on a later run).
        stale_job_ids = sorted({task.job_id for task in stale if task.job_id})
        beyond_cap = set(db.scalars(
            select(Job.id).where(*_due_conditions(horizon), Job.id.in_(stale_job_ids))
        ).all()) if stale_job_ids else set()
        stale = [task for task in stale if task.job_id not in beyond_cap]
    dismissed = 0
    for task in stale:
        quality_tasks.resolve_task(task, ReviewTaskStatus.DISMISSED.value, user_id=None, note=_NOT_DUE_NOTE)
        dismissed += 1
    db.commit()
    # Every active review_due task whose reminder webhook has not gone out
    # yet -- the ones just created, and any whose dispatch failed or was
    # interrupted after an earlier commit. The caller dispatches and marks
    # them (mark_webhook_sent), so a reminder is never silently lost.
    pending = [
        (task.id, task.job_id, task.collection_id)
        for task in db.scalars(
            select(ReviewTask).where(
                ReviewTask.kind == REVIEW_DUE_KIND, ReviewTask.status.in_(REVIEW_TASK_ACTIVE_STATUSES)
            )
        ).all()
        if task.job_id and not (isinstance(task.details, dict) and task.details.get(WEBHOOK_SENT_KEY))
    ]
    return {'created': created, 'updated': updated, 'dismissed': dismissed, 'pending_webhooks': pending}


def mark_webhook_sent(db: Session, task_id: str, now: datetime | None = None) -> None:
    """Record on the review_due task that its `document.review_due` webhook
    was dispatched (no commit)."""
    task = db.get(ReviewTask, task_id)
    if task is not None:
        details = dict(task.details) if isinstance(task.details, dict) else {}
        details[WEBHOOK_SENT_KEY] = (now or _now()).isoformat()
        task.details = details
