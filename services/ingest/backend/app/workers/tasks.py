from pathlib import Path
import logging
import os
import re
import resource
import shutil
import sys
import tempfile
import threading
import uuid
from datetime import datetime, timedelta, timezone

from billiard.einfo import ExceptionWithTraceback
from billiard.exceptions import WorkerLostError
from celery import bootsteps
from celery.exceptions import SoftTimeLimitExceeded
from celery.signals import celeryd_after_setup, task_prerun, worker_process_init, worker_ready, worker_shutting_down
from celery.worker import state as worker_state
from celery.worker.control import inspect_command
from celery.worker.request import Request
from redis import Redis
from sqlalchemy import and_, case, create_engine, func, or_, select, update
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.core.config import settings
from app.database.session import SessionLocal, bounded_connect_args, engine
from app.models.models import ImportRun, ImportRunStatus, Job, JobStatus, User, VlConnection
from app.services.paddle_service import (
    ConversionCancelled,
    VlExtractionError,
    convert_to_markdown_with_details,
    effective_pipeline_profile_id,
    get_paddle_settings,
    get_runtime_capability,
    is_paddle_available,
)
from app.services.technical_identity import identity_names
# Module-object import (security.decrypt_vl_api_key) rather than a
# from-import: matches import_tasks.py's late-binding convention for
# security.decrypt_import_credential, keeping the helper monkeypatchable in
# tests.
from app.services import job_attempts, object_store, reingest, security, transcript_refine
from app.workers import log_capture, schema_guard, webhook_tasks
from app.workers.celery_app import OCR_INTERACTIVE_QUEUE, OCR_QUEUE, celery_app, enqueued_at


logger = logging.getLogger(__name__)


@celeryd_after_setup.connect
def _add_interactive_lane(sender=None, instance=None, **kwargs) -> None:
    """A worker that consumes the OCR queue also consumes the
    interactive OCR lane, even when its queue list (CELERY_QUEUES of an
    older Compose file or chart) does not name it yet. A worker without
    the OCR queue (the IO pool) is left alone."""
    queues = instance.app.amqp.queues
    consumed = set(queues.consume_from or ())
    if OCR_QUEUE in consumed and OCR_INTERACTIVE_QUEUE not in consumed:
        queues.select_add(OCR_INTERACTIVE_QUEUE)
        logger.info('Worker %s also consumes the interactive OCR lane %s', sender, OCR_INTERACTIVE_QUEUE)


@worker_process_init.connect
def _reset_db_pool_after_fork(sender=None, **kwargs) -> None:  # pragma: no cover
    """Drop inherited DB pool references in every freshly forked pool child.

    The prefork master touches the database in the worker_ready recovery hook
    below, which leaves an open (possibly TLS) connection in the module-level
    engine's pool. Children forked afterwards (steady churn under
    CELERY_MAX_TASKS_PER_CHILD) inherit that socket, and two processes
    multiplexing one TLS stream corrupt it -- psycopg then fails with
    "SSL error: decryption failed or bad record mac". dispose(close=False)
    forgets the inherited connections without closing them (they still belong
    to the parent), so each child lazily opens its own fresh pool.
    """
    engine.dispose(close=False)


_RECOVERY_LOCK_KEY = 'worker:recovery:startup-lock'
# Lost-worker recoveries after which a job on a heavy profile is stopped for
# a manual retry with a lower profile instead of being retried on the same
# profile again (the usual cause is the OOM killer). One recovery alone is
# no evidence: a routine scale-down or rolling update also loses the running
# task once.
_PROFILE_DOWNGRADE_AFTER_RECOVERIES = 2
_LOWER_PROFILE_RETRY_MAP = {
    'ppocrv6_medium_structurev3': 'ppocrv6_small_structurev3',
    'ppocrv6_small_structurev3': 'ppocrv6_tiny_structurev3',
    'ppocrv6_medium': 'ppocrv6_tiny',
    'ppocrv6_small': 'ppocrv6_tiny',
}


def _job_stale_cutoff(now: datetime) -> datetime:
    """A RUNNING job last seen before this has lost its worker."""
    return now - timedelta(seconds=settings.job_stale_seconds)


def _job_last_seen():
    # Rows claimed before heartbeats existed fall back to updated_at.
    return func.coalesce(Job.heartbeat_at, Job.updated_at)


def lost_running_job_filter(now: datetime):
    """WHERE clause of a RUNNING job whose worker stopped heartbeating:
    what the reaper requeues, a claim may take over and restart-pending
    resets."""
    return and_(Job.status == JobStatus.RUNNING, _job_last_seen() < _job_stale_cutoff(now))


def active_running_job_ids(db) -> set[str]:
    """RUNNING jobs whose worker is still heartbeating.

    The database, not `celery inspect`, is the source of truth: inspect
    misses busy or slow workers in a large pool and returns nothing at all on
    a broker hiccup, which made a running job look restartable.
    """
    cutoff = _job_stale_cutoff(datetime.now(timezone.utc))
    return set(
        db.scalars(
            select(Job.id).where(Job.status == JobStatus.RUNNING).where(_job_last_seen() >= cutoff)
        ).all()
    )


def _owns_claim(db, job_id: str, token: str) -> bool:
    """Lock the job row and confirm this attempt still holds its claim.

    Called right before a terminal write: an attempt whose worker was
    presumed lost and whose job was reclaimed must neither overwrite the
    newer attempt's result nor fire its webhooks. On PostgreSQL the row lock
    keeps a concurrent reclaim out until the write has committed.
    """
    current = db.execute(
        select(Job.claim_token).where(Job.id == job_id).with_for_update()
    ).scalar_one_or_none()
    return current is not None and current == token


def _after_result(db, job_id: str, step: str, action) -> None:
    try:
        action()
    except Exception:
        db.rollback()
        logger.exception('Job %s: %s failed after its result was committed', job_id, step)


def _auto_release(db, job: Job) -> None:
    if job.import_run_id:
        from app.workers import publication_tasks

        publication_tasks.auto_release_import_jobs(db, job.import_run_id, [job.id])


def _still_owned(db, job: Job, job_id: str, token: str) -> bool:
    """Fence for the writes before the conversion: lock the row, confirm
    the claim, and reread the row so a concurrent cancel or
    reclaim is never overwritten from this session's older copy."""
    if not _owns_claim(db, job_id, token):
        db.rollback()
        logger.info('Job %s: claim withdrawn before the conversion started; nothing to do', job_id)
        return False
    db.refresh(job)
    return True


class _Heartbeat:
    """Refreshes jobs.heartbeat_at while process_job runs.

    Runs in a daemon thread with its own short-lived session, so the task's
    session stays outside any transaction during the conversion. Stops by
    itself once the claim is gone (the job was reclaimed elsewhere, deleted
    or cancelled) and then sets `lost`: the conversion stops at its
    next page or chunk. A database error is not a lost claim.
    """

    def __init__(self, job_id: str, token: str) -> None:
        self._job_id = job_id
        self._token = token
        self._stop = threading.Event()
        self.lost = threading.Event()
        self._thread = threading.Thread(target=self._run, name=f'job-heartbeat-{job_id}', daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5)

    def _run(self) -> None:
        interval = max(1, int(settings.job_heartbeat_seconds))
        while not self._stop.wait(interval):
            if not self._beat():
                return

    def _beat(self) -> bool:
        """One heartbeat; False once the claim is gone (then `lost` is set)."""
        db = SessionLocal()
        try:
            beat = db.execute(
                update(Job)
                .where(Job.id == self._job_id, Job.claim_token == self._token)
                # A heartbeat is not a content change: keep updated_at.
                .values(heartbeat_at=datetime.now(timezone.utc), updated_at=Job.updated_at)
            )
            db.commit()
            if not beat.rowcount:
                logger.warning('Job %s is no longer claimed by this worker; stopping its conversion', self._job_id)
                self.lost.set()
                return False
        except Exception:
            db.rollback()
            logger.warning('Heartbeat for job %s failed; retrying', self._job_id, exc_info=True)
        finally:
            db.close()
        return True


# Scratch dirs under settings.worker_tmp_dir are named job-<pid>-<random>:
# the owning process id tells _purge_orphaned_task_dirs which ones were left
# behind by a process that died without cleaning up.
_TASK_DIR_PREFIX = 'job-'


def _new_task_dir() -> Path:
    """A private scratch directory for one task run; removed when it ends."""
    root = Path(settings.worker_tmp_dir)
    root.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=f'{_TASK_DIR_PREFIX}{os.getpid()}-', dir=root))


@worker_process_init.connect
def _purge_orphaned_task_dirs(sender=None, **kwargs) -> None:  # pragma: no cover
    """Remove scratch dirs of task processes that died mid-task (hard time
    limit, OOM killer) and so never ran their cleanup. A dir whose owner pid
    no longer exists cannot be in use any more."""
    root = Path(settings.worker_tmp_dir)
    if not root.is_dir():
        return
    for entry in root.iterdir():
        pid_text = entry.name[len(_TASK_DIR_PREFIX):].split('-', 1)[0]
        if not entry.name.startswith(_TASK_DIR_PREFIX) or not pid_text.isdigit():
            continue
        try:
            os.kill(int(pid_text), 0)
        except ProcessLookupError:
            shutil.rmtree(entry, ignore_errors=True)
        except PermissionError:
            continue  # the pid belongs to a live process of another user


def _materialize_upload(db, job: Job, task_dir: Path) -> Path:
    """Copy the job's stored original into the task's scratch directory."""
    if job.upload_object_id is None:
        raise FileNotFoundError(f'Job {job.id} has no stored upload')
    suffix = Path(job.upload_path).suffix or Path(job.original_filename).suffix or '.pdf'
    return object_store.copy_to_path(db, job.upload_object_id, task_dir / f'{job.id}{suffix}')


def _normalize_execution_page_count(details: dict, upload_path: Path) -> dict:
    normalized = {**details}
    if isinstance(normalized.get('page_count'), int):
        return normalized

    structure = normalized.get('structure') if isinstance(normalized.get('structure'), dict) else {}
    structure_page_count = structure.get('page_count') if isinstance(structure.get('page_count'), int) else None
    if structure_page_count is not None:
        normalized['page_count'] = structure_page_count
        return normalized

    # For single-file non-PDF uploads (images, office docs converted to one stream),
    # expose at least a stable page_count value for UI consistency.
    if upload_path.suffix.lower() != '.pdf':
        normalized['page_count'] = 1

    return normalized


def _try_acquire_recovery_lock() -> tuple[Redis | None, str | None]:
    """Acquire a short-lived distributed lock for startup recovery."""
    token = str(uuid.uuid4())
    client = Redis.from_url(settings.redis_url, decode_responses=True)
    acquired = client.set(_RECOVERY_LOCK_KEY, token, nx=True, ex=120)
    if acquired:
        return client, token
    return None, None


def _release_recovery_lock(client: Redis | None, token: str | None) -> None:
    if not client or not token:
        return
    try:
        current = client.get(_RECOVERY_LOCK_KEY)
        if current == token:
            client.delete(_RECOVERY_LOCK_KEY)
    except Exception:
        # Lock has an expiry and will self-heal; no hard failure required here.
        pass


def _stage_webhooks(db, job: Job, *events: str) -> list:
    """Stage the job's webhook deliveries in the transaction that writes its
    terminal status (outbox, see app/workers/webhook_tasks.py): the caller
    commits them together with that status and calls
    webhook_tasks.enqueue_deliveries after the commit. Webhooks must never
    break a job: a failing stage is logged and the job goes on without that
    delivery."""
    staged: list = []
    for event in events:
        try:
            staged += webhook_tasks.stage_job_event(db, job, event)
        except Exception:
            logger.exception('webhook dispatch failed for job %s (%s)', job.id, event)
    return staged


def reap_stale_running_jobs() -> int:
    """Requeue RUNNING jobs whose worker stopped heartbeating.

    Runs at worker start and on every publication tick (see
    app/workers/publication_tasks.py), so a job lost to a killed worker, a
    scale-down or the OOM killer is picked up again about job_stale_seconds
    after its last heartbeat, plus up to one publication_tick_seconds -- not
    only after the broker's visibility timeout or the next worker restart.
    The requeued job starts over from the beginning. Clearing claim_token
    fences the lost attempt: should its worker still be alive after all, its
    heartbeat and its result write find the claim gone. Once
    job_max_recoveries recoveries in a row are used up, the next loss fails
    the job instead of looping forever (heavy profiles stop earlier, see
    _PROFILE_DOWNGRADE_AFTER_RECOVERIES).
    """
    db = SessionLocal()
    to_restart: list[Job] = []
    failed_jobs: list[Job] = []
    try:
        # skip_locked: a concurrent reaper (startup recovery on another
        # replica) or a terminal write holding the row just skips it.
        stale_jobs = db.scalars(
            select(Job)
            .where(Job.status == JobStatus.RUNNING)
            .where(_job_last_seen() < _job_stale_cutoff(datetime.now(timezone.utc)))
            .order_by(Job.updated_at)
            .limit(100)
            .with_for_update(skip_locked=True)
        ).all()
        for job in stale_jobs:
            info = job.processing_info if isinstance(job.processing_info, dict) else {}
            # Named job_settings (not `settings`): shadowing the module-level
            # settings would make the job_max_recoveries lookup an UnboundLocalError.
            job_settings = info.get('settings') if isinstance(info.get('settings'), dict) else {}
            execution = info.get('execution') if isinstance(info.get('execution'), dict) else {}
            now = datetime.now(timezone.utc)
            job.claim_token = None

            # A job its worker marked in a warm shutdown (rollout,
            # scale-in) was not lost to a crash: requeued without counting a
            # recovery. Only far too many drains in a row stop it (OOM
            # during a drain also counts as drained: the known limit).
            drained = job.drained_at is not None
            if drained:
                closed = job_attempts.close_attempt(
                    info, outcome=job_attempts.LOST, cause=job_attempts.CAUSE_DRAINED, ended_at=now,
                )
                drains = job_attempts.drains_in_a_row(closed)
                if drains > _max_drains():
                    detail = f'Job was interrupted by worker shutdowns {drains} times and has been stopped.'
                    lost_in_a_row = job.recovery_count
                    job.status = JobStatus.FAILED
                    job.error_message = detail
                    job.recovery_count = 0
                    job.processing_info = {
                        **closed,
                        'execution': {
                            **execution, 'status': 'failed', 'error': detail, 'recoveries': lost_in_a_row,
                        },
                    }
                    failed_jobs.append(job)
                    continue
                recoveries = job.recovery_count
                requeue_detail = 'Job was interrupted by a worker shutdown and has been requeued.'
                lost_cause = job_attempts.CAUSE_DRAINED
            else:
                recoveries = job.recovery_count + 1
                requeue_detail = 'Job was running during worker restart and has been requeued.'
                lost_cause = job_attempts.CAUSE_HEARTBEAT_STALE

            if not drained and recoveries > settings.job_max_recoveries:
                closed = job_attempts.close_attempt(
                    info, outcome=job_attempts.LOST, cause=job_attempts.CAUSE_HEARTBEAT_STALE,
                    ended_at=datetime.now(timezone.utc),
                )
                last = job_attempts.describe_loss(job_attempts.last_loss(closed))
                detail = f'Job was lost by its worker {recoveries} times in a row and has been stopped' + (
                    f' (last loss: {last}).' if last else '.'
                )
                job.status = JobStatus.FAILED
                job.error_message = detail
                job.recovery_count = 0
                job.processing_info = {
                    **closed,
                    'execution': {**execution, 'status': 'failed', 'error': detail, 'recoveries': recoveries},
                }
                failed_jobs.append(job)
                continue

            job.recovery_count = recoveries
            job.status = JobStatus.PENDING
            job.error_message = None
            job.processing_info = job_attempts.close_attempt(
                {
                    **info,
                    'settings': job_settings,
                    'execution': {**execution, 'status': 'requeued', 'detail': requeue_detail},
                },
                outcome=job_attempts.LOST, cause=lost_cause, ended_at=now,
            )
            to_restart.append(job)

        staged = [delivery for job in failed_jobs for delivery in _stage_webhooks(db, job, 'job.failed')]
        db.commit()
        for job in failed_jobs:
            logger.warning('Stopping job %s: %s', job.id, job.error_message)
        webhook_tasks.enqueue_deliveries(staged)
        for job in failed_jobs:
            # A job of an admin re-ingest: let the run finalize it.
            reingest.nudge_for_job(job)
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()

    for job in to_restart:
        redispatch_job(job)
        logger.warning('Requeued job %s after its worker stopped heartbeating', job.id)

    return len(to_restart)


def reap_stale_import_runs() -> int:
    """Re-send the task message for import runs whose worker died or whose
    continuation/creation message was lost -- the ImportRun counterpart of
    reap_stale_running_jobs, run from the same places (worker start, every
    publication tick).

    A stale 'running' run (updated_at older than import_stale_run_seconds,
    i.e. no chunk heartbeat) is replayed with its PREVIOUS chunk_seq so
    import_confluence's stale-lease reclaim resumes it from the persisted
    frontier; a stale 'pending' run (creation message lost) is replayed with
    its current seq through the normal claim path. Both are idempotent: a
    run that is merely queued behind a backlog, or alive after all, makes
    the replay a no-op -- which is also why this function never counts or
    fails anything: a lost worker is only ever OBSERVED by the reclaim in
    import_confluence, and that is where import_max_recoveries applies.

    The only write is `requeued_at` in ImportRun.state (so a replay already
    in flight gets the full stale window before the next one), done WITHOUT
    touching updated_at -- a refreshed updated_at would make the run look
    alive and defeat the very reclaim this schedules -- and guarded on the
    row being exactly what was read (updated_at, chunk_seq, status): a
    slow-but-alive worker committing in between keeps its newer state, and
    a concurrent reaper (worker start vs. tick) skips the run.
    """
    db = SessionLocal()
    to_requeue: list[tuple[str, int]] = []
    now = datetime.now(timezone.utc)
    stale_cutoff = now - timedelta(seconds=settings.import_stale_run_seconds)
    try:
        stale_runs = db.scalars(
            select(ImportRun)
            .where(ImportRun.status.in_([ImportRunStatus.PENDING, ImportRunStatus.RUNNING]))
            .where(ImportRun.updated_at < stale_cutoff)
            .order_by(ImportRun.updated_at)
            .limit(100)
        ).all()
        for run in stale_runs:
            state = dict(run.state) if isinstance(run.state, dict) else {}
            requeued_at = _parse_iso(state.get('requeued_at'))
            if requeued_at is not None and requeued_at >= stale_cutoff:
                continue  # replay already in flight, give it the full stale window
            claimed = db.execute(
                update(ImportRun)
                .where(ImportRun.id == run.id)
                .where(ImportRun.updated_at == run.updated_at)
                .where(ImportRun.chunk_seq == run.chunk_seq)
                .where(ImportRun.status == run.status)
                .values(state={**state, 'requeued_at': now.isoformat()}, updated_at=run.updated_at)
            )
            if not claimed.rowcount:
                continue  # the row moved under us: a live worker or another reaper owns it
            replay_seq = run.chunk_seq if run.status == ImportRunStatus.PENDING else run.chunk_seq - 1
            to_requeue.append((run.id, replay_seq))
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()

    for run_id, replay_seq in to_requeue:
        # By name so this module keeps zero imports from import_tasks at call
        # time; running runs replay with the PREVIOUS seq (reclaim path),
        # pending runs with their current seq (normal claim path).
        celery_app.send_task('import_confluence', args=[run_id, replay_seq])
        logger.warning('Requeued stale import run %s at chunk_seq %s', run_id, replay_seq)
    return len(to_requeue)


def _dispatch_args(job: Job) -> tuple:
    info = job.processing_info if isinstance(job.processing_info, dict) else {}
    job_settings = info.get('settings') if isinstance(info.get('settings'), dict) else {}

    def text(key: str) -> str | None:
        value = job_settings.get(key)
        return value if isinstance(value, str) else None

    # settings.profile_id holds the user-facing selection, which may be
    # 'vl:<connection_id>'; the task needs the real pipeline id.
    return (job.id, effective_pipeline_profile_id(text('profile_id')), text('mode'), text('email'), text('department'))


def enqueue_process_job(
    job_id: str, profile_id: str | None, mode: str | None, email: str | None, department: str | None,
    *, interactive: bool = False,
) -> None:
    """Sends process_job. `interactive`: someone is waiting for this
    one job -- it goes to the interactive OCR lane instead of the bulk lane,
    so it never waits behind a collection start."""
    args = (job_id, profile_id, mode, email, department)
    if interactive:
        process_job.apply_async(args=args, queue=OCR_INTERACTIVE_QUEUE)
    else:
        process_job.delay(*args)




def redispatch_job(job: Job) -> None:
    """Sends process_job for a job that is PENDING again, with the arguments
    its settings hold: reaper, startup recovery, the PENDING
    sweep and restart-pending all go through here. A duplicate send is
    harmless: the claim turns it into a no-op. The job goes back to
    the lane of its last send (job_attempts.lane_is_interactive)."""
    enqueue_process_job(
        *_dispatch_args(job), interactive=job_attempts.lane_is_interactive(job.processing_info, OCR_INTERACTIVE_QUEUE),
    )


# A PENDING job whose message was sent ('queued'/'requeued') but that
# nobody claimed: its message was lost (Redis restarted without persistence,
# a failed send after the commit). Re-sent once the OCR queue is empty and
# the job has waited _PENDING_LOST_AFTER, or after _PENDING_LOST_HARD in any
# case (a long backlog, or Redis unreachable for the queue length).
_PENDING_LOST_AFTER = timedelta(seconds=600)
_PENDING_LOST_HARD = timedelta(seconds=7200)


def _ocr_queue_length() -> int | None:
    """Messages waiting on both OCR lanes; None if Redis does not
    answer within 2 s."""
    try:
        client = Redis.from_url(settings.redis_url, socket_timeout=2, socket_connect_timeout=2)
        return int(client.llen(OCR_QUEUE)) + int(client.llen(OCR_INTERACTIVE_QUEUE))
    except Exception:
        logger.warning('PENDING sweep: OCR queue length unknown (Redis unreachable); only very old jobs are re-sent')
        return None


def requeue_lost_pending_jobs() -> int:
    """Re-sends process_job for dispatched PENDING jobs whose message was
    lost (see _PENDING_LOST_AFTER). Runs in the publication tick. Each send
    restarts the job's wait (updated_at), so a job is re-sent at most once
    per window; jobs waiting for a manual start carry no marker and are
    never touched."""
    now = datetime.now(timezone.utc)
    backlog = _ocr_queue_length()
    cutoff = now - (_PENDING_LOST_AFTER if backlog == 0 else _PENDING_LOST_HARD)
    db = SessionLocal()
    try:
        jobs = db.scalars(
            select(Job)
            .where(Job.status == JobStatus.PENDING)
            .where(Job.updated_at < cutoff)
            .where(Job.processing_info[('execution', 'status')].as_string().in_(job_attempts.SWEEP_STATES))
            .order_by(Job.updated_at)
            .limit(100)
            .with_for_update(skip_locked=True)
        ).all()
        for job in jobs:
            job.updated_at = now
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
    unsent: list[str] = []
    for job in jobs:
        try:
            redispatch_job(job)
        except Exception:
            logger.exception('PENDING sweep could not re-send job %s; trying again next tick', job.id)
            unsent.append(job.id)
            continue
        logger.warning('Re-sent PENDING job %s: its queue message was lost', job.id)
    if unsent:
        # Give the unsent ones their wait back, so the next tick retries them.
        with SessionLocal() as db:
            db.execute(
                update(Job).where(Job.id.in_(unsent), Job.status == JobStatus.PENDING)
                .values(updated_at=cutoff).execution_options(synchronize_session=False)
            )
            db.commit()
    return len(jobs) - len(unsent)


def _parse_iso(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def requeue_running_jobs_after_restart() -> int:
    """Startup recovery: lost RUNNING jobs, stale import runs and stranded
    attachment children.

    This makes processing resilient across worker restarts and hard kills.
    The lost-job and stale-import-run parts also run periodically
    (reap_stale_running_jobs / reap_stale_import_runs on the publication
    tick).
    """
    db = SessionLocal()
    stranded_pending_children: list[Job] = []
    stale_run_cutoff = datetime.now(timezone.utc) - timedelta(seconds=settings.import_stale_run_seconds)
    try:
        # SH-04: PENDING attachment-OCR children of a run that already
        # finished (FINISHED/FAILED/CANCELLED) -- _finalize_run's backstop
        # re-send may have failed for these, or never reached them. Gated by
        # the same staleness cutoff as the import-run reaper so a child
        # just committed by a still-in-progress run isn't double-sent.
        terminal_pending_jobs = db.scalars(
            select(Job)
            .join(ImportRun, ImportRun.id == Job.import_run_id)
            .where(Job.status == JobStatus.PENDING)
            .where(Job.updated_at < stale_run_cutoff)
            .where(ImportRun.status.in_([
                ImportRunStatus.FINISHED, ImportRunStatus.FAILED, ImportRunStatus.CANCELLED,
            ]))
        ).all()
        stranded_pending_children.extend(terminal_pending_jobs)

        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()

    restarted_jobs = reap_stale_running_jobs()
    restarted_runs = reap_stale_import_runs()

    for job in stranded_pending_children:
        # SH-04: still PENDING, so the normal PENDING->RUNNING claim in
        # process_job makes a duplicate send (e.g. a concurrent late
        # _finalize_run backstop) a no-op -- same idempotency as to_restart.
        redispatch_job(job)
        logger.warning('Requeued stranded PENDING child job %s of a terminal import run', job.id)

    return restarted_jobs + restarted_runs + len(stranded_pending_children)


def _log_schema_lag() -> None:
    db = SessionLocal()
    try:
        lag = schema_guard.schema_lag(db)
    finally:
        db.close()
    if lag is not None:
        logger.error(
            'Database schema %s is behind this worker (expects %s): documents wait until the ingest backend '
            'of the same release has started and migrated. Check its rollout.', lag[0], lag[1],
        )


@worker_ready.connect
def _recover_jobs_on_worker_ready(sender=None, **kwargs) -> None:  # pragma: no cover
    lock_client: Redis | None = None
    lock_token: str | None = None
    try:
        _log_schema_lag()
        lock_client, lock_token = _try_acquire_recovery_lock()
        if not lock_client:
            logger.info('Skipping startup recovery; another worker instance is handling it.')
            return
        restarted = requeue_running_jobs_after_restart()
        if restarted:
            logger.warning('Recovered %s RUNNING job(s) after worker restart', restarted)
    except Exception as exc:
        logger.exception('Failed to recover RUNNING jobs after worker restart: %s', exc)
    finally:
        _release_recovery_lock(lock_client, lock_token)
        # The prefork master needs the database only for this recovery; give
        # its connection back instead of holding it idle for the pod's
        # lifetime (every pod counts against max_connections).
        engine.dispose()

    # Kickstart the confluence-refresh self-re-enqueue chain (see
    # app/workers/refresh_tasks.py's module docstring for the full design).
    # Deliberately NOT gated on the recovery lock above -- that one is a
    # one-shot startup action and releases (or expires) in seconds, whereas
    # the refresh chain must be revived by ANY future restart if it ever
    # died. confluence_refresh_tick is itself the single source of truth for
    # whether a chain is already alive (its own long-lived NX lock, checked
    # on every call including this token-less kickstart), so a redundant
    # send from a simultaneous multi-replica startup is a harmless no-op.
    try:
        celery_app.send_task('confluence_refresh_tick', args=[None])
    except Exception:
        logger.exception('Failed to kickstart the confluence-refresh tick chain')

    # Kickstart the session-cleanup self-re-enqueue chain (see
    # app/workers/session_cleanup_tasks.py's module docstring) -- same
    # not-gated-on-the-recovery-lock reasoning as the confluence-refresh
    # kickstart above: session_cleanup_tick owns its own long-lived NX lock
    # and is itself the single source of truth for whether a chain is
    # already alive, so a redundant send here is a harmless no-op.
    try:
        celery_app.send_task('session_cleanup_tick', args=[None])
    except Exception:
        logger.exception('Failed to kickstart the session-cleanup tick chain')

    # Publication outbox reconciler: the release row is committed before any
    # queue trigger, so a lost queue message is recovered by this chain.
    try:
        celery_app.send_task('publication_tick', args=[None])
    except Exception:
        logger.exception('Failed to kickstart the publication tick chain')

    # Document freshness chains (app/workers/freshness_tasks.py): due
    # reviews and topic-subscription notifications. Same self-locking,
    # not-gated-on-the-recovery-lock reasoning as session_cleanup_tick.
    for tick_name in ('document_review_tick', 'change_notification_tick'):
        try:
            celery_app.send_task(tick_name, args=[None])
        except Exception:
            logger.exception('Failed to kickstart the %s chain', tick_name)


def _wait_for_schema(task, job_id: str) -> None:
    """Leaves the job PENDING and retries later while the database lacks
    this worker's newest migration (see app/workers/schema_guard.py) --
    before the claim, so neither the job's status nor its recovery_count
    changes. Raises celery's Retry in that case."""
    db = SessionLocal()
    try:
        lag = schema_guard.schema_lag(db)
        if lag is None:
            return
        schema_guard.note_waiting(db, job_id, *lag)
    finally:
        db.close()
    applied, expected = lag
    logger.warning(
        'Job %s waits for database migration %s (database is at %s); retrying in %ss',
        job_id, expected, applied, schema_guard.WAIT_SECONDS,
    )
    raise task.retry(countdown=schema_guard.WAIT_SECONDS)


def _run_bounded(fn, timeout: float = 5, what: str = 'Worker-loss bookkeeping') -> bool:
    """Runs fn for code in the Celery master (pool timeout handler,
    failure callbacks, the tick watchdog). The master's event loop must
    never hang on a stuck database or broker, so fn runs in a daemon thread
    that is waited for at most `timeout` seconds; an unfinished thread is
    left behind. Errors are logged, never raised. Returns whether fn
    finished in time."""
    def target() -> None:
        try:
            fn()
        except Exception:
            logger.exception('%s in the Celery master failed', what)

    thread = threading.Thread(target=target, name='weave-master-bookkeeping', daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        logger.warning('%s still running after %s s; the master goes on without it', what, timeout)
        return False
    return True


# The five self-re-enqueuing tick chains, each with the Redis lock
# its live chain renews every tick (TTL three ticks, at least 60 s: tick_lock.lock_ttl).
# worker_ready kickstarts them once per worker start; a chain lost later
# (Redis restarted without persistence, its message dropped on a broker
# loss -- Celery drops reserved countdown messages then and Redis gives
# them back only after the visibility timeout) used to stay dead until the
# next worker restart, and with it the reapers and the PENDING sweep.
_TICK_WATCHDOG_SECONDS = 120
_TICK_WATCHDOG_TIMEOUT_SECONDS = 5
_TICK_WATCHDOG_BUSY = threading.Lock()
_TICK_WATCHDOG_SOCKET_OPTIONS = {'socket_timeout': 2, 'socket_connect_timeout': 2}


def _tick_chains() -> list[tuple[str, str]]:
    from app.workers import freshness_tasks, publication_tasks, refresh_tasks, session_cleanup_tasks

    return [
        (publication_tasks.TICK_TASK_NAME, publication_tasks._LOCK_KEY),
        (refresh_tasks.TICK_TASK_NAME, refresh_tasks._REFRESH_LOCK_KEY),
        (session_cleanup_tasks.TICK_TASK_NAME, session_cleanup_tasks._CLEANUP_LOCK_KEY),
        *freshness_tasks._LOCK_KEYS.items(),
    ]


def kickstart_dead_tick_chains() -> list[str]:
    """Sends a token-less tick (the worker_ready kickstart) for every chain
    whose lock is missing; returns their names. All locks are read in one
    roundtrip on a client with 2 s socket timeouts, and the ticks go out
    over their own broker connection with the same timeouts (the app's
    pooled connections have none: a publish on a dead one would wait
    forever). A redundant kickstart is a no-op: the tick stands down while
    another chain holds the lock, and of two token-less ticks only one wins
    the lock. Never raises."""
    chains = _tick_chains()
    try:
        client = Redis.from_url(settings.redis_url, socket_timeout=2, socket_connect_timeout=2)
        pipe = client.pipeline(transaction=False)
        for _, key in chains:
            pipe.exists(key)
        alive = pipe.execute()
    except Exception:
        logger.warning('tick watchdog: Redis unreachable, checking again in %s s', _TICK_WATCHDOG_SECONDS, exc_info=True)
        return []
    dead = [name for (name, _), present in zip(chains, alive) if not present]
    if not dead:
        return []
    started = []
    try:
        with celery_app.connection_for_write(
            transport_options={**celery_app.conf.broker_transport_options, **_TICK_WATCHDOG_SOCKET_OPTIONS},
        ) as connection:
            for name in dead:
                try:
                    celery_app.send_task(name, args=[None], connection=connection)
                    started.append(name)
                except Exception:
                    logger.exception('tick watchdog: failed to kickstart %s', name)
    except Exception:
        logger.exception('tick watchdog: no broker connection for the kickstart')
    if started:
        # Usually a lost chain; a tick running later than its lock's TTL
        # (backed-up default queue) looks the same and stands down.
        logger.warning('tick watchdog: no live lock, kickstarted: %s', ', '.join(started))
    return started


def _watch_tick_chains() -> None:
    """Timer callback in the worker's master: bounded by
    _TICK_WATCHDOG_TIMEOUT_SECONDS, and skipped while an earlier check is
    still stuck."""
    def check() -> None:
        if not _TICK_WATCHDOG_BUSY.acquire(blocking=False):
            return
        try:
            kickstart_dead_tick_chains()
        finally:
            _TICK_WATCHDOG_BUSY.release()

    _run_bounded(check, timeout=_TICK_WATCHDOG_TIMEOUT_SECONDS, what='Tick watchdog')


class TickWatchdog(bootsteps.StartStopStep):
    """Worker bootstep: every _TICK_WATCHDOG_SECONDS on the worker's timer,
    restart the tick chains without a live lock (kickstart_dead_tick_chains).
    Runs in every worker pod; redundant kickstarts are no-ops."""

    requires = {'celery.worker.components:Timer'}

    def __init__(self, worker, **kwargs) -> None:
        super().__init__(worker, **kwargs)
        self.tref = None

    def start(self, worker) -> None:
        self.tref = worker.timer.call_repeatedly(_TICK_WATCHDOG_SECONDS, _watch_tick_chains, priority=10)

    def stop(self, worker) -> None:
        if self.tref is not None:
            self.tref.cancel()
            self.tref = None


celery_app.steps['worker'].add(TickWatchdog)


_master_engine = None


def _master_session():
    """Session for the rare writes from the Celery master. NullPool: no
    connection stays open in the master (the connection budget counts the
    master with its log mirror only), and a fork of a pool child inherits
    no socket. Short connect, statement and lock timeouts on PostgreSQL keep
    _run_bounded's thread from waiting long."""
    global _master_engine
    if _master_engine is None:
        _master_engine = create_engine(
            settings.database_url, future=True, hide_parameters=True, poolclass=NullPool,
            connect_args=bounded_connect_args(settings.database_url, 4000),
        )
    return sessionmaker(bind=_master_engine, autoflush=False, autocommit=False, expire_on_commit=False)()


def _record_worker_loss(
    job_id: str,
    task_id: str | None,
    *,
    cause: str,
    fail: bool,
    detail: str,
    signal: str | None = None,
) -> None:
    """Called from the Celery master when a process_job child failed for
    good: a hard time limit (billiard runs the hook BEFORE it kills the
    child, so the child and its heartbeat are still alive here) or a child
    that died (killed, crashed). Closes that delivery's attempt as lost with
    `cause` and, with fail, ends the job FAILED right away instead of leaving
    it to the reaper (a hard time limit would only hit again).

    Fenced: only a RUNNING job whose current claim still belongs to an open
    attempt of this delivery (task id) on this host. A job another worker
    reclaimed meanwhile, or one that already ended, is left alone. Taking
    claim_token away also fences out the still-living child of a hard
    limit: its heartbeat and result write match on the token, so any write
    of the child to the job must go through _owns_claim / the token."""
    host = log_capture._WORKER_NAME
    staged: list = []
    with _master_session() as db:
        job = db.scalar(select(Job).where(Job.id == job_id).with_for_update())
        if job is None or job.status != JobStatus.RUNNING or not job.claim_token:
            return
        info = job.processing_info if isinstance(job.processing_info, dict) else {}
        attempt = job_attempts.running_attempt(info, task_id=task_id, host=host)
        claim = attempt.get('claim') if attempt else None
        if not isinstance(claim, str) or not claim or not job.claim_token.startswith(claim):
            return
        now = datetime.now(timezone.utc)
        info = job_attempts.close_attempt(
            info, outcome=job_attempts.LOST, cause=cause, ended_at=now, token=job.claim_token,
            extra={'signal': signal} if signal else None,
        )
        # The child is gone, not drained: a drain mark from a warm shutdown
        # must not turn this loss into an uncounted one.
        job.drained_at = None
        if fail:
            recoveries = job.recovery_count
            job.status = JobStatus.FAILED
            job.error_message = detail
            job.recovery_count = 0
            job.claim_token = None
            info = {**info, 'execution': _terminal_execution(info, 'failed', recoveries, error=detail, failure_kind=cause)}
        job.processing_info = info
        if fail:
            staged = _stage_webhooks(db, job, 'job.failed')
        db.commit()
        if fail:
            webhook_tasks.enqueue_deliveries(staged)
            reingest.nudge_for_job(job)
    if fail:
        logger.error('Job %s failed in its worker: %s', job_id, detail)
    else:
        logger.warning('Worker of job %s died (%s); the job is requeued once its message returns or its heartbeat is stale', job_id, signal or cause)


def _max_drains() -> int:
    """Drained losses in attempts after which the reaper stops a job (
    more than 2 x job_max_recoveries, at least 2). A drain is no crash, so
    JOB_MAX_RECOVERIES=0 (fail on the first crash) must not fail a job on
    its first rollout either. attempts_kept() keeps at least that many
    entries."""
    return 2 * max(1, int(settings.job_max_recoveries))


def _mark_draining_jobs(deliveries: list[tuple[str, str | None]]) -> None:
    """Stamps drained_at on the RUNNING jobs of these (job_id, task_id)
    deliveries whose open attempt is still this host's: a job another worker
    reclaimed meanwhile is left alone. Only this column is written: the
    master runs beside living children and must never write their
    processing_info (lost update); it is only read here."""
    if not deliveries:
        return
    host = log_capture._WORKER_NAME
    task_ids = dict(deliveries)
    now = datetime.now(timezone.utc)
    marked: list[str] = []
    with _master_session() as db:
        rows = db.execute(
            select(Job.id, Job.processing_info)
            .where(Job.id.in_(list(task_ids)), Job.status == JobStatus.RUNNING)
            .with_for_update()
        ).all()
        for job_id, info in rows:
            if job_attempts.running_attempt(info, task_id=task_ids[job_id], host=host) is not None:
                marked.append(job_id)
        if marked:
            db.execute(
                update(Job)
                .where(Job.id.in_(marked), Job.status == JobStatus.RUNNING)
                .values(drained_at=now)
                .execution_options(synchronize_session=False)
            )
        db.commit()
    if marked:
        logger.warning('Warm shutdown: marked %s running job(s) as draining: %s', len(marked), ', '.join(sorted(marked)))


@worker_shutting_down.connect
def _mark_draining_jobs_on_warm_shutdown(sender=None, sig=None, how=None, exitcode=None, **kwargs) -> None:
    """A warm shutdown lets running tasks finish within the grace; a
    process_job that does not finish is lost to the rollout, not to a crash.
    Mark those jobs so the reaper does not count them. A cold shutdown is a
    hard stop and stays a loss. Reads celery.worker.state at call time."""
    if how != 'Warm':
        return
    deliveries = sorted({
        (request.args[0], getattr(request, 'id', None))
        for request in list(worker_state.active_requests)
        if getattr(request, 'name', None) == 'process_job'
        and request.args and isinstance(request.args[0], str)
    })
    if deliveries:
        _run_bounded(lambda: _mark_draining_jobs(deliveries))


_SIGNAL_IN_MESSAGE = re.compile(r'signal \d+ \((SIG[A-Z0-9]+)\)')


class JobRequest(Request):
    """Request class of process_job: its hooks run in the Celery master
    (celery.worker.request.Request, Celery 5.7) once the child can no longer
    report for itself. Everything they write goes through _run_bounded."""

    def _job_id(self) -> str | None:
        args = self.args or ()
        job_id = args[0] if args else (self.kwargs or {}).get('job_id')
        return job_id if isinstance(job_id, str) and job_id else None

    def on_timeout(self, soft, timeout):
        # Celery skips the failure handling of a hard limit during a cold
        # shutdown (state.should_terminate); so does this.
        job_id = self._job_id()
        if not soft and job_id and not worker_state.should_terminate:
            _run_bounded(lambda: _record_worker_loss(
                job_id, self.id, cause=job_attempts.CAUSE_HARD_TIME_LIMIT, fail=True,
                detail=f'Hard time limit ({timeout} s) exceeded: the conversion was killed.',
            ))
        return super().on_timeout(soft, timeout)

    def on_failure(self, exc_info, send_failed_event=True, return_ok=False):
        exc = getattr(exc_info, 'exception', None)
        if isinstance(exc, ExceptionWithTraceback):
            exc = exc.exc
        job_id = self._job_id()
        # A SystemExit of a child Celery itself killed (revoke, cancel on a
        # lost connection) is not a crash; Celery redelivers that message.
        killed_on_purpose = self._already_cancelled or self._already_revoked
        if job_id and isinstance(exc, (WorkerLostError, SystemExit)) and not killed_on_purpose:
            match = _SIGNAL_IN_MESSAGE.search(str(exc))
            signal = match.group(1) if match else None
            _run_bounded(lambda: _record_worker_loss(
                job_id, self.id, cause=job_attempts.CAUSE_WORKER_DIED, fail=False,
                detail=str(exc)[:300], signal=signal,
            ))
        return super().on_failure(exc_info, send_failed_event=send_failed_event, return_ok=return_ok)


@celery_app.task(name='process_job', bind=True, acks_late=True, reject_on_worker_lost=True, max_retries=None, Request=JobRequest)
def process_job(
    self,
    job_id: str,
    profile_id: str | None = None,
    mode: str | None = None,
    email: str | None = None,
    department: str | None = None,
) -> None:
    _wait_for_schema(self, job_id)
    db = SessionLocal()
    token: str | None = None
    heartbeat: _Heartbeat | None = None
    task_dir: Path | None = None
    try:
        now = datetime.now(timezone.utc)
        # Claim a PENDING job, or reclaim a RUNNING one whose worker stopped
        # heartbeating (lost worker, redelivered message). A live job's fresh
        # heartbeat turns every duplicate delivery into a no-op. The fresh
        # claim_token fences any older attempt out of the result write.
        new_token = str(uuid.uuid4())
        # The drain mark of the attempt this claim may take over, read under
        # the row lock and cleared by the claim itself.
        was_drained = db.scalar(
            select(Job.drained_at.is_not(None)).where(Job.id == job_id).with_for_update()
        )
        claimed = db.execute(
            update(Job)
            .where(Job.id == job_id)
            .where(or_(
                Job.status == JobStatus.PENDING,
                and_(Job.status == JobStatus.RUNNING, _job_last_seen() < _job_stale_cutoff(now)),
            ))
            .values(
                status=JobStatus.RUNNING,
                error_message=None,
                updated_at=now,
                heartbeat_at=now,
                claim_token=new_token,
                drained_at=None,
                # A reclaim counts as a recovery unless the job was drained;
                # the CASE sees drained_at before this UPDATE.
                recovery_count=case(
                    (and_(Job.status == JobStatus.RUNNING, Job.drained_at.is_(None)), Job.recovery_count + 1),
                    else_=Job.recovery_count,
                ),
            )
        )

        if not claimed.rowcount:
            return

        db.commit()
        token = new_token
        heartbeat = _Heartbeat(job_id, token)
        heartbeat.start()
        job = db.get(Job, job_id)
        if job is None or not _still_owned(db, job, job_id, token):
            return
        # Own commit: the exception path rolls back, and the attempt must
        # survive a failure before the next commit.
        job.processing_info = job_attempts.open_attempt(
            job.processing_info,
            token=token,
            host=log_capture._WORKER_NAME,
            task_id=self.request.id,
            queue=(self.request.delivery_info or {}).get('routing_key'),
            queued_at=enqueued_at(self.request),
            started_at=now,
            taken_over_cause=job_attempts.CAUSE_DRAINED if was_drained else job_attempts.CAUSE_RECLAIMED,
        )
        db.commit()

        # Normalised here as well as at every dispatch site: a message that
        # still carries the 'vl:<connection_id>' form (an older sender, a
        # message queued before an upgrade) must run the real VL pipeline,
        # not fall back to the default OCR profile.
        effective_profile_id = effective_pipeline_profile_id(profile_id)

        # Do not auto-downgrade the profile after repeated worker loss (the
        # usual cause is the OOM killer on a heavy profile). Mark the job
        # failed with guidance so users can explicitly retry with a lower
        # profile; a single lost attempt is simply retried.
        if job.recovery_count >= _PROFILE_DOWNGRADE_AFTER_RECOVERIES and isinstance(profile_id, str):
            suggested = _LOWER_PROFILE_RETRY_MAP.get(profile_id)
            if suggested and suggested != profile_id:
                if not _still_owned(db, job, job_id, token):
                    return
                last = job_attempts.describe_loss(job_attempts.last_loss(job.processing_info))
                warning_detail = (
                    f'Worker-loss redelivery detected for profile {profile_id}'
                    + (f' (last loss: {last})' if last else '')
                    + f'. Automatic fallback is disabled. Retry manually with lower profile {suggested}.'
                )
                job.status = JobStatus.FAILED
                job.error_message = warning_detail
                existing = job.processing_info if isinstance(job.processing_info, dict) else {}
                settings = existing.get('settings') if isinstance(existing.get('settings'), dict) else {}
                runtime = existing.get('runtime') if isinstance(existing.get('runtime'), dict) else {}
                job.processing_info = {
                    **existing,
                    'settings': {
                        **settings,
                        'requested_profile_id': profile_id,
                        'profile_id': profile_id,
                    },
                    'runtime': runtime,
                    'execution': _terminal_execution(
                        existing, 'failed', job.recovery_count,
                        warning=warning_detail,
                        error=warning_detail,
                        suggested_profile_id=suggested,
                        profile_id=profile_id,
                    ),
                }
                job.processing_info = job_attempts.close_attempt(
                    job.processing_info, outcome='stopped', ended_at=now, token=token,
                )
                job.recovery_count = 0
                staged = _stage_webhooks(db, job, 'job.failed')
                db.commit()
                logger.warning('Stopping redelivered job %s for manual retry: %s -> %s', job_id, profile_id, suggested)
                webhook_tasks.enqueue_deliveries(staged)
                reingest.nudge_for_job(job)
                return

        runtime = get_paddle_settings()
        capability = get_runtime_capability()
        # Fence: from here to the RUNNING commit (and the VL-unavailable
        # stop) this session holds the row lock and writes the current row.
        if not _still_owned(db, job, job_id, token):
            return
        existing_info = job.processing_info if isinstance(job.processing_info, dict) else {}
        existing_settings = existing_info.get('settings') if isinstance(existing_info.get('settings'), dict) else {}

        # Jobs created with a 'vl:<connection_id>' profile (uploads, restarts,
        # imports, portal comparison variants -- see paddle_service.
        # resolve_profile_selection / vl_settings_for_worker) stamp
        # vl_connection_id into settings at creation time; every other job
        # leaves it unset and vl_override stays None, which is a no-op for
        # every non-openai_vision profile and byte-identical to the
        # env-based openai_vision path when it IS the profile.
        vl_connection_id = existing_settings.get('vl_connection_id') if isinstance(existing_settings, dict) else None
        vl_override: dict[str, str] | None = None
        if vl_connection_id:
            vl_conn = db.get(VlConnection, vl_connection_id)
            if vl_conn is None or not vl_conn.enabled:
                job.status = JobStatus.FAILED
                job.error_message = 'VL connection is no longer available'
                job.processing_info = job_attempts.close_attempt(
                    {
                        **job.processing_info,
                        'execution': _terminal_execution(
                            job.processing_info, 'failed', job.recovery_count, error=job.error_message,
                        ),
                    },
                    outcome='failed', ended_at=datetime.now(timezone.utc), token=token,
                )
                job.recovery_count = 0
                staged = _stage_webhooks(db, job, 'job.failed')
                db.commit()
                webhook_tasks.enqueue_deliveries(staged)
                return
            vl_override = {
                'base_url': vl_conn.base_url,
                'api_key': security.decrypt_vl_api_key(vl_conn.api_key_encrypted),
                'model': vl_conn.model,
                'system_prompt': vl_conn.system_prompt,
                # Used by paddle_service to label user-facing error messages
                # (job.error_message, benchmark report/export) instead of the
                # admin-configured base_url -- see
                # paddle_service._call_vision_chat_api's docstring.
                'name': vl_conn.name,
            }

        # Dispatch sites translate a 'vl:<connection_id>' selection into the
        # real pipeline id (effective_pipeline_profile_id), and
        # effective_profile_id above normalises any message that still carries
        # the vl: form. The vl: selection recorded in settings at creation
        # time is the job's user-facing profile identity (jobs table, detail page, restart's
        # previous_profile_id audit) and must survive the RUNNING transition —
        # vl_override resolution reads settings.vl_connection_id either way.
        existing_profile = (
            existing_settings.get('profile_id')
            if isinstance(existing_settings.get('profile_id'), str)
            else None
        )
        keep_vl_identity = bool(existing_profile) and existing_profile.startswith('vl:')

        execution_payload = {'status': 'running', 'started_at': now.isoformat()}
        job.processing_info = {
            'settings': {
                **existing_settings,
                'default_profile': runtime.get('default_profile'),
                'requested_profile_id': existing_profile if keep_vl_identity else profile_id,
                'profile_id': existing_profile if keep_vl_identity else effective_profile_id,
                'timeout_seconds': runtime.get('timeout_seconds'),
                'mode': mode,
                'email': email,
                'department': department,
            },
            'runtime': capability,
            'execution': execution_payload,
            # Provenance, not a result: when the document was originally
            # uploaded (a new version of it shares the upload), cited as
            # uploaded_at in its release.
            **(
                {'source_uploaded_at': existing_info['source_uploaded_at']}
                if isinstance(existing_info.get('source_uploaded_at'), str) else {}
            ),
            # The attempt history outlives every rebuild.
            'attempts': job_attempts.attempts(existing_info),
        }
        db.commit()

        task_dir = _new_task_dir()
        upload_path = _materialize_upload(db, job, task_dir)

        # Enrich the frontmatter metadata with everything the DB already
        # knows about this job -- job identity/version/hash/lineage plus the
        # uploader's identity -- so _build_rag_frontmatter can render it
        # without paddle_service needing its own DB access. profile_id and
        # engine are deliberately NOT set here: only paddle_service knows
        # which pipeline/fallback actually ran for this conversion.
        # The 'team' stamp is the owner's primary team ID, never its name
        #Retrieval compares it to the ids of the asking user.
        owner_username: str | None = None
        owner_team_id: str | None = None
        if job.owner_id:
            owner = db.get(User, job.owner_id)
            if owner is not None:
                owner_username = owner.username
                owner_team_id = owner.team_id
        else:
            owner_username = identity_names(db, [job.technical_identity_id]).get(job.technical_identity_id)

        # Collection identity (see app/api/routes.py's upload_document_to_
        # collection/start_collection_processing, which stamp both into
        # processing_info.settings) -- only set when the job actually belongs
        # to a collection, so _build_rag_frontmatter's 'collection'/
        # 'collection_name' fields stay absent for ordinary single uploads.
        collection_slug = existing_settings.get('collection_slug')
        collection_name = existing_settings.get('collection_name')

        metadata = {
            'mode': mode or 'single',
            'email': email or '',
            'department': department or '',
            'job_id': job.id,
            'original_filename': job.original_filename,
            'document_version': job.document_version,
            'content_sha256': job.content_sha256,
            'previous_job_id': job.previous_job_id,
            'uploaded_by': owner_username,
            'team': owner_team_id,
            'tags': sorted(tag.name for tag in job.tags),
            'collection_slug': collection_slug if isinstance(collection_slug, str) else None,
            'collection_name': collection_name if isinstance(collection_name, str) else None,
        }
        # End the read transaction the lookups above opened: the conversion
        # can run for many minutes and must not hold a connection "idle in
        # transaction" (and its table locks, which would block migrations).
        db.commit()

        # Clean-up instructions for a .vtt transcript (POST /collections/
        # {id}/upload's transcript_instructions): resolve the LLM of
        # the knowledge space here, where there is a session, and hand paddle_service
        # the ready-to-use configuration. Without LLM access it fails
        # the job with load_refinement's message rather than silently
        # skipping what the uploader asked for.
        transcript_instructions = existing_settings.get('transcript_instructions')
        refinement = None
        if isinstance(transcript_instructions, str) and transcript_instructions.strip() and upload_path.suffix.lower() == '.vtt':
            refinement = transcript_refine.load_refinement(db, transcript_instructions.strip(), job)
            db.commit()

        _count_ocr_job_in_child()
        markdown, details = convert_to_markdown_with_details(
            str(upload_path),
            profile_id=effective_profile_id,
            vl_override=vl_override,
            metadata=metadata,
            transcript_refinement=refinement,
            # Stops between pages/chunks once the claim is gone.
            cancel_event=heartbeat.lost if heartbeat is not None else None,
        )
        details = _normalize_execution_page_count(details, upload_path)
        if not _owns_claim(db, job_id, token):
            db.rollback()
            logger.warning('Discarding result of job %s: another attempt has taken it over', job_id)
            return
        # _owns_claim locked the row; reread what the run recorded meanwhile
        # (the session still holds the copy from before the conversion).
        db.refresh(job, attribute_names=['processing_info'])

        finished_now = datetime.now(timezone.utc)
        job.status = JobStatus.FINISHED
        job.result_markdown = markdown
        existing = job.processing_info if isinstance(job.processing_info, dict) else {}
        job.processing_info = job_attempts.close_attempt(
            {
                **existing,
                'execution': _terminal_execution(
                    existing, 'finished', job.recovery_count, started=now, ended=finished_now,
                    **details, worker_memory=_worker_memory(),
                ),
            },
            outcome='fallback' if details.get('used_fallback') else 'finished',
            ended_at=finished_now,
            token=token,
        )
        job.error_message = None
        job.recovery_count = 0
        # document.processed (contracts/events/document.processed.md) rides
        # alongside job.finished -- same per-task opt-in, staged separately
        # so a failure in one never drops the other, and never fires for
        # job.failed. Both commit with FINISHED and are enqueued after it.
        staged = _stage_webhooks(db, job, 'job.finished', 'document.processed')
        db.commit()
        _after_result(db, job_id, 'webhook delivery', lambda: webhook_tasks.enqueue_deliveries(staged))
        # An attachment of an auto-approved import that finishes after its run.
        _after_result(db, job_id, 'auto-release', lambda: _auto_release(db, job))
        # A job of an admin re-ingest: let the run finalize it and start the next.
        _after_result(db, job_id, 're-ingest nudge', lambda: reingest.nudge_for_job(job))
    except Exception as exc:  # pragma: no cover
        db.rollback()
        # Only the attempt that still holds the claim may fail the job; a
        # failure before the claim, or after a takeover, leaves it alone.
        job = db.get(Job, job_id) if token is not None and _owns_claim(db, job_id, token) else None
        if job is None and isinstance(exc, ConversionCancelled):
            # Deleted, cancelled or taken over while converting -- the
            # heartbeat stopped the run; nothing to write.
            logger.info('Job %s: conversion cancelled, the job is no longer claimed by this worker', job_id)
        if job is not None:
            # The rollback above expires nothing when no transaction was
            # open (the conversion runs outside one): reread what the run
            # recorded, under the row lock _owns_claim took.
            db.refresh(job, attribute_names=['processing_info', 'status'])
            if job.status != JobStatus.RUNNING:
                logger.exception('Job %s failed after its result was committed', job_id)
                job = None
        if job is not None:
            failed_now = datetime.now(timezone.utc)
            error, failure_kind = _failure_reason(exc)
            job.status = JobStatus.FAILED
            recoveries = job.recovery_count
            job.recovery_count = 0
            job.error_message = error
            existing = job.processing_info if isinstance(job.processing_info, dict) else {}
            if not any(entry.get('claim') == token[:8] for entry in job_attempts.attempts(existing)):
                # Failed between the claim and the attempt's own commit: record
                # the attempt now (closing one it took over as reclaimed), so
                # it can be closed as failed below.
                existing = job_attempts.open_attempt(
                    existing,
                    token=token,
                    host=log_capture._WORKER_NAME,
                    task_id=self.request.id,
                    queue=(self.request.delivery_info or {}).get('routing_key'),
                    queued_at=enqueued_at(self.request),
                    started_at=now,
                )
            job.processing_info = job_attempts.close_attempt(
                {
                    **existing,
                    'execution': _terminal_execution(
                        existing, 'failed', recoveries, started=now, ended=failed_now,
                        error=error,
                        **({'failure_kind': failure_kind} if failure_kind else {}),
                        # How far a VL document got (vl_pages_done/_total, vl_failed_page),
                        # set on VlExtractionError and on a soft limit in the VL page loop.
                        **_vl_progress(exc),
                        worker_memory=_worker_memory(),
                    ),
                },
                outcome='failed', ended_at=failed_now, token=token,
            )
            staged = _stage_webhooks(db, job, 'job.failed')
            db.commit()
            webhook_tasks.enqueue_deliveries(staged)
            reingest.nudge_for_job(job)
    finally:
        if heartbeat is not None:
            heartbeat.stop()
        if task_dir is not None:
            shutil.rmtree(task_dir, ignore_errors=True)
        db.close()


# How many tasks this process has run (every task, the way billiard's
# max-tasks-per-child counts them) and how many of them converted a document.
# A prefork child starts with the master's zeros and counts its own; with
# the solo/threads pool the one process counts everything.
_TASKS_IN_CHILD = 0
_OCR_JOBS_IN_CHILD = 0
_PROC_STATUS = Path('/proc/self/status')


@task_prerun.connect(weak=False, dispatch_uid='weave_ingest_count_tasks_in_child')
def _count_task_in_child(**_kwargs) -> None:
    global _TASKS_IN_CHILD
    _TASKS_IN_CHILD += 1


def _count_ocr_job_in_child() -> None:
    global _OCR_JOBS_IN_CHILD
    _OCR_JOBS_IN_CHILD += 1


def _rss_mb() -> float | None:
    """Current resident set size of this process (VmRSS), None without
    /proc (macOS dev workers)."""
    try:
        for line in _PROC_STATUS.read_text().splitlines():
            if line.startswith('VmRSS:'):
                return round(int(line.split()[1]) / 1024, 1)
    except (OSError, ValueError, IndexError):
        return None
    return None


def _rss_peak_mb() -> float | None:
    """Peak resident set size of this process: ru_maxrss, the value
    billiard's max-memory-per-child compares (KiB on Linux, bytes on
    macOS)."""
    try:
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    except (OSError, ValueError):
        return None
    return round(peak / (1024 * 1024 if sys.platform == 'darwin' else 1024), 1)


def _worker_memory() -> dict:
    """execution.worker_memory of an OCR job's terminal write."""
    return {
        'rss_mb': _rss_mb(),
        'rss_peak_mb': _rss_peak_mb(),
        'tasks_in_child': _TASKS_IN_CHILD,
        'ocr_jobs_in_child': _OCR_JOBS_IN_CHILD,
    }


# Keys of a running execution that describe its state, not a measurement:
# a terminal write sets its own.
_EXECUTION_STATE_KEYS = frozenset({'status', 'detail', 'error', 'warning', 'started_at'})


def _terminal_execution(
    info: object,
    status: str,
    recoveries: int,
    *,
    started: datetime | None = None,
    ended: datetime | None = None,
    **fields,
) -> dict:
    """execution of a job's terminal write (success, failure, downgrade
    stop). Keeps what the running attempt recorded in execution while it ran
    (progress, timing, memory), adds the terminal fields and, as
    recoveries, how many lost attempts preceded this one -- recovery_count
    is reset to 0 by the same write."""
    current = info.get('execution') if isinstance(info, dict) else None
    carried = (
        {key: value for key, value in current.items() if key not in _EXECUTION_STATE_KEYS}
        if isinstance(current, dict) and current.get('status') == 'running' else {}
    )
    execution = {**carried, 'status': status, **fields}
    if started is not None and ended is not None:
        execution.update({
            'started_at': started.isoformat(),
            'finished_at': ended.isoformat(),
            'duration_seconds': round((ended - started).total_seconds(), 3),
        })
    execution['recoveries'] = int(recoveries or 0)
    return execution


def _vl_progress(exc: BaseException) -> dict[str, int]:
    progress = getattr(exc, 'progress', None)
    if not isinstance(progress, dict):
        return {}
    return {
        key: value for key, value in progress.items()
        if key.startswith('vl_') and isinstance(value, (int, dict))
    }


def _failure_reason(exc: BaseException) -> tuple[str, str | None]:
    """The message stored on a failed job and, where known, a machine-readable
    kind for it. str(SoftTimeLimitExceeded()) is just 'SoftTimeLimitExceeded()',
    which tells nobody what happened."""
    if isinstance(exc, SoftTimeLimitExceeded):
        return (
            f'Processing exceeded the time limit of {settings.celery_task_soft_time_limit_seconds} s '
            'and was stopped. Split the document or retry with a faster profile.',
            'soft_time_limit',
        )
    if isinstance(exc, VlExtractionError):
        return str(exc), exc.kind
    return str(exc), None


@inspect_command(name='weave_ocr_status')
def ocr_status(state) -> dict:
    consumer = state.consumer.task_consumer
    consumed = {queue.name for queue in consumer.queues} if consumer else set()
    return {
        'host': log_capture._WORKER_NAME,
        'serves_ocr': not consumed.isdisjoint((OCR_QUEUE, OCR_INTERACTIVE_QUEUE)),
        'paddle_available': is_paddle_available(),
    }


# The worker entrypoint is `celery -A app.workers.tasks`, so any task module
# must be imported from here to register with the app.
import app.workers.import_tasks  # noqa: E402,F401  (registers import_confluence)
import app.workers.refresh_tasks  # noqa: E402,F401  (registers confluence_refresh_tick)
import app.workers.session_cleanup_tasks  # noqa: E402,F401  (registers session_cleanup_tick)
import app.workers.publication_tasks  # noqa: E402,F401  (registers publication tasks)
import app.workers.reingest_tasks  # noqa: E402,F401  (registers reingest_advance)
import app.workers.freshness_tasks  # noqa: E402,F401  (registers document_review_tick, change_notification_tick)
# webhook_tasks (registers deliver_webhook) is already imported above (as
# `webhook_tasks`, module-object style) for the completion hooks' own use --
# no separate registration-only import needed here, unlike the three above.
