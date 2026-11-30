"""Lock and progress of the bulk re-embedding run (app/cli.py reindex,
started through POST /api/v1/internal/reindex as the reindex_all task).

One `reindex_state` row (id=1). Every transition is a conditional UPDATE
whose row count says whether it won, so two requests (a config save in
Weave-Ingest plus a click on "Fehlende nachholen") never re-embed in
parallel.

Liveness is a heartbeat written by a thread of the running worker every
settings.reindex_heartbeat_seconds, independent of how long one document
takes. A run whose heartbeat is older than settings.reindex_stale_seconds
is orphaned (worker killed, message lost) and may be claimed again. A
Celery redelivery of a run whose heartbeat is still fresh cannot tell a
live worker from one that just died, so it is not dropped but retried after
the stale window (RunBusy, see app/workers/tasks.py reindex_all): by then
the run has either finished (the retry is a no-op) or is orphaned (the
retry takes it over and starts over).

The progress the admin UI shows is counted from the data (app/api/reindex.py);
this row says whether a run is queued or running, how it ended (failed
documents and their ids, an error that aborted it) and the provider
configuration of the last complete full run, so a provider change under an
unchanged model name -- invisible in the per-row `embedding_model` -- still
reads as "not re-embedded yet".
"""

import logging
import threading
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.models import Chunk, Document, KnowledgeCard, ReindexState

logger = logging.getLogger(__name__)

_ROW_ID = 1
_ERROR_CHARS = 500


class RunBusy(Exception):
    """The run is started and its heartbeat is fresh: a live worker runs it,
    or one died less than reindex_stale_seconds ago. Retry later."""


def not_on_model(table, model: str):
    """Rows of `table` (Chunk or KnowledgeCard) without a vector of `model`
    -- invisible to Retrieval, which filters on the configured model."""
    return or_(table.embedding_model.is_(None), table.embedding_model != model, table.embedding.is_(None))


def stale_document(model: str):
    """Documents with a chunk or a card (as primary source) not on `model`."""
    return or_(
        Document.id.in_(select(Chunk.document_id).where(not_on_model(Chunk, model))),
        Document.id.in_(select(KnowledgeCard.document_id).where(not_on_model(KnowledgeCard, model))),
    )


def fingerprint(provider: str, base_url: str, model: str) -> str:
    """What decides the vectors besides the model name (API keys and batch
    size do not)."""
    return f'{provider.strip().lower()}|{base_url.strip().rstrip("/")}|{model}'[:1024]


def current_fingerprint() -> str:
    return fingerprint(settings.embedding_provider, settings.embedding_base_url, settings.embedding_model)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _stale_before() -> datetime:
    return _now() - timedelta(seconds=settings.reindex_stale_seconds)


def state(db: Session) -> ReindexState:
    """The row, created on first use (migration 0009 inserts it; a test
    database built with create_all does not)."""
    row = db.get(ReindexState, _ROW_ID)
    if row is None:
        db.add(ReindexState(id=_ROW_ID))
        try:
            db.commit()
        except IntegrityError:  # created concurrently
            db.rollback()
        row = db.get(ReindexState, _ROW_ID)
    return row


def _free(model: str | None):
    """Nothing claimed, the last run finished, it is orphaned, or -- with
    `model` -- it embeds with another model than the one now configured
    (superseded: its worker stops at its next heartbeat)."""
    conditions = [
        ReindexState.run_id.is_(None),
        ReindexState.finished_at.is_not(None),
        ReindexState.heartbeat_at < _stale_before(),
    ]
    if model is not None:
        conditions.append(and_(ReindexState.started_at.is_not(None), ReindexState.model != model))
    return or_(*conditions)


def claim(db: Session, *, only_stale: bool, model: str | None = None) -> str | None:
    """Reserve the next run; returns its id, or None while one is queued or
    running on `model`. An only-stale run keeps the previous run's
    `failed_ids` -- it retries them. Commits."""
    state(db)
    run_id = str(uuid.uuid4())
    now = _now()
    values = dict(
        run_id=run_id, only_stale=only_stale, model=None, requested_at=now, started_at=None,
        heartbeat_at=now, finished_at=None, total=0, processed=0, failed=0, error=None,
    )
    if not only_stale:
        values['failed_ids'] = None
    result = db.execute(
        update(ReindexState)
        .where(ReindexState.id == _ROW_ID, _free(model))
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    db.commit()
    return run_id if result.rowcount == 1 else None


def release(db: Session, run_id: str) -> None:
    """Give up a claimed run that could not be enqueued. Commits."""
    db.execute(
        update(ReindexState)
        .where(ReindexState.id == _ROW_ID, ReindexState.run_id == run_id, ReindexState.started_at.is_(None))
        .values(run_id=None, finished_at=None, requested_at=None, heartbeat_at=None)
        .execution_options(synchronize_session=False)
    )
    db.commit()


def start(db: Session, run_id: str, *, model: str, total: int) -> bool:
    """The worker takes the run. False when it is no longer this run
    (finished or superseded): skip it. Raises RunBusy when it is started
    with a fresh heartbeat (see module docstring). Commits."""
    now = _now()
    result = db.execute(
        update(ReindexState)
        .where(
            ReindexState.id == _ROW_ID,
            ReindexState.run_id == run_id,
            ReindexState.finished_at.is_(None),
            or_(ReindexState.started_at.is_(None), ReindexState.heartbeat_at < _stale_before()),
        )
        .values(started_at=now, heartbeat_at=now, model=model, total=total, processed=0, failed=0, error=None)
        .execution_options(synchronize_session=False)
    )
    db.commit()
    if result.rowcount == 1:
        return True
    row = state(db)
    db.refresh(row)
    if row.run_id == run_id and row.finished_at is None and row.started_at is not None:
        raise RunBusy(run_id)
    return False


def _alive(db: Session, run_id: str, **values) -> bool:
    result = db.execute(
        update(ReindexState)
        .where(ReindexState.id == _ROW_ID, ReindexState.run_id == run_id, ReindexState.finished_at.is_(None))
        .values(heartbeat_at=_now(), **values)
        .execution_options(synchronize_session=False)
    )
    db.commit()
    return result.rowcount == 1


def beat(db: Session, run_id: str, *, processed: int, failed: int, failed_ids: list[str] | None = None) -> bool:
    """Progress after a document (plus a heartbeat). False when the run was
    taken over meanwhile: stop then. Commits."""
    values: dict = {'processed': processed, 'failed': failed}
    if failed_ids is not None:
        values['failed_ids'] = failed_ids
    return _alive(db, run_id, **values)


def finish(
    db: Session, run_id: str, *, processed: int, failed: int, failed_ids: list[str] | None = None,
    error: str | None = None, full_fingerprint: str | None = None,
) -> None:
    """`full_fingerprint`: set by a full run that went through every
    document. Commits."""
    now = _now()
    values: dict = {
        'heartbeat_at': now, 'finished_at': now, 'processed': processed, 'failed': failed,
        'failed_ids': failed_ids or None, 'error': error[:_ERROR_CHARS] if error else None,
    }
    if full_fingerprint is not None:
        values['full_fingerprint'] = full_fingerprint
    db.execute(
        update(ReindexState)
        .where(ReindexState.id == _ROW_ID, ReindexState.run_id == run_id, ReindexState.finished_at.is_(None))
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    db.commit()


class Heartbeat:
    """Keeps `run_id` alive from a thread with its own session, so one slow
    document never makes a live run look orphaned. `taken_over` turns True
    once the run is no longer this one (superseded or claimed again)."""

    def __init__(self, session_factory, run_id: str) -> None:
        self._factory = session_factory
        self._run_id = run_id
        self._stop = threading.Event()
        self.taken_over = False
        self._thread = threading.Thread(target=self._run, name=f'reindex-heartbeat-{run_id[:8]}', daemon=True)

    def _run(self) -> None:
        while not self._stop.wait(settings.reindex_heartbeat_seconds):
            try:
                with self._factory() as db:
                    if not _alive(db, self._run_id):
                        self.taken_over = True
                        return
            except Exception:  # noqa: BLE001 - a missed beat is retried; a long outage makes the run stale
                logger.warning('reindex: heartbeat for run %s failed', self._run_id, exc_info=True)

    def __enter__(self) -> 'Heartbeat':
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._stop.set()
        self._thread.join(timeout=settings.reindex_heartbeat_seconds + 5)


def phase(row: ReindexState) -> str:
    """idle (never run), queued, running, stalled (orphaned) or done."""
    if row.run_id is None:
        return 'idle'
    if row.finished_at is not None:
        return 'done'
    heartbeat = row.heartbeat_at
    if heartbeat is not None and heartbeat.tzinfo is None:  # SQLite returns naive UTC
        heartbeat = heartbeat.replace(tzinfo=timezone.utc)
    if heartbeat is None or heartbeat < _stale_before():
        return 'stalled'
    return 'running' if row.started_at is not None else 'queued'
