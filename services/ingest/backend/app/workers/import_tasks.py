"""Chunked Confluence-import Celery task (spec §3).

One execution processes at most `import_chunk_pages` pages, persists the
crawl frontier/visited map on the ImportRun row, and re-enqueues itself for
the next chunk -- so a long crawl never holds one worker slot for the whole
run (OCR has its own queue, weave.ingest.ocr; only where one worker consumes
both queues do OCR jobs interleave between chunks). A chunk's page loop
also has a time budget (`import_chunk_budget_seconds`, at least one page per
chunk), the API enumeration its own; either ends the chunk with a
continuation, as does the Celery soft time limit. `chunk_seq` is an
optimistic lease: each execution's claim UPDATE increments it, a stale-lease
reclaim recovers runs whose worker died mid-chunk (acks_late redelivery),
and duplicate deliveries while the owner is alive no-op silently.

Registered from app/workers/tasks.py (the `celery -A app.workers.tasks`
entrypoint) via an explicit import; the API enqueues by name only
(`import_confluence`).

Also processes Confluence-refresh runs (started by
app/workers/refresh_tasks.py's confluence_refresh_tick, flagged via
`options['is_refresh']`) through this exact same task -- the only
difference is per-page: unchanged pages (matching ImportPageState) are
skipped instead of re-imported, and changed pages chain onto their
predecessor via Job.previous_job_id/document_version, same as a manual
re-upload. See _import_one_page, _seed_page_states_if_empty, and
_record_refresh_outcome.
"""

import hashlib
import json
import logging
import re
import socket
import time
import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from types import SimpleNamespace

from celery.exceptions import SoftTimeLimitExceeded
from kombu.exceptions import OperationalError as BrokerOperationalError
from sqlalchemy import Row, func, or_, select, update
from sqlalchemy.exc import OperationalError as DbOperationalError
from sqlalchemy.orm import defer
from sqlalchemy.orm.attributes import flag_modified

from app.core.config import settings
from app.database.session import SessionLocal
from app.models.models import (
    CLASSIFICATIONS,
    Collection,
    CollectionRole,
    DocumentRelease,
    ImportPageState,
    ImportRun,
    ImportRunStatus,
    ImportSource,
    ImportSync,
    Job,
    JobArtifact,
    JobStatus,
    Tag,
    User,
    clip_tag_name,
    inherited_tags,
)
from app.schemas.import_ import ApiEndpointConfig
from app.services import job_attempts, object_store, security
from app.services.api_source import (
    ApiAuthError,
    ApiClient,
    ApiSkipped,
    AttachmentListingIncomplete,
    convert_api_record,
    create_api_client,
    initial_enum_state,
    oauth_private_hosts,
    resolve_artifact_refs,
)
from app.services.reingest import is_manually_edited
from app.services.collection_access import collection_role, role_at_least
from app.services.confluence import AttachmentMeta, ConfluenceError, Page, PageSource, create_client, is_transient
from app.services.confluence_markdown import add_frontmatter_keys, convert_page, rewrite_cross_page_links, sanitize_filename
from app.services.paddle_service import effective_pipeline_profile_id, vl_settings_for_worker
from app.services.website import NotHtmlPage, convert_web_page, create_website_client, private_hosts_for
from app.workers import publication_tasks, webhook_tasks
from app.workers.celery_app import celery_app


logger = logging.getLogger(__name__)

IMPORT_TASK_NAME = 'import_confluence'

_ERROR_MESSAGE_MAX_CHARS = 2000
_ERROR_ENTRY_MAX_CHARS = 500
_ERROR_LIST_MAX_ENTRIES = 200

# Our classification only (extension + leading magic bytes); the remote
# Content-Type header / API media type is never trusted (§2.2 rule 5).
_IMAGE_SPECS: dict[str, tuple[str, tuple[bytes, ...]]] = {
    '.png': ('image/png', (b'\x89PNG\r\n\x1a\n',)),
    '.jpg': ('image/jpeg', (b'\xff\xd8\xff',)),
    '.jpeg': ('image/jpeg', (b'\xff\xd8\xff',)),
    '.gif': ('image/gif', (b'GIF87a', b'GIF89a')),
    '.webp': ('image/webp', ()),  # RIFF....WEBP, checked specially
}
# The existing OCR upload allowlist minus the inline-image types (which rule 2
# claims first); these may additionally spawn a child OCR job.
_OCR_DOC_SPECS: dict[str, tuple[str, tuple[bytes, ...]]] = {
    '.pdf': ('application/pdf', (b'%PDF',)),
    '.docx': ('application/vnd.openxmlformats-officedocument.wordprocessingml.document', (b'PK\x03\x04',)),
    '.pptx': ('application/vnd.openxmlformats-officedocument.presentationml.presentation', (b'PK\x03\x04',)),
    '.xlsx': ('application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', (b'PK\x03\x04',)),
    '.xls': ('application/vnd.ms-excel', (b'\xd0\xcf\x11\xe0',)),
}
_TEXT_SPECS: dict[str, str] = {
    '.txt': 'text/plain',
    '.md': 'text/markdown',
    '.csv': 'text/csv',
    '.log': 'text/plain',
    '.json': 'application/json',
}


def _aware_utc(value: datetime) -> datetime:
    # Local copy of app.api.deps._aware_utc / refresh_tasks._aware_utc's
    # naive-vs-aware sqlite fixup -- workers must not import the API module,
    # same reasoning as _attach_tags being a local copy of routes._attach_tags.
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _truncate(value: str, limit: int) -> str:
    return value if len(value) <= limit else value[: limit - 3] + '...'


def _slug(value: str) -> str:
    slug = re.sub(r'[^A-Za-z0-9]+', '-', value).strip('-').lower()
    return (slug or 'page')[:80]


def _classify_attachment(filename: str, data: bytes) -> tuple[str, str, str] | None:
    """(kind, content_type, extension) per the ordered §2.2 attachment rules,
    or None to skip. An extension that claims a validated binary type but
    fails its magic-byte check is skipped outright rather than stored under
    a type it demonstrably is not."""
    name = filename.rsplit('/', 1)[-1]
    dot = name.rfind('.')
    ext = name[dot:].lower() if dot > 0 else ''

    if ext in _IMAGE_SPECS:
        content_type, magics = _IMAGE_SPECS[ext]
        if ext == '.webp':
            valid = data[:4] == b'RIFF' and data[8:12] == b'WEBP'
        else:
            valid = any(data.startswith(magic) for magic in magics)
        return ('image', content_type, ext) if valid else None

    if ext in _OCR_DOC_SPECS:
        content_type, magics = _OCR_DOC_SPECS[ext]
        if any(data.startswith(magic) for magic in magics):
            return 'attachment', content_type, ext
        return None

    if ext == '.svg':
        # Never kind='image' (inline-SVG XSS vector, §2.2 rule 2): stored as a
        # plain attachment, served attachment-disposition + nosniff.
        return 'attachment', 'image/svg+xml', ext

    if ext in _TEXT_SPECS:
        return 'attachment', _TEXT_SPECS[ext], ext

    return None


def _dedupe_filename(name: str, used: set[str]) -> str:
    if name not in used:
        used.add(name)
        return name
    stem, dot, ext = name.rpartition('.')
    base, extension = (stem, f'.{ext}') if dot else (name, '')
    counter = 2
    while f'{base}-{counter}{extension}' in used:
        counter += 1
    final = f'{base}-{counter}{extension}'
    used.add(final)
    return final


def _attach_tags(db, job: Job, tags: list[str]) -> None:
    # Minimal local copy of routes._attach_tags: the worker must not import
    # the API module. Cut here as well as in _parse_tags: path tags, API
    # record tags and run tags a sync saved before the cut existed all land
    # here, and a longer name aborts the page's transaction on PostgreSQL.
    # Case-insensitive against the tags the version already carries (its
    # predecessor's, see inherited_tags): a tag lowercased by hand
    # (PUT .../tags, editor) must not come back as a case variant on the next
    # sync, since the search filter compares tags exactly.
    seen = {tag.name.casefold() for tag in job.tags}
    names = []
    for name in (clip_tag_name(tag) for tag in tags if isinstance(tag, str)):
        if name and name.casefold() not in seen:
            seen.add(name.casefold())
            names.append(name)
    if not names:
        return
    existing = {tag.name: tag for tag in db.scalars(select(Tag).where(Tag.name.in_(names))).all()}
    for tag_name in names:
        tag_obj = existing.get(tag_name)
        if tag_obj is None:
            tag_obj = Tag(name=tag_name)
            db.add(tag_obj)
            existing[tag_name] = tag_obj
        if tag_obj not in job.tags:
            job.tags.append(tag_obj)


def _describe_run_scope(run: ImportRun) -> str:
    return f'{run.scope_type}={run.scope_value!r}'


def _default_folder(run: ImportRun) -> str:
    # Spec §1.4: folder defaults to imports/<space-or-root-slug> so the
    # folder browser groups a run.
    base = run.scope_value if run.scope_type == 'space' else (run.root_page_title or run.scope_value)
    return f'imports/{_slug(base)}'


def _normalize_frontier_entry(entry) -> list:
    """Defensive unpack for one persisted frontier entry into the current
    `[page_id, depth, path_titles, parent_page_id]` shape.

    Tolerates the legacy 2-element `[page_id, depth]` shape written by runs
    that started before path/parent tracking existed: a resume against a
    still-running (or crashed-and-reclaimed) old-format run must not crash,
    it just gets an empty path (`path_titles=[]`) and no parent
    (`parent_page_id=None`, so that page contributes no children_titles
    entry -- see _import_one_page). Anything shorter is defensively treated
    the same way rather than raising.
    """
    values = list(entry)
    page_id = str(values[0]) if values else ''
    depth = int(values[1]) if len(values) > 1 else 0
    raw_path = values[2] if len(values) > 2 else None
    path_titles = [str(title) for title in raw_path] if isinstance(raw_path, list) else []
    parent_page_id = values[3] if len(values) > 3 and values[3] is not None else None
    return [page_id, depth, path_titles, str(parent_page_id) if parent_page_id is not None else None]


class _RunState:
    """Mutable view over ImportRun.state (plain JSON column: whole-dict
    reassignment on every persist, per the model contract)."""

    def __init__(self, run: ImportRun) -> None:
        self._run_id = run.id
        raw = run.state if isinstance(run.state, dict) else {}
        frontier = raw.get('frontier') if isinstance(raw.get('frontier'), list) else []
        self.frontier: list[list] = [
            _normalize_frontier_entry(entry) for entry in frontier if isinstance(entry, (list, tuple)) and len(entry) >= 2
        ]
        visited = raw.get('visited') if isinstance(raw.get('visited'), dict) else {}
        self.visited: dict[str, str | None] = dict(visited)
        errors = raw.get('errors') if isinstance(raw.get('errors'), list) else []
        self.errors: list[dict] = [entry for entry in errors if isinstance(entry, dict)]
        self.missing_pages: list[dict] = list(raw.get('missing_pages') or [])
        self.discovery_complete = raw.get('discovery_complete', True)
        self.unavailable_pages = set(raw.get('unavailable_pages') or [])
        # Known pages converted again by an admin re-ingest (force_reimport):
        # like unchanged pages of a refresh they must not use up max_pages.
        self.forced_reimports = int(raw.get('forced_reimports') or 0)
        # The run root's space key, resolved once via fetch_context on the
        # first chunk (see import_confluence's "first chunk" block) and
        # persisted so a resumed run never re-fetches it.
        space_key = raw.get('space_key')
        self.space_key: str | None = space_key if isinstance(space_key, str) and space_key else None
        # parent_page_id -> ordered list of imported/visited child titles, in
        # crawl order (spec AUFGABE 2). Built incrementally in
        # _import_one_page as each child is imported/visited, keyed by the
        # parent_page_id carried on its frontier entry; consumed once at
        # _finalize_run to stamp children_titles onto the parent's markdown.
        children_titles = raw.get('children_titles') if isinstance(raw.get('children_titles'), dict) else {}
        self.children_titles: dict[str, list[str]] = {
            str(key): [str(title) for title in value] for key, value in children_titles.items() if isinstance(value, list)
        }
        # Automatic-restart bookkeeping (see app/workers/tasks.py's
        # reap_stale_import_runs and _defer_run below): restarts after a
        # lost worker/message, deferrals after transient Confluence errors
        # during setup, and per-page transient retries. All three are
        # bounded by settings.import_max_recoveries / _PAGE_TRANSIENT_RETRIES.
        self.recoveries = int(raw.get('recoveries') or 0)
        requeued_at = raw.get('requeued_at')
        self.requeued_at: str | None = requeued_at if isinstance(requeued_at, str) and requeued_at else None
        self.transient_retries = int(raw.get('transient_retries') or 0)
        page_retries = raw.get('page_retries') if isinstance(raw.get('page_retries'), dict) else {}
        self.page_retries: dict[str, int] = {str(key): int(value) for key, value in page_retries.items()}
        self.page_failures = int(raw.get('page_failures') or 0)
        pending_children = raw.get('pending_children') if isinstance(raw.get('pending_children'), list) else []
        self.pending_children: list[list] = [
            [str(page_id), int(depth), [str(title) for title in child_path], int(retries)]
            for page_id, depth, child_path, retries in pending_children
        ]
        attachments_page = raw.get('attachments_page')
        self.attachments_page: str | None = attachments_page if isinstance(attachments_page, str) else None
        self.checked_files: dict[str, tuple[str, dict]] = {}
        # API runs (kind 'api'): the resumable enumeration position --
        # {'done', 'cursor', 'requests', 'truncated', 'last_total'} (see
        # app/services/api_source.py's initial_enum_state) -- and the list
        # data of every enumerated, not yet processed record: id -> [title,
        # list version hash]. Both stay empty for other kinds; the cursor
        # and the item map are dropped at finalize.
        api_enum = raw.get('api_enum') if isinstance(raw.get('api_enum'), dict) else {}
        self.api_enum: dict = dict(api_enum)
        api_items = raw.get('api_items') if isinstance(raw.get('api_items'), dict) else {}
        self.api_items: dict[str, list] = {
            str(key): list(value) for key, value in api_items.items() if isinstance(value, list) and len(value) == 2
        }
        # API runs: ids of the missing-detection baseline this run could
        # neither confirm nor report (incomplete enumeration, or no refresh),
        # carried forward to the next run's baseline (_detect_missing_api_records).
        missing_baseline = raw.get('missing_baseline') if isinstance(raw.get('missing_baseline'), list) else []
        self.missing_baseline: list[str] = [str(page_id) for page_id in missing_baseline]
        # API runs: records read (a detail call that returned a record, or a
        # list-version fast skip) / detail calls that hit a skip status. A
        # run whose every read was skipped (e.g. a key that lost its
        # read permission answers 403 everywhere) cannot judge which records
        # are gone (_detect_missing_api_records).
        self.api_detail_ok = int(raw.get('api_detail_ok') or 0)
        self.api_detail_skipped = int(raw.get('api_detail_skipped') or 0)

    def add_error(
        self, page_id: str, title: str, error: str, *, level: int = logging.WARNING, note: bool = False,
    ) -> None:
        # Every recorded per-page problem also becomes a log line -- this is
        # the ONE place all of them funnel through, so it is where the whole
        # crawl's diagnosability lives: a swallowed sub-page (the reported
        # symptom) or a stray 403/404 now always leaves a trace in the
        # Admin Logs tab, not just in this run's own error list. `level`
        # lets callers downgrade a routine cap/frontier event (max_pages,
        # byte cap) to INFO -- those are not failures, and logging them at
        # WARNING would make an intentionally-truncated tree look broken.
        logger.log(level, 'import run %s, page %s (%r): %s', self._run_id, page_id, title or '(unknown title)', error)
        if len(self.errors) < (_ERROR_LIST_MAX_ENTRIES // 2 if note else _ERROR_LIST_MAX_ENTRIES):
            self.errors.append(
                {
                    'page_id': str(page_id),
                    'title': _truncate(str(title), _ERROR_ENTRY_MAX_CHARS),
                    'error': _truncate(str(error), _ERROR_ENTRY_MAX_CHARS),
                    **({'note': True} if note else {}),
                }
            )

    def add_child_title(self, parent_page_id: str | None, title: str) -> None:
        # No parent tracked for this frontier entry (the run root, or a
        # legacy pre-feature frontier entry normalized above): nothing to
        # attribute the title to.
        if parent_page_id is None:
            return
        self.children_titles.setdefault(parent_page_id, []).append(title)

    def persist(self, run: ImportRun) -> None:
        # Copies, not references: run.state must never share list/dict objects
        # with this instance, or later in-place mutations (frontier.pop/append,
        # add_error) would mutate the committed value too and SQLAlchemy's
        # equality-based change detection would silently skip the UPDATE.
        run.state = {
            'unavailable_pages': sorted(self.unavailable_pages),
            'missing_pages': [dict(entry) for entry in self.missing_pages],
            'discovery_complete': self.discovery_complete,
            'forced_reimports': self.forced_reimports,
            'frontier': [list(entry) for entry in self.frontier],
            'visited': dict(self.visited),
            'errors': [dict(entry) for entry in self.errors],
            'space_key': self.space_key,
            'children_titles': {key: list(value) for key, value in self.children_titles.items()},
            'recoveries': self.recoveries,
            'requeued_at': self.requeued_at,
            'transient_retries': self.transient_retries,
            'page_retries': dict(self.page_retries),
            'page_failures': self.page_failures,
            'pending_children': [[*entry[:2], list(entry[2]), entry[3]] for entry in self.pending_children],
            'attachments_page': self.attachments_page,
            'api_enum': {key: (dict(value) if isinstance(value, dict) else value) for key, value in self.api_enum.items()},
            'api_items': {key: list(value) for key, value in self.api_items.items()},
            'missing_baseline': list(self.missing_baseline),
            'api_detail_ok': self.api_detail_ok,
            'api_detail_skipped': self.api_detail_skipped,
        }


class _LeaseLost(Exception):
    """Another execution reclaimed this run's chunk lease, or an API backstop
    force-terminated the run. Every further write from this execution must
    be abandoned -- the run's state belongs to someone else now."""


def _claim_chunk(db, run_id: str, expected_seq: int, now: datetime) -> int | None:
    """Optimistic lease claim + stale-lease reclaim (mirrors process_job's
    stale-RUNNING recovery). Commits and returns the claimed chunk_seq on
    success (every later write is guarded on it via _commit_owned); None when
    another live execution owns the run or it is terminal."""
    claimed = db.execute(
        update(ImportRun)
        .where(ImportRun.id == run_id)
        .where(ImportRun.chunk_seq == expected_seq)
        .where(ImportRun.status.in_([ImportRunStatus.PENDING, ImportRunStatus.RUNNING]))
        .values(
            chunk_seq=ImportRun.chunk_seq + 1,
            status=ImportRunStatus.RUNNING,
            started_at=func.coalesce(ImportRun.started_at, now),
            updated_at=now,
        )
    )
    if claimed.rowcount:
        db.commit()
        return expected_seq + 1
    # The previous execution claimed chunk expected+1 and then died
    # (acks_late redelivered this message with the old seq). Reclaim only
    # when the heartbeat is stale -- a fresh updated_at means another
    # live execution owns the run and this delivery must no-op.
    stale_cutoff = now - timedelta(seconds=settings.import_stale_run_seconds)
    claimed = db.execute(
        update(ImportRun)
        .where(ImportRun.id == run_id)
        .where(ImportRun.chunk_seq == expected_seq + 1)
        .where(ImportRun.status == ImportRunStatus.RUNNING)
        .where(ImportRun.updated_at < stale_cutoff)
        .values(chunk_seq=ImportRun.chunk_seq + 1, updated_at=now)
    )
    if claimed.rowcount:
        db.commit()
        return expected_seq + 2
    db.rollback()
    return None


def _commit_owned(db, run_id: str, claimed_seq: int) -> None:
    """Flush + commit the session's pending work, but only while this
    execution still owns the chunk lease AND the run is still 'running' in
    the DB. Doubles as the staleness heartbeat (touches updated_at inside the
    same transaction). no_autoflush so the guard reads the committed DB row,
    not this session's pending terminal transition. On a lost lease (stale
    reclaim by another execution, or the API cap-reaper/force-cancel flipping
    the run terminal) everything pending is rolled back and _LeaseLost is
    raised -- a superseded execution can never write."""
    with db.no_autoflush:
        owned = db.execute(
            update(ImportRun)
            .where(ImportRun.id == run_id)
            .where(ImportRun.chunk_seq == claimed_seq)
            .where(ImportRun.status == ImportRunStatus.RUNNING)
            .values(updated_at=datetime.now(timezone.utc))
        )
    if not owned.rowcount:
        db.rollback()
        raise _LeaseLost()
    db.commit()


def _record_refresh_outcome(db, run: ImportRun, *, error: str | None) -> None:
    """Sync bookkeeping on the run's ImportSync (see refresh_tasks.py):
    any run of a sync -- the first import, a scheduled refresh or a manual
    "sync now" -- counts. Success clears the error, advances last_success_at
    (the anchor of the next scheduled run) and refreshes the display title;
    failure only records the error text and leaves last_success_at
    untouched, so the very next tick retries a possibly-transient failure
    instead of waiting out a full interval. Cancellation is neither --
    deliberately left untouched."""
    if not run.sync_id:
        return
    sync = db.get(ImportSync, run.sync_id)
    if sync is None:
        return
    if error is None:
        sync.last_success_at = datetime.now(timezone.utc)
        sync.last_error = None
        if run.root_page_title:
            sync.root_page_title = run.root_page_title
    else:
        sync.last_error = _truncate(error, _ERROR_MESSAGE_MAX_CHARS)


def _fail_run(db, run: ImportRun, state: _RunState, message: str, claimed_seq: int) -> None:
    logger.warning('import run %s failed (setup): %s', run.id, message)
    run.status = ImportRunStatus.FAILED
    run.error_message = _truncate(message, _ERROR_MESSAGE_MAX_CHARS)
    run.finished_at = datetime.now(timezone.utc)
    run.current_page_title = ''
    state.persist(run)
    _record_refresh_outcome(db, run, error=message)
    _commit_owned(db, run.id, claimed_seq)


def _cancel_run(db, run: ImportRun, state: _RunState, claimed_seq: int) -> None:
    logger.info(
        'import run %s cancelled: imported=%d failed=%d discovered=%d',
        run.id, run.pages_imported, run.pages_failed, run.pages_discovered,
    )
    run.status = ImportRunStatus.CANCELLED
    run.cancel_requested = True
    run.finished_at = datetime.now(timezone.utc)
    run.current_page_title = ''
    state.persist(run)
    _commit_owned(db, run.id, claimed_seq)


# Transient per-page failures (429/5xx/network) put the page back at the
# END of the frontier this many times before it counts as failed.
_PAGE_TRANSIENT_RETRIES = 3
_MAX_PAGE_FAILURES_IN_A_ROW = 20
_TRANSIENT_BACKOFF_BASE_SECONDS = 60
_TRANSIENT_BACKOFF_MAX_SECONDS = 600


def _transient_backoff_seconds(attempt: int) -> int:
    return min(_TRANSIENT_BACKOFF_MAX_SECONDS, _TRANSIENT_BACKOFF_BASE_SECONDS * (2 ** max(0, attempt - 1)))


def _send_continuation(app, run_id: str, seq: int, *, countdown: int | None = None) -> bool:
    """Enqueue the run's next chunk. A broker failure here must never fail
    the run: everything up to this point is committed, the run stays
    'running', and reap_stale_import_runs (app/workers/tasks.py) replays it
    once its heartbeat is older than import_stale_run_seconds."""
    try:
        app.send_task(IMPORT_TASK_NAME, args=[run_id, seq], countdown=countdown)
        return True
    except Exception:
        logger.exception(
            'import run %s: could not enqueue chunk %s; the stale-run reaper will restart it', run_id, seq
        )
        return False


def _defer_run(db, run: ImportRun, state: _RunState, message: str, claimed_seq: int, app) -> None:
    """A transient Confluence failure during chunk setup (rate limit,
    server error, network): keep the run 'running' and retry the SAME chunk
    after an exponential backoff instead of failing it -- bounded by
    settings.import_max_recoveries, beyond which _fail_run applies."""
    state.transient_retries += 1
    if state.transient_retries > settings.import_max_recoveries:
        _fail_run(
            db, run, state,
            f'{message} (gave up after {state.transient_retries - 1} automatic retries)',
            claimed_seq,
        )
        return
    delay = _transient_backoff_seconds(state.transient_retries)
    logger.warning(
        'import run %s: transient failure, retry %s/%s in %ss: %s',
        run.id, state.transient_retries, settings.import_max_recoveries, delay, message,
    )
    _retry_chunk_later(db, run, state, message, delay, claimed_seq, app)


def _defer_failed_page(db, run: ImportRun, state: _RunState, message: str, claimed_seq: int, app) -> None:
    state.page_failures += 1
    _retry_chunk_later(
        db, run, state, message, _transient_backoff_seconds(state.page_failures), claimed_seq, app,
    )


def _retry_chunk_later(
    db, run: ImportRun, state: _RunState, message: str, delay: int, claimed_seq: int, app,
) -> None:
    run.error_message = _truncate(f'{message} (automatic retry in {delay}s)', _ERROR_MESSAGE_MAX_CHARS)
    state.persist(run)
    _commit_owned(db, run.id, claimed_seq)
    # Replayed with the CURRENT seq, exactly like an ordinary continuation:
    # the heartbeat above is fresh, so a stale-lease reclaim (previous seq)
    # would refuse until import_stale_run_seconds have passed. A concurrent
    # reaper replay (previous seq) stays a no-op either way.
    _send_continuation(app, run.id, claimed_seq, countdown=delay)


def _is_retryable_failure(exc: BaseException) -> bool:
    """Failures the stale-run reaper should recover from by restarting the
    run (never a bug in this code, never a local file-system problem):
    transient Confluence errors, a lost database or broker connection,
    connection-level socket errors."""
    return is_transient(exc) or isinstance(
        exc, (DbOperationalError, BrokerOperationalError, ConnectionError, TimeoutError, socket.gaierror)
    )


def _note_retryable_failure(db, run_id: str, exc: BaseException) -> None:
    """Leave the reason for an upcoming automatic restart on the run (UI and
    the eventual give-up message) without refreshing updated_at -- the run
    must keep looking stale so the reaper actually restarts it."""
    try:
        db.execute(
            update(ImportRun)
            .where(ImportRun.id == run_id)
            .where(ImportRun.status.in_([ImportRunStatus.PENDING, ImportRunStatus.RUNNING]))
            .values(
                error_message=_truncate(f'{exc} (automatic restart pending)', _ERROR_MESSAGE_MAX_CHARS),
                updated_at=ImportRun.updated_at,
            )
        )
        db.commit()
    except Exception:  # the database itself may be what failed
        db.rollback()


def _note_progress(run: ImportRun, state: _RunState) -> None:
    """A successful Confluence round-trip: the transient-retry budget applies
    to CONSECUTIVE failures only, and an interim "automatic retry/restart"
    note must not outlive the recovery. Persisted by the caller's next
    lease-guarded commit."""
    if state.transient_retries or state.page_failures or run.error_message:
        state.transient_retries = 0
        state.page_failures = 0
        run.error_message = None


def _run_collection_id(run: ImportRun) -> str | None:
    return (run.options if isinstance(run.options, dict) else {}).get('collection_id') or None


def _page_state_in_space(collection_id: str | None):
    """ImportPageState is kept per knowledge space (ADR 0008): the same page
    imported into two spaces is two documents, and a sync of one space must
    never chain onto, skip for or report the other space's copy."""
    if collection_id is None:
        return ImportPageState.collection_id.is_(None)
    return ImportPageState.collection_id == collection_id


def ids_delivered_elsewhere(db, run: ImportRun, page_ids: set[str]) -> set[str]:
    """The `page_ids` that ANOTHER import of the same connection and
    knowledge space still delivers: visited, and not gone, in the most
    recent finished run of its scope. ImportPageState is shared per
    (connection, space, page id), so such a page is not missing --
    withdrawing it would remove the other import's document too."""
    if not page_ids:
        return set()
    collection_id = _run_collection_id(run)
    in_space = ImportSync.collection_id.is_(None) if collection_id is None else ImportSync.collection_id == collection_id
    standing = {tuple(row) for row in db.execute(select(ImportSync.scope_type, ImportSync.scope_value).where(
        ImportSync.source_id == run.source_id, in_space, or_(ImportSync.enabled, ImportSync.scope_type == 'api'),
    ))}
    own_scope = (run.scope_type, run.scope_value)
    own_run_ids: list[str] = []
    delivered: set[str] = set()
    seen_scopes = {own_scope}
    for candidate in db.execute(select(ImportRun.id, ImportRun.scope_type, ImportRun.scope_value, ImportRun.options).where(
        ImportRun.source_id == run.source_id, ImportRun.id != run.id, ImportRun.status == ImportRunStatus.FINISHED,
    ).order_by(ImportRun.created_at.desc(), ImportRun.id.desc())).all():
        scope = (candidate.scope_type, candidate.scope_value)
        if _run_collection_id(candidate) != collection_id:
            continue
        if scope == own_scope:
            own_run_ids.append(candidate.id)
        if scope in seen_scopes:
            continue
        seen_scopes.add(scope)
        visited, gone = db.execute(
            select(ImportRun.state['visited'], ImportRun.state['unavailable_pages']).where(ImportRun.id == candidate.id)
        ).one()
        found = page_ids.intersection(visited or {}).difference(gone or [], delivered)
        if scope not in standing:
            for own_run_id in own_run_ids:
                if not found:
                    break
                found.difference_update(
                    db.scalar(select(ImportRun.state['visited']).where(ImportRun.id == own_run_id)) or {}
                )
        delivered |= found
    return delivered


def api_record_identity(api, include_attachments: bool = True) -> str | None:
    """How an API import reads and versions ONE record: its detail request
    (method, path, query, body, headers), the mapping key that salts every
    record version (app/services/api_source.py), the list version path and
    the effective attachment configuration (it feeds the per-record
    attachments signature the refresh check compares). Imports of one
    connection and knowledge space share ImportPageState per record id, so
    they may differ in their list request only -- with any other difference,
    equal ids would overwrite each other's document on every refresh. None
    for a configuration that does not validate."""
    try:
        endpoint = api if isinstance(api, ApiEndpointConfig) else ApiEndpointConfig.model_validate(api or {})
    except ValueError:
        return None
    request = endpoint.detail.request
    attachments = endpoint.attachments if include_attachments and endpoint.attachments.enabled else None
    identity = {
        'method': request.method, 'path': request.path, 'query': request.query, 'body': request.body,
        # Header names are case-insensitive.
        'headers': {name.lower(): value for name, value in request.headers.items()},
        # The client's own computation (it only reads .endpoint), so the two
        # can never drift apart.
        'mapping_key': ApiClient._compute_mapping_key(SimpleNamespace(endpoint=endpoint)),
        'version_path': endpoint.list.version_path,
        # Disabled attachments (by the switch or the run option) are one
        # identity, whatever else their configuration still holds.
        'attachments': attachments.model_dump(mode='json') if attachments is not None else None,
    }
    return json.dumps(identity, sort_keys=True, separators=(',', ':'), default=str)


def _api_identity_of(options) -> str | None:
    options = options if isinstance(options, dict) else {}
    return api_record_identity(options.get('api'), bool(options.get('include_attachments', True)))


def conflicting_api_sync(db, *, source_id: str, collection_id: str | None, scope_value: str, options: dict) -> ImportSync | None:
    """Another API import (sync) of the same connection and knowledge space
    whose record identity (api_record_identity) differs from the one of
    `options` (run/sync options: 'api' and 'include_attachments'); None when
    there is none. A sync whose stored configuration no longer validates is
    ignored here (its own runs fail)."""
    identity = _api_identity_of(options)
    if identity is None:
        return None
    in_space = ImportSync.collection_id.is_(None) if collection_id is None else ImportSync.collection_id == collection_id
    for other in db.scalars(select(ImportSync).where(
        ImportSync.source_id == source_id, ImportSync.scope_type == 'api', in_space, ImportSync.scope_value != scope_value,
    ).order_by(ImportSync.created_at.asc(), ImportSync.id.asc())):
        other_identity = _api_identity_of(other.options)
        if other_identity is not None and other_identity != identity:
            return other
    return None


def api_identity_conflict_message(other: ImportSync) -> str:
    return (
        f'Ein anderer API-Import dieser Verbindung im selben Wissensbereich ({other.scope_value}) liest die '
        'Datensätze mit einer anderen Detail-Abfrage, Zuordnung, Versionsangabe oder Anhang-Einstellung. Gleiche Datensatz-IDs '
        'würden sich gegenseitig überschreiben: gleiche die Einstellungen an oder importiere in einen anderen '
        'Wissensbereich bzw. über eine eigene Verbindung.'
    )


def _detect_missing_api_records(db, run: ImportRun, state: _RunState) -> None:
    """Missing-record detection of an API run: complete when the
    enumeration finished untruncated and nothing is left in the frontier --
    per-record errors do not block it (failed records sit in `visited` as
    None, so they are never "missing"); records that now return 404/410
    (`unavailable_pages`) are always missing, other skip statuses (403 ...)
    never are. A run whose every detail call hit a skip status cannot judge
    at all (like an incomplete one, plus a note). Compared
    against the MOST RECENT previous finished run of the same import only:
    its visited ids, its still-open missing findings and the baseline ids it
    carried forward. A run that cannot judge (incomplete, or not a refresh)
    carries its unconfirmed baseline ids forward instead of dropping them."""
    is_refresh = bool((run.options or {}).get('is_refresh'))
    complete = bool(state.api_enum.get('done')) and not state.api_enum.get('truncated') and not state.frontier
    collection_id = _run_collection_id(run)
    previous = next((candidate for candidate in db.scalars(select(ImportRun).where(
        ImportRun.source_id == run.source_id, ImportRun.id != run.id,
        ImportRun.scope_type == run.scope_type, ImportRun.scope_value == run.scope_value,
        ImportRun.status == ImportRunStatus.FINISHED,
    ).order_by(ImportRun.created_at.desc(), ImportRun.id.desc()).options(defer(ImportRun.state))).all() if _run_collection_id(candidate) == collection_id), None)
    page_ids: set[str] = set()
    if previous is not None:
        previous_state = previous.state if isinstance(previous.state, dict) else {}
        page_ids.update(str(key) for key in (previous_state.get('visited') or {}))
        page_ids.update(
            str(entry.get('page_id')) for entry in previous_state.get('missing_pages') or []
            if isinstance(entry, dict) and entry.get('page_id')
        )
        page_ids.update(str(page_id) for page_id in previous_state.get('missing_baseline') or [])
    unconfirmed = page_ids.difference(state.visited)
    unreadable = state.api_detail_skipped > 0 and state.api_detail_ok == 0
    if unreadable:
        state.add_error(
            '', '', f'Kein Datensatz konnte gelesen werden: alle {state.api_detail_skipped} Detail-Abrufe endeten mit '
            'einem Überspringen-Status (z. B. HTTP 403 nach entzogenen Leserechten). Fehlende Datensätze werden in '
            'diesem Lauf nicht gemeldet; bitte die Berechtigungen der Verbindung prüfen.',
        )
    if not is_refresh or unreadable:
        state.missing_baseline = sorted(unconfirmed)
        return
    if complete:
        missing_ids = unconfirmed | page_ids.intersection(state.unavailable_pages)
        state.missing_baseline = []
    else:
        missing_ids = page_ids.intersection(state.unavailable_pages)
        state.missing_baseline = sorted(unconfirmed)
    if missing_ids:
        missing_ids -= ids_delivered_elsewhere(db, run, missing_ids)
    tracked = db.scalars(select(ImportPageState).where(
        ImportPageState.source_id == run.source_id, _page_state_in_space(collection_id),
        ImportPageState.page_id.in_(missing_ids),
    )).all() if missing_ids else []
    state.missing_pages = [
        {'page_id': page.page_id, 'title': page.title, 'job_id': page.job_id, 'url': page.url}
        for page in tracked if page.job_id
    ]


def _detect_missing_pages(db, run: ImportRun, state: _RunState) -> None:
    if run.scope_type == 'api' and run.source_id:
        _detect_missing_api_records(db, run, state)
        return
    if not (run.options or {}).get('is_refresh') or not run.source_id:
        return
    failed = run.pages_failed or any(not entry.get('note') for entry in state.errors)
    complete = not (failed or state.frontier) and state.discovery_complete
    collection_id = _run_collection_id(run)
    page_ids = set()
    previous_ids = []
    for previous in db.execute(select(
        ImportRun.id, ImportRun.options, ImportRun.state['visited'].label('visited'),
    ).where(
        ImportRun.source_id == run.source_id, ImportRun.id != run.id,
        ImportRun.scope_type == run.scope_type, ImportRun.scope_value == run.scope_value,
        ImportRun.status == ImportRunStatus.FINISHED,
    ), execution_options={'yield_per': 1}):
        if _run_collection_id(previous) == collection_id:
            previous_ids.append(previous.id)
            page_ids.update(previous.visited or {})
    for job in db.scalars(select(Job).where(Job.import_run_id.in_(previous_ids)).options(
        defer(Job._result_markdown),
    )).all():
        job_settings = (job.processing_info or {}).get('settings') or {}
        if job_settings.get('mode') == 'import':
            page_id = (job_settings.get('import') or {}).get('source_page_id')
            if page_id:
                page_ids.add(str(page_id))
    missing_ids = page_ids.intersection(state.unavailable_pages)
    if complete:
        missing_ids |= page_ids.difference(state.visited)
    tracked = [page for page in db.scalars(select(ImportPageState).where(
        ImportPageState.source_id == run.source_id, _page_state_in_space(collection_id),
        ImportPageState.job_id.is_not(None),
    )) if page.page_id in missing_ids]
    delivered = ids_delivered_elsewhere(db, run, {page.page_id for page in tracked})
    state.missing_pages = [
        {'page_id': page.page_id, 'title': page.title, 'job_id': page.job_id, 'url': page.url}
        for page in tracked if page.page_id not in delivered
    ]


def _finalize_run(db, run: ImportRun, state: _RunState, claimed_seq: int) -> None:
    """End-of-run cross-page link rewrite (§2.2) + children_titles stamp
    (spec AUFGABE 2) + terminal transition + re-enqueue backstop for
    stranded attachment-OCR children."""
    # API record ids are arbitrary strings: never treat them as Confluence
    # page ids in links (rewrite_cross_page_links matches /pages/<n>).
    mapping = {str(page_id): job_id for page_id, job_id in state.visited.items() if job_id} if run.kind != 'api' else {}
    if mapping or state.children_titles:
        page_jobs = db.scalars(
            select(Job)
            .where(Job.import_run_id == run.id)
            .where(Job.markdown_present())
        ).all()
        object_store.preload_offloaded(db, page_jobs)
        for job in page_jobs:
            info = job.processing_info if isinstance(job.processing_info, dict) else {}
            job_settings = info.get('settings') if isinstance(info.get('settings'), dict) else {}
            if job_settings.get('mode') != 'import':
                continue
            markdown = job.result_markdown or ''
            rewritten = rewrite_cross_page_links(markdown, mapping) if mapping else markdown
            # children_titles only ever stamps a job created IN THIS RUN (the
            # page_jobs query above is already scoped to Job.import_run_id ==
            # run.id) -- an unchanged refresh parent (case (b) in
            # _import_one_page, whose job belongs to an earlier run) is
            # deliberately left untouched here, same "no new versioning
            # logic" discipline as the link rewrite right above it.
            import_info = job_settings.get('import') if isinstance(job_settings.get('import'), dict) else {}
            page_id = import_info.get('source_page_id')
            children = state.children_titles.get(str(page_id)) if page_id else None
            if children:
                rewritten = add_frontmatter_keys(rewritten, {'children_titles': list(children)})
            if rewritten != job.result_markdown:
                job.result_markdown = rewritten

    _detect_missing_pages(db, run, state)
    if run.kind == 'api':
        # State size: the list data and the pagination position are only
        # needed while the run is active (visited stays: missing detection).
        state.api_items = {}
        state.api_enum.pop('cursor', None)
    run.status = ImportRunStatus.FINISHED
    run.finished_at = datetime.now(timezone.utc)
    run.current_page_title = ''
    run.error_message = None
    duration_seconds = (
        (run.finished_at - _aware_utc(run.started_at)).total_seconds() if run.started_at else None
    )
    logger.info(
        'import run %s finished: imported=%d failed=%d attachments=%d duration=%s',
        run.id,
        run.pages_imported,
        run.pages_failed,
        run.attachments_saved,
        f'{duration_seconds:.1f}s' if duration_seconds is not None else 'unknown',
    )
    state.persist(run)
    _record_refresh_outcome(db, run, error=None)
    # 'import_run.finished' webhook: staged so it commits together with the
    # run's FINISHED status (outbox, see app/workers/webhook_tasks.py), and
    # enqueued only after that commit. A _LeaseLost from _commit_owned rolls
    # the staged row back with everything else. Never allowed to break run
    # completion -- same try/except+logger.exception discipline as the job
    # hooks in app/workers/tasks.py.
    staged: list = []
    try:
        staged = webhook_tasks.stage_run_event(db, run)
    except Exception:
        logger.exception('webhook dispatch failed for import run %s (import_run.finished)', run.id)
    _commit_owned(db, run.id, claimed_seq)
    webhook_tasks.enqueue_deliveries(staged)

    # Backstop for child OCR jobs that were committed but never enqueued (a
    # crash between a per-page commit and its send_task, or a heartbeat
    # commit by an execution that later lost its lease): re-send every
    # still-PENDING child of this run. process_job's PENDING->RUNNING claim
    # UPDATE makes a duplicate send for an already-enqueued child a no-op.
    options = run.options if isinstance(run.options, dict) else {}
    pending_children = db.scalars(
        select(Job.id).where(Job.import_run_id == run.id).where(Job.status == JobStatus.PENDING)
    ).all()
    # SH-04: each send guarded individually (unlike a bare loop) so a broker
    # error for one child doesn't abort the backstop for the rest -- the run
    # already committed FINISHED above and startup recovery's terminal-PENDING
    # branch (app/workers/tasks.py) catches whatever is left unsent here.
    failed_sends = 0
    for child_id in pending_children:
        try:
            celery_app.send_task(
                'process_job',
                args=[
                    child_id,
                    effective_pipeline_profile_id(options.get('ocr_profile_id')),
                    'import_attachment',
                    options.get('email') or '',
                    None,
                ],
            )
        except Exception:
            failed_sends += 1
            logger.exception(
                'backstop send failed for attachment job %s of finished import run %s', child_id, run.id
            )
    if failed_sends:
        logger.warning(
            'import run %s finished with %d/%d backstop attachment send(s) failed',
            run.id, failed_sends, len(pending_children),
        )

    # Auto-approval (options.auto_release): release this run's finished
    # documents now; attachment jobs still processing are released by
    # process_job when they finish.
    publication_tasks.auto_release_import_jobs(db, run.id)
    if options.get('reingest_run_id'):
        from app.services.reingest import nudge

        nudge(options['reingest_run_id'])


def _cancel_requested(db, run_id: str) -> bool:
    # Fresh column read (bypasses the identity map) so a cancel issued by the
    # API between pages is observed without expiring the run instance.
    return bool(db.execute(select(ImportRun.cancel_requested).where(ImportRun.id == run_id)).scalar())


def _attachments_signature(attachments: list[AttachmentMeta]) -> str:
    """Fingerprint of a page's attachment listing (id + versioned download
    URL), so additions, deletions and re-uploads are all detected."""
    lines = sorted(f'{attachment.id}\t{attachment.download_url}' for attachment in attachments)
    return hashlib.sha256('\n'.join(lines).encode('utf-8')).hexdigest()


# Versions a page gets for attachments that keep failing with a transient
# error (or the run byte cap): the first import plus two retries. After that
# an unchanged page stays unchanged until its content or attachment listing
# changes, instead of a new version on every refresh.
_ATTACHMENT_RETRY_ROUNDS = 3
_GENERATED_FILE_MAX_AGE = timedelta(hours=1)


def _attachment_retry_due(import_settings: dict) -> bool:
    """Whether the last version left attachments to fetch again
    (_store_attachments) and may still be retried as a new version."""
    if not import_settings.get('attachments_retry'):
        return False
    attempts = import_settings.get('attachments_retry_attempts')
    return (attempts if isinstance(attempts, int) else 1) < _ATTACHMENT_RETRY_ROUNDS


def _import_settings(job: Job | None) -> dict:
    info = job.processing_info if job is not None and isinstance(job.processing_info, dict) else {}
    job_settings = info.get('settings') if isinstance(info.get('settings'), dict) else {}
    return job_settings.get('import') if isinstance(job_settings.get('import'), dict) else {}


def _attachments_changed(
    db, run: ImportRun, state: _RunState, client: PageSource, page: Page, existing_job: Job, claimed_seq: int,
) -> bool:
    """Whether an unchanged-version page's attachments differ from what its
    last job stored -- or files it could not fetch are due for a retry
    (_attachment_retry_due). Adding/removing an attachment in Confluence
    does NOT bump the page version, so the version compare alone misses it.
    Listing failures count as unchanged (the page keeps its last good
    import)."""
    try:
        attachments = list(client.iter_attachments(page.id))
    except ApiAuthError:
        raise  # rejected API credentials fail the whole run (import_confluence)
    except ConfluenceError as exc:
        logger.warning('attachment listing for refresh check of page %s failed: %s', page.id, exc)
        return False
    import_settings = ((existing_job.processing_info or {}).get('settings') or {}).get('import') or {}
    stored_signature = import_settings.get('attachments_signature')
    if stored_signature is not None:
        return (
            stored_signature != _attachments_signature(attachments)
            or _attachment_retry_due(import_settings)
            or _attachment_replaced(db, run, state, page, existing_job, attachments, claimed_seq)
        )
    # Job imported before signatures were recorded, or after an incomplete
    # listing: fall back to "is any listed attachment not stored as an
    # artifact yet".
    stored_urls = set(db.scalars(select(JobArtifact.source_url).where(JobArtifact.job_id == existing_job.id)))
    return any(
        attachment.download_url[:2048] not in stored_urls for attachment in attachments
    ) or _attachment_replaced(db, run, state, page, existing_job, attachments, claimed_seq)


def _attachment_replaced(
    db, run: ImportRun, state: _RunState, page: Page, existing_job: Job, attachments: list[AttachmentMeta], claimed_seq: int,
) -> bool:
    checkable = [attachment for attachment in attachments if attachment.fetch_changed is not None]
    if not checkable:
        return False
    stored = {
        artifact.source_url: artifact
        for artifact in db.execute(
            select(JobArtifact.source_url, JobArtifact.sha256, JobArtifact.size_bytes).where(JobArtifact.job_id == existing_job.id)
        )
    }
    import_info = _import_settings(existing_job)
    known = import_info.get('attachments_validators') or {}
    unconfirmed = import_info.get('attachments_unconfirmed') or {}
    resume_at = import_info.get('attachments_check_from')
    first = next((index for index, attachment in enumerate(checkable) if attachment.id == resume_at), 0)
    deadline = time.monotonic() + _import_chunk_budget_seconds()
    for attachment in checkable[first:] + checkable[:first]:
        artifact = stored.get(attachment.download_url[:2048])
        if artifact is None:
            continue
        if time.monotonic() >= deadline:
            _update_import_settings(db, run, existing_job, claimed_seq, attachments_check_from=attachment.id)
            state.add_error(
                page.id, page.title,
                'time budget reached: not every attachment was checked for changes; the next sync continues there', note=True,
            )
            return False
        validators = known.get(attachment.id) or {'size': artifact.size_bytes}
        if attachment.download_url not in state.checked_files:
            try:
                data = attachment.fetch_changed(validators)
            except ApiAuthError:
                raise
            except ConfluenceError as exc:
                logger.warning('change check of attachment %r of page %s failed: %s', attachment.filename, page.id, exc)
                _commit_owned(db, run.id, claimed_seq)
                continue
            _commit_owned(db, run.id, claimed_seq)
            if data is None:
                if attachment.id in unconfirmed:
                    return True
                continue
            if _classify_attachment(attachment.filename, data) is None:
                continue
            state.checked_files[attachment.download_url] = (hashlib.sha256(data).hexdigest(), attachment.validators)
        sha256, current_validators = state.checked_files[attachment.download_url]
        changed_sha256 = sha256 if sha256 != artifact.sha256 else None
        if changed_sha256 and (
            changed_sha256 == unconfirmed.get(attachment.id) or _validators_prove_change(validators, current_validators)
        ):
            return True
        if current_validators != known.get(attachment.id, {}) or changed_sha256 != unconfirmed.get(attachment.id):
            known = _with_entry(known, attachment.id, current_validators)
            unconfirmed = _with_entry(unconfirmed, attachment.id, changed_sha256)
            _update_import_settings(
                db, run, existing_job, claimed_seq, attachments_validators=known, attachments_unconfirmed=unconfirmed,
            )
    if resume_at:
        _update_import_settings(db, run, existing_job, claimed_seq, attachments_check_from=None)
    return False


def _validators_prove_change(known: dict, current: dict) -> bool:
    if 'size' in current:
        return True
    modified = current.get('last-modified')
    if not modified or modified == known.get('last-modified'):
        return False
    try:
        return _aware_utc(parsedate_to_datetime(modified)) < datetime.now(timezone.utc) - _GENERATED_FILE_MAX_AGE
    except ValueError:
        return False


def _with_entry(entries: dict, key: str, value) -> dict:
    remaining = {name: entry for name, entry in entries.items() if name != key}
    return {**remaining, key: value} if value else remaining


def _update_import_settings(db, run: ImportRun, job: Job, claimed_seq: int, **changes) -> None:
    db.refresh(job, ['processing_info'], with_for_update=True)
    import_info = _import_settings(job)
    for key, value in changes.items():
        if value:
            import_info[key] = value
        else:
            import_info.pop(key, None)
    flag_modified(job, 'processing_info')
    _commit_owned(db, run.id, claimed_seq)


def _released(db, job_id: str | None) -> bool:
    return bool(job_id) and db.scalar(select(DocumentRelease.id).where(DocumentRelease.job_id == job_id)) is not None


def _may_reconvert(db, options: dict, job: Job) -> bool:
    """Admin re-ingest (app/services/reingest.py): may this unchanged page or
    attachment version be converted again as the next version? Not a
    manually edited one unless the admin included those; a released one only
    when the admin chose to release again and it is live in Knowledge (it is
    then released again); not an unreleased version that sits on a released
    one (a new version on top would keep the old release live); and not one
    this re-ingest already created (two syncs sharing a page)."""
    from app.services.reingest import live_job_ids

    if is_manually_edited(job) and not options.get('reingest_include_edited'):
        return False
    if _released(db, job.id):
        return bool(options.get('reingest_rerelease')) and job.id in live_job_ids(db, options.get('reingest_run_id'))
    if _released(db, job.previous_job_id):
        return False
    previous_run = db.get(ImportRun, job.import_run_id) if job.import_run_id else None
    previous_options = previous_run.options if previous_run is not None and isinstance(previous_run.options, dict) else {}
    return not (previous_options.get('reingest_run_id') and previous_options.get('reingest_run_id') == options.get('reingest_run_id'))


def _force_reimport(db, options: dict, existing_job: Job | None) -> bool:
    """Convert a known, unchanged page again (forced run of an admin
    re-ingest) -- see _may_reconvert."""
    if not options.get('force_reimport') or existing_job is None:
        return False
    return _may_reconvert(db, options, existing_job)


def _is_forced(job: Job | None) -> bool:
    return bool(_import_settings(job).get('forced_reimport'))


def _source_tags(tags: list[str]) -> list[str]:
    return [name for name in (clip_tag_name(tag) for tag in tags if isinstance(tag, str)) if name]


def _new_source_tags(previous: Job | None, tags: list[str]) -> list[str]:
    known = _import_settings(previous).get('source_tags')
    if not isinstance(known, list):
        return tags
    seen = {tag.casefold() for tag in known}
    return [tag for tag in tags if tag.casefold() not in seen]


def _carried_review(previous: Job | None) -> dict:
    info = previous.processing_info if previous is not None and isinstance(previous.processing_info, dict) else {}
    review = info.get('portal_review')
    return {'portal_review': dict(review)} if isinstance(review, dict) else {}


def _previous_attachment_versions(db, page_job: Job, page: Page, filename: str) -> list[Job]:
    """The newest versions of the same attachment of the latest earlier
    version of the page that has any: same import run as that page (children
    are created with their page; a portal edit keeps the run), same file,
    same source page."""
    previous_id = page_job.previous_job_id
    while previous_id:
        previous = db.execute(select(Job.import_run_id, Job.previous_job_id).where(Job.id == previous_id)).one_or_none()
        if previous is None:
            break
        if previous.import_run_id:
            versions = [
                candidate
                for candidate in db.scalars(
                    select(Job)
                    .where(Job.import_run_id == previous.import_run_id, Job.original_filename == filename)
                    .options(defer(Job._result_markdown))
                )
                if _attachment_of(candidate, page.id)
                and db.scalar(select(Job.id).where(Job.previous_job_id == candidate.id).limit(1)) is None
            ]
            if versions:
                return versions
        previous_id = previous.previous_job_id
    return []


def _attachment_exception(db, page_job: Job, page: Page, filename: str, collection_id: str | None) -> str | None:
    """The classification an owner gave this attachment at an earlier version of
    the page: an ordinary sync stores changed attachments as new documents, which
    inherit nothing. Looks further back when a version has no such file (its download
    failed). Every version of a document has the same value; of several documents
    the strictest counts."""
    found: set[str | None] = set()
    previous_id = page_job.previous_job_id
    while previous_id and not found:
        previous = db.execute(select(Job.import_run_id, Job.previous_job_id).where(Job.id == previous_id)).one_or_none()
        if previous is None:
            break
        if previous.import_run_id:
            candidates = db.execute(select(Job.classification, Job.processing_info).where(
                Job.import_run_id == previous.import_run_id, Job.original_filename == filename
            ))
            found = {candidate.classification for candidate in candidates if _attachment_of(candidate, page.id)}
        previous_id = previous.previous_job_id
    if len(found) < 2:
        return found.pop() if found else None
    collection = db.get(Collection, collection_id) if collection_id else None
    space = collection.classification if collection is not None else 'internal'
    return max(found, key=lambda value: (CLASSIFICATIONS.index(value or space), value is not None))


def _attachment_of(job: Job | Row, page_id) -> bool:
    info = job.processing_info if isinstance(job.processing_info, dict) else {}
    job_settings = info.get('settings') if isinstance(info.get('settings'), dict) else {}
    import_info = job_settings.get('import') if isinstance(job_settings.get('import'), dict) else {}
    return job_settings.get('mode') == 'import_attachment' and str(import_info.get('source_page_id')) == str(page_id)


def _store_attachments(
    db,
    run: ImportRun,
    state: _RunState,
    job: Job,
    page: Page,
    client: PageSource,
    options: dict,
    folder: str,
    subfolder: str,
    claimed_seq: int,
    stored_names: dict[str, str] | None = None,
) -> list[str]:
    """Apply the ordered §2.2 attachment rules for one page. Returns the ids
    of created child OCR jobs (to enqueue after the page commit). Attachment
    problems are recorded as run errors and never fail the page.
    `stored_names`, when given, receives attachment id -> stored filename
    for every artifact saved (API records resolve their inline references
    with it).

    Commits (lease-guarded) after every download attempt: the attachment
    phase is the one stretch of a page whose duration is unbounded relative
    to import_stale_run_seconds (up to 50 downloads with a per-socket-op
    timeout each), so it must heartbeat -- and the heartbeat's lease guard
    aborts this execution the moment another one reclaims the run. The page
    is already in state.visited by the time this runs, so the partial
    commits can never cause a duplicate re-import."""
    child_job_ids: list[str] = []
    used_names: set[str] = set()
    per_attachment_cap = settings.import_attachment_max_bytes
    total_cap = settings.import_run_max_total_bytes

    # The signature (recorded at the end) lets a later refresh see
    # attachment-only changes, which do not bump the Confluence page version
    # (_attachments_changed). Files lost to a transient download failure or
    # the run byte cap are recorded next to it (attachments_retry), so an
    # otherwise unchanged refresh fetches them again as the next version --
    # a bounded number of times (_ATTACHMENT_RETRY_ROUNDS). Deliberately
    # skipped files (type, size cap, permanent failure) never cause one.
    # After an incomplete listing (or an interruption) no signature is
    # recorded: the next refresh compares the listing against the stored
    # artifacts instead.
    listing_complete = True
    retry_ids: list[str] = []
    validators: dict[str, dict] = {}
    try:
        attachments: list[AttachmentMeta] = list(client.iter_attachments(page.id))
    except AttachmentListingIncomplete as exc:
        state.add_error(page.id, page.title, f'attachment listing incomplete: {exc}')
        attachments = list(exc.partial)
        listing_complete = False
    except ApiAuthError:
        raise  # rejected API credentials fail the whole run (import_confluence)
    except ConfluenceError as exc:
        state.add_error(page.id, page.title, f'attachment listing failed: {exc}')
        return child_job_ids

    for attachment in attachments:
        display_name = attachment.filename or attachment.id
        claimed_size = attachment.size_bytes or 0
        if claimed_size > per_attachment_cap:
            state.add_error(page.id, page.title, f'attachment {display_name!r} skipped: larger than the per-attachment limit')
            continue
        if run.artifact_bytes + run.content_bytes + claimed_size > total_cap:
            state.add_error(
                page.id, page.title, f'attachment {display_name!r} skipped: run byte cap reached', level=logging.INFO
            )
            retry_ids.append(attachment.id)
            continue

        try:
            data = attachment.fetch_bytes()
        except ApiAuthError:
            raise
        except ConfluenceError as exc:
            state.add_error(page.id, page.title, f'attachment {display_name!r} download failed: {exc}')
            if is_transient(exc):
                retry_ids.append(attachment.id)
            data = None
        # Heartbeat after every download attempt (success or failure), lease-
        # guarded; raises _LeaseLost if this execution was superseded.
        state.persist(run)
        _commit_owned(db, run.id, claimed_seq)
        if data is None:
            continue
        if len(data) > per_attachment_cap:
            state.add_error(page.id, page.title, f'attachment {display_name!r} skipped: larger than the per-attachment limit')
            continue
        if run.artifact_bytes + run.content_bytes + len(data) > total_cap:
            state.add_error(
                page.id, page.title, f'attachment {display_name!r} skipped: run byte cap reached', level=logging.INFO
            )
            retry_ids.append(attachment.id)
            continue

        classified = _classify_attachment(attachment.filename, data)
        if classified is None:
            continue  # disallowed/unrecognized type: silently skipped
        kind, content_type, extension = classified

        sanitized_name = sanitize_filename(attachment.filename)
        filename = _dedupe_filename(sanitized_name, used_names)
        if filename != sanitized_name:
            # The converted markdown references artifacts/{sanitized_name};
            # a collision rename is invisible to it, so surface the mismatch.
            state.add_error(
                page.id,
                page.title,
                f'attachment stored as {filename!r}: another attachment on this page already sanitized to '
                f'{sanitized_name!r}, so inline references to that name show the other file',
            )
        sha256 = hashlib.sha256(data).hexdigest()
        stored = object_store.put_bytes(db, data, content_type=content_type)
        db.add(
            JobArtifact(
                job_id=job.id,
                kind=kind,
                filename=filename,
                content_type=content_type,
                object_id=stored.id,
                size_bytes=len(data),
                source_url=attachment.download_url[:2048],
                sha256=sha256,
            )
        )
        if attachment.validators:
            validators[attachment.id] = attachment.validators
        run.attachments_saved += 1
        run.artifact_bytes += len(data)
        if stored_names is not None:
            stored_names.setdefault(attachment.id, filename)

        if extension in _OCR_DOC_SPECS and options.get('ocr_attachments'):
            # A page converted again by an admin re-ingest chains its
            # attachments onto their previous versions, so a re-release
            # supersedes them in Knowledge -- under the same rules as pages.
            page_forced = _is_forced(job)
            previous_child: Job | None = None
            previous_children = _previous_attachment_versions(db, job, page, filename)
            if page_forced:
                if len(previous_children) > 1:
                    continue  # ambiguous (deduplicated names follow the listing order): keep them
                previous_child = previous_children[0] if previous_children else None
                if previous_child is not None and not _may_reconvert(db, options, previous_child):
                    continue  # keep the current version of this attachment
            elif any(
                previous.content_sha256 == sha256 and previous.status != JobStatus.FAILED for previous in previous_children
            ):
                continue
            run_tags = _source_tags(options.get('tags') or [])
            child_id = str(uuid.uuid4())
            folder_path = '/'.join(filter(None, [folder, subfolder])) or 'inbox'
            child_storage_folder = f'{folder_path}/{child_id}'
            child = Job(
                id=child_id,
                original_filename=filename,
                # Logical path: the worker only needs its suffix. The bytes
                # are the artifact's own stored object.
                upload_path=f'{child_storage_folder}/{child_id}{extension}',
                upload_object_id=stored.id,
                upload_mime_type=content_type,
                upload_size_bytes=len(data),
                content_sha256=sha256,
                status=JobStatus.PENDING,
                owner_id=run.owner_id,
                import_run_id=run.id,
                document_version=previous_child.document_version + 1 if previous_child is not None else 1,
                previous_job_id=previous_child.id if previous_child is not None else None,
                # Tags hold for the lineage: the run's tags are added below.
                tags=inherited_tags(db, previous_child.id if previous_child is not None else None),
                # A chained version inherits its predecessor's by itself.
                classification=(
                    _attachment_exception(db, job, page, filename, options.get('collection_id'))
                    if previous_child is None else None
                ),
                processing_info={
                    'settings': {
                        'mode': 'import_attachment',
                        'email': options.get('email') or '',
                        'department': None,
                        'profile_id': options.get('ocr_profile_id'),
                        'collection_id': options.get('collection_id'),
                        'collection_slug': options.get('collection_slug'),
                        'collection_name': options.get('collection_name'),
                        'folder': folder,
                        'subfolder': subfolder,
                        'storage_folder': child_storage_folder,
                        'import': {
                            'parent_job_id': job.id,
                            'source_page_id': page.id,
                            'source_tags': run_tags,
                            # The parent's provenance, so a released
                            # attachment is attributed to the right origin.
                            **_child_provenance(job),
                            **({'forced_reimport': True} if page_forced else {}),
                        },
                        # Admin re-ingest: process_job nudges the run when it
                        # ends (settings survive its claim; the reviewer's
                        # decision is restored when the run is finalized).
                        **(
                            {'reingest': {'run_id': options['reingest_run_id'], **_carried_review(previous_child)}}
                            if options.get('reingest_run_id') else {}
                        ),
                        # vl_connection_id/variant_label for a 'vl:'
                        # ocr_profile_id ({} for a static profile) -- see
                        # vl_settings_for_worker (non-raising: the
                        # connection was already validated once at run
                        # creation in import_routes.py).
                        **vl_settings_for_worker(db, options.get('ocr_profile_id')),
                    },
                    # Sent after the commit; the PENDING sweep re-sends a lost one.
                    'execution': {'status': job_attempts.QUEUED},
                },
            )
            db.add(child)
            _attach_tags(db, child, _new_source_tags(previous_child, run_tags))
            child_job_ids.append(child_id)

    if listing_complete:
        import_info = job.processing_info['settings']['import']
        signature = _attachments_signature(attachments)
        import_info['attachments_signature'] = signature
        if validators:
            import_info['attachments_validators'] = validators
        import_info.pop('attachments_retry', None)
        import_info.pop('attachments_retry_attempts', None)
        if retry_ids:
            attempts = _previous_attachment_retry_attempts(db, job, signature) + 1
            import_info['attachments_retry'] = sorted(set(retry_ids))
            import_info['attachments_retry_attempts'] = attempts
            if attempts >= _ATTACHMENT_RETRY_ROUNDS:
                state.add_error(
                    page.id, page.title,
                    f'{len(import_info["attachments_retry"])} attachment(s) still not fetched after {attempts} attempts: '
                    'not retried again until the page or its attachments change',
                )
        flag_modified(job, 'processing_info')
    return child_job_ids


def _previous_attachment_retry_attempts(db, job: Job, signature: str) -> int:
    """How many versions in a row before `job` already failed to fetch some
    attachment of the same listing (0 when the previous version did not,
    or listed other attachments)."""
    previous = db.get(Job, job.previous_job_id) if job.previous_job_id else None
    info = previous.processing_info if previous is not None and isinstance(previous.processing_info, dict) else {}
    job_settings = info.get('settings') if isinstance(info.get('settings'), dict) else {}
    import_info = job_settings.get('import') if isinstance(job_settings.get('import'), dict) else {}
    if import_info.get('attachments_signature') != signature or not import_info.get('attachments_retry'):
        return 0
    attempts = import_info.get('attachments_retry_attempts')
    return attempts if isinstance(attempts, int) else 1


def _child_provenance(page_job: Job) -> dict:
    """source_kind / source_url (http(s) only) / fetched_at of a page job,
    for its attachment children."""
    info = page_job.processing_info if isinstance(page_job.processing_info, dict) else {}
    job_settings = info.get('settings') if isinstance(info.get('settings'), dict) else {}
    import_info = job_settings.get('import') if isinstance(job_settings.get('import'), dict) else {}
    provenance: dict = {}
    for key in ('source_kind', 'fetched_at'):
        value = import_info.get(key)
        if isinstance(value, str) and value:
            provenance[key] = value
    source_url = import_info.get('source_url')
    if isinstance(source_url, str) and source_url.startswith(('https://', 'http://')):
        provenance['source_url'] = source_url
    return provenance


def _seed_page_states_if_empty(db, run: ImportRun, claimed_seq: int) -> None:
    """One-time backfill for a source's very first refresh run (spec AUFGABE
    2 "Seeding"): turn every still-known page-level job across the source's
    PAST runs into an ImportPageState row before any per-page comparison
    happens -- otherwise the first refresh would find no state anywhere and
    re-import (duplicating) every page in scope. A no-op once any state row
    already exists for this source, which also covers normal (non-refresh)
    runs having already written rows themselves (see _import_one_page's
    unconditional upsert) by the time refresh is ever turned on. Both the
    check and the backfill stay inside the run's knowledge space.

    Page-level jobs are identified by processing_info.settings.mode ==
    'import' (excludes attachment-OCR children, which carry a
    source_page_id too but a different mode -- the same discriminator
    _finalize_run uses); the most recently created job wins per page_id when
    a page was imported more than once across separate runs.
    """
    if not run.source_id:
        return
    collection_id = _run_collection_id(run)
    already_seeded = db.scalar(
        select(ImportPageState.id)
        .where(ImportPageState.source_id == run.source_id, _page_state_in_space(collection_id))
        .limit(1)
    )
    if already_seeded is not None:
        return

    source_run_ids = db.scalars(select(ImportRun.id).where(ImportRun.source_id == run.source_id)).all()
    if not source_run_ids:
        return
    jobs = db.scalars(
        select(Job)
        .where(Job.import_run_id.in_(source_run_ids))
        .order_by(Job.created_at.asc())
        .options(defer(Job._result_markdown))
    ).all()

    latest_by_page: dict[str, Job] = {}
    for job in jobs:
        info = job.processing_info if isinstance(job.processing_info, dict) else {}
        job_settings = info.get('settings') if isinstance(info.get('settings'), dict) else {}
        if job_settings.get('mode') != 'import' or (job_settings.get('collection_id') or None) != collection_id:
            continue
        import_info = job_settings.get('import') if isinstance(job_settings.get('import'), dict) else {}
        page_id = import_info.get('source_page_id')
        version = import_info.get('source_page_version')
        if isinstance(page_id, str) and page_id and isinstance(version, int):
            latest_by_page[page_id] = job  # ascending created_at: last write wins

    if not latest_by_page:
        return

    for page_id, job in latest_by_page.items():
        info = job.processing_info if isinstance(job.processing_info, dict) else {}
        job_settings = info.get('settings') if isinstance(info.get('settings'), dict) else {}
        import_info = job_settings.get('import') if isinstance(job_settings.get('import'), dict) else {}
        db.add(
            ImportPageState(
                source_id=run.source_id,
                collection_id=collection_id,
                page_id=page_id,
                page_version=import_info.get('source_page_version'),
                job_id=job.id,
                title=job.original_filename,
                url=str(import_info.get('source_url') or '')[:2048],
            )
        )
    _commit_owned(db, run.id, claimed_seq)


# Stored original of an API record per options.api.content_format.
_API_UPLOAD_TYPES = {
    'html': ('.html', 'text/html'),
    'markdown': ('.md', 'text/markdown'),
    'text': ('.txt', 'text/plain'),
}


def _job_tags(options: dict, path_titles: list[str] | None) -> list[str]:
    """Run tags (options.tags) plus, when options.path_tags is set, the
    page's ancestor titles (spec AUFGABE 1) -- deduplicated, order not
    significant beyond "run tags first". Titles are trimmed and lowercased
    like run tags (routes._parse_tags); _attach_tags cuts them to the
    column width."""
    tags = list(options.get('tags') or [])
    if options.get('path_tags') and path_titles:
        seen = set(tags)
        for title in path_titles:
            title = title.strip().lower() if isinstance(title, str) else ''
            if title and title not in seen:
                seen.add(title)
                tags.append(title)
    return tags


def _resolve_collection(db, source: ImportSource, options: dict) -> Collection | None:
    """Resolve an assigned collection before any page job can be written.

    The API applies visibility/control checks at creation time. This second
    check protects queued runs and periodic refreshes from a deleted or no
    longer controllable assignment. An admin source owner may retain an
    assignment to another owner's collection, matching the API contract.
    """
    collection_id = options.get('collection_id')
    if collection_id is None or collection_id == '':
        # Slugs are never fallback selectors. Legacy runs without a collection
        # id remain unassigned; malformed assigned snapshots fail closed.
        if options.get('collection_slug') or options.get('collection_name'):
            raise ValueError('collection assignment is missing its collection_id')
        return None

    collection = db.get(Collection, str(collection_id))
    if collection is None:
        raise ValueError('assigned collection no longer exists; refusing an unassigned import')

    source_owner = db.get(User, source.owner_id)
    if source_owner is None:
        raise ValueError('import source owner no longer exists; refusing collection assignment')
    if not role_at_least(collection_role(db, collection, source_owner), CollectionRole.MEMBER):
        raise ValueError('assigned collection is no longer controllable by the import source owner')

    # Re-normalize queued snapshots from the authoritative row. This also
    # lets a collection name change flow into a later refresh safely.
    options['collection_id'] = collection.id
    options['collection_slug'] = collection.slug
    options['collection_name'] = collection.name
    return collection


def _import_one_page(
    db,
    run: ImportRun,
    state: _RunState,
    client: PageSource,
    page_id: str,
    options: dict,
    claimed_seq: int,
    *,
    depth: int,
    max_depth: int,
    path_titles: list[str] | None = None,
    parent_page_id: str | None = None,
) -> tuple[Page | None, bool]:
    """Fetch + convert + persist one page (per-page commit). Returns
    (page, byte_cap_hit); page is None when the page failed, the cap
    stopped the run before importing it, its address redirects to a page
    this run already visited, or a queued page may redirect to it.

    `path_titles` is this page's ancestor-title path (space root down to its
    direct parent, this page itself never included -- see PageContext/
    convert_page's contract) and `parent_page_id` is the direct parent's
    Confluence page id, both carried on the frontier entry this page was
    popped from (see import_confluence's main loop and _discover_children).
    Both are None/empty for the run root and for a legacy pre-feature
    frontier entry (_normalize_frontier_entry's resume tolerance)."""
    collection_id = options.get('collection_id') or None
    is_refresh = bool(options.get('is_refresh'))
    page = client.fetch_page(page_id)
    redirect_target = page.url if run.kind == 'website' and page.url != page.id else None
    if redirect_target:
        tracked = _has_document(_page_state(db, run, collection_id, page.id))
        target_tracked = _has_document(_page_state(db, run, collection_id, redirect_target))
        if redirect_target in state.visited and not (is_refresh and tracked):
            state.visited[page_id] = state.visited[redirect_target]
            run.pages_discovered = max(run.pages_discovered - 1, 0)
            state.persist(run)
            _commit_owned(db, run.id, claimed_seq)
            return None, False
    if run.kind == 'website' and is_refresh and _known_redirect_queued(db, run, state, collection_id, page):
        state.frontier.append([page_id, depth, list(path_titles or []), parent_page_id])
        state.persist(run)
        _commit_owned(db, run.id, claimed_seq)
        return None, False
    if redirect_target:
        if target_tracked and not tracked:
            page = replace(page, id=redirect_target)
        elif target_tracked and is_refresh:
            redirect_target = None
        queued = next((entry for entry in state.frontier if entry[0] == redirect_target), None)
        if queued is not None and queued[1] < depth:
            _, depth, path_titles, parent_page_id = queued
    html_bytes = page.html.encode('utf-8')

    if run.artifact_bytes + run.content_bytes + len(html_bytes) > settings.import_run_max_total_bytes:
        # §5.4: hitting the total-bytes cap ends discovery gracefully -- the
        # run finishes with a note instead of failing.
        state.add_error(
            page.id, page.title, 'run byte cap reached; import stopped before this page', level=logging.INFO
        )
        return None, True

    if not run.root_page_title:
        run.root_page_title = page.title[:512]
    run.current_page_title = page.title[:512]

    # Confluence refresh (spec AUFGABE 2): compare against the page's last
    # known state. Looked up unconditionally (not just for refresh runs) --
    # a NORMAL run can also land on an already-known page_id (re-importing
    # overlapping scope without ever having enabled refresh), and the
    # upsert below must UPDATE rather than INSERT then, since (source_id,
    # collection_id, page_id) is unique. Only a refresh run acts on the
    # comparison itself (skip unchanged / version-chain changed); normal runs
    # always take the plain-import path below, unchanged from before this
    # feature. Another space's copy of the page is never looked at.
    existing_state = _page_state(db, run, collection_id, page.id)
    # The predecessor job the state row points to, looked up once and reused
    # below by both branches -- it may be gone (deleted independently of its
    # state row, notably on sqlite where ImportPageState.job_id's ON DELETE
    # SET NULL is never enforced -- see the model docstring).
    existing_job = (
        db.get(Job, existing_state.job_id)
        if is_refresh and existing_state is not None and existing_state.job_id
        else None
    )

    unchanged = (
        is_refresh
        and existing_state is not None
        and existing_state.page_version == page.version
        and existing_job is not None
        and not (
            options.get('include_attachments', True)
            and _attachments_changed(db, run, state, client, page, existing_job, claimed_seq)
        )
    )
    # Admin re-ingest (app/services/reingest.py): convert an unchanged page
    # again with the current converter and chain it as the next version (see
    # _may_reconvert). A changed page takes the normal refresh path.
    force_reimport = unchanged and _force_reimport(db, options, existing_job)
    if unchanged and not force_reimport:
        # Case (b): unchanged since last known state -- no new job. Still
        # marked visited (with the PREVIOUS job id, so _finalize_run's
        # cross-page link rewriting still resolves this page id) and
        # children are still discovered by the caller below, so new pages
        # nested under an unchanged parent are not missed. Deliberately does
        # NOT increment pages_imported (no job was created); a refresh run
        # over an all-unchanged space can finish with pages_imported == 0
        # despite visiting every page in scope, which is now the correct
        # reading of that counter. Requires existing_job is not None: a page
        # whose predecessor was manually deleted must never be silently
        # skipped forever just because its remote version hasn't changed --
        # it falls through to the changed-page branch below instead, which
        # re-imports it (existing_job is None there too, so it starts a
        # fresh version-1 chain, exactly like a page seen for the first
        # time).
        existing_state.url = page.url[:2048]
        state.visited[page_id] = state.visited[str(page.id)] = existing_state.job_id
        _cover_redirect_target(run, state, redirect_target, existing_state.job_id)
        _note_children_due(run, state, page, depth, max_depth, path_titles)
        # An unchanged page must not consume max_pages (checked against
        # pages_discovered in _discover_children), or trees near the cap
        # would silently stop discovering new pages on refresh.
        run.pages_discovered = max(run.pages_discovered - 1, 0)
        state.add_child_title(parent_page_id, page.title)
        state.persist(run)
        _commit_owned(db, run.id, claimed_seq)
        return page, False

    document_version = 1
    previous_job_id: str | None = None
    if is_refresh and existing_state is not None:
        # Case (c): version changed, or the page's predecessor job was
        # deleted (existing_job is None despite existing_state being
        # present -- see above) -- chain onto the predecessor exactly like
        # the manual re-upload path (routes.create_job_from_upload). Falls
        # back to a fresh version-1 chain start when there is no predecessor
        # to chain onto.
        if existing_job is not None:
            document_version = existing_job.document_version + 1
            previous_job_id = existing_job.id
    if force_reimport:
        state.forced_reimports += 1
        run.pages_discovered = max(run.pages_discovered - 1, 0)

    # Provenance stored on the job for release-time citations
    # (app/services/publications.py): source_url always, plus fetched_at /
    # legal_status / source_kind for website pages; source_kind 'api',
    # fetched_at, external_id (and source_url only for an http(s) link) for
    # API records.
    provenance: dict = {'source_url': page.url}
    record_tags: list[str] = []
    if run.kind == 'website':
        conversion, provenance = convert_web_page(
            page, import_run_id=run.id, legal_source=bool(options.get('legal_source')),
        )
    elif run.kind == 'api':
        record = client.record(page.id)
        conversion, provenance = convert_api_record(page, record, import_run_id=run.id)
        record_tags = record.tags
    else:
        conversion = convert_page(
            page.html,
            base_url=run.source.base_url if run.source is not None else '',
            title=page.title,
            page_id=page.id,
            page_url=page.url,
            page_version=page.version,
            import_run_id=run.id,
            # include_attachments off: no artifacts will be stored, so same-host
            # images keep their absolute URL instead of a dangling artifacts/ ref.
            capture_attachments=bool(options.get('include_attachments', True)),
            space_key=state.space_key,
            path_titles=path_titles,
        )
    collection_slug = options.get('collection_slug')
    collection_name = options.get('collection_name')
    if collection_slug and collection_name:
        conversion.markdown = add_frontmatter_keys(
            conversion.markdown,
            {'collection': collection_slug, 'collection_name': collection_name},
        )

    job_tags = _job_tags(options, path_titles)
    job_tags.extend(tag for tag in record_tags if tag not in job_tags)
    job_tags = _source_tags(job_tags)
    folder = options.get('folder') or _default_folder(run)
    subfolder = options.get('subfolder') or ''
    folder_path = '/'.join(filter(None, [folder, subfolder])) or 'inbox'
    job_id = str(uuid.uuid4())
    storage_folder = f'{folder_path}/{job_id}'

    # The stored original: the export_view / page HTML, or an API record's
    # raw content in its own format.
    upload_extension, upload_mime = _API_UPLOAD_TYPES.get(
        str(((options.get('api') or {}) if run.kind == 'api' else {}).get('content_format') or 'html'), ('.html', 'text/html'),
    )
    job = Job(
        id=job_id,
        original_filename=f'{_slug(page.title)}.md',
        # .html: the stored original is the export_view HTML (kept for a
        # future re-convert; restart endpoints 409 on mode='import').
        upload_path=f'{storage_folder}/{job_id}{upload_extension}',
        upload_object_id=object_store.put_bytes(db, html_bytes, content_type=upload_mime).id,
        upload_mime_type=upload_mime,
        upload_size_bytes=len(html_bytes),
        content_sha256=hashlib.sha256(html_bytes).hexdigest(),
        # API records: labels only until the attachments are stored -- the
        # job row is committed during the attachment phase, so placeholder
        # links must never reach it (resolved again below).
        result_markdown=resolve_artifact_refs(conversion.markdown, {}) if run.kind == 'api' else conversion.markdown,
        status=JobStatus.FINISHED,
        owner_id=run.owner_id,
        import_run_id=run.id,
        document_version=document_version,
        previous_job_id=previous_job_id,
        # Tags hold for the lineage: the run's, path and record tags are added below.
        tags=inherited_tags(db, previous_job_id),
        processing_info={
            'settings': {
                'mode': 'import',
                'email': options.get('email') or '',
                'department': None,
                'profile_id': None,
                'collection_id': options.get('collection_id'),
                'collection_slug': options.get('collection_slug'),
                'collection_name': options.get('collection_name'),
                'folder': folder,
                'subfolder': subfolder,
                'storage_folder': storage_folder,
                'import': {
                    'source_page_id': page.id,
                    'source_page_version': page.version,
                    'source_tags': job_tags,
                    **provenance,
                    # Converted again by an admin re-ingest (not changed upstream).
                    **({'forced_reimport': True} if force_reimport else {}),
                },
            },
            'execution': {'status': 'finished', 'engine': f'{run.kind}-import'},
            # A forced re-import keeps the reviewer's skip/park decision.
            **_carried_review(existing_job if force_reimport else None),
        },
    )
    db.add(job)
    # Flush the job row NOW, before the ImportPageState upsert below writes
    # its id into import_page_states.job_id. ImportPageState carries the raw
    # FK column but no relationship() to Job, so SQLAlchemy's unit of work
    # sees no dependency between the two mappers and orders the
    # import_page_states write BEFORE the jobs INSERT -- which Postgres
    # rejects with a ForeignKeyViolation on every single imported page.
    # (SQLite silently accepts the dangling reference unless
    # PRAGMA foreign_keys=ON, which is why the test suite pins that on; see
    # tests/conftest.py.)
    db.flush()
    _attach_tags(db, job, _new_source_tags(existing_job, job_tags))

    # Upsert ImportPageState -- spec AUFGABE 2/5: written for BOTH normal
    # and refresh runs, so a later refresh always has real prior state to
    # diff against instead of relying on _seed_page_states_if_empty's
    # historical-jobs backfill. Must UPDATE (not INSERT) when a row already
    # exists, since (source_id, collection_id, page_id) is unique.
    if run.source_id:
        if existing_state is not None:
            existing_state.page_version = page.version
            existing_state.job_id = job_id
            existing_state.title = job.original_filename
            existing_state.url = page.url[:2048]
        else:
            db.add(
                ImportPageState(
                    source_id=run.source_id,
                    collection_id=collection_id,
                    page_id=str(page.id),
                    page_version=page.version,
                    job_id=job_id,
                    title=job.original_filename,
                    url=page.url[:2048],
                )
            )

    state.visited[page_id] = state.visited[str(page.id)] = job_id
    _cover_redirect_target(run, state, redirect_target, job_id)
    _note_children_due(run, state, page, depth, max_depth, path_titles)
    state.add_child_title(parent_page_id, page.title)
    run.pages_imported += 1
    run.content_bytes += len(html_bytes)

    child_job_ids: list[str] = []
    stored_names: dict[str, str] = {}
    if options.get('include_attachments', True):
        state.attachments_page = str(page.id)
        child_job_ids = _store_attachments(
            db, run, state, job, page, client, options, folder, subfolder, claimed_seq, stored_names=stored_names,
        )
    if run.kind == 'api':
        # Inline file references now point at what was actually stored
        # (sanitized, extension-appended, de-duplicated names), or become
        # plain text.
        job.result_markdown = resolve_artifact_refs(conversion.markdown, stored_names)

    state.attachments_page = None
    state.persist(run)
    # Lease-guarded commit; also the per-page staleness heartbeat.
    _commit_owned(db, run.id, claimed_seq)

    # Enqueue child OCR jobs only after their rows are committed.
    for child_id in child_job_ids:
        try:
            celery_app.send_task(
                'process_job',
                args=[
                    child_id,
                    effective_pipeline_profile_id(options.get('ocr_profile_id')),
                    'import_attachment',
                    options.get('email') or '',
                    None,
                ],
            )
        except SoftTimeLimitExceeded:
            raise
        except Exception:
            logger.exception('could not enqueue attachment job %s of import run %s', child_id, run.id)
    return page, False


def _page_state(db, run: ImportRun, collection_id: str | None, page_id: str) -> ImportPageState | None:
    if not run.source_id:
        return None
    return db.scalar(
        select(ImportPageState).where(
            ImportPageState.source_id == run.source_id,
            _page_state_in_space(collection_id),
            ImportPageState.page_id == str(page_id),
        )
    )


def _has_document(page_state: ImportPageState | None) -> bool:
    return page_state is not None and page_state.job_id is not None


def _known_redirect_queued(db, run: ImportRun, state: _RunState, collection_id: str | None, page: Page) -> bool:
    if any(_has_document(_page_state(db, run, collection_id, known)) for known in {page.id, page.url}):
        return False
    redirecting = set(db.scalars(select(ImportPageState.page_id).where(
        ImportPageState.source_id == run.source_id, _page_state_in_space(collection_id),
        ImportPageState.url == page.url[:2048], ImportPageState.page_id != page.url, ImportPageState.job_id.is_not(None),
    )))
    return any(entry[0] in redirecting for entry in state.frontier)


def _cover_redirect_target(run: ImportRun, state: _RunState, target: str | None, job_id: str) -> None:
    if target is None:
        return
    state.visited.setdefault(target, job_id)
    remaining = [entry for entry in state.frontier if entry[0] != target]
    run.pages_discovered = max(run.pages_discovered - (len(state.frontier) - len(remaining)), 0)
    state.frontier = remaining


def _source_answers(state: _RunState, client: PageSource) -> bool:
    page_id = next((page_id for page_id, job_id in state.visited.items() if job_id), None) or next(
        entry[0] for entry in reversed(state.frontier) if entry[0] not in state.page_retries
    )
    try:
        client.fetch_page(page_id)
    except ConfluenceError as exc:
        return not is_transient(exc)
    return True


def _note_children_due(
    run: ImportRun, state: _RunState, page: Page, depth: int, max_depth: int, path_titles: list[str] | None,
) -> None:
    if run.kind == 'api':
        return
    if depth < max_depth:
        state.pending_children.append([str(page.id), depth, [*(path_titles or []), page.title], 0])
    else:
        state.discovery_complete = False


def _forget_rolled_back_page(db, state: _RunState, page_id: str) -> None:
    job_id = state.visited.get(page_id)
    if job_id is None or db.scalar(select(Job.id).where(Job.id == job_id)) is not None:
        return
    forgotten = {key for key, value in state.visited.items() if value == job_id}
    for key in forgotten:
        del state.visited[key]
    state.pending_children = [entry for entry in state.pending_children if entry[0] not in forgotten]
    state.attachments_page = None


def _discover_children(
    db,
    run: ImportRun,
    state: _RunState,
    client: PageSource,
    max_pages: int,
    claimed_seq: int,
    app,
) -> bool:
    """Append the child page ids of the first page in state.pending_children
    to the frontier (bounded by max_pages and the frontier link-bomb guard).
    Failures are never fatal: recorded, or retried later (returns False).

    Each new frontier entry carries the child's own path (`path_titles` --
    this page's path plus this page's own title, per the PageContext/
    convert_page contract) and this page's id as `parent_page_id`, so
    _import_one_page can thread both through to convert_page and to
    state.add_child_title once the child is actually imported."""
    frontier_cap = max_pages * 4
    frontier_ids = {entry[0] for entry in state.frontier}
    page_id, depth, child_path, retries = state.pending_children[0]
    title = child_path[-1]
    capped_reason: str | None = None
    try:
        for child_id in client.iter_children(page_id):
            child_id = str(child_id)
            if child_id in state.visited or child_id in frontier_ids:
                continue
            if run.pages_discovered >= max_pages:
                capped_reason = f'max_pages ({max_pages}) reached'
                break
            if len(state.frontier) >= frontier_cap:
                capped_reason = f'frontier link-bomb guard ({frontier_cap}) reached'
                break
            state.frontier.append([child_id, depth + 1, list(child_path), page_id])
            frontier_ids.add(child_id)
            run.pages_discovered += 1
    except ConfluenceError as exc:
        # This is exactly where a whole undiscovered sub-tree disappears
        # silently today (spec: "genau da verschwinden Sub-Pages heute
        # stumm") -- page_id/title here are the PARENT whose children
        # could not be listed, giving the admin the context to act on.
        if is_transient(exc) and retries < _PAGE_TRANSIENT_RETRIES and state.page_failures < settings.import_max_recoveries:
            state.pending_children[0][3] += 1
            _defer_failed_page(db, run, state, f'listing children of page {page_id}: {exc}', claimed_seq, app)
            return False
        state.add_error(page_id, title, f'listing children of this page failed: {exc}')
    else:
        _note_progress(run, state)
    if capped_reason is not None:
        # Pages beyond the cap were never visited: they must not be reported
        # as missing (_detect_missing_pages).
        state.discovery_complete = False
        # Not a failure -- a truncated tree by design (spec: an INFO note so
        # this does not read as an error next to the real ones above).
        logger.info(
            'import run %s: child discovery under page %s (%r) stopped -- %s',
            run.id, page_id, title, capped_reason,
        )
    del state.pending_children[0]
    state.persist(run)
    _commit_owned(db, run.id, claimed_seq)
    return True


def _api_max_items(options: dict) -> int:
    requested = ((options.get('api') or {}) if isinstance(options.get('api'), dict) else {}).get('max_items')
    cap = settings.import_api_max_items
    return min(int(requested), cap) if isinstance(requested, int) and requested > 0 else cap


def _api_token_private_hosts(source: ImportSource) -> frozenset[str]:
    oauth2 = (source.api_config or {}).get('oauth2') if isinstance(source.api_config, dict) else None
    token_url = oauth2.get('token_url') if isinstance(oauth2, dict) else None
    if not token_url:
        return frozenset()
    return oauth_private_hosts(
        token_url=token_url, base_url=source.base_url, allow_private_target=source.allow_private_target,
        global_allowlist=settings.import_private_host_allowlist,
    )


def _import_chunk_budget_seconds() -> float:
    # Same cap as the enumeration: leaves the rest of the soft time limit for
    # the commit and the continuation.
    return min(float(settings.import_chunk_budget_seconds), 0.4 * settings.celery_task_soft_time_limit_seconds)


def _api_enumeration_budget_seconds() -> float:
    # Leaves the rest of the chunk's soft time limit for the commit and the
    # continuation; a long enumeration simply spans several chunks.
    return min(600.0, 0.4 * settings.celery_task_soft_time_limit_seconds)


def _drain_api_notes(client, state: _RunState, page_id: str) -> None:
    notes = getattr(client, 'notes', None)
    while notes:
        state.add_error(page_id, '', notes.pop(0), level=logging.INFO)


def _enumerate_api_records(
    db, run: ImportRun, state: _RunState, client, source: ImportSource, options: dict, claimed_seq: int, app,
    *, started: float | None = None,
) -> bool:
    """Enumerate an API run's list endpoint into the frontier, one committed
    list page at a time (the commit is the heartbeat). Resumable: the
    position lives in state.api_enum, so a time-budget stop, a soft time
    limit, a deferral or a lost worker continues where it left off. Returns
    True when the enumeration is complete and records may be imported; False
    when this execution ended (continuation sent, run deferred, failed or
    cancelled)."""
    if not state.api_enum:
        # Also guarded when a sync is saved (import_routes.py); checked again
        # here for scheduled runs and for syncs saved before that check.
        conflict = conflicting_api_sync(
            db, source_id=run.source_id, collection_id=_run_collection_id(run), scope_value=run.scope_value,
            options=options,
        )
        if conflict is not None:
            _fail_run(db, run, state, api_identity_conflict_message(conflict), claimed_seq)
            return False
        logger.info(
            'import run %s starting: scope=%s max_items=%s include_attachments=%s ocr_attachments=%s is_refresh=%s',
            run.id, _describe_run_scope(run), _api_max_items(options), options.get('include_attachments', True),
            bool(options.get('ocr_attachments')), bool(options.get('is_refresh')),
        )
        if options.get('is_refresh'):
            # Before ANY record is compared -- see _seed_page_states_if_empty.
            _seed_page_states_if_empty(db, run, claimed_seq)
        state.api_enum = initial_enum_state()
        # True again only after a clean, untruncated finish.
        state.discovery_complete = False
        # The run's display root is the connection, not the first record.
        run.root_page_title = (source.name or run.scope_value)[:512]
        state.persist(run)
        _commit_owned(db, run.id, claimed_seq)

    max_items = _api_max_items(options)
    seen = {str(entry[0]) for entry in state.frontier} | set(state.visited) | set(state.api_items)
    # Measured from the chunk's start and capped by the chunk budget: the
    # enumeration and the page loop after it share one budget, so a chunk
    # holds its slot for at most about that plus one list page or record.
    started = time.monotonic() if started is None else started
    budget = min(_api_enumeration_budget_seconds(), _import_chunk_budget_seconds())
    try:
        while not state.api_enum.get('done'):
            if _cancel_requested(db, run.id):
                _cancel_run(db, run, state, claimed_seq)
                return False
            refs, enum_state = client.list_page(state.api_enum, seen, max_items)
            # Records first, then the position. A soft time limit restores
            # the last commit (below); a lost worker resumes from it too, so
            # the page is re-read, and list_page's stop rule does not end the
            # enumeration on a page whose ids are already known.
            for ref in refs:
                seen.add(ref.id)
                state.frontier.append([ref.id, 0, [], None])
                state.api_items[ref.id] = [ref.title, ref.version]
            run.pages_discovered += len(refs)
            state.api_enum = enum_state
            _drain_api_notes(client, state, '')
            _note_progress(run, state)
            state.persist(run)
            _commit_owned(db, run.id, claimed_seq)
            if not state.api_enum.get('done') and time.monotonic() - started > budget:
                # Checked after a page, so every chunk makes progress.
                state.recoveries = 0
                state.persist(run)
                _commit_owned(db, run.id, claimed_seq)
                _send_continuation(app, run.id, claimed_seq)
                return False
    except SoftTimeLimitExceeded:
        db.rollback()
        fresh = db.get(ImportRun, run.id)
        if fresh is None:
            return False
        # Continue from the last committed snapshot, never from the
        # in-memory state: the limit may have hit between the frontier
        # append and the api_enum assignment of a page (the page is re-read).
        committed = _RunState(fresh)
        committed.recoveries = 0
        committed.persist(fresh)
        _commit_owned(db, fresh.id, claimed_seq)
        _send_continuation(app, fresh.id, claimed_seq)
        return False
    except ConfluenceError as exc:
        message = f'API-Liste konnte nicht gelesen werden: {exc}'
        if is_transient(exc):
            _defer_run(db, run, state, message, claimed_seq, app)
        else:
            _fail_run(db, run, state, message, claimed_seq)
        return False

    truncated = bool(state.api_enum.get('truncated'))
    state.discovery_complete = not truncated
    if truncated:
        state.add_error(
            '', '', f'enumeration incomplete (item cap {max_items}, request cap, a changing total, a repeated page, '
            'a page without the list or fewer records than the reported total); '
            'records beyond it were not imported and missing records are not reported', level=logging.INFO,
        )
    logger.info('import run %s: enumeration done, %d records discovered (truncated=%s)', run.id, run.pages_discovered, truncated)
    state.persist(run)
    _commit_owned(db, run.id, claimed_seq)
    return True


def _api_fast_skip(db, run: ImportRun, state: _RunState, options: dict, page_id: str, list_version, claimed_seq: int) -> bool:
    """Refresh fast-skip of an unchanged API record WITHOUT a detail call:
    only when the list carries a version (list.version_path), the stored
    page_version equals it, the record's job still exists, attachments (if
    imported at all) were recorded, and this is not a forced re-import.
    Counts like the unchanged case (b) of _import_one_page."""
    api = options.get('api') if isinstance(options.get('api'), dict) else {}
    if (
        not options.get('is_refresh')
        or options.get('force_reimport')
        or list_version is None
        or not ((api.get('list') or {}).get('version_path'))
        or not run.source_id
    ):
        return False
    existing_state = db.scalar(select(ImportPageState).where(
        ImportPageState.source_id == run.source_id,
        _page_state_in_space(options.get('collection_id') or None),
        ImportPageState.page_id == page_id,
    ))
    if existing_state is None or existing_state.page_version != list_version or not existing_state.job_id:
        return False
    existing_job = db.get(Job, existing_state.job_id)
    if existing_job is None:
        return False
    if options.get('include_attachments', True):
        import_settings = ((existing_job.processing_info or {}).get('settings') or {}).get('import') or {}
        if import_settings.get('attachments_signature') is None or _attachment_retry_due(import_settings):
            return False
    state.visited[page_id] = existing_state.job_id
    state.api_items.pop(page_id, None)
    run.pages_discovered = max(run.pages_discovered - 1, 0)
    state.persist(run)
    _commit_owned(db, run.id, claimed_seq)
    return True


@celery_app.task(name=IMPORT_TASK_NAME, bind=True, acks_late=True, reject_on_worker_lost=True)
def import_confluence(self, run_id: str, chunk_seq: int) -> None:
    db = SessionLocal()
    claimed_seq: int | None = None
    try:
        now = datetime.now(timezone.utc)
        claimed_seq = _claim_chunk(db, run_id, chunk_seq, now)
        if claimed_seq is None:
            # Another live execution owns the run, or it is already terminal.
            return

        run = db.get(ImportRun, run_id)
        if run is None:
            return
        state = _RunState(run)
        options = run.options if isinstance(run.options, dict) else {}
        if state.attachments_page is not None:
            state.add_error(
                state.attachments_page, run.current_page_title,
                'interrupted while storing the attachments of this page; some of them may be missing',
            )
            state.attachments_page = None

        if claimed_seq == chunk_seq + 2:
            # Stale-lease reclaim: the previous execution of this chunk died
            # mid-way (worker lost, hard time limit, retryable crash). This
            # is the ONE place a lost worker is actually observed -- the
            # reaper only ever re-sends messages -- so the restart budget is
            # counted here. Reset once a chunk completes (see the
            # continuation/finalize sites), so only CONSECUTIVE losses count.
            state.recoveries += 1
            if state.recoveries > settings.import_max_recoveries:
                last_error = f'; last error: {run.error_message}' if run.error_message else ''
                _fail_run(
                    db, run, state,
                    f'worker was lost {state.recoveries - 1} times in a row while importing; '
                    f'start a new run to continue{last_error}',
                    claimed_seq,
                )
                return
            logger.warning(
                'import run %s: resuming after a lost worker (restart %s/%s)',
                run.id, state.recoveries, settings.import_max_recoveries,
            )

        if run.cancel_requested:
            _cancel_run(db, run, state, claimed_seq)
            return

        # Setup errors (auth, deleted source, undecryptable credential, bad
        # server kind, unresolvable root) fail the run; per-page errors do not.
        source = db.get(ImportSource, run.source_id) if run.source_id else None
        if source is None:
            _fail_run(db, run, state, 'import source was deleted; the run cannot continue', claimed_seq)
            return
        try:
            # Deactivation blocks the person at once (ADR 0008), including
            # imports that run with their credential and their space rights.
            source_owner = db.get(User, source.owner_id)
            if source_owner is not None and not source_owner.is_active:
                raise ValueError('import source owner is deactivated; refusing the import')
            _resolve_collection(db, source, options)
            # Persist worker-side normalization before any page job is made.
            # This is also what makes a queued refresh use the current
            # authoritative collection display values consistently.
            run.options = dict(options)
            state.persist(run)
            _commit_owned(db, run.id, claimed_seq)
        except ValueError as exc:
            _fail_run(db, run, state, str(exc), claimed_seq)
            return
        try:
            credential = security.decrypt_import_credential(source.credential_encrypted)
        except ValueError:
            _fail_run(
                db, run, state,
                'stored credential can no longer be decrypted (SECRET_KEY changed?); re-enter it on the source and start a new run',
                claimed_seq,
            )
            return
        try:
            if source.kind == 'api':
                client: PageSource = create_api_client(
                    base_url=source.base_url,
                    endpoint=options.get('api'),
                    connection=source.api_config or {},
                    auth_type=source.auth_type,
                    auth_username=source.auth_username,
                    credential=credential,
                    allowed_private_hosts=private_hosts_for(
                        kind=source.kind, base_url=source.base_url, allow_private_target=source.allow_private_target,
                        global_allowlist=settings.import_private_host_allowlist,
                    ),
                    token_private_hosts=_api_token_private_hosts(source),
                    timeout=float(settings.import_fetch_timeout_seconds),
                    max_response_bytes=settings.import_fetch_max_bytes,
                    max_attachment_bytes=settings.import_attachment_max_bytes,
                    connection_name=source.name,
                )
            elif source.kind == 'website':
                client = create_website_client(
                    base_url=source.base_url,
                    start_url=run.scope_value,
                    crawl_scope=str(options.get('crawl_scope') or 'prefix'),
                    auth_type=source.auth_type,
                    auth_username=source.auth_username,
                    credential=credential,
                    allowed_private_hosts=private_hosts_for(
                        kind=source.kind, base_url=source.base_url, allow_private_target=source.allow_private_target,
                        global_allowlist=settings.import_private_host_allowlist,
                    ),
                    timeout=float(settings.import_fetch_timeout_seconds),
                    max_response_bytes=settings.import_fetch_max_bytes,
                    max_attachment_bytes=settings.import_attachment_max_bytes,
                    include_linked_documents=bool(options.get('include_attachments', True)),
                )
            else:
                client = create_client(
                    base_url=source.base_url,
                    server_kind=source.server_kind,
                    auth_type=source.auth_type,
                    auth_username=source.auth_username,
                    credential=credential,
                    allowed_private_hosts=frozenset(settings.import_private_host_allowlist),
                    timeout=float(settings.import_fetch_timeout_seconds),
                    max_response_bytes=settings.import_fetch_max_bytes,
                    max_attachment_bytes=settings.import_attachment_max_bytes,
                )
        except ConfluenceError as exc:
            if is_transient(exc):
                _defer_run(db, run, state, str(exc), claimed_seq, self.app)
            else:
                _fail_run(db, run, state, str(exc), claimed_seq)
            return

        # Re-clamped here even though the API already clamps at run creation:
        # options are a snapshot and max_depth=0 is a legal value (root only).
        raw_max_pages = options.get('max_pages')
        max_pages = settings.import_max_pages if not raw_max_pages else min(int(raw_max_pages), settings.import_max_pages)
        if run.kind == 'api':
            # Flat records, not a page tree: options.max_pages does not apply;
            # the API item cap (and the sync's own api.max_items) does.
            max_pages = _api_max_items(options)
        raw_max_depth = options.get('max_depth')
        max_depth = (
            settings.import_max_depth if raw_max_depth is None else min(int(raw_max_depth), settings.import_max_depth)
        )

        # API runs: enumerate the list endpoint into the frontier first --
        # resumable across chunks (state.api_enum); records are imported only
        # once the enumeration is done.
        chunk_started = time.monotonic()
        if run.scope_type == 'api' and not state.api_enum.get('done'):
            if not _enumerate_api_records(
                db, run, state, client, source, options, claimed_seq, self.app, started=chunk_started,
            ):
                return
        # First chunk: count the seeded frontier as discovered, and resolve
        # the space homepage for space-scoped runs (creation makes no
        # outbound requests, so their frontier starts empty).
        elif run.scope_type != 'api' and run.pages_discovered == 0 and not state.visited:
            logger.info(
                'import run %s starting: scope=%s server_kind=%s max_pages=%s max_depth=%s '
                'include_attachments=%s ocr_attachments=%s is_refresh=%s',
                run.id,
                _describe_run_scope(run),
                source.server_kind,
                max_pages,
                max_depth,
                options.get('include_attachments', True),
                bool(options.get('ocr_attachments')),
                bool(options.get('is_refresh')),
            )
            if options.get('is_refresh'):
                # Seeding must run before ANY page is compared -- see
                # _seed_page_states_if_empty's docstring (spec AUFGABE 2).
                _seed_page_states_if_empty(db, run, claimed_seq)
            if not state.frontier and run.scope_type == 'space':
                try:
                    root_id = client.resolve_space_root(run.scope_value)
                except ConfluenceError as exc:
                    message = f'could not resolve space {run.scope_value!r}: {exc}'
                    if is_transient(exc):
                        _defer_run(db, run, state, message, claimed_seq, self.app)
                    else:
                        _fail_run(db, run, state, message, claimed_seq)
                    return
                _note_progress(run, state)
                state.frontier = [[str(root_id), 0, [], None]]
            if state.frontier:
                # Root context (spec AUFGABE 1): resolved once, here, for the
                # run's single root frontier entry -- space_key is persisted
                # on the run state (survives resume), and the root's
                # ancestor_titles become its path_titles (the part of the
                # tree ABOVE the imported subtree; the root's own title is
                # never in its own path, same as everywhere else in the
                # PageContext contract). Best-effort: a fetch_context failure
                # here must not fail the run, only degrade it to an empty
                # context (space/confluence_path frontmatter simply absent).
                root_entry = state.frontier[0]
                try:
                    root_context = client.fetch_context(root_entry[0])
                    state.space_key = root_context.space_key
                    root_entry[2] = list(root_context.ancestor_titles)
                except ConfluenceError as exc:
                    state.add_error(root_entry[0], '', f'could not fetch root context: {exc}')
                run.pages_discovered = len(state.frontier)
                state.persist(run)
                _commit_owned(db, run.id, claimed_seq)

        byte_cap_hit = False
        cancelled = False
        pages_this_chunk = 0
        # chunk_started was taken before an API enumeration: both share the budget.
        chunk_budget = _import_chunk_budget_seconds()
        # The page currently being imported; None between pages. Read by the
        # soft-time-limit handler to keep the §3 resume contract (a crash
        # re-imports at most the in-flight page -- never silently drops it).
        in_flight: tuple[str, int, list[str], str | None] | None = None
        try:
            while state.pending_children or (state.frontier and pages_this_chunk < settings.import_chunk_pages):
                if state.pending_children:
                    if not _discover_children(db, run, state, client, max_pages, claimed_seq, self.app):
                        return
                    continue
                if run.pages_imported - state.forced_reimports >= max_pages:
                    # Not a failure -- an intentional stop, logged at INFO so
                    # an admin reading the logs does not mistake a capped
                    # (truncated-by-design) tree for a broken crawl.
                    logger.info(
                        'import run %s: max_pages (%d) reached with %d pages still queued; stopping',
                        run.id, max_pages, len(state.frontier),
                    )
                    break
                if _cancel_requested(db, run_id):
                    cancelled = True
                    break
                if pages_this_chunk and time.monotonic() - chunk_started >= chunk_budget:
                    # At a page boundary, before the pop: the continuation
                    # below persists the frontier and re-enqueues the run at
                    # the back of the queue, so waiting ticks get their turn.
                    logger.info(
                        'import run %s: chunk time budget reached after %d pages; continuing in a new chunk',
                        run.id, pages_this_chunk,
                    )
                    break

                page_id, depth, path_titles, parent_page_id = state.frontier.pop(0)
                page_id = str(page_id)
                if page_id in state.visited:
                    state.api_items.pop(page_id, None)
                    continue
                in_flight = (page_id, int(depth), list(path_titles), parent_page_id)
                pages_this_chunk += 1

                if run.kind == 'api':
                    list_title, list_version = state.api_items.get(page_id) or [None, None]
                    client.prime(page_id, list_title, list_version)
                    if _api_fast_skip(db, run, state, options, page_id, list_version, claimed_seq):
                        # Confirmed readable through the list version: counts as
                        # a successful read for the "nothing readable" rule.
                        state.api_detail_ok += 1
                        in_flight = None
                        continue

                try:
                    page, byte_cap_hit = _import_one_page(
                        db, run, state, client, page_id, options, claimed_seq,
                        depth=int(depth), max_depth=max_depth, path_titles=path_titles, parent_page_id=parent_page_id,
                    )
                except (SoftTimeLimitExceeded, _LeaseLost):
                    raise
                except Exception as exc:
                    # Per-page failure: roll back the partial page, record it,
                    # move on. Setup-level problems were handled above.
                    db.rollback()
                    run = db.get(ImportRun, run_id)
                    if run is None:
                        return
                    _forget_rolled_back_page(db, state, page_id)
                    if (
                        is_transient(exc)
                        and state.page_retries.get(page_id, 0) < _PAGE_TRANSIENT_RETRIES
                        and state.page_failures < settings.import_max_recoveries
                    ):
                        # Rate limit / server error / network blip: the page
                        # goes back to the END of the frontier and this chunk
                        # ends with a backed-off continuation -- retrying
                        # immediately is exactly what a 429 forbids.
                        state.page_retries[page_id] = state.page_retries.get(page_id, 0) + 1
                        state.frontier.append([page_id, int(depth), list(path_titles), parent_page_id])
                        logger.warning(
                            'import run %s, page %s: transient failure, retry %s/%s queued: %s',
                            run.id, page_id, state.page_retries[page_id], _PAGE_TRANSIENT_RETRIES, exc,
                        )
                        _defer_failed_page(db, run, state, f'page {page_id}: {exc}', claimed_seq, self.app)
                        return
                    if is_transient(exc):
                        state.page_failures += 1
                        if state.page_failures > _MAX_PAGE_FAILURES_IN_A_ROW and any(
                            entry[0] not in state.page_retries for entry in state.frontier
                        ):
                            if not _source_answers(state, client):
                                _fail_run(
                                    db, run, state,
                                    f'page {page_id}: {exc} (gave up after {state.page_failures} failures in a row)', claimed_seq,
                                )
                                return
                            state.page_failures = settings.import_max_recoveries
                    if getattr(exc, 'fatal', False):
                        # API credentials rejected even after a fresh login
                        # (detail call or attachment phase): every further
                        # record would fail the same way.
                        _fail_run(db, run, state, str(exc), claimed_seq)
                        return
                    state.api_items.pop(page_id, None)
                    if isinstance(exc, ApiSkipped):
                        # A configured skip status (e.g. a never-approved
                        # text): skipped, not a failure. Only 404/410 say
                        # the record is gone (missing detection); any other
                        # skip status (403 ...) keeps its last import.
                        logger.info('import run %s, record %s skipped: %s', run.id, page_id, exc)
                        state.api_detail_skipped += 1
                        if exc.status_code in (404, 410):
                            state.unavailable_pages.add(page_id)
                        state.visited[page_id] = None
                        state.persist(run)
                        _commit_owned(db, run.id, claimed_seq)
                        in_flight = None
                        continue
                    if isinstance(exc, NotHtmlPage) and parent_page_id is not None:
                        run.pages_discovered = max(run.pages_discovered - 1, 0)
                        state.unavailable_pages.add(page_id)
                        state.visited[page_id] = None
                        state.add_error(page_id, '', str(exc), level=logging.INFO, note=True)
                        state.persist(run)
                        _commit_owned(db, run.id, claimed_seq)
                        in_flight = None
                        continue
                    state.attachments_page = None
                    run.pages_failed += 1
                    if isinstance(exc, ConfluenceError) and exc.status_code in (404, 410):
                        state.unavailable_pages.add(page_id)
                    state.visited[page_id] = None
                    state.add_error(page_id, '', str(exc))
                    state.persist(run)
                    _commit_owned(db, run.id, claimed_seq)
                    in_flight = None
                    continue

                _note_progress(run, state)
                if run.kind == 'api':
                    state.api_detail_ok += 1
                    _drain_api_notes(client, state, page_id)
                    state.api_items.pop(page_id, None)
                if byte_cap_hit:
                    state.discovery_complete = False
                    if run.kind == 'api':
                        state.api_enum['truncated'] = True  # records left unimported: not a complete view
                    state.frontier = []
                    state.persist(run)
                    _commit_owned(db, run.id, claimed_seq)
                    break
                in_flight = None
        except SoftTimeLimitExceeded:
            # Same continuation path as a full chunk, but first discard the
            # half-imported page's uncommitted rows and put the in-flight
            # page back at the head of the frontier -- otherwise the popped
            # page would be silently omitted from the import.
            db.rollback()
            run = db.get(ImportRun, run_id)
            if run is None:
                return
            if in_flight is not None:
                flight_id, flight_depth, flight_path_titles, flight_parent_page_id = in_flight
                # A job row rolled back with the session: forget the phantom
                # visited entry so the continuation re-imports the page
                # (idempotent -- nothing was stored).
                _forget_rolled_back_page(db, state, flight_id)
                if flight_id not in state.visited:
                    state.frontier.insert(0, [flight_id, flight_depth, flight_path_titles, flight_parent_page_id])
            state.recoveries = 0  # this chunk got through; losses are counted consecutively
            state.persist(run)
            _commit_owned(db, run.id, claimed_seq)
            _send_continuation(self.app, run_id, claimed_seq)
            return

        if cancelled:
            _cancel_run(db, run, state, claimed_seq)
            return
        state.recoveries = 0  # this chunk got through; losses are counted consecutively
        if state.frontier and run.pages_imported - state.forced_reimports < max_pages and not byte_cap_hit:
            state.persist(run)
            _commit_owned(db, run.id, claimed_seq)
            _send_continuation(self.app, run_id, claimed_seq)
            return

        _finalize_run(db, run, state, claimed_seq)
    except _LeaseLost:
        # Another execution (stale reclaim) or an API backstop owns the run
        # now; this execution must neither write nor flip anything terminal.
        db.rollback()
        return
    except Exception as exc:
        db.rollback()
        if _is_retryable_failure(exc):
            # Lost DB/broker connection, network error, transient Confluence
            # failure outside the handled sites: leave the run 'running' --
            # its heartbeat goes stale, reap_stale_import_runs re-sends it,
            # and the stale-lease reclaim resumes it from the last committed
            # frontier (the reclaim counts the restart against
            # import_max_recoveries). Only the reason is noted on the run.
            logger.warning(
                'import run %s: retryable failure, the stale-run reaper will restart it: %s', run_id, exc, exc_info=True
            )
            _note_retryable_failure(db, run_id, exc)
            return
        logger.exception('import run %s failed: %s', run_id, exc)
        # The terminal write is fenced like _commit_owned, so an
        # execution that lost its lease (stale reclaim, API backstop) cannot
        # fail a run another execution now owns.
        if claimed_seq is not None:
            lease_seq, live_statuses = claimed_seq, [ImportRunStatus.RUNNING]
        else:
            # Failure before/inside the claim: this execution holds no
            # lease. Fail the run only while it still sits at the seq this
            # delivery was sent to claim, i.e. nobody has claimed it since.
            lease_seq, live_statuses = chunk_seq, [ImportRunStatus.PENDING, ImportRunStatus.RUNNING]
        now = datetime.now(timezone.utc)
        failed = db.execute(
            update(ImportRun)
            .where(ImportRun.id == run_id)
            .where(ImportRun.chunk_seq == lease_seq)
            .where(ImportRun.status.in_(live_statuses))
            .values(
                status=ImportRunStatus.FAILED,
                error_message=_truncate(str(exc), _ERROR_MESSAGE_MAX_CHARS),
                finished_at=now,
                updated_at=now,
            )
        )
        if not failed.rowcount:
            db.rollback()
            logger.warning('import run %s: not marked failed, this execution no longer owns the run', run_id)
            return
        run = db.get(ImportRun, run_id)
        if run is not None:
            _record_refresh_outcome(db, run, error=str(exc))
        db.commit()
    finally:
        db.close()
