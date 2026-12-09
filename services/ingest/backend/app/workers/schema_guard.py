"""Keeps a worker from running ahead of the database schema.

Only the ingest backend migrates (entrypoint.sh, RUN_ALEMBIC_ON_STARTUP). In a
rolling update the workers of a new release can start before the new backend
has migrated -- or the backend rollout stalls, e.g. on a namespace quota --
and every job then fails on a column the old schema lacks
("column users.advanced_options_enabled does not exist", 0.7.38). Instead,
process_job asks :func:`schema_lag` before claiming a job and, while the
database is behind the newest migration this image ships, leaves the job
PENDING and retries later.

Only "behind" blocks. An unknown state (no alembic_version table, as in tests
and a fresh SQLite setup, or an image without alembic/) and a database ahead
of the code (an older worker; migrations are additive) let the job run as
before.
"""

from __future__ import annotations

import logging
import threading

from sqlalchemy import select, text, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.version import code_db_head
from app.models.models import Job, JobStatus

logger = logging.getLogger(__name__)

# Delay between two checks of one waiting job. A minute keeps the queue and
# the log quiet while the backend rollout finishes; the job starts at most
# this long after the migration.
WAIT_SECONDS = 60

# Head revision this process has already seen applied. The schema only moves
# forward, so once current it stays current for this image: no further query.
_confirmed: str | None = None
_lock = threading.Lock()


def _ordinal(revision: str | None) -> int | None:
    # Same NNNN_description convention as app/services/backup._revision_ordinal.
    if not revision:
        return None
    prefix = revision.split('_', 1)[0]
    return int(prefix) if prefix.isdigit() else None


def schema_lag(db: Session) -> tuple[str, str] | None:
    """``(applied, expected)`` while the database is behind this code's newest
    migration, otherwise None (current, ahead or unknown)."""
    global _confirmed
    expected = code_db_head()
    if expected is None or _confirmed == expected:
        return None
    try:
        applied = db.execute(text('SELECT version_num FROM alembic_version')).scalar()
    except SQLAlchemyError:
        # No alembic_version table: not an Alembic-managed database. Roll back
        # so the session stays usable (PostgreSQL aborts the transaction).
        db.rollback()
        return None
    applied_ordinal, expected_ordinal = _ordinal(applied), _ordinal(expected)
    if applied_ordinal is None or expected_ordinal is None:
        return None
    if applied_ordinal < expected_ordinal:
        return applied, expected
    with _lock:
        _confirmed = expected
    return None


def note_waiting(db: Session, job_id: str, applied: str, expected: str) -> None:
    """Records on a PENDING job why it has not started (technical details).

    Touches only ``status`` and ``processing_info`` with core statements: the
    ORM entity of a newer release may map columns the old schema lacks.
    """
    try:
        row = db.execute(
            select(Job.processing_info).where(Job.id == job_id, Job.status == JobStatus.PENDING)
        ).first()
        if row is None:
            return
        info = row[0] if isinstance(row[0], dict) else {}
        execution = info.get('execution') if isinstance(info.get('execution'), dict) else {}
        db.execute(
            update(Job)
            .where(Job.id == job_id, Job.status == JobStatus.PENDING)
            .values(processing_info={
                **info,
                'execution': {
                    **execution,
                    'status': 'waiting_for_schema',
                    'detail': (
                        f'Waiting for database migration {expected} (database is at {applied}); '
                        'the ingest backend applies it when it starts.'
                    ),
                },
            })
        )
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        logger.warning('Could not record the schema wait on job %s', job_id, exc_info=True)


def reset_cache() -> None:
    """For tests."""
    global _confirmed
    with _lock:
        _confirmed = None
