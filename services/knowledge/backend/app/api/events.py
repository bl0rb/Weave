"""Inbound webhook consumer for the Weave-Ingest event types delivered over
the same signed webhook route: `document.processed`, `document.released`,
`document.metadata`, `document.withdrawn` (see contracts/events/) and
`collection.updated` (see _handle_collection_updated below for the
rationale -- there is no separate contract doc for it, it carries no
document-shaped payload at all).

`POST /api/v1/events/ingest` is the only route here. Processing order
mirrors the contract's own "Idempotenz"/"Signaturverfahren" sections
exactly:

1. Verify the contract-v2 signature (see _verify_signature): HMAC-SHA256
   with settings.weave_ingest_webhook_secret over a fixed context, the
   send timestamp, a per-delivery event id and the RAW body, constant-time
   -- 401 on a missing/wrong/stale signature, 409 on a replayed event id,
   503 when the secret or the shared replay store is unavailable (fail
   closed: an unsigned-by-default ingress would let anyone write into the
   index). Applies identically to every event type below.
2. Parse the envelope. `event == 'collection.updated'` is handled by
   _handle_collection_updated (immediate registry resync, see its
   docstring) and returns before any document-specific steps below run.
   `event == 'document.processed'` is acknowledged as `awaiting_release`
   without persistence. `event == 'document.metadata'` updates the document
   in place (_handle_metadata), without a new index run.
   `event == 'document.released'`
   continues through steps 3-5. Any other event type is silently ignored (204), not an error
   (a webhook connection can be subscribed to more than one event).
3. Idempotency: `event_key = f'release:{release_id}'` is inserted into
   `ingest_events` inside the SAME transaction as the Document upsert below
   (via `db.flush()`, not a separate `db.commit()`) -- a unique-constraint
   violation means this exact release was already
   processed, so no Document is created or updated. A pending Document is
   re-enqueued before `{'status': 'duplicate'}` (200); an indexed one is not.
   Weave-Ingest delivers at-least-once, so a redelivered event is the
   expected common case, not an error.
4. `quality.recommendation == 'block'` -> the Document is created/updated
   with status='blocked' and NO index task is enqueued (a blocked document
   is never indexed until someone re-processes it upstream with a
   passing/absent quality gate).
5. Otherwise: Document upsert (source_job_id unique) with status='pending'
   and `weave.knowledge.index_document` enqueued for it (202).

Two concurrent document.released events for the SAME job_id but DIFFERENT
release_id values both have distinct event_keys, so both pass step 3's dedup
check -- and both can see "no existing Document for this job_id" before
either has committed. Only one of their INSERTs can win
documents.source_job_id's own unique constraint; the loser's `db.commit()`
raises IntegrityError. `_upsert_document` below is retried exactly once on
that: rollback, re-add the IngestEvent row (the rollback discards it too),
and re-run the same upsert -- this time the SELECT finds the winner's row,
so it becomes a normal update instead of a colliding insert. The response
shape is identical to the regular update path; Weave-Ingest still delivered
a real, distinct event, so it is still processed (task enqueued), never
silently dropped or surfaced as a raw 500.

`quality.recommendation is None` (no quality-gate result at all) is treated
like 'warn' for this branch -- i.e. NOT blocked, same as the contract's own
null-recommendation semantics ("Konsumenten behandeln null wie 'warn'").
The raw value (including None) is still stored verbatim in
`Document.quality_recommendation` for anyone auditing it later.

An optional `frontmatter.collection` slug (see the Collections contract
point 2) is denormalized onto `Document.collection_slug` in step 5's upsert
regardless of the block/accept outcome above -- a blocked document still
gets to carry its collection for whenever it is eventually re-processed and
accepted. If that slug isn't in the local `collections` registry mirror yet
(app/services/collection_sync.py, kept warm by
app/workers/collection_sync_tasks.py's periodic tick), `ingest_event` below
triggers exactly one lazy reload attempt of that mirror -- AFTER its own
`db.commit()`, in a separate session (see `_ensure_collection_known`'s
docstring for why: a second write transaction opened while the upsert's own
commit is still pending would deadlock against it on SQLite). A failed
reload is only logged, never surfaced to Weave-Ingest or turned into a
failure of this request -- indexing must proceed either way (contract point
3): the registry is Weave-Retrieval's read-time concern, not a precondition
for this service to do its own job.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import time
from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from redis import Redis
from sqlalchemy import delete, select, text, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.db import SessionLocal, get_db
from app.models.models import Chunk, Collection, Document, DocumentStatus, IngestEvent, KnowledgeMemory
from app.services import memory, vector_index
from app.schemas.events import DocumentMetadataEvent, DocumentReleasedEvent
from app.services.collection_sync import CollectionSyncError, sync_collections
from app.services.validity import validity_period
from app.workers.tasks import delete_vectors, index_document

logger = logging.getLogger(__name__)

router = APIRouter(prefix='/api/v1/events')

_SIGNATURE_HEADER = 'X-Weave-Ingest-Signature'
_TIMESTAMP_HEADER = 'X-Weave-Ingest-Timestamp'
_EVENT_ID_HEADER = 'X-Weave-Ingest-Event-Id'
_SIGNATURE_PREFIX = 'v2='
# Contract v2 (contracts/events/document.released.md, "Signatur"): the
# context separates this signature from every other use of the same key
# (app/api/indexing.py); the window bounds a replay, the event id closes it.
_SIGNATURE_CONTEXT = b'weave.ingest-event.v2\n'
_MAX_SKEW_SECONDS = 60
_EVENT_ID_TTL_SECONDS = 300
_EVENT_ID_RE = re.compile(r'^[0-9a-f]{32}$')
_TIMESTAMP_RE = re.compile(r'^[0-9]{1,12}$')
_RELEASE_ID_KEY = '_weave_release_id'
_MARKDOWN_SHA256_KEY = '_weave_markdown_sha256'
_RELEASE_METADATA_KEYS = {_RELEASE_ID_KEY, _MARKDOWN_SHA256_KEY}

# Document columns copied straight off the event's top-level fields plus a
# few denormalized out of `frontmatter` -- see app/models/models.py's
# Document docstring for why team/department/tags get their own columns.
_EVENT_FIELDS = (
    'content_sha256', 'document_version', 'previous_job_id', 'lineage_id', 'original_filename',
    'markdown_url', 'engine',
)
# Values that may change after the release, see _handle_metadata.
_LIVE_FIELDS = ('classification', 'last_reviewed_at', 'review_due_at')
_LOCK_NOT_AVAILABLE = '55P03'
_WITHDRAWAL_LOCK_TIMEOUT_SECONDS = 5


def _verify_signature(
    raw_body: bytes, signature_header: str | None, timestamp_header: str | None, event_id_header: str | None,
) -> None:
    secret = settings.weave_ingest_webhook_secret
    if not secret:
        # Fail closed, exactly like Weave-Tools' delegation-secret check.
        # Skipping verification on an unset secret would leave this route --
        # the one that writes documents into the index -- open to anyone who
        # can reach it: a forged document.processed carries whatever
        # markdown, team and collection slug the sender chooses, and the
        # search layer trusts what is indexed. 503 (misconfigured service),
        # not 401, so an operator can tell a deployment mistake from a
        # caller presenting a bad signature.
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail='service misconfigured',
        )
    if (
        not signature_header or not signature_header.startswith(_SIGNATURE_PREFIX)
        or not timestamp_header or not _TIMESTAMP_RE.fullmatch(timestamp_header)
        or not event_id_header or not _EVENT_ID_RE.fullmatch(event_id_header)
    ):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='missing or malformed signature')
    provided = signature_header[len(_SIGNATURE_PREFIX):]
    message = _SIGNATURE_CONTEXT + f'{timestamp_header}\n{event_id_header}\n'.encode('ascii') + raw_body
    expected = hmac.new(secret.encode('utf-8'), message, hashlib.sha256).hexdigest()
    # Bytes, not str: compare_digest raises TypeError on a non-ASCII str
    # header, which would surface as a 500 instead of this 401.
    if not hmac.compare_digest(provided.encode(), expected.encode()):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='signature mismatch')
    if abs(time.time() - int(timestamp_header)) > _MAX_SKEW_SECONDS:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='signature expired')
    _reserve_event_id(event_id_header)


def _replay_store() -> Redis:
    return Redis.from_url(settings.redis_url, socket_timeout=5, socket_connect_timeout=5)


def _reserve_event_id(event_id: str) -> None:
    """Record an authentic event id once, atomically for every API replica
    (SET NX EX, longer than the accepted time window). A second delivery of
    the same signed request is a replay (409). No store, no acceptance."""
    try:
        reserved = _replay_store().set(f'weave:knowledge:ingest-event:{event_id}', '1', nx=True, ex=_EVENT_ID_TTL_SECONDS)
    except Exception as exc:  # noqa: BLE001 - any store failure fails closed
        logger.warning('ingest event replay store unavailable: %s', type(exc).__name__)
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail='replay protection unavailable') from None
    if not reserved:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='event already received')


def _ensure_collection_known(slug: str) -> None:
    """One-off lazy reload of the local collection-registry mirror when an
    event names a `collection` slug this service hasn't synced yet (see the
    Collections contract point 3) -- a brand-new collection can reach its
    first document before the next scheduled
    app/workers/collection_sync_tasks.py tick catches up to it.

    Runs in its OWN short-lived session, never the caller's request-scoped
    `db`: sync_collections() commits internally, and opening a second
    session that also writes to the same database WHILE `db`'s own
    Document/IngestEvent upsert transaction is still open would deadlock
    against it on SQLite ("database is locked", this service's local
    dev/test backend). That is exactly why ingest_event() below only calls
    this AFTER its own `db.commit()` has returned -- never from inside
    _upsert_document, which runs mid-transaction (see this module's
    docstring, step 3's flush-now/commit-later discipline and "FINDING 1").

    Never raises: a failed lazy reload must never block indexing (contract
    point 3 -- "ein fehlender Registry-Eintrag darf keine Indizierung
    verhindern"), only get logged. Whether `slug` ever actually appears in
    the mirror is enforced at search time by Weave-Retrieval, not here --
    this is best-effort freshness, not a gate.
    """
    sync_db = SessionLocal()
    try:
        if sync_db.get(Collection, slug) is not None:
            return
        try:
            sync_collections(sync_db)
        except CollectionSyncError:
            logger.warning(
                'document.released event: collection %r is not in the local registry mirror and the '
                'lazy reload failed; indexing the document anyway', slug, exc_info=True,
            )
            return
        if sync_db.get(Collection, slug) is None:
            logger.warning(
                'document.released event: collection %r is still unknown after a registry reload '
                '(not created upstream yet, or already renamed/removed there); indexing the document anyway',
                slug,
            )
    finally:
        sync_db.close()


def _handle_collection_updated(db: Session) -> Response:
    """Handles an inbound `collection.updated` event: Weave-Ingest sends
    this over the SAME signed webhook route as the document events
    whenever its `collections` table changes (created/renamed/deleted, or
    -- the case this exists for -- an ACL edit such as `read_teams` shrinking
    to revoke a team's read access). Triggers an immediate
    app/services/collection_sync.py::sync_collections() rather than waiting
    for the next app/workers/collection_sync_tasks.py periodic tick (up to
    settings.collection_sync_tick_seconds, see that setting's docstring --
    this event is exactly why that window no longer needs to be wide: it is
    now a fallback, not the primary freshness mechanism).

    Deliberately NOT run through the `ingest_events` idempotency ledger that
    `document.released` uses below (see IngestEvent's docstring and step 3
    above): that ledger's dedup key is `release:<release_id>`, and this
    event type carries neither -- it names no document and no job at all,
    only "the registry may have changed, go re-fetch the whole thing". A
    redelivered `collection.updated` (Weave-Ingest's at-least-once delivery
    applies here too) just runs sync_collections() an extra time, which is
    a plain full-mirror upsert (see that function's docstring) and therefore
    idempotent on its own -- there is nothing here a ledger row would guard
    against, and every ledger row would need a synthetic key never derived
    from the event's actual (empty) content.

    Errors are only logged, never turned into a non-200 response: a
    transient sync failure here (Weave-Ingest unreachable, say) must not
    push this webhook delivery into Weave-Ingest's retry loop -- the
    periodic tick above will pick up the same change on its own schedule
    regardless, so retrying the webhook itself would buy nothing beyond
    load. Uses the request-scoped `db` directly (unlike
    _ensure_collection_known's own short-lived session below) since this is
    the very first thing this request does to it -- no other write is open
    on it yet to deadlock against.
    """
    try:
        sync_collections(db)
    except CollectionSyncError:
        logger.warning(
            'collection.updated event: immediate sync_collections() failed; '
            'the next periodic collection_sync_tick will retry', exc_info=True,
        )
    return JSONResponse(status_code=status.HTTP_200_OK, content={'status': 'ok'})


def _parse_processed_at(value: str) -> datetime:
    """`processed_at` is 'YYYY-MM-DDTHH:MM:SSZ' per the contract; also
    tolerate an offset-suffixed ISO-8601 value defensively rather than
    assuming exactly one wire format forever. Falls back to "now" for a
    value that parses as neither -- this field is a display/audit
    timestamp, not something worth failing the whole webhook over."""
    try:
        return datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        logger.warning('document.processed event: unparseable processed_at %r, using current time', value)
        return datetime.now(timezone.utc)


async def _read_raw_body(request: Request) -> bytes:
    return await request.body()


def _canonicalize_release_frontmatter(frontmatter: dict, event: DocumentReleasedEvent) -> dict:
    """Keep producer supplied metadata while owning the reserved keys.

    Release identity is trusted only from the signed top-level event.  A
    stale or forged copy nested in frontmatter must never become provenance.
    """
    canonical = {
        key: value for key, value in frontmatter.items() if key not in _RELEASE_METADATA_KEYS
    }
    canonical[_RELEASE_ID_KEY] = str(event.release_id)
    canonical[_MARKDOWN_SHA256_KEY] = event.markdown_sha256
    return canonical


def _stored_release_metadata(document: Document) -> tuple[str, str] | None:
    """Return validated release metadata, or None for a legacy row.

    A partially present or malformed reserved value is treated as unsafe by
    the caller, rather than being mistaken for a legacy document.
    """
    frontmatter = document.frontmatter or {}
    if not isinstance(frontmatter, dict):
        raise ValueError('stored frontmatter is invalid')
    present = _RELEASE_METADATA_KEYS.intersection(frontmatter)
    if not present:
        return None
    release_id = frontmatter.get(_RELEASE_ID_KEY)
    markdown_sha256 = frontmatter.get(_MARKDOWN_SHA256_KEY)
    if not isinstance(release_id, str) or not isinstance(markdown_sha256, str):
        raise ValueError('stored release metadata is incomplete')
    try:
        normalized_release_id = str(UUID(release_id))
    except (ValueError, AttributeError):
        raise ValueError('stored release_id is invalid')
    if len(markdown_sha256) != 64 or any(char not in '0123456789abcdef' for char in markdown_sha256):
        raise ValueError('stored markdown_sha256 is invalid')
    return normalized_release_id, markdown_sha256


def _upsert_document(db: Session, event: DocumentReleasedEvent, frontmatter: dict, recommendation: str) -> tuple[Document, bool]:
    """Create-or-update the Document row for `event.job_id`, applying every
    field this event carries. Returns `(document, is_new)` -- `is_new`
    tells the caller whether this call issued an INSERT (and can therefore
    race another request's INSERT for the same job_id, see FINDING 1 in
    this module's docstring) or an UPDATE (which cannot collide on
    source_job_id's unique constraint, since it doesn't insert a new row).
    """
    document = db.execute(select(Document).where(Document.source_job_id == event.job_id)).scalar_one_or_none()
    _check_lineage(db, event, frontmatter.get('collection'), document)
    is_new = document is None
    if is_new:
        document = Document(source_job_id=event.job_id)
        db.add(document)
    else:
        if document.status == DocumentStatus.SUPERSEDED:
            # A newer version of this lineage is live; an older version never
            # becomes indexable again (one head per lineage).
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='document version is superseded')
        try:
            stored = _stored_release_metadata(document)
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='job has invalid release metadata') from exc
        if stored is not None and stored != (str(event.release_id), event.markdown_sha256):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail='job already has a different release',
            )

    for field_name in _EVENT_FIELDS + _LIVE_FIELDS:
        setattr(document, field_name, getattr(event, field_name))
    document.quality_grade = event.quality.grade
    document.quality_recommendation = event.quality.recommendation
    document.frontmatter = frontmatter
    document.team = frontmatter.get('team')
    document.department = frontmatter.get('department')
    live_tags = event.live_tags()
    if live_tags is not None:
        # Weave-Ingest's tags of the lineage win over the snapshot's, also
        # in the index run (app/workers/tasks.py).
        document.live_tags = live_tags
        document.tags = live_tags
    elif document.live_tags is not None:
        # An event without tags (older or rolled-back Ingest) on a row that
        # already has a live value: keep it, the index run does the same.
        document.tags = document.live_tags
    else:
        document.tags = frontmatter.get('tags') or []
    document.valid_from, document.valid_until = validity_period(frontmatter)
    # 'collection'/'collection_name' are optional Weave-Ingest frontmatter
    # fields (see the Collections contract point 2) -- only the slug gets
    # its own column (same "one column, frontmatter stays the source of
    # truth for the rest" discipline as team/department above);
    # collection_name is still readable off `document.frontmatter` verbatim
    # if ever needed for display. The registry's read_teams ACL is
    # deliberately NEVER derived from frontmatter (contract point 2) --
    # only resolved later, read-only, out of the `collections` mirror.
    document.collection_slug = frontmatter.get('collection')
    document.processed_at = _parse_processed_at(event.processed_at)
    document.error = None
    document.status = DocumentStatus.BLOCKED if recommendation == 'block' else DocumentStatus.PENDING
    # A new release/version starts a fresh indexing run -- carrying over a
    # stale embedding-retry count would both shrink its retry budget and
    # (once indexed) risk pass 3 of _redrive_stalled_index_retries mistaking
    # it for a stalled reindex retry (see collection_sync_tasks.py).
    document.embedding_attempts = 0

    # The lazy registry reload (see _ensure_collection_known) deliberately
    # does NOT happen here, even though this is where collection_slug is
    # set: this function runs INSIDE the caller's still-open db transaction
    # (see this module's docstring, step 3's flush-now/commit-later
    # discipline) -- _ensure_collection_known opens its own session and
    # commits to the SAME database, which on SQLite (this service's local
    # dev/test backend) deadlocks against that still-uncommitted write lock
    # ("database is locked"). ingest_event() below calls it only AFTER its
    # own db.commit() has released that lock.

    return document, is_new


def _check_lineage(db: Session, event: DocumentReleasedEvent, collection_slug: str | None, document: Document | None) -> None:
    """Refuse a release whose lineage contradicts what this service holds
    Weave-Ingest owns the lineage identity, so a mismatch is a
    producer defect and is never repaired here."""
    if document is not None and document.lineage_id != event.lineage_id:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='job already belongs to a different lineage')
    if event.previous_job_id is not None:
        previous = db.execute(
            select(Document.lineage_id, Document.collection_slug).where(Document.source_job_id == event.previous_job_id)
        ).one_or_none()
        if previous is not None and previous.collection_slug == collection_slug and previous.lineage_id != event.lineage_id:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='previous version belongs to a different lineage')
    same_slot = select(Document.id).where(
        Document.lineage_id == event.lineage_id,
        Document.document_version == event.document_version,
        Document.source_job_id != event.job_id,
        Document.collection_slug.is_(None) if collection_slug is None else Document.collection_slug == collection_slug,
    )
    if db.scalar(same_slot.limit(1)) is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='version already held by another job of this lineage')


def _lock_source_job(db: Session, job_id: str) -> None:
    if db.bind.dialect.name == 'postgresql':
        key = int.from_bytes(hashlib.sha256(job_id.encode()).digest()[:8], signed=True)
        db.execute(text('SELECT pg_advisory_xact_lock(:key)'), {'key': key})


def _handle_withdrawal(db: Session, raw_payload: dict, raw_body: bytes) -> Response:
    try:
        job_id = str(UUID(raw_payload['job_id']))
    except (KeyError, TypeError, ValueError, AttributeError):
        raise HTTPException(status_code=400, detail='Invalid withdrawal job_id') from None
    try:
        return _withdraw(db, job_id, raw_body)
    except OperationalError as exc:
        if getattr(exc.orig, 'sqlstate', None) != _LOCK_NOT_AVAILABLE:
            raise
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail='document is locked') from None


def _lock_withdrawn_job(db: Session, job_id: str) -> None:
    if db.bind.dialect.name == 'postgresql':
        db.execute(text(f"SET LOCAL lock_timeout = '{_WITHDRAWAL_LOCK_TIMEOUT_SECONDS}s'"))
    _lock_source_job(db, job_id)


def _withdraw(db: Session, job_id: str, raw_body: bytes) -> Response:
    _lock_withdrawn_job(db, job_id)
    event_key = f'withdrawn:{job_id}'
    if db.scalar(select(IngestEvent.id).where(IngestEvent.event_key == event_key)) is None:
        db.add(IngestEvent(event_key=event_key, event_type='document.withdrawn', payload_sha256=hashlib.sha256(raw_body).hexdigest()))
        try:
            db.flush()
        except IntegrityError:
            db.rollback()
            _lock_withdrawn_job(db, job_id)
    document = db.scalar(select(Document).where(Document.source_job_id == job_id).with_for_update())
    collection_slug = None
    vector_keys: list[str] = []
    document_id = None
    if document is not None:
        collection_slug = document.collection_slug
        document_id = document.id
        # Optional S3 Vectors mirror (empty unless VECTOR_BACKEND=s3vectors):
        # keys collected before the delete, vectors deleted only after the
        # commit below, best effort and off this request path (the
        # delete_vectors task) -- see app/services/vector_index.py.
        vector_keys = vector_index.chunk_keys(db, document.id)
        db.execute(delete(Chunk).where(Chunk.document_id == document.id))
        # ADR-0009: the summary goes with the document, in the same transaction.
        db.execute(delete(KnowledgeMemory).where(KnowledgeMemory.document_id == document.id))
        memory.delete_document_cards(db, document)
        db.delete(document)
    db.commit()
    if vector_keys:
        try:
            delete_vectors.delay(vector_keys, str(document_id))
        except Exception:  # noqa: BLE001 - the withdrawal is committed; never turn it into a 500
            logger.warning(
                's3vectors: could not enqueue the delete of %d vector(s) of withdrawn document %s; '
                'run `python -m app.cli s3vectors sync --prune` to repair',
                len(vector_keys), document_id, exc_info=True,
            )
    memory.touch(db, collection_slug)
    return JSONResponse(status_code=200, content={'status': 'withdrawn', 'job_id': job_id})


def _set_chunk_tags(db: Session, document_id, tags: list[str]) -> None:
    """Keep `chunks.meta['tags']`, which Weave-Retrieval filters on, in step
    with the document's live tags. Same shape as build_chunk_meta: no key
    for no tags. The dict is replaced, not mutated (plain JSON column)."""
    rows = []
    # Only id and meta: the embeddings stay in the database.
    for chunk_id, stored in db.execute(select(Chunk.id, Chunk.meta).where(Chunk.document_id == document_id)):
        meta = {key: value for key, value in (stored or {}).items() if key != 'tags'}
        if tags:
            meta['tags'] = tags
        if meta != (stored or {}):
            rows.append({'id': chunk_id, 'meta': meta})
    if rows:
        # Bulk UPDATE by primary key.
        db.execute(update(Chunk), rows)


def _handle_metadata(db: Session, raw_payload: dict) -> Response:
    """`document.metadata`: classification, review dates or tags of a
    released document changed (contracts/events/document.metadata.md).
    Always overwrites the three required values, and the tags if the event
    carries them, so it needs no ledger row. Weave-Ingest repeats
    everything but a 200."""
    try:
        event = DocumentMetadataEvent.model_validate(raw_payload)
    except ValidationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    job_id = str(event.job_id)
    try:
        # An index run holds the row across embedding, longer than
        # Weave-Ingest waits for an answer. key_share: the foreign key locks
        # of chunks and cards are no reason to refuse.
        current = db.execute(
            select(Document.id, Document.collection_slug, Document.tags)
            .where(Document.source_job_id == job_id).with_for_update(nowait=True, key_share=True)
        ).one_or_none()
    except OperationalError as exc:
        if getattr(exc.orig, 'sqlstate', None) != _LOCK_NOT_AVAILABLE:
            raise
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail='document is locked') from None
    if current is None:
        if db.scalar(select(IngestEvent.id).where(IngestEvent.event_key == f'withdrawn:{job_id}')) is not None:
            return JSONResponse(status_code=200, content={'status': 'withdrawn', 'job_id': job_id})
        # Its release may still be on the way with the previous values.
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='unknown document')
    values = {name: getattr(event, name) for name in _LIVE_FIELDS}
    # Missing tags (an older Weave-Ingest) leave the stored ones alone.
    live_tags = event.live_tags()
    if live_tags is not None:
        values.update(live_tags=live_tags, tags=live_tags)
        _set_chunk_tags(db, current.id, live_tags)
    db.execute(
        update(Document).where(Document.id == current.id)
        # updated_at paces the index retries (collection_sync_tasks.py).
        .values(updated_at=Document.updated_at, **values)
    )
    db.commit()
    if live_tags is not None and live_tags != current.tags:
        # The topics of the knowledge space overview come from the tags.
        memory.touch(db, current.collection_slug)
    return JSONResponse(status_code=200, content={'status': 'updated', 'job_id': job_id})


@router.post('/ingest')
def ingest_event(
    raw_body: bytes = Depends(_read_raw_body),
    signature_header: str | None = Header(default=None, alias=_SIGNATURE_HEADER),
    timestamp_header: str | None = Header(default=None, alias=_TIMESTAMP_HEADER),
    event_id_header: str | None = Header(default=None, alias=_EVENT_ID_HEADER),
    db: Session = Depends(get_db),
) -> Response:
    _verify_signature(raw_body, signature_header, timestamp_header, event_id_header)

    try:
        raw_payload = json.loads(raw_body)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='invalid JSON body') from exc
    if not isinstance(raw_payload, dict):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='request body must be a JSON object')

    event_type = raw_payload.get('event')

    if event_type == 'document.withdrawn':
        return _handle_withdrawal(db, raw_payload, raw_body)

    if event_type == 'document.metadata':
        return _handle_metadata(db, raw_payload)

    if event_type == 'collection.updated':
        return _handle_collection_updated(db)

    if event_type == 'document.processed':
        # Processing is deliberately acknowledged without persistence. Only a
        # signed document.released event can create an indexable Document.
        return JSONResponse(status_code=status.HTTP_200_OK, content={'status': 'awaiting_release'})

    if event_type != 'document.released':
        # Not an event type this service consumes -- ignored, not an error.
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    try:
        event = DocumentReleasedEvent.model_validate(raw_payload)
    except ValidationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    event_key = f'release:{event.release_id}'
    _lock_source_job(db, event.job_id)
    if db.scalar(select(IngestEvent.id).where(IngestEvent.event_key == f'withdrawn:{event.job_id}')) is not None:
        return JSONResponse(status_code=200, content={'status': 'withdrawn', 'job_id': event.job_id})
    payload_sha256 = hashlib.sha256(raw_body).hexdigest()

    # Flushed (not committed) so the unique-constraint check and the
    # Document upsert below land in one transaction: either both are
    # persisted together, or -- on a crash before the final commit -- a
    # subsequent redelivery finds neither and can safely retry the whole
    # thing, rather than seeing a "duplicate" that never actually created a
    # Document.
    db.add(IngestEvent(event_key=event_key, event_type=event.event, payload_sha256=payload_sha256))
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        existing = db.execute(select(IngestEvent).where(IngestEvent.event_key == event_key)).scalar_one_or_none()
        if existing is not None and existing.payload_sha256 != payload_sha256:
            # Same release key, different body -- would
            # indicate a Weave-Ingest bug, not a normal at-least-once retry
            # (see IngestEvent's docstring). Still deduped either way: the
            # dedup key is release_id by contract, not a
            # payload hash.
            logger.warning('document.released event %s redelivered with a different payload body', event_key)
        document = db.execute(
            select(Document).where(Document.source_job_id == event.job_id)
        ).scalar_one_or_none()
        if document is not None and document.status == DocumentStatus.SUPERSEDED:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='document version is superseded')
        # "Neu indizieren" (incident 2026-09-22): Ingest's reindex endpoint
        # re-queues the SAME release (same release_id -> same event_key
        # here), so a reindex delivery always lands in this duplicate-event
        # branch, never the fresh-Document path below -- event.reindex must
        # still enqueue a full re-index even though the document is already
        # INDEXED, not only the original "PENDING but never actually
        # enqueued" recovery case. BLOCKED is excluded even with
        # event.reindex=True: a document held back by the quality gate
        # (recommendation == 'block') must stay un-indexed until someone
        # re-processes it upstream with a passing/absent quality gate --
        # "Neu indizieren" is not a way to bypass that gate.
        if (
            document is not None
            and document.status != DocumentStatus.BLOCKED
            and (document.status == DocumentStatus.PENDING or event.reindex)
        ):
            # The previous delivery may have committed the Document and then
            # failed while publishing to Redis. Do not acknowledge that
            # delivery as complete until a pending document has been offered
            # to the index queue again. An enqueue error deliberately escapes
            # as 500 so the outbox will redeliver once more.
            index_document.delay(str(document.id), reindex=event.reindex)
        return JSONResponse(status_code=status.HTTP_200_OK, content={'status': 'duplicate'})

    frontmatter = _canonicalize_release_frontmatter(event.frontmatter, event)
    recommendation = event.quality.recommendation or 'warn'
    if event.quality.grade == 'C' and event.quality_override:
        recommendation = 'warn'

    try:
        document, is_new = _upsert_document(db, event, frontmatter, recommendation)
    except HTTPException:
        db.rollback()
        raise

    try:
        db.commit()
    except IntegrityError:
        # See FINDING 1 in this module's docstring. A unique-constraint
        # violation on what was supposed to be an UPDATE of an
        # already-loaded row would be a genuinely unexpected error (not
        # this race) -- don't swallow that case, only the documented
        # concurrent-INSERT one.
        db.rollback()
        if not is_new:
            raise
        _lock_source_job(db, event.job_id)
        db.add(IngestEvent(event_key=event_key, event_type=event.event, payload_sha256=payload_sha256))
        try:
            document, _ = _upsert_document(db, event, frontmatter, recommendation)
        except HTTPException:
            db.rollback()
            raise
        db.commit()

    db.refresh(document)

    # Only now -- db's own write transaction is committed, its lock
    # released -- is it safe to open a second session for the lazy registry
    # reload (see _ensure_collection_known's docstring and _upsert_document's
    # comment above on why this can't happen any earlier).
    if document.collection_slug:
        _ensure_collection_known(document.collection_slug)

    if recommendation == 'block':
        return JSONResponse(
            status_code=status.HTTP_200_OK, content={'status': 'blocked', 'document_id': str(document.id)}
        )

    index_document.delay(str(document.id), reindex=event.reindex)

    return JSONResponse(
        status_code=status.HTTP_202_ACCEPTED, content={'status': 'accepted', 'document_id': str(document.id)}
    )
