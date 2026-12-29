"""Index pipeline Celery task: fetch -> chunk -> enrich -> embed -> persist.

Enqueued by app/api/events.py only after a document.released webhook is
accepted. The task itself only needs `document_id`; release identity and
the expected snapshot hash are stored in reserved Document frontmatter keys.
Rows without valid release metadata are treated as legacy and are a no-op.

Retry policy for a transient app.services.ingest_client.fetch_released_markdown
failure mirrors Weave-Ingest's own app/workers/webhook_tasks.py's
deliver_webhook: a self-re-enqueue via `self.app.send_task(...,
countdown=...)` rather than Celery's built-in Task.retry. Same reasoning as
that module's own docstring gives for the choice -- a countdown-based
re-send keeps this task's control flow linear (no exception-driven retry
loop), and the attempt count is persisted on `Document.index_attempts`
rather than threaded through task arguments or Celery's own
`self.request.retries` (which only increments through a *real*
broker-mediated redelivery, never a direct call -- see
celery.app.task.Task.retry's `request.called_directly` short-circuit --
which would make this task's retry behavior unable to be exercised by a
plain, no-broker-needed unit test).

Backoff schedule (30, 60, 120, 240 seconds, max 5 total attempts) is the
same as webhook_tasks.py's own _BACKOFF_SECONDS/_MAX_ATTEMPTS, which in turn
mirrors contracts/events/document.processed.md's own delivery-retry section
("bis zu 5 Versuche mit exponentiellem Backoff (30s, 60s, 120s, 240s)").
"""

from __future__ import annotations

import hashlib
import logging
import re
import threading
import uuid
import weakref
from datetime import datetime, timezone

from celery import bootsteps
from celery.exceptions import SoftTimeLimitExceeded
from celery.signals import worker_ready
from redis import Redis
from sqlalchemy import delete, select, text
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.db import SessionLocal
from app.models.models import Chunk, Document, DocumentStatus
from app.services import contradictions, ingest_client, memory, vector_index
from app.services.chunker import chunk_markdown
from app.services.embeddings import EmbeddingProviderError, embed_chunks, get_provider
from app.services.enrichment import build_chunk_meta
from app.services.validity import validity_period
from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)

INDEX_TASK_NAME = 'weave.knowledge.index_document'
REINDEX_TASK_NAME = 'weave.knowledge.reindex_all'
DELETE_VECTORS_TASK_NAME = 'weave.knowledge.delete_vectors'
POST_INDEX_TASK_NAME = 'weave.knowledge.post_index'

# Total attempts a document gets at fetching its markdown before this task
# gives up and marks it status='failed' for good (attempt 1 is the initial
# try, not a retry) -- see the module docstring for where this schedule
# comes from.
_MAX_ATTEMPTS = 5
_BACKOFF_SECONDS = (30, 60, 120, 240)

# Incident 2026-09-22: a SEPARATE schedule for a transient
# app.services.embeddings.EmbeddingProviderError (the embeddings service
# OOMKilled/restarting under a burst) -- longer-tailed than the fetch retry
# above because recovering an embeddings pod (redeploy, autoscale) can
# legitimately take much longer than a Weave-Ingest hiccup. Attempts are
# counted on Document.embedding_attempts, not index_attempts (see that
# column's own docstring for why the two budgets must stay independent).
# Max attempts is settings-driven (EMBEDDING_MAX_ATTEMPTS, default 6) per
# the cross-area contract; the backoff table itself is not.
_EMBEDDING_BACKOFF_SECONDS = (30, 120, 600, 1800, 3600)


def _embedding_backoff_seconds(attempt: int) -> int:
    index = min(attempt - 1, len(_EMBEDDING_BACKOFF_SECONDS) - 1)
    return _EMBEDDING_BACKOFF_SECONDS[max(index, 0)]


_RELEASE_ID_KEY = '_weave_release_id'
_MARKDOWN_SHA256_KEY = '_weave_markdown_sha256'
_SHA256_HEX_RE = re.compile(r'^[a-f0-9]{64}$')
_DOCUMENT_LOCKS: weakref.WeakValueDictionary[str, threading.Lock] = weakref.WeakValueDictionary()
_DOCUMENT_LOCKS_GUARD = threading.Lock()


def _document_lock(document_id: str) -> threading.Lock:
    with _DOCUMENT_LOCKS_GUARD:
        lock = _DOCUMENT_LOCKS.get(document_id)
        if lock is None:
            lock = threading.Lock()
            _DOCUMENT_LOCKS[document_id] = lock
        return lock


# The run arrives in message headers, not arguments: a worker from before
# the run lock has `reindex_all()` without parameters and would fail on
# kwargs. With headers it simply re-embeds everything as it always did, so
# the knowledge API and worker can be rolled out in any order.
RUN_ID_HEADER = 'weave_run_id'
ONLY_STALE_HEADER = 'weave_only_stale'


@celery_app.task(name=REINDEX_TASK_NAME, bind=True)
def reindex_all(self, run_id: str | None = None, only_stale: bool = False) -> int:
    """Re-embed all indexed documents with the current provider settings
    (`only_stale`: only those not on the current model yet). The run claimed
    by POST /api/v1/internal/reindex comes in the RUN_ID_HEADER /
    ONLY_STALE_HEADER headers (arguments still work), see
    app/services/reindex_runs.py. A redelivery (acks_late) while the run's
    heartbeat is fresh retries after the stale window -- the retry keeps the
    headers -- and then finds the run finished, or orphaned and takes it over."""
    from app.cli import reindex
    from app.services.reindex_runs import RunBusy

    run_id = run_id or getattr(self.request, RUN_ID_HEADER, None)
    only_stale = only_stale or bool(getattr(self.request, ONLY_STALE_HEADER, False))
    try:
        return reindex(run_id=run_id, only_stale=only_stale)
    except RunBusy as exc:
        raise self.retry(exc=exc, countdown=settings.reindex_stale_seconds, max_retries=None) from exc


def _release_metadata(document: Document) -> tuple[str, str] | None:
    """Read the release provenance written by the signed event handler.

    Documents created before the release workflow remain readable and
    indexed. A task replay for one of those legacy rows is a no-op, which
    keeps a stale processed webhook from publishing unapproved content.
    """
    frontmatter = document.frontmatter or {}
    if not isinstance(frontmatter, dict):
        return None
    release_id = frontmatter.get(_RELEASE_ID_KEY)
    markdown_sha256 = frontmatter.get(_MARKDOWN_SHA256_KEY)
    if not isinstance(release_id, str) or not isinstance(markdown_sha256, str):
        return None
    try:
        normalized_release_id = str(uuid.UUID(release_id))
    except ValueError:
        return None
    if not _SHA256_HEX_RE.fullmatch(markdown_sha256):
        return None
    return normalized_release_id, markdown_sha256


def _canonicalize_snapshot_frontmatter(frontmatter: dict, release_id: str, markdown_sha256: str) -> dict:
    """Prevent downloaded YAML from changing the signed release identity."""
    sanitized = {
        key: value for key, value in frontmatter.items()
        if key not in {_RELEASE_ID_KEY, _MARKDOWN_SHA256_KEY}
    }
    sanitized[_RELEASE_ID_KEY] = release_id
    sanitized[_MARKDOWN_SHA256_KEY] = markdown_sha256
    return sanitized


def _backoff_seconds(attempt: int) -> int:
    index = min(attempt - 1, len(_BACKOFF_SECONDS) - 1)
    return _BACKOFF_SECONDS[max(index, 0)]


def _mark_failed(db: Session, document: Document, error: str) -> None:
    if document.status == DocumentStatus.INDEXED:
        document.index_attempts = 0
        document.embedding_attempts = 0
    else:
        document.status = DocumentStatus.FAILED
    document.error = error
    db.commit()


def _mark_unexpected_failure(db: Session, document_id: str, error: str) -> None:
    """Mark an unexpected task failure without clobbering a later success.

    The task's original transaction is rolled back before this runs. The
    fresh FOR UPDATE read waits for a concurrent indexer and observes its
    committed status, so a successful worker cannot be overwritten by the
    losing worker's defensive FAILED transition.
    """
    db.rollback()
    document = db.execute(
        select(Document).where(Document.id == uuid.UUID(document_id)).with_for_update()
    ).scalar_one_or_none()
    if document is None or document.status == DocumentStatus.INDEXED:
        return
    document.status = DocumentStatus.FAILED
    document.error = error
    db.commit()


def _mark_time_limit_exceeded(db: Session, document_id: str, error: str) -> Session:
    """Terminal transition after the soft time limit. The limit may
    have fired while PostgreSQL waited for a lock (lineage advisory lock,
    row lock): psycopg then leaves the connection mid-query and a rollback
    on it fails -- so the session is discarded and a fresh one writes the
    outcome. A new document ends FAILED with `error`. An already INDEXED
    one (a reindex) keeps its index; its retry counters are reset, or the
    stalled-retry redrive would send it into the same limit forever.
    Returns the session to close."""
    try:
        db.rollback()
    except Exception:  # noqa: BLE001 - the connection is unusable, drop it
        db.invalidate()
    db.close()
    db = SessionLocal()
    document = db.execute(
        select(Document).where(Document.id == uuid.UUID(document_id)).with_for_update()
    ).scalar_one_or_none()
    if document is None:
        return db
    if document.status == DocumentStatus.INDEXED:
        if document.index_attempts or document.embedding_attempts:
            document.index_attempts = 0
            document.embedding_attempts = 0
            db.commit()
        return db
    document.status = DocumentStatus.FAILED
    document.error = error
    db.commit()
    return db


def _lineage_siblings(document: Document):
    """Other versions of this document's lineage in the same knowledge space.
    A release in one space never retires a document of another
    space (ADR 0008)."""
    same_space = (
        Document.collection_slug.is_(None) if document.collection_slug is None
        else Document.collection_slug == document.collection_slug
    )
    return select(Document).where(
        Document.lineage_id == document.lineage_id, Document.id != document.id, same_space,
    )


def _retire(db: Session, document: Document) -> list[str]:
    """Mark one version SUPERSEDED and delete its chunks. Returns the S3
    Vectors keys of the deleted chunks (empty unless VECTOR_BACKEND=s3vectors,
    see app/services/vector_index.py) for deletion after the commit -- never
    before: a rolled-back supersede must keep its vectors."""
    keys = vector_index.chunk_keys(db, document.id)
    db.execute(delete(Chunk).where(Chunk.document_id == document.id))
    document.status = DocumentStatus.SUPERSEDED
    document.chunk_count = 0
    return keys


def _newer_version_live(db: Session, document: Document) -> bool:
    return db.scalar(
        _lineage_siblings(document).with_only_columns(Document.id).where(
            Document.document_version > document.document_version,
            Document.status == DocumentStatus.INDEXED,
        ).limit(1)
    ) is not None


def _supersede_older_versions(db: Session, document: Document) -> list[str]:
    """Retire every older version of the lineage in the same space, in the
    SAME transaction as this version's own indexing commit, flushed before
    this version becomes INDEXED (uq_documents_live_lineage allows one live
    version per lineage and space). Gaps in the received chain no longer
    matter: the lineage identity, not previous_job_id, decides."""
    keys: list[str] = []
    older = db.execute(
        _lineage_siblings(document).where(
            Document.document_version < document.document_version,
            Document.status != DocumentStatus.SUPERSEDED,
        ).with_for_update()
    ).scalars().all()
    for previous in older:
        keys += _retire(db, previous)
    db.flush()
    return keys


def _run_pipeline(self, db: Session, document: Document, *, reindex: bool = False) -> None:
    release_metadata = _release_metadata(document)
    if release_metadata is None:
        logger.warning(
            'index_document: document %s has no valid release metadata; refusing legacy/unapproved indexing',
            document.id,
        )
        return
    if document.status in (DocumentStatus.SUPERSEDED, DocumentStatus.BLOCKED):
        # A retired lineage version is never resurrected, and a document
        # held back by the quality gate is never indexed -- true regardless
        # of `reindex` or of who enqueued the task.
        return
    if _newer_version_live(db, document):
        # A newer version of this lineage is already live: this one can
        # never become the head again (late or out-of-order delivery).
        stale = _retire(db, document)
        db.commit()
        _enqueue_post_index(str(document.id), stale)
        return
    if document.status == DocumentStatus.INDEXED and not reindex:
        # A duplicate delivery after a successful commit is a no-op, unless
        # the caller explicitly asked for a fresh reindex (payload.reindex
        # on document.released -- see app/api/events.py / "Neu indizieren").
        return
    release_id, markdown_sha256 = release_metadata
    try:
        markdown = ingest_client.fetch_released_markdown(release_id, markdown_sha256)
    except (ValueError, ingest_client.PermanentFetchError) as exc:
        # ValueError is the release fetcher's local target validation (see its
        # docstring) -- no request was ever made. Both cases are equally
        # unretryable: an unchanged markdown_url will fail the same way
        # every time.
        logger.error('index_document: permanent failure for document %s: %s', document.id, exc)
        _mark_failed(db, document, str(exc))
        return
    except ingest_client.TransientFetchError as exc:
        document.index_attempts += 1
        attempts = document.index_attempts
        if attempts >= _MAX_ATTEMPTS:
            logger.error(
                'index_document: exhausted %d attempt(s) fetching document %s: %s', attempts, document.id, exc,
            )
            _mark_failed(db, document, str(exc))
            return
        db.commit()
        countdown = _backoff_seconds(attempts)
        logger.warning(
            'index_document: transient fetch error for document %s (attempt %d/%d); retrying in %ds: %s',
            document.id, attempts, _MAX_ATTEMPTS, countdown, exc,
        )
        try:
            # reindex is threaded through so a reindex request whose fetch
            # step itself hit a transient error doesn't lose that intent on
            # retry -- without it, the retried run would see status=INDEXED
            # and reindex defaulting to False and skip itself entirely.
            self.app.send_task(
                INDEX_TASK_NAME, args=[str(document.id)], kwargs={'reindex': reindex}, countdown=countdown,
            )
        except Exception:
            # SH-03: a broker hiccup here must not fail the document -- it's
            # already retry-eligible (attempts incremented and committed
            # above, status still PENDING). The periodic
            # collection_sync_tick's stalled-retry sweep re-drives it if
            # this send never lands.
            logger.warning(
                'index_document: failed to enqueue retry for document %s (attempt %d/%d); '
                'will be re-driven by the periodic stalled-retry sweep', document.id, attempts, _MAX_ATTEMPTS,
            )
        return

    document.markdown_body = markdown
    document.index_attempts = 0

    frontmatter, chunks = chunk_markdown(markdown)
    frontmatter = _canonicalize_snapshot_frontmatter(frontmatter, release_id, markdown_sha256)
    # Kept in lockstep with the freshly-parsed body: build_chunk_meta below
    # and embed_chunks's own use of document.frontmatter (see
    # app/services/embeddings.py) must both see the exact same frontmatter
    # that actually produced these chunks, not whatever was stored at
    # webhook-receipt time (should be byte-identical per the contract, but
    # this removes any chance of drift between the two).
    document.frontmatter = frontmatter
    # Access-relevant metadata comes from the hash-checked snapshot, not
    # only from the event. The knowledge space decides who may
    # read the document and which lineage slot it occupies: a snapshot that
    # names another space than the release event is refused, not moved.
    if frontmatter.get('collection') != document.collection_slug:
        logger.error('index_document: snapshot of document %s names another knowledge space than its release', document.id)
        document.status = DocumentStatus.FAILED
        _mark_failed(db, document, 'snapshot collection does not match the release event')
        return
    document.team = frontmatter.get('team')
    document.department = frontmatter.get('department')
    # Weave-Ingest's live tags (app/api/events.py) win over the snapshot's,
    # in the document and in the chunks Weave-Retrieval filters on.
    chunk_frontmatter = frontmatter
    if document.live_tags is not None:
        chunk_frontmatter = {**frontmatter, 'tags': document.live_tags}
    else:
        document.tags = frontmatter.get('tags') or []
    document.valid_from, document.valid_until = validity_period(frontmatter)

    # Defensive: wipe any chunks a previous (crashed/partial) attempt at
    # indexing THIS SAME document already wrote -- an at-least-once task
    # redelivery (acks_late) must not hit chunks' own
    # (document_id, chunk_index) unique constraint on the rewrite below.
    # Their S3 Vectors keys (empty unless VECTOR_BACKEND=s3vectors) are
    # collected first and only deleted after the commit below -- every
    # failure branch before it rolls this delete back.
    stale_vector_keys = vector_index.chunk_keys(db, document.id)
    db.execute(delete(Chunk).where(Chunk.document_id == document.id))

    chunk_rows = [
        Chunk(
            document_id=document.id,
            chunk_index=chunk.chunk_index,
            text=chunk.text,
            heading_path=chunk.heading_path,
            page_start=chunk.page_start,
            page_end=chunk.page_end,
            char_count=chunk.char_count,
            meta=build_chunk_meta(chunk_frontmatter, chunk),
        )
        for chunk in chunks
    ]

    document_id = document.id
    try:
        # Inside the try: an unloaded control-plane configuration is a
        # transient embedding failure and retried like one.
        provider = get_provider()
        embed_chunks(db, document, chunk_rows, provider)
    except EmbeddingProviderError as exc:
        # Incident 2026-09-22: chunks were deleted above (and embed_chunks
        # itself already db.add_all'd the fresh, not-yet-embedded chunk_rows
        # into the session) but nothing has been committed yet -- roll back
        # first so a retry never persists a half-embedded chunk set or an
        # orphaned delete. Rollback also releases the FOR UPDATE lock taken
        # in _index_document_unlocked, so the row is re-read (and re-locked)
        # fresh rather than trusting the now-stale in-memory `document`.
        db.rollback()
        document = db.execute(
            select(Document).where(Document.id == document_id).with_for_update()
        ).scalar_one_or_none()
        if document is None:
            return
        if not exc.transient:
            logger.error(
                'index_document: non-transient embedding failure for document %s: %s', document_id, exc,
            )
            _mark_failed(db, document, str(exc))
            return
        document.embedding_attempts += 1
        attempts = document.embedding_attempts
        max_attempts = settings.embedding_max_attempts
        if attempts >= max_attempts:
            logger.error(
                'index_document: exhausted %d embedding attempt(s) for document %s: %s',
                attempts, document_id, exc,
            )
            _mark_failed(db, document, str(exc))
            return
        db.commit()
        countdown = _embedding_backoff_seconds(attempts)
        logger.warning(
            'index_document: transient embedding error for document %s (attempt %d/%d); retrying in %ds: %s',
            document_id, attempts, max_attempts, countdown, exc,
        )
        try:
            self.app.send_task(
                INDEX_TASK_NAME, args=[str(document_id)], kwargs={'reindex': reindex}, countdown=countdown,
            )
        except Exception:
            # SH-03: same broker-hiccup fallback as the fetch-retry branch
            # above -- the periodic stalled-retry sweep re-drives it.
            logger.warning(
                'index_document: failed to enqueue embedding retry for document %s (attempt %d/%d); '
                'will be re-driven by the periodic stalled-retry sweep', document_id, attempts, max_attempts,
            )
        return

    if reindex:
        # "Neu indizieren" re-embeds with the current model; the document's
        # cards must follow, or Retrieval (filtering on the model) drops them.
        memory.reembed_document_cards(db, document, provider)

    stale_vector_keys += _supersede_older_versions(db, document)

    document.chunk_count = len(chunk_rows)
    document.indexed_at = datetime.now(timezone.utc)
    document.status = DocumentStatus.INDEXED
    document.error = None
    # A successful embed clears any transient-retry count from earlier
    # attempts -- otherwise pass 3 of _redrive_stalled_index_retries (see
    # collection_sync_tasks.py) mistakes this perfectly healthy document
    # for a stalled reindex retry and keeps re-triggering full reindexes.
    document.embedding_attempts = 0

    db.commit()
    memory.touch(db, document.collection_slug)
    # The optional S3 Vectors mirror and the contradiction check run in their
    # own task (post_index_document below), so neither S3 calls nor the
    # neighbour queries and the report to Weave-Ingest hold this index run.
    _enqueue_post_index(str(document.id), stale_vector_keys)


def _enqueue_post_index(document_id: str, stale_keys: list[str]) -> None:
    """Hand the post-index work to the queue; a no-op when neither the S3
    Vectors mirror nor the contradiction check is enabled. If the broker
    cannot take it, run it inline -- both parts are best effort anyway."""
    if not vector_index.enabled() and not settings.contradiction_check_enabled:
        return
    try:
        post_index_document.delay(document_id, stale_keys)
    except Exception:  # noqa: BLE001 - never fail an index run over follow-up work
        logger.warning('index_document: could not enqueue post-index work for %s; running inline', document_id, exc_info=True)
        post_index_document(document_id, stale_keys)


def _report_contradiction_candidates(db: Session, document: Document) -> None:
    """Best-effort contradiction check after a successful index commit (see
    app/services/contradictions.py -- a heuristic that only flags *possible*
    contradictions within the same knowledge space for human review) and
    report to Weave-Ingest (ingest_client.report_contradictions).

    Runs AFTER the commit and swallows every error, so neither a failing
    check nor an unreachable Weave-Ingest can ever turn an indexed document
    into a failed one or trigger an index retry. Disabled with
    CONTRADICTION_CHECK_ENABLED=false.
    """
    if not settings.contradiction_check_enabled:
        return
    try:
        reports = contradictions.find_candidates(db, document)
        if reports:
            logger.info(
                'index_document: %d contradiction candidate(s) for document %s', len(reports), document.id,
            )
            ingest_client.report_contradictions(reports)
    except Exception:  # noqa: BLE001 - best effort, see docstring
        db.rollback()
        logger.warning('index_document: contradiction check failed for document %s', document.id, exc_info=True)


def _index_document_unlocked(self, document_id: str, *, reindex: bool = False) -> None:
    """Run fetch -> chunk -> embed -> persist for one Document row.

    Never raises on a fetch failure -- both the permanent and the
    (exhausted) transient case end in a committed status='failed' (an
    already indexed document keeps its index and status), and a
    still-retryable transient failure re-enqueues itself and returns
    normally -- so a worker restart / task redelivery never sees this task
    as crash-looping. Embedding-provider errors are handled in _run_pipeline
    (transient: retried with backoff up to EMBEDDING_MAX_ATTEMPTS; otherwise
    the same outcome). Any other unexpected failure (a bug) is still caught
    here and also ends in status='failed', same defensive outer catch-all as
    Weave-Ingest's own deliver_webhook.
    """
    db = SessionLocal()
    try:
        # PostgreSQL keeps this row lock through fetch/chunk/embed/commit, so
        # duplicate deliveries that enqueue the same pending document cannot
        # interleave chunk deletion and writes. SQLite ignores FOR UPDATE,
        # but the pipeline remains transactionally serialized there by its
        # single-writer behavior.
        lineage_id = db.scalar(select(Document.lineage_id).where(Document.id == uuid.UUID(document_id)))
        if lineage_id is None:
            logger.warning('index_document: document %s not found; nothing to do', document_id)
            return
        # One indexer per lineage at a time: the newer-version check
        # and the supersede of older versions must see every concurrent
        # version's outcome. Lineage lock first, then the row lock -- the
        # same order everywhere. PostgreSQL: transaction-scoped advisory
        # lock across worker processes; the in-process lock covers SQLite.
        with _document_lock(f'lineage:{lineage_id}'):
            if db.bind.dialect.name == 'postgresql':
                key = int.from_bytes(hashlib.sha256(f'lineage:{lineage_id}'.encode()).digest()[:8], signed=True)
                db.execute(text('SELECT pg_advisory_xact_lock(:key)'), {'key': key})
            document = db.execute(
                select(Document).where(Document.id == uuid.UUID(document_id)).with_for_update()
            ).scalar_one_or_none()
            if document is None:
                logger.warning('index_document: document %s not found; nothing to do', document_id)
                return
            _run_pipeline(self, db, document, reindex=reindex)
    except SoftTimeLimitExceeded:
        limit = settings.index_task_soft_time_limit_seconds
        logger.error('index_document: document %s exceeded the time limit of %s s', document_id, limit)
        db = _mark_time_limit_exceeded(db, document_id, f'indexing exceeded the time limit of {limit} s')
    except Exception as exc:  # noqa: BLE001 - defensive terminal transition, see docstring
        logger.exception('index_document: unexpected failure for document %s', document_id)
        _mark_unexpected_failure(db, document_id, str(exc))
    finally:
        db.close()


@celery_app.task(
    name=INDEX_TASK_NAME, bind=True, acks_late=True, reject_on_worker_lost=True,
    # A run (including the wait for the lineage and row locks) stops
    # at the soft limit and ends FAILED with a readable reason; the hard
    # limit is the backstop if the soft one is swallowed.
    soft_time_limit=settings.index_task_soft_time_limit_seconds,
    time_limit=settings.index_task_soft_time_limit_seconds + 60,
)
def index_document(self, document_id: str, reindex: bool = False) -> None:
    # reindex=True (set by app/api/events.py from payload.reindex, or by
    # the SH-03 redrive sweep resuming a stalled reindex retry) forces a
    # full re-index even of an already-INDEXED document -- see
    # _run_pipeline's status check and "Neu indizieren" in contracts/events/
    # document.released.md.
    #
    # The database row lock below serializes this across PostgreSQL worker
    # processes. This small per-document lock also covers concurrent direct
    # calls and SQLite workers, where SQLite ignores FOR UPDATE.
    with _document_lock(document_id):
        _index_document_unlocked(self, document_id, reindex=reindex)


# post_index and delete_vectors swallow their own errors (best
# effort), so a soft limit would never reach them -- only a hard backstop.
@celery_app.task(name=POST_INDEX_TASK_NAME, acks_late=True, reject_on_worker_lost=True, time_limit=600)
def post_index_document(document_id: str, stale_keys: list[str] | None = None) -> None:
    """Follow-up of a committed index run (enqueued by _run_pipeline): the
    optional S3 Vectors mirror (vector_index.mirror_document, which also
    deletes `stale_keys`) and the contradiction check. Own session, best
    effort -- neither part ever raises. If the document is gone or no longer
    indexed by now, only the stale vectors are deleted."""
    db = SessionLocal()
    try:
        document = db.get(Document, uuid.UUID(document_id))
        if document is None or document.status != DocumentStatus.INDEXED:
            vector_index.forget_keys(stale_keys or [], document_id=document_id)
            return
        vector_index.mirror_document(db, document, stale_keys=stale_keys or [])
        _report_contradiction_candidates(db, document)
    finally:
        db.close()


@celery_app.task(name=DELETE_VECTORS_TASK_NAME, acks_late=True, reject_on_worker_lost=True, time_limit=600)
def delete_vectors(keys: list[str], document_id: str | None = None) -> None:
    """Delete the optional S3 Vectors copies of chunks whose delete is
    already committed -- enqueued by the document.withdrawn webhook
    (app/api/events.py) so that an S3 call (bounded, but with retries up to
    well over a minute when S3 is slow/unreachable) never runs inside a
    webhook request Weave-Ingest times out after 15s. Best effort like every
    mirror write (vector_index.forget_keys never raises): a failed delete
    leaves orphaned vectors that Retrieval's Postgres recheck drops and
    `python -m app.cli s3vectors sync --prune` removes. A no-op while
    VECTOR_BACKEND is not 's3vectors'."""
    vector_index.forget_keys(keys, document_id=document_id)


@worker_ready.connect
def _kickstart_collection_sync_tick(sender=None, **kwargs) -> None:  # pragma: no cover
    """Kickstart the collection-sync self-re-enqueue chain (see
    app/workers/collection_sync_tasks.py's module docstring for the full
    design) on every worker start. Sent by name only, token-less
    (args=[None]) -- same "by name, no direct import needed for the send
    itself" style as Weave-Ingest's own worker_ready hook kickstarting
    confluence_refresh_tick/session_cleanup_tick. collection_sync_tick is
    itself the single source of truth for whether a chain is already alive
    (its own long-lived Redis NX lock, checked on every call including this
    token-less kickstart), so a redundant send from a simultaneous
    multi-replica startup, or from a worker restarting years into an
    already-healthy chain, is a harmless no-op rather than a second chain.
    """
    try:
        celery_app.send_task('weave.knowledge.collection_sync_tick', args=[None])
    except Exception:
        logger.exception('Failed to kickstart the collection-sync tick chain')


# Watchdog for the collection-sync chain (mirrors Weave-Ingest's
# TickWatchdog). worker_ready kickstarts the chain once per worker start; a
# chain lost later -- its next tick is a countdown message that Celery 5.7
# drops on a broker connection loss and Redis gives back only after the
# visibility timeout (at least 2 h) -- would leave the permission
# mirror, the redrives, the lost-PENDING sweep and memory scheduling dead
# until then. Every check interval, a missing lock means no live chain: a
# token-less kickstart restarts it. A redundant kickstart is a no-op (the
# tick stands down while another chain holds the lock), so the check runs
# in every worker pod.
_TICK_WATCHDOG_SECONDS = 120
_TICK_WATCHDOG_TIMEOUT_SECONDS = 5
_TICK_WATCHDOG_BUSY = threading.Lock()
_TICK_WATCHDOG_SOCKET_OPTIONS = {'socket_timeout': 2, 'socket_connect_timeout': 2}


def kickstart_dead_sync_chain() -> bool:
    """Send the token-less kickstart when the chain's lock is missing;
    True when one went out. The lock is read on a client with 2 s socket
    timeouts and the tick goes out over its own broker connection with the
    same timeouts (the app's pooled connections have none: a publish on a
    dead one would wait forever). Never raises."""
    from app.workers import collection_sync_tasks

    try:
        client = Redis.from_url(settings.redis_url, **_TICK_WATCHDOG_SOCKET_OPTIONS)
        alive = client.exists(collection_sync_tasks._SYNC_LOCK_KEY)
    except Exception:
        logger.warning('tick watchdog: Redis unreachable, checking again in %s s', _TICK_WATCHDOG_SECONDS, exc_info=True)
        return False
    if alive:
        return False
    try:
        with celery_app.connection_for_write(
            transport_options={**celery_app.conf.broker_transport_options, **_TICK_WATCHDOG_SOCKET_OPTIONS},
        ) as connection:
            celery_app.send_task(collection_sync_tasks.TICK_TASK_NAME, args=[None], connection=connection)
    except Exception:
        logger.exception('tick watchdog: failed to kickstart the collection-sync chain')
        return False
    # Usually a lost chain; a tick running later than its lock's TTL
    # (backed-up queue) looks the same and stands down.
    logger.warning('tick watchdog: no live collection-sync lock, kickstarted the chain')
    return True


def _watch_sync_chain() -> None:
    """Timer callback in the worker's master: the check runs in a daemon
    thread waited for at most _TICK_WATCHDOG_TIMEOUT_SECONDS (the master's
    event loop must never hang on Redis or the broker), and is skipped
    while an earlier check is still stuck."""
    def check() -> None:
        # Taken in the thread (as in Weave-Ingest), so a thread that could
        # not even start never leaves the watchdog locked for good.
        if not _TICK_WATCHDOG_BUSY.acquire(blocking=False):
            return
        try:
            kickstart_dead_sync_chain()
        except Exception:
            logger.exception('tick watchdog failed')
        finally:
            _TICK_WATCHDOG_BUSY.release()

    thread = threading.Thread(target=check, name='weave-tick-watchdog', daemon=True)
    thread.start()
    thread.join(_TICK_WATCHDOG_TIMEOUT_SECONDS)
    if thread.is_alive():
        logger.warning('tick watchdog still running after %s s; the master goes on without it', _TICK_WATCHDOG_TIMEOUT_SECONDS)


class TickWatchdog(bootsteps.StartStopStep):
    """Worker bootstep: every _TICK_WATCHDOG_SECONDS on the worker's timer,
    restart the collection-sync chain if it has no live lock."""

    requires = {'celery.worker.components:Timer'}

    def __init__(self, worker, **kwargs) -> None:
        super().__init__(worker, **kwargs)
        self.tref = None

    def start(self, worker) -> None:
        self.tref = worker.timer.call_repeatedly(_TICK_WATCHDOG_SECONDS, _watch_sync_chain, priority=10)

    def stop(self, worker) -> None:
        if self.tref is not None:
            self.tref.cancel()
            self.tref = None


celery_app.steps['worker'].add(TickWatchdog)


# Registers weave.knowledge.collection_sync_tick with the Celery app the
# same way Weave-Ingest's own tasks.py registers import_tasks.py /
# refresh_tasks.py / session_cleanup_tasks.py -- an explicit import at the
# bottom of the module Celery is started with (`celery -A app.workers.tasks
# worker`, see README.md), placed after every definition above purely by
# convention (the import itself has no ordering dependency on anything
# above it).
import app.workers.collection_sync_tasks  # noqa: E402,F401  (registers weave.knowledge.collection_sync_tick)
import app.workers.memory_tasks  # noqa: E402,F401  (registers weave.knowledge.build_memory)
