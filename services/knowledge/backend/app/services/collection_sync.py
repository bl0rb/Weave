"""Pulls Weave-Ingest's authoritative collection registry into this
service's own read-only mirror (see app/models/models.py's `Collection`
docstring for why the mirror carries no FK and is allowed to lag).

Called from three places:
- app/workers/collection_sync_tasks.py's `collection_sync_tick` -- the
  periodic self-re-enqueuing sync (no Celery Beat in this deployment).
- app/api/events.py -- a one-off lazy reload when a `document.released`
  event names a `collection` slug this mirror doesn't know yet (a brand-new
  collection can outrace the next scheduled tick).
- app/workers/collection_sync_tasks.py's `keep_mirror_fresh` -- a thread of the
  API process that syncs when the tick is late.

Kept DB-session-argument-taking (not opening its own SessionLocal) so both
callers control the transaction: the periodic tick uses its own short-lived
session, while the lazy-reload path can be handed a fresh one too without
this module needing to care which.

SSRF note: unlike app/services/ingest_client.py's fetch_released_markdown, the URL
built here (`_registry_url()`) never incorporates ANY value from an inbound
event or other foreign data -- it is the fixed `/api/v1/collections/registry`
path appended to this service's own configured `weave_ingest_base_url`, the
same "build locally from settings, never from foreign data" discipline that
module's docstring describes, just with no attacker-influenced path segment
to begin with (ingest_client needs `_validate_markdown_url` because a job_id
interpolates into its path; there is nothing here for a malicious value to
interpolate into).
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import delete, or_, select, text, update
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.models import CLASSIFICATIONS, Collection, KnowledgeCard, KnowledgeMemory, RegistrySyncState
from app.services import memory

logger = logging.getLogger(__name__)

_DEFAULT_TIMEOUT_SECONDS = 30.0
_REGISTRY_PATH = '/api/v1/collections/registry'


def _registry_url() -> str:
    return f"{settings.weave_ingest_base_url.rstrip('/')}{_REGISTRY_PATH}"


class CollectionSyncError(Exception):
    """Raised for any failure fetching or parsing the registry response --
    a transport error, a non-2xx status, or a response shaped unlike the
    contract's `{'items': [{slug, name, description, visibility, read_teams,
    read_users, memory_cards_enabled, chat_only, classification}, ...]}`
    (see `_extract_registry_items` below for why a bare
    list is still tolerated defensively).

    Deliberately a single flat exception type (unlike ingest_client's
    Transient/Permanent split): callers here never retry synchronously --
    the periodic tick just logs and lets the next tick try again on its own
    schedule, and the lazy-reload path in app/api/events.py must swallow
    this and index the document anyway (contract point 3) -- neither caller
    branches on *why* the sync failed.
    """


def _extract_registry_items(payload: object, url: str) -> list:
    """Pulls the list of registry entries out of Weave-Ingest's response
    body.

    The canonical, contractual shape is the object envelope
    `{'items': [...]}` -- this matches Weave-Ingest's actual
    `CollectionRegistryResponse` (see its app/schemas/jobs.py), which every
    other list-returning endpoint over there (`CollectionListResponse`,
    `JobListResponse`, ...) uses too. A bare JSON list is still accepted
    defensively (some older/hypothetical caller or a hand-rolled test
    fixture might send one), but it is NOT the contract -- new code should
    only ever need to handle the object form.
    """
    if isinstance(payload, dict):
        items = payload.get('items')
        if isinstance(items, list):
            return items
        raise CollectionSyncError(
            f"{url!r} returned an object without a list 'items' field, expected {{'items': [...]}}"
        )
    if isinstance(payload, list):
        return payload
    raise CollectionSyncError(
        f"{url!r} returned {type(payload).__name__}, expected a JSON object shaped {{'items': [...]}}"
    )


def _database_now(db: Session) -> datetime:
    """The database clock (one clock for every API and worker replica);
    SQLite, single-process in tests and development, uses the local one."""
    if db.bind.dialect.name == 'postgresql':
        return db.scalar(text('SELECT clock_timestamp()'))
    return datetime.now(timezone.utc)


def _claim_newest(db: Session, started_at: datetime) -> bool:
    """Compare-and-set on `registry_sync_state`: True when no
    sync that started later has been applied, and from then on this
    transaction holds the row, so a concurrent sync waits for our commit
    and then sees that we are newer. The first statement that writes in
    the sync's transaction -- nothing is applied before it."""
    if db.get(RegistrySyncState, 1) is None:
        # Only a schema built without the migrations (SQLite tests) lacks it.
        db.add(RegistrySyncState(id=1))
        db.flush()
    claimed = db.execute(
        update(RegistrySyncState)
        .where(
            RegistrySyncState.id == 1,
            or_(RegistrySyncState.started_at.is_(None), RegistrySyncState.started_at < started_at),
        )
        .values(started_at=started_at)
    ).rowcount
    return claimed == 1


def sync_collections(db: Session, *, timeout: float = _DEFAULT_TIMEOUT_SECONDS) -> int:
    """Fetch Weave-Ingest's collection registry and upsert this service's
    own `collections` mirror to match it exactly -- including deleting a
    locally-mirrored row whose slug is no longer present upstream (this is
    a full mirror, not an additive cache: a collection deleted at
    Weave-Ingest must stop being resolvable here too).

    Each entry's `visibility`/`read_users` are persisted verbatim when
    present. A missing `visibility` means 'restricted' (fail closed;
    no fallback for registries without the field) and a missing
    `read_users` means `[]`. A missing
    `memory_cards_enabled` means OFF (fail closed); switching it off deletes
    the space's knowledge cards, switching it on marks the space for a build.
    `chat_only` ("Nur im Chat") is mirrored as given; missing means off.
    A missing or unknown `classification` means 'internal'.

    Returns the number of collections in the upstream response (post-sync
    row count of `collections`). Raises CollectionSyncError on any failure;
    commits on success, never partially (a raised exception leaves `db`
    without an uncommitted sync in progress -- callers still own rollback
    if they wrap this in a larger transaction).
    """
    url = _registry_url()
    headers = {'Authorization': f'Bearer {settings.weave_ingest_api_token}'}
    # Taken before the fetch: the registry this call reads reflects every
    # change made before this moment. Ordering syncs by it means the newest
    # applied state always includes the latest revocation.
    started_at = _database_now(db)
    try:
        response = httpx.get(url, headers=headers, timeout=timeout, follow_redirects=False, trust_env=False)
    except httpx.HTTPError as exc:
        raise CollectionSyncError(f'fetching {url!r} failed: {exc}') from exc

    if response.status_code != 200:
        raise CollectionSyncError(f'fetching {url!r} returned HTTP {response.status_code}')

    try:
        payload = response.json()
    except ValueError as exc:
        raise CollectionSyncError(f'{url!r} returned a non-JSON body: {exc}') from exc
    items = _extract_registry_items(payload, url)
    for entry in items:
        if not isinstance(entry, dict) or 'slug' not in entry:
            raise CollectionSyncError(f'{url!r} returned a malformed entry: {entry!r}')

    if not _claim_newest(db, started_at):
        # A sync that started later already applied a newer registry.
        db.rollback()
        logger.info('collection sync: result discarded, a newer sync was already applied')
        return len(items)

    now = started_at
    seen_slugs: set[str] = set()
    renamed: list[str] = []
    cards_on: list[str] = []
    cards_off: list[str] = []
    for entry in items:
        slug = entry['slug']
        seen_slugs.add(slug)
        collection = db.get(Collection, slug)
        if collection is None:
            collection = Collection(slug=slug)
            db.add(collection)
        elif (collection.name, collection.description) != (entry.get('name', slug), entry.get('description')):
            renamed.append(slug)
        collection.name = entry.get('name', slug)
        collection.description = entry.get('description')
        collection.read_teams = entry.get('read_teams') or []
        # Only an explicit 'public' opens a space to everyone.
        collection.visibility = 'public' if entry.get('visibility') == 'public' else 'restricted'
        collection.read_users = entry.get('read_users') or []
        cards_enabled = entry.get('memory_cards_enabled') is True
        if cards_enabled != bool(collection.memory_cards_enabled):
            (cards_on if cards_enabled else cards_off).append(slug)
        collection.memory_cards_enabled = cards_enabled
        collection.chat_only = entry.get('chat_only') is True
        classification = entry.get('classification')
        collection.classification = classification if classification in CLASSIFICATIONS else 'internal'
        collection.synced_at = now

    # Full-mirror semantics: drop any local row the upstream response no
    # longer lists (a collection deleted at Weave-Ingest since the last
    # sync). Not gated on seen_slugs being non-empty vs. using
    # `.not_in(seen_slugs)` unconditionally -- an empty IN/NOT IN list is
    # dialect-fragile, so an empty registry response just deletes every
    # local row via the plain unfiltered branch instead.
    if seen_slugs:
        stale = db.execute(select(Collection).where(Collection.slug.not_in(seen_slugs))).scalars().all()
    else:
        stale = db.execute(select(Collection)).scalars().all()
    for row in stale:
        db.delete(row)
        db.execute(delete(KnowledgeMemory).where(KnowledgeMemory.collection_slug == row.slug))
        db.execute(delete(KnowledgeCard).where(KnowledgeCard.collection_slug == row.slug))
    for slug in cards_off:
        memory.drop_cards(db, slug)

    db.commit()
    # ADR-0009: a new name or description changes the collection's overview;
    # switching cards on builds them on the next run.
    for slug in dict.fromkeys(renamed + cards_on):
        memory.touch(db, slug)
    logger.info('collection sync: upserted %d collection(s), removed %d stale row(s)', len(seen_slugs), len(stale))
    return len(seen_slugs)


def refresh_stale_mirror(db: Session, max_age: timedelta) -> bool:
    synced_at = db.scalar(select(RegistrySyncState.started_at).where(RegistrySyncState.id == 1))
    if synced_at is not None:
        if synced_at.tzinfo is None:
            synced_at = synced_at.replace(tzinfo=timezone.utc)
        if _database_now(db) - synced_at <= max_age:
            return False
    sync_collections(db)
    return True


_JOB_COLLECTIONS_PATH = '/api/v1/collections/registry/jobs'


def fetch_job_collections(job_ids: list[str], *, timeout: float = _DEFAULT_TIMEOUT_SECONDS) -> dict[str, tuple[str, str]]:
    """Ask Weave-Ingest which space each of `job_ids` (at most 100, its
    per-request limit) belongs to: `{job_id: (slug, name)}`, jobs without
    a space absent. Used by `python -m app.cli reconcile-collections`.
    Same token and fixed path as sync_collections(); the job ids are this
    service's own `source_job_id`s and only travel as query parameters.
    Raises CollectionSyncError on any failure."""
    url = f"{settings.weave_ingest_base_url.rstrip('/')}{_JOB_COLLECTIONS_PATH}"
    headers = {'Authorization': f'Bearer {settings.weave_ingest_api_token}'}
    try:
        response = httpx.get(url, params={'job_id': job_ids}, headers=headers, timeout=timeout, follow_redirects=False, trust_env=False)
    except httpx.HTTPError as exc:
        raise CollectionSyncError(f'fetching {url!r} failed: {exc}') from exc
    if response.status_code != 200:
        raise CollectionSyncError(f'fetching {url!r} returned HTTP {response.status_code}')
    try:
        payload = response.json()
    except ValueError as exc:
        raise CollectionSyncError(f'{url!r} returned a non-JSON body: {exc}') from exc

    requested = set(job_ids)
    result: dict[str, tuple[str, str]] = {}
    for entry in _extract_registry_items(payload, url):
        if not isinstance(entry, dict) or not all(isinstance(entry.get(key), str) for key in ('job_id', 'collection')):
            raise CollectionSyncError(f'{url!r} returned a malformed entry: {entry!r}')
        if entry['job_id'] in requested and entry['collection']:
            result[entry['job_id']] = (entry['collection'], entry.get('collection_name') or entry['collection'])
    return result
