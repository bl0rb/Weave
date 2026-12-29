"""Disaster-recovery admin API over the app/services/backup.py engine.
Mirrors app/api/technical_identities.py's shape: one `router` gated by
`require_admin` + `origin_guard` at the router level.

Built for several API replicas without shared storage:

- Export: POST /exports streams the archive straight into the response,
  generated from one consistent database snapshot. No file is kept on any
  pod, so there is nothing to download later from a different replica.
  The BackupRun row records the run for the history.
- Import: the uploaded (or S3) archive is decrypted and authenticated as a
  whole while it is read, into a private temp file on this pod's scratch
  space (BACKUP_DIR/incoming); a wrong passphrase, another format or any
  change to the archive is refused with 422 before a run row exists or the
  database is touched. A background thread on the same pod then imports
  the verified file; status and result land in the BackupRun row, readable
  from every replica. Scratch need of a restore: Starlette's upload spool
  (TMPDIR, at most BACKUP_MAX_UPLOAD_BYTES) plus the verified plaintext
  (smaller than the archive) while the request runs, then the plaintext
  alone -- at most 2 x BACKUP_MAX_UPLOAD_BYTES. Large archives
  (migrations between installations) belong in the CLI
  (`python -m app.cli backup import`), run inside a pod or as a Job.
- Access: admin browser sessions only (no API tokens). Starting an export
  or a restore needs a step-up: an account with a local
  password uses a session at most 15 minutes old and confirms that
  password; an account without one needs a re-authentication at its
  identity provider from this very session, at most 5 minutes ago
  (`GET /api/v1/auth/oidc/reauth`). There is no other way
  in. Every run start/end, every refused confirmation and every S3
  archive deletion is written to the audit log (logger `app.audit`,
  marker `backup_audit`). The run history itself cannot be deleted.

Live import progress is kept in-memory (`_live_progress`, keyed by run id):
import_backup keeps its wipe+insert inside ONE transaction, and a progress
write against the same database from that thread would deadlock on SQLite's
file lock. GET /runs overlays it for a RUNNING run when the poll reaches the
pod doing the import; elsewhere only the status is visible.

Single active run: the check-then-insert runs under a PostgreSQL advisory
lock (all replicas) plus a per-process lock (SQLite, tests), and the
process executing a run holds the run-holder lock for its whole duration
(app/services/backup.py, "Run liveness"). A QUEUED/RUNNING run without a
holder -- its pod died -- is marked failed at the next check, at once;
a live run is never failed for taking long.
"""

from __future__ import annotations

import inspect
import io
import logging
import os
import re
import threading
import uuid
from collections.abc import Callable, Generator
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile, status
from fastapi.responses import StreamingResponse
from sqlalchemy import select, text
from sqlalchemy.orm import Session
from starlette.types import Receive, Scope, Send

from app.api.auth import _clear_failed_logins, _login_locked, _register_failed_login
from app.api.deps import origin_guard, require_session_admin, session_cookie_name
from app.core.config import settings
from app.database.session import SessionLocal, get_db
from app.models.models import BackupRun, BackupRunKind, BackupRunStatus, User
from app.models.models import Session as SessionModel
from app.schemas.backup import (
    BackupExportRequest,
    BackupRunListResponse,
    BackupRunResponse,
    S3BackupImportRequest,
    S3BackupListResponse,
    TargetStateResponse,
)
from app.services import object_store
from app.services.backup import (
    ARCHIVE_SUFFIX,
    ArchiveTooLargeError,
    BackupError,
    RunHolder,
    VerifiedArchive,
    acquire_run_holder,
    decrypt_archive,
    import_backup,
    iter_export_backup,
    run_is_live,
    target_state,
)
from app.services.branding import invalidate_cache as invalidate_branding_cache
from app.services.security import hash_session_token, verify_password

logger = logging.getLogger(__name__)
audit_logger = logging.getLogger('app.audit')

router = APIRouter(
    prefix='/api/v1/admin/backup',
    tags=['backup-admin'],
    dependencies=[Depends(require_session_admin), Depends(origin_guard)],
)

# Starting an export or a restore needs a recent sign-in: an
# archive carries every secret of the installation, a restore replaces all
# data. Fixed, like the session lifetime.
FRESH_SESSION_MAX_AGE = timedelta(minutes=15)
_STALE_SESSION_DETAIL = (
    'Für Sicherung und Wiederherstellung ist eine frische Anmeldung nötig. Bitte melden Sie sich ab und '
    'erneut an (höchstens 15 Minuten vor dem Start).'
)

# Accounts without a local password: the `auth_time` of a re-authentication
# at the identity provider, started from this session, may be at
# most this old. Fixed, like the session lifetime.
OIDC_REAUTH_MAX_AGE = timedelta(minutes=5)
_REAUTH_REQUIRED_DETAIL = (
    'Für Sicherung und Wiederherstellung ist eine erneute Anmeldung beim Identitätsanbieter nötig '
    '(höchstens 5 Minuten vor dem Start).'
)

# One detail for a missing, wrong or locked-out confirmation -- never which.
_STEP_UP_FAILED_DETAIL = 'Die Bestätigung mit Ihrem aktuellen Passwort ist fehlgeschlagen.'
# What a run that failed for an unexpected reason shows:
# exception text can carry paths, SQL or endpoints; it stays in the server log.
_INTERNAL_ERROR_MESSAGE = 'Interner Fehler – Details im Server-Log.'
_AWS_ERROR_CODE = re.compile(r'[A-Za-z0-9.]{1,64}')

_run_lock = threading.Lock()
# Fixed advisory-lock key for "at most one backup run" across replicas.
_RUN_LOCK_KEY = 7302000101
_ACTIVE_RUN_DETAIL = (
    'Es läuft bereits eine Sicherung oder Wiederherstellung. Bitte warten Sie, bis dieser Vorgang abgeschlossen ist.'
)
_REINGEST_ACTIVE_DETAIL = (
    'Es läuft gerade ein Re-Ingest. Bitte warten Sie, bis er abgeschlossen ist, oder brechen Sie ihn ab.'
)
_TARGET_POPULATED_DETAIL = (
    'Das Ziel enthält bereits Daten. Setzen Sie "Vorhandene Daten überschreiben", um fortzufahren.'
)

# See module docstring's "Progress is kept in-memory" section.
_progress_lock = threading.Lock()
_live_progress: dict[str, dict] = {}


def require_fresh_session_admin(
    request: Request, db: Session = Depends(get_db), user: User = Depends(require_session_admin),
) -> User:
    """The session half of the step-up. With a local password:
    an admin browser session created at most FRESH_SESSION_MAX_AGE ago (the
    password itself is checked by _require_current_password). Without one:
    this session carries a re-authentication at the identity provider at
    most OIDC_REAUTH_MAX_AGE old -- a merely recent single sign-on
    does not count."""
    token = request.cookies.get(session_cookie_name()) or ''
    session = db.scalar(select(SessionModel).where(SessionModel.token_hash == hash_session_token(token)))
    now = datetime.now(timezone.utc)
    if user.password_hash is None:
        reauthenticated_at = _aware(session.reauthenticated_at) if session is not None else None
        if reauthenticated_at is None or now - reauthenticated_at > OIDC_REAUTH_MAX_AGE:
            _audit('step_up', 'refused', run_id=None, target='-', **_actor(user))
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=_REAUTH_REQUIRED_DETAIL)
        return user
    created_at = _aware(session.created_at) if session is not None else None
    if created_at is None or now - created_at > FRESH_SESSION_MAX_AGE:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=_STALE_SESSION_DETAIL)
    return user


def _aware(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _require_current_password(db: Session, user: User, current_password: str | None) -> None:
    """Step-up for export and restore: an account with a local
    password confirms it. Failures count towards the login lockout, through
    the login's own helpers, so the confirmation cannot be used to guess the
    password past it. Accounts without a password were already held to the
    identity-provider re-authentication in require_fresh_session_admin.
    """
    if user.password_hash is None:
        return
    now = datetime.now(timezone.utc)
    locked = _login_locked(user, now)
    if locked or not current_password or not verify_password(current_password, user.password_hash):
        # Like the login: no counting during an active lockout, or it would
        # extend it indefinitely.
        if not locked:
            _register_failed_login(db, user, now)  # commits
        _audit('step_up', 'refused', run_id=None, target='-', **_actor(user))
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=_STEP_UP_FAILED_DETAIL)
    _clear_failed_logins(db, user)


def _audit(action: str, outcome: str, *, run_id: str | None, user_id: str | None, username: str | None,
           target: str) -> None:
    """One audit line per run start/end, refused confirmation and S3 archive
    deletion."""
    audit_logger.info(
        'backup_audit action=%s outcome=%s run_id=%s user_id=%s username=%s target=%s',
        action, outcome, run_id, user_id, username, target,
    )


def _finished_outcome(result: dict) -> str:
    return 'incomplete' if result.get('missing_objects') else 'finished'


def _active_run(db: Session) -> BackupRun | None:
    return db.scalar(
        select(BackupRun).where(BackupRun.status.in_([BackupRunStatus.QUEUED, BackupRunStatus.RUNNING]))
    )


def _fail_stale_runs(db: Session) -> None:
    """A run whose process died never reaches FINISHED/FAILED by itself; it
    is recognised by its missing holder (module docstring)."""
    active = db.scalars(
        select(BackupRun).where(BackupRun.status.in_([BackupRunStatus.QUEUED, BackupRunStatus.RUNNING]))
    ).all()
    for run in active:
        if run_is_live(db, run.id):
            continue
        run.status = BackupRunStatus.FAILED
        run.finished_at = datetime.now(timezone.utc)
        run.error_message = 'Der Vorgang wurde nicht abgeschlossen (Pod beendet?).'
    db.flush()  # the session does not autoflush; _active_run must see this


def _refuse_during_reingest(db: Session) -> None:
    """A restore wipes the jobs and releases an active re-ingest is working
    on; an export would freeze jobs whose state only the re-ingest restores."""
    from app.services.reingest import active_run as active_reingest_run

    if active_reingest_run(db) is not None:
        db.commit()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=_REINGEST_ACTIVE_DETAIL)


def _start_run(db: Session, run: BackupRun) -> tuple[BackupRun, RunHolder]:
    """Insert `run` unless another run is active -- atomically across
    replicas (PostgreSQL advisory lock) and threads (_run_lock) -- and
    return it with its holder, taken BEFORE the row is committed so no
    other process ever sees it without one. The runner releases the holder."""
    if run.id is None:
        run.id = str(uuid.uuid4())
    with _run_lock:
        if db.get_bind().dialect.name == 'postgresql':
            db.execute(text('SELECT pg_advisory_xact_lock(:key)'), {'key': _RUN_LOCK_KEY})
        _fail_stale_runs(db)
        if _active_run(db) is not None:
            db.commit()
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=_ACTIVE_RUN_DETAIL)
        _refuse_during_reingest(db)
        holder = acquire_run_holder(db, run.id)
        if holder is None:
            db.commit()
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=_ACTIVE_RUN_DETAIL)
        try:
            db.add(run)
            db.commit()
            db.refresh(run)
        except BaseException:
            holder.release()
            raise
    return run, holder


def _set_live_progress(run_id: str, table: str, rows_done: int) -> None:
    with _progress_lock:
        _live_progress[run_id] = {'table': table, 'rows_done': rows_done}


def _pop_live_progress(run_id: str) -> dict | None:
    with _progress_lock:
        return _live_progress.pop(run_id, None)


def _serialize_run(run: BackupRun) -> BackupRunResponse:
    response = BackupRunResponse.model_validate(run)
    if run.status == BackupRunStatus.RUNNING:
        with _progress_lock:
            live = _live_progress.get(run.id)
        if live is not None:
            response.progress = live
    return response


def _fail_run(db: Session, run_id: str, exc: Exception) -> None:
    db.rollback()
    run = db.get(BackupRun, run_id)
    if run is not None:
        run.status = BackupRunStatus.FAILED
        run.finished_at = datetime.now(timezone.utc)
        # Only the engine's own user-facing messages; anything else was
        # logged by the caller with its traceback.
        run.error_message = exc.detail if isinstance(exc, BackupError) else _INTERNAL_ERROR_MESSAGE
        db.commit()


def _finish_run(run_id: str, size_bytes: int, report: dict) -> None:
    """Mark an export FINISHED through its own session, once the exporter's
    snapshot transaction has ended."""
    with SessionLocal() as run_db:
        run = run_db.get(BackupRun, run_id)
        if run is not None:
            run.status = BackupRunStatus.FINISHED
            run.finished_at = datetime.now(timezone.utc)
            run.size_bytes = size_bytes
            run.report = report
            run_db.commit()


def _check_import_allowed(db: Session, force: bool) -> None:
    """Cheap refusals before an archive is fetched or decrypted: an active
    run, or a populated target without `force`. Advisory only -- _start_run
    re-checks the run under its lock."""
    with _run_lock:
        _fail_stale_runs(db)
        active = _active_run(db)
        db.commit()
    if active is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=_ACTIVE_RUN_DETAIL)
    _refuse_during_reingest(db)
    if not force and not target_state(db)['fresh']:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=_TARGET_POPULATED_DETAIL)


def _archive_file_name(run_id: str) -> str:
    timestamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    return f'{timestamp}-{run_id[:8]}{ARCHIVE_SUFFIX}'


# --- Background thread runners ----------------------------------------------

def _stream_export(run_id: str, passphrase: str, holder: RunHolder, actor: dict):
    """Generate the archive into the response. Runs after the request's own
    session is gone, so it opens its own; the run row is updated through a
    separate session once the snapshot transaction has ended."""
    db = SessionLocal()
    manifest: dict = {}
    size_bytes = 0
    try:
        for chunk in iter_export_backup(db, passphrase=passphrase, manifest_out=manifest):
            size_bytes += len(chunk)
            yield chunk
        db.rollback()  # end the read-only snapshot
        _finish_run(run_id, size_bytes, {
            'tables': manifest.get('tables', {}),
            'warnings': manifest.get('warnings', []),
            'missing_objects': manifest.get('missing_objects', 0),
        })
        _audit('export', _finished_outcome(manifest), run_id=run_id, target='download', **actor)
    except BaseException as exc:  # GeneratorExit included: the download was aborted
        db.rollback()
        if not isinstance(exc, GeneratorExit):
            logger.exception('backup export run %s failed', run_id)
        reason = exc if isinstance(exc, Exception) else BackupError('Der Download wurde abgebrochen.')
        with SessionLocal() as run_db:
            _fail_run(run_db, run_id, reason)
        _audit('export', 'failed', run_id=run_id, target='download', **actor)
        raise
    finally:
        db.close()
        holder.release()


def _abandon_export(run_id: str, holder: RunHolder, actor: dict) -> None:
    try:
        with SessionLocal() as run_db:
            _fail_run(run_db, run_id, BackupError('Der Download wurde abgebrochen.'))
        _audit('export', 'failed', run_id=run_id, target='download', **actor)
    finally:
        holder.release()


class _ExportStreamingResponse(StreamingResponse):
    def __init__(self, generator: Generator[bytes], *, on_abandoned: Callable[[], None], **kwargs) -> None:
        super().__init__(generator, **kwargs)
        self._generator = generator
        self._on_abandoned = on_abandoned

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            if inspect.getgeneratorstate(self._generator) == inspect.GEN_CREATED:
                self._generator.close()
                self._on_abandoned()


def _run_s3_export(run_id: str, passphrase: str, key: str, holder: RunHolder, actor: dict) -> None:
    """Generate the archive straight into a multipart upload; nothing is
    spooled on the pod."""
    db = SessionLocal()
    manifest: dict = {}
    counted = {'bytes': 0}

    def chunks():
        for chunk in iter_export_backup(db, passphrase=passphrase, manifest_out=manifest):
            counted['bytes'] += len(chunk)
            yield chunk

    stream = chunks()
    target = f's3://{settings.s3_bucket}/{key}'
    try:
        object_store.s3_upload_file(
            io.BufferedReader(object_store.IterReader(stream)), key, 'application/octet-stream'
        )
        db.rollback()  # end the read-only snapshot
        _finish_run(run_id, counted['bytes'], {
            'tables': manifest.get('tables', {}),
            'warnings': manifest.get('warnings', []),
            'missing_objects': manifest.get('missing_objects', 0),
            'location': target,
        })
        _audit('s3_export', _finished_outcome(manifest), run_id=run_id, target=target, **actor)
    except Exception as exc:  # noqa: BLE001 -- any failure must still flip the run to FAILED
        logger.exception('backup s3 export run %s failed', run_id)
        db.rollback()
        with SessionLocal() as run_db:
            _fail_run(run_db, run_id, exc)
        _audit('s3_export', 'failed', run_id=run_id, target=target, **actor)
    finally:
        stream.close()  # releases the snapshot and the S3 deletion lock on failure
        db.close()
        holder.release()


def _run_import(
    run_id: str, archive: VerifiedArchive, importing_admin_id: str, force: bool, holder: RunHolder,
    action: str, target: str, actor: dict,
) -> None:
    db = SessionLocal()
    try:
        run = db.get(BackupRun, run_id)
        if run is None:
            return
        run.status = BackupRunStatus.RUNNING
        run.started_at = datetime.now(timezone.utc)
        db.commit()

        def progress_cb(table: str, rows_done: int) -> None:
            _set_live_progress(run_id, table, rows_done)

        # Commits itself, or rolls everything back (data stays as it was).
        report = import_backup(
            db, archive=archive, importing_admin_id=importing_admin_id, force=force, progress_cb=progress_cb,
        )
        archive.discard()  # before the run shows as finished
        # The restored colours and images show at once in this process.
        invalidate_branding_cache()

        run = db.get(BackupRun, run_id)
        run.status = BackupRunStatus.FINISHED
        run.finished_at = datetime.now(timezone.utc)
        run.report = report
        run.progress = _pop_live_progress(run_id) or {}
        db.commit()
        _audit(action, _finished_outcome(report), run_id=run_id, target=target, **actor)
    except Exception as exc:  # noqa: BLE001 -- any failure must still flip the run to FAILED
        logger.exception('backup import run %s failed', run_id)
        _fail_run(db, run_id, exc)
        _audit(action, 'failed', run_id=run_id, target=target, **actor)
    finally:
        _pop_live_progress(run_id)
        archive.discard()
        db.close()
        holder.release()


def _actor(user: User) -> dict:
    return {'user_id': user.id, 'username': user.username}


# --- Routes -------------------------------------------------------------

@router.post('/exports')
def create_export(
    payload: BackupExportRequest,
    db: Session = Depends(get_db),
    user: User = Depends(require_fresh_session_admin),
) -> StreamingResponse:
    """Stream a new archive straight to the caller (see module docstring)."""
    _require_current_password(db, user, payload.current_password)
    run_id = str(uuid.uuid4())
    file_name = _archive_file_name(run_id)
    _, holder = _start_run(db, BackupRun(
        id=run_id,
        kind=BackupRunKind.EXPORT,
        status=BackupRunStatus.RUNNING,
        created_by=user.id,
        file_name=file_name,
        started_at=datetime.now(timezone.utc),
    ))
    _audit('export', 'started', run_id=run_id, target='download', **_actor(user))
    # Contains every secret in the system (passphrase-protected) -- never
    # cacheable by an intermediary or the browser's own disk cache.
    actor = _actor(user)
    return _ExportStreamingResponse(
        _stream_export(run_id, payload.passphrase, holder, actor),
        on_abandoned=lambda: _abandon_export(run_id, holder, actor),
        media_type='application/octet-stream',
        headers={
            'Content-Disposition': f'attachment; filename="{file_name}"',
            'Cache-Control': 'no-store',
        },
    )


def _require_s3() -> None:
    if not settings.s3_bucket:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail='S3 ist nicht konfiguriert (S3_BUCKET fehlt).',
        )


def _s3_error(exc: Exception) -> HTTPException:
    """The detail names at most the AWS error code: the exception text carries
    endpoint, bucket and key; it stays in the server log."""
    from botocore.exceptions import ClientError

    logger.warning('backup s3 request failed: %s', exc)
    detail = 'S3-Zugriff fehlgeschlagen.'
    if isinstance(exc, ClientError):
        code = str(exc.response.get('Error', {}).get('Code') or '')
        if _AWS_ERROR_CODE.fullmatch(code):
            detail = f'S3-Zugriff fehlgeschlagen ({code}).'
    return HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=detail)


_listing_client_lock = threading.Lock()
_listing_client: tuple[int, object] | None = None


def _listing_s3_client():
    """Like object_store.s3_client(), cached per process, but with short
    timeouts and one retry: an unreachable endpoint must not keep the admin
    page waiting through the full retry budget."""
    global _listing_client
    pid = os.getpid()
    with _listing_client_lock:
        if _listing_client is None or _listing_client[0] != pid:
            _listing_client = (pid, object_store.build_s3_client(
                endpoint_url=settings.s3_endpoint_url,
                region=settings.s3_region,
                access_key_id=settings.s3_access_key_id,
                secret_access_key=settings.s3_secret_access_key,
                addressing_style=settings.s3_addressing_style,
                max_attempts=2,
                timeout_seconds=5,
            ))
    return _listing_client[1]


def _checked_backup_key(key: str) -> str:
    """Only format-2 archives under the backup prefix; objects with the old
    `.weave-backup.tar.gz` suffix are neither listed nor touched."""
    if not key.startswith(object_store.s3_backup_prefix()) or not key.endswith(ARCHIVE_SUFFIX):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Sicherung nicht gefunden.')
    return key


@router.post('/s3/exports', status_code=status.HTTP_202_ACCEPTED, response_model=BackupRunResponse)
def create_s3_export(
    payload: BackupExportRequest,
    db: Session = Depends(get_db),
    user: User = Depends(require_fresh_session_admin),
) -> BackupRun:
    """Write a new archive to <S3_KEY_PREFIX>backups/ in the background."""
    _require_current_password(db, user, payload.current_password)
    _require_s3()
    run_id = str(uuid.uuid4())
    file_name = _archive_file_name(run_id)
    run, holder = _start_run(db, BackupRun(
        id=run_id,
        kind=BackupRunKind.EXPORT,
        status=BackupRunStatus.RUNNING,
        created_by=user.id,
        file_name=file_name,
        started_at=datetime.now(timezone.utc),
    ))
    key = f'{object_store.s3_backup_prefix()}{file_name}'
    _audit('s3_export', 'started', run_id=run_id, target=f's3://{settings.s3_bucket}/{key}', **_actor(user))
    try:
        threading.Thread(
            target=_run_s3_export, args=(run_id, payload.passphrase, key, holder, _actor(user)), daemon=True,
        ).start()
    except BaseException:
        holder.release()
        raise
    return run


@router.get('/s3', response_model=S3BackupListResponse)
def list_s3_backups() -> S3BackupListResponse:
    if not settings.s3_bucket:
        return S3BackupListResponse(configured=False, location='', archives=[])
    prefix = object_store.s3_backup_prefix()
    archives = []
    try:
        paginator = _listing_s3_client().get_paginator('list_objects_v2')
        for page in paginator.paginate(Bucket=settings.s3_bucket, Prefix=prefix):
            for item in page.get('Contents', []):
                if item['Key'].endswith(ARCHIVE_SUFFIX):
                    archives.append({
                        'key': item['Key'],
                        'file_name': item['Key'].removeprefix(prefix),
                        'size_bytes': item.get('Size'),
                        'last_modified': item.get('LastModified'),
                    })
    except Exception as exc:  # noqa: BLE001
        raise _s3_error(exc) from exc
    archives.sort(key=lambda item: item['key'], reverse=True)
    return S3BackupListResponse(configured=True, location=f's3://{settings.s3_bucket}/{prefix}', archives=archives)


@router.post('/s3/imports', status_code=status.HTTP_202_ACCEPTED, response_model=BackupRunResponse)
def create_s3_import(
    payload: S3BackupImportRequest,
    db: Session = Depends(get_db),
    user: User = Depends(require_fresh_session_admin),
) -> BackupRun:
    _require_current_password(db, user, payload.current_password)
    _require_s3()
    key = _checked_backup_key(payload.key)
    _check_import_allowed(db, payload.force)  # before fetching up to backup_max_upload_bytes
    source = io.BufferedReader(object_store.IterReader(object_store.s3_iter(key, 1024 * 1024)))
    try:
        archive = _decrypt_or_refuse(source, payload.passphrase)
    except object_store.ObjectNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Sicherung nicht gefunden.') from exc
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise _s3_error(exc) from exc
    finally:
        source.close()
    return _start_import(db, user, archive, payload.force, 's3_import', f's3://{settings.s3_bucket}/{key}')


@router.delete('/s3/archives', status_code=status.HTTP_204_NO_CONTENT)
def delete_s3_backup(key: str, user: User = Depends(require_session_admin)) -> None:
    _require_s3()
    checked = _checked_backup_key(key)
    try:
        object_store.s3_client().delete_object(Bucket=settings.s3_bucket, Key=checked)
    except Exception as exc:  # noqa: BLE001
        raise _s3_error(exc) from exc
    _audit('delete_s3_archive', 'finished', run_id=None, target=f's3://{settings.s3_bucket}/{checked}', **_actor(user))


@router.get('/runs', response_model=BackupRunListResponse)
def list_runs(db: Session = Depends(get_db)) -> BackupRunListResponse:
    runs = db.scalars(select(BackupRun).order_by(BackupRun.created_at.desc())).all()
    return BackupRunListResponse(runs=[_serialize_run(run) for run in runs])


@router.get('/target-state', response_model=TargetStateResponse)
def get_target_state(db: Session = Depends(get_db)) -> TargetStateResponse:
    return TargetStateResponse(**target_state(db))


@router.post('/imports', status_code=status.HTTP_202_ACCEPTED, response_model=BackupRunResponse)
def create_import(
    file: UploadFile = File(...),
    passphrase: str = Form(...),
    force: bool = Form(False),
    current_password: str | None = Form(None, max_length=256),
    db: Session = Depends(get_db),
    user: User = Depends(require_fresh_session_admin),
) -> BackupRun:
    _require_current_password(db, user, current_password)
    _check_import_allowed(db, force)
    # Starlette already spooled the upload (TMPDIR); it is decrypted from
    # there straight into the verified plaintext -- no second copy of the
    # archive itself.
    archive = _decrypt_or_refuse(file.file, passphrase)
    return _start_import(db, user, archive, force, 'import', 'upload')


def _decrypt_or_refuse(source, passphrase: str) -> VerifiedArchive:
    """Decrypt and authenticate the whole archive, bounded by
    backup_max_upload_bytes; refusals happen before any run or data change."""
    try:
        return decrypt_archive(source, passphrase, max_bytes=settings.backup_max_upload_bytes)
    except ArchiveTooLargeError as exc:
        raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail='Das Archiv ist zu groß.') from exc
    except BackupError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=exc.detail) from exc


def _start_import(
    db: Session, user: User, archive: VerifiedArchive, force: bool, action: str, target: str,
) -> BackupRun:
    """Shared by the upload and the S3 import once the archive is verified."""
    try:
        _check_import_allowed(db, force)
        run, holder = _start_run(db, BackupRun(
            kind=BackupRunKind.IMPORT,
            status=BackupRunStatus.QUEUED,
            created_by=user.id,
            file_name=archive.path.name,
            size_bytes=archive.source_bytes,
        ))
    except BaseException:
        archive.discard()
        raise
    _audit(action, 'started', run_id=run.id, target=target, **_actor(user))
    try:
        threading.Thread(
            target=_run_import,
            args=(run.id, archive, user.id, force, holder, action, target, _actor(user)),
            daemon=True,
        ).start()
    except BaseException:
        archive.discard()
        holder.release()
        raise
    return run
