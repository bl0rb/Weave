"""Job ownership across several workers (app/workers/tasks.py): the claim
token, the heartbeat-based staleness rule, the fenced result write, the
lost-job reaper and the profile-downgrade stop after repeated worker loss.

The task body runs directly (not via `.delay`) against the shared sqlite test
database, with the OCR conversion stubbed out.
"""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.models.models import ImportRun, ImportRunStatus, Job, JobStatus
from app.workers import tasks
from conftest import TestingSessionLocal, stored_upload


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _stale() -> datetime:
    return _now() - timedelta(seconds=settings.job_stale_seconds + 10)


@pytest.fixture(autouse=True)
def _worker_env(monkeypatch, tmp_path):
    monkeypatch.setattr(tasks, 'SessionLocal', TestingSessionLocal)
    monkeypatch.setattr(settings, 'worker_tmp_dir', tmp_path / 'work')
    # Other modules leave RUNNING rows behind; the reaper would see them.
    with TestingSessionLocal() as db:
        db.query(Job).filter(Job.status == JobStatus.RUNNING).delete()
        db.commit()


@pytest.fixture
def events(monkeypatch) -> list[tuple[str, str]]:
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(
        tasks.webhook_tasks, 'stage_job_event', lambda db, job, event: sent.append((job.id, event)) or []
    )
    return sent


def _add_job(job_id: str, status: JobStatus, **fields) -> None:
    upload_object_id = stored_upload(b'%PDF-1.4 claim test')
    with TestingSessionLocal() as db:
        db.query(Job).filter(Job.id == job_id).delete()
        db.commit()  # release the write lock before stored_upload()
        db.add(Job(
            id=job_id,
            original_filename=f'{job_id}.pdf',
            upload_path=f'{job_id}.pdf',
            upload_object_id=upload_object_id,
            upload_mime_type='application/pdf',
            upload_size_bytes=19,
            status=status,
            processing_info={'settings': {'storage_folder': 'inbox', 'profile_id': fields.pop('profile_id', None)}},
            **fields,
        ))
        db.commit()


def _get(job_id: str) -> Job:
    with TestingSessionLocal() as db:
        job = db.get(Job, job_id)
        assert job is not None
        return job


def test_duplicate_delivery_of_a_live_job_is_a_no_op(monkeypatch, events) -> None:
    _add_job('claim-live', JobStatus.RUNNING, heartbeat_at=_now(), claim_token='other-worker')
    calls: list[str] = []
    monkeypatch.setattr(tasks, 'convert_to_markdown_with_details', lambda *a, **k: calls.append('x') or ('# x', {}))

    tasks.process_job('claim-live')

    assert calls == []
    job = _get('claim-live')
    assert job.status == JobStatus.RUNNING
    assert job.claim_token == 'other-worker'
    assert events == []


def test_stale_job_is_reclaimed_outside_any_transaction_and_finished(monkeypatch, events) -> None:
    _add_job('claim-stale', JobStatus.RUNNING, heartbeat_at=_stale(), claim_token='lost-worker')
    sessions = []

    def session_factory():
        session = TestingSessionLocal()
        sessions.append(session)
        return session

    monkeypatch.setattr(tasks, 'SessionLocal', session_factory)
    observed: dict = {}

    def convert(*args, **kwargs):
        # The task's own session must not sit in a transaction while OCR runs.
        observed['in_transaction'] = sessions[0].in_transaction()
        with TestingSessionLocal() as db:
            job = db.get(Job, 'claim-stale')
            observed['recovery_count'] = job.recovery_count
            observed['token'] = job.claim_token
        return '# fresh', {'page_count': 1}

    monkeypatch.setattr(tasks, 'convert_to_markdown_with_details', convert)

    tasks.process_job('claim-stale')

    assert observed['in_transaction'] is False
    assert observed['recovery_count'] == 1
    assert observed['token'] not in (None, 'lost-worker')
    job = _get('claim-stale')
    assert job.status == JobStatus.FINISHED
    assert job.result_markdown == '# fresh'
    assert job.recovery_count == 0
    assert ('claim-stale', 'job.finished') in events


def test_result_of_a_taken_over_attempt_is_discarded(monkeypatch, events) -> None:
    _add_job('claim-fenced', JobStatus.PENDING)

    def convert(*args, **kwargs):
        # Another worker reclaims the job while this attempt is still converting.
        with TestingSessionLocal() as db:
            db.execute(update(Job).where(Job.id == 'claim-fenced').values(claim_token='newer-attempt'))
            db.commit()
        return '# late result', {'page_count': 1}

    monkeypatch.setattr(tasks, 'convert_to_markdown_with_details', convert)

    tasks.process_job('claim-fenced')

    job = _get('claim-fenced')
    assert job.status == JobStatus.RUNNING
    assert job.claim_token == 'newer-attempt'
    assert job.result_markdown is None
    assert events == []


def test_failure_of_a_taken_over_attempt_does_not_fail_the_job(monkeypatch, events) -> None:
    _add_job('claim-fenced-fail', JobStatus.PENDING)

    def convert(*args, **kwargs):
        with TestingSessionLocal() as db:
            db.execute(update(Job).where(Job.id == 'claim-fenced-fail').values(claim_token='newer-attempt'))
            db.commit()
        raise RuntimeError('converter crashed')

    monkeypatch.setattr(tasks, 'convert_to_markdown_with_details', convert)

    tasks.process_job('claim-fenced-fail')

    job = _get('claim-fenced-fail')
    assert job.status == JobStatus.RUNNING
    assert job.error_message is None
    assert events == []


@pytest.mark.parametrize(('prior_recoveries', 'expected'), [(0, JobStatus.FINISHED), (1, JobStatus.FAILED)])
def test_repeated_worker_loss_on_a_heavy_profile_stops_for_manual_downgrade(
    monkeypatch, events, prior_recoveries, expected
) -> None:
    job_id = f'claim-downgrade-{prior_recoveries}'
    _add_job(job_id, JobStatus.RUNNING, heartbeat_at=_stale(), recovery_count=prior_recoveries)
    monkeypatch.setattr(tasks, 'convert_to_markdown_with_details', lambda *a, **k: ('# ok', {'page_count': 1}))

    tasks.process_job(job_id, 'ppocrv6_medium')

    job = _get(job_id)
    assert job.status == expected
    assert job.recovery_count == 0
    if expected == JobStatus.FAILED:
        assert job.processing_info['execution']['suggested_profile_id'] == 'ppocrv6_tiny'
        assert (job_id, 'job.failed') in events


def test_reaper_requeues_lost_jobs_and_stops_repeat_offenders(monkeypatch, events) -> None:
    _add_job('reap-lost', JobStatus.RUNNING, heartbeat_at=_stale(), claim_token='t1', profile_id='ppocrv6_tiny')
    _add_job('reap-live', JobStatus.RUNNING, heartbeat_at=_now(), claim_token='t2')
    _add_job(
        'reap-poison', JobStatus.RUNNING, heartbeat_at=_stale(), claim_token='t3',
        recovery_count=settings.job_max_recoveries,
    )
    delayed: list[tuple] = []
    monkeypatch.setattr(tasks.process_job, 'delay', lambda *args: delayed.append(args))

    assert tasks.reap_stale_running_jobs() == 1

    assert [entry[0] for entry in delayed] == ['reap-lost']
    assert delayed[0][1] == 'ppocrv6_tiny'
    lost = _get('reap-lost')
    assert lost.status == JobStatus.PENDING
    assert lost.recovery_count == 1
    assert lost.claim_token is None
    live = _get('reap-live')
    assert live.status == JobStatus.RUNNING
    assert live.claim_token == 't2'
    poison = _get('reap-poison')
    assert poison.status == JobStatus.FAILED
    assert poison.recovery_count == 0
    assert ('reap-poison', 'job.failed') in events


def test_reaper_requeues_lost_vl_job_with_openai_vision(monkeypatch, events) -> None:
    """A lost job whose settings carry the 'vl:<connection_id>' selection is
    re-sent with the real pipeline id. Sending the raw vl: form made the
    worker fall back to the default OCR profile without a trace."""
    _add_job('reap-vl', JobStatus.RUNNING, heartbeat_at=_stale(), claim_token='t1', profile_id='vl:conn-1')
    delayed: list[tuple] = []
    monkeypatch.setattr(tasks.process_job, 'delay', lambda *args: delayed.append(args))

    assert tasks.reap_stale_running_jobs() == 1

    assert [entry[:2] for entry in delayed] == [('reap-vl', 'openai_vision')]
    # The stored selection stays the user-facing identity.
    assert _get('reap-vl').processing_info['settings']['profile_id'] == 'vl:conn-1'


def test_active_running_job_ids_follow_the_heartbeat() -> None:
    _add_job('active-fresh', JobStatus.RUNNING, heartbeat_at=_now())
    _add_job('active-stale', JobStatus.RUNNING, heartbeat_at=_stale())
    _add_job('active-finished', JobStatus.FINISHED, heartbeat_at=_now())

    with TestingSessionLocal() as db:
        active = tasks.active_running_job_ids(db)

    assert 'active-fresh' in active
    assert 'active-stale' not in active
    assert 'active-finished' not in active


def test_scratch_dirs_of_dead_task_processes_are_purged(monkeypatch, tmp_path) -> None:
    import os

    root = tmp_path / 'work'
    monkeypatch.setattr(settings, 'worker_tmp_dir', root)
    dead = root / 'job-999999-abc'  # no such pid
    alive = root / f'job-{os.getpid()}-def'
    unrelated = root / 'keep-me'
    for path in (dead, alive, unrelated):
        path.mkdir(parents=True)

    tasks._purge_orphaned_task_dirs()

    assert not dead.exists()
    assert alive.exists()
    assert unrelated.exists()


def test_soft_time_limit_fails_the_job_with_a_readable_reason(monkeypatch, events) -> None:
    """Celery's soft limit inside the conversion ends the job FAILED with a
    message that names the limit, not the bare 'SoftTimeLimitExceeded()'."""
    from celery.exceptions import SoftTimeLimitExceeded

    _add_job('soft-limit', JobStatus.PENDING, profile_id='ppocrv6_tiny')

    def convert(*args, **kwargs):
        raise SoftTimeLimitExceeded()

    monkeypatch.setattr(tasks, 'convert_to_markdown_with_details', convert)

    tasks.process_job('soft-limit', 'ppocrv6_tiny')

    job = _get('soft-limit')
    assert job.status == JobStatus.FAILED
    execution = job.processing_info['execution']
    assert execution['failure_kind'] == 'soft_time_limit'
    assert f'{settings.celery_task_soft_time_limit_seconds} s' in job.error_message
    assert execution['error'] == job.error_message
    assert job.result_markdown is None
    assert ('soft-limit', 'job.failed') in events


def test_vl_extraction_error_fails_job_and_records_page_progress(monkeypatch, events) -> None:
    """A VL page that keeps failing ends the job FAILED; how far it got is kept
    in execution so the user sees which page broke."""
    from app.services.paddle_service import VlExtractionError

    _add_job('vl-page-error', JobStatus.PENDING, profile_id='openai_vision')
    progress = {'vl_pages_done': 4, 'vl_pages_total': 9, 'vl_failed_page': 5}

    def convert(*args, **kwargs):
        raise VlExtractionError('VL endpoint "Prod VL" returned HTTP 503 for page 5', progress=progress)

    monkeypatch.setattr(tasks, 'convert_to_markdown_with_details', convert)

    tasks.process_job('vl-page-error', 'openai_vision')

    job = _get('vl-page-error')
    assert job.status == JobStatus.FAILED
    assert job.error_message == 'VL endpoint "Prod VL" returned HTTP 503 for page 5'
    execution = job.processing_info['execution']
    assert execution['failure_kind'] == 'vl_extraction'
    assert {key: execution[key] for key in progress} == progress
    assert ('vl-page-error', 'job.failed') in events


def test_soft_time_limit_in_a_vl_page_keeps_the_page_progress(monkeypatch, events) -> None:
    from celery.exceptions import SoftTimeLimitExceeded

    _add_job('vl-soft-limit', JobStatus.PENDING, profile_id='openai_vision')
    progress = {'vl_pages_done': 40, 'vl_pages_total': 60, 'vl_failed_page': 41}

    def convert(*args, **kwargs):
        exc = SoftTimeLimitExceeded()
        exc.progress = progress
        raise exc

    monkeypatch.setattr(tasks, 'convert_to_markdown_with_details', convert)

    tasks.process_job('vl-soft-limit', 'openai_vision')

    execution = _get('vl-soft-limit').processing_info['execution']
    assert execution['failure_kind'] == 'soft_time_limit'
    assert {key: execution[key] for key in progress} == progress


def test_vl_time_budget_stop_is_its_own_failure_kind_with_timing(monkeypatch, events) -> None:
    from app.services.paddle_service import VlExtractionError

    _add_job('vl-budget', JobStatus.PENDING, profile_id='openai_vision')
    progress = {
        'vl_pages_done': 3, 'vl_pages_total': 100,
        'vl_timing': {'pages': 3, 'seconds_total': 60.0, 'seconds_max': 20.0},
    }

    def convert(*args, **kwargs):
        raise VlExtractionError('projected', progress=progress, kind='vl_time_budget')

    monkeypatch.setattr(tasks, 'convert_to_markdown_with_details', convert)

    tasks.process_job('vl-budget', 'openai_vision')

    execution = _get('vl-budget').processing_info['execution']
    assert execution['failure_kind'] == 'vl_time_budget'
    assert execution['vl_pages_done'] == 3
    assert execution['vl_timing'] == progress['vl_timing']


# --- processing_info.attempts -------------------------------------

from app.services import job_attempts  # noqa: E402
from app.workers import log_capture  # noqa: E402


def _deliver(job_id: str, *args, task_id: str | None = None, enqueued_at: str | None = None,
             routing_key: str | None = 'weave.ingest.ocr') -> None:
    """Runs process_job the way a worker does: the message headers are
    attributes of self.request, delivery_info names the queue."""
    request = {'id': task_id, 'delivery_info': {'routing_key': routing_key}}
    if enqueued_at is not None:
        request['weave_enqueued_at'] = enqueued_at
    tasks.process_job.push_request(**request)
    try:
        tasks.process_job.run(job_id, *args)
    finally:
        tasks.process_job.pop_request()


def _running_attempt(host: str = 'old-pod', claim: str = 'aaaaaaaa', task_id: str | None = 'task-old') -> dict:
    return {
        'host': host, 'claim': claim, 'task_id': task_id, 'queue': 'weave.ingest.ocr',
        'queued_at': None, 'redelivered': False, 'started_at': '2026-12-13T09:00:00+00:00',
        'ended_at': None, 'outcome': 'running',
    }


def _with_attempts(job_id: str, entries: list[dict]) -> None:
    with TestingSessionLocal() as db:
        job = db.get(Job, job_id)
        job.processing_info = {**job.processing_info, 'attempts': entries}
        db.commit()


def test_attempt_is_recorded_from_claim_to_finish(monkeypatch, events) -> None:
    _add_job('attempt-ok', JobStatus.PENDING)
    seen: dict = {}

    def convert(*args, **kwargs):
        # The attempt is committed at the claim, before the conversion runs.
        with TestingSessionLocal() as db:
            job = db.get(Job, 'attempt-ok')
            seen['attempts'] = job.processing_info.get('attempts')
            seen['token'] = job.claim_token
        return '# ok', {'page_count': 1}

    monkeypatch.setattr(tasks, 'convert_to_markdown_with_details', convert)

    _deliver('attempt-ok', task_id='task-1', enqueued_at='2026-12-13T10:00:00+00:00')

    assert len(seen['attempts']) == 1
    assert seen['attempts'][0]['outcome'] == 'running'
    job = _get('attempt-ok')
    assert job.status == JobStatus.FINISHED
    [attempt] = job.processing_info['attempts']
    assert attempt['outcome'] == 'finished'
    assert attempt['host'] == log_capture._WORKER_NAME
    assert attempt['claim'] == seen['token'][:8]
    assert attempt['task_id'] == 'task-1'
    assert attempt['queue'] == 'weave.ingest.ocr'
    assert attempt['queued_at'] == '2026-12-13T10:00:00+00:00'
    assert attempt['redelivered'] is False
    assert attempt['started_at'] and attempt['ended_at']
    assert 'cause' not in attempt
    assert job.processing_info['execution']['recoveries'] == 0


def test_fallback_result_is_a_fallback_attempt(monkeypatch, events) -> None:
    _add_job('attempt-fallback', JobStatus.PENDING)
    monkeypatch.setattr(
        tasks, 'convert_to_markdown_with_details',
        lambda *a, **k: ('# pypdf', {'page_count': 1, 'used_fallback': True, 'fallback_reason': 'boom'}),
    )

    _deliver('attempt-fallback', task_id='task-fb')

    job = _get('attempt-fallback')
    assert job.status == JobStatus.FINISHED
    assert [a['outcome'] for a in job.processing_info['attempts']] == ['fallback']


def test_reaper_closes_lost_attempt_and_reclaim_keeps_history(monkeypatch, events) -> None:
    _add_job('attempt-reaped', JobStatus.RUNNING, heartbeat_at=_stale(), claim_token='aaaaaaaa-lost')
    _with_attempts('attempt-reaped', [_running_attempt()])
    monkeypatch.setattr(tasks.process_job, 'delay', lambda *args: None)

    assert tasks.reap_stale_running_jobs() == 1

    [lost] = _get('attempt-reaped').processing_info['attempts']
    assert lost['outcome'] == 'lost'
    assert lost['cause'] == 'heartbeat_stale'
    assert lost['ended_at']

    monkeypatch.setattr(tasks, 'convert_to_markdown_with_details', lambda *a, **k: ('# ok', {'page_count': 1}))
    _deliver('attempt-reaped', task_id='task-new')

    job = _get('attempt-reaped')
    assert job.status == JobStatus.FINISHED
    first, second = job.processing_info['attempts']
    assert first == lost
    assert second['outcome'] == 'finished'
    assert second['host'] == log_capture._WORKER_NAME
    assert job.processing_info['execution']['recoveries'] == 1


def test_redelivered_stale_claim_marks_previous_attempt_lost(monkeypatch, events) -> None:
    # No reaper ran: the redelivered message itself reclaims the stale job.
    _add_job('attempt-reclaimed', JobStatus.RUNNING, heartbeat_at=_stale(), claim_token='aaaaaaaa-lost')
    _with_attempts('attempt-reclaimed', [_running_attempt(task_id='task-r')])
    monkeypatch.setattr(tasks, 'convert_to_markdown_with_details', lambda *a, **k: ('# ok', {'page_count': 1}))

    _deliver('attempt-reclaimed', task_id='task-r', enqueued_at='2026-12-13T08:00:00+00:00')

    first, second = _get('attempt-reclaimed').processing_info['attempts']
    assert (first['outcome'], first['cause']) == ('lost', 'reclaimed')
    assert first['ended_at'] == second['started_at']
    assert second['outcome'] == 'finished'


def test_redelivered_message_has_no_wait_time(monkeypatch, events) -> None:
    # Same task_id as an earlier attempt: the message is the old one and its
    # stamp predates that attempt, so the wait would include it.
    _add_job('attempt-redelivered', JobStatus.PENDING)
    done = {**_running_attempt(task_id='task-same'), 'outcome': 'lost', 'cause': 'heartbeat_stale',
            'ended_at': '2026-12-13T09:05:00+00:00'}
    _with_attempts('attempt-redelivered', [done])
    monkeypatch.setattr(tasks, 'convert_to_markdown_with_details', lambda *a, **k: ('# ok', {'page_count': 1}))

    _deliver('attempt-redelivered', task_id='task-same', enqueued_at='2026-12-13T08:00:00+00:00')

    second = _get('attempt-redelivered').processing_info['attempts'][1]
    assert second['redelivered'] is True
    assert second['queued_at'] is None

    # A direct call or an unknown task id is never a redelivery.
    _add_job('attempt-no-id', JobStatus.PENDING)
    _with_attempts('attempt-no-id', [{**done, 'task_id': None}])
    _deliver('attempt-no-id', task_id=None, enqueued_at='2026-12-13T08:00:00+00:00')
    second = _get('attempt-no-id').processing_info['attempts'][1]
    assert second['redelivered'] is False
    assert second['queued_at'] == '2026-12-13T08:00:00+00:00'


def test_failed_and_stopped_attempts_are_closed(monkeypatch, events) -> None:
    _add_job('attempt-failed', JobStatus.PENDING)

    def boom(*args, **kwargs):
        raise RuntimeError('converter crashed')

    monkeypatch.setattr(tasks, 'convert_to_markdown_with_details', boom)
    _deliver('attempt-failed', task_id='task-f')
    job = _get('attempt-failed')
    assert job.status == JobStatus.FAILED
    assert [a['outcome'] for a in job.processing_info['attempts']] == ['failed']
    assert job.processing_info['execution']['recoveries'] == 0

    # Heavy profile lost before: the downgrade stop ends the attempt as stopped.
    _add_job('attempt-stopped', JobStatus.RUNNING, heartbeat_at=_stale(), recovery_count=1)
    _deliver('attempt-stopped', 'ppocrv6_medium', task_id='task-s')
    job = _get('attempt-stopped')
    assert job.status == JobStatus.FAILED
    assert [a['outcome'] for a in job.processing_info['attempts']] == ['stopped']
    assert job.processing_info['execution']['recoveries'] == 2

    # A VL connection that is gone fails the attempt as well.
    _add_job('attempt-vl-gone', JobStatus.PENDING)
    with TestingSessionLocal() as db:
        job = db.get(Job, 'attempt-vl-gone')
        job.processing_info = {'settings': {**job.processing_info['settings'], 'vl_connection_id': 'missing'}}
        db.commit()
    _deliver('attempt-vl-gone', task_id='task-v')
    job = _get('attempt-vl-gone')
    assert job.status == JobStatus.FAILED
    assert [a['outcome'] for a in job.processing_info['attempts']] == ['failed']


def test_terminal_paths_keep_fields_written_during_the_run(monkeypatch, events) -> None:
    # A field the running attempt wrote into execution (progress, memory,
    # timing) survives the success and the failure write.
    for job_id, result in (('attempt-keep-ok', ('# ok', {'page_count': 1})), ('attempt-keep-fail', None)):
        _add_job(job_id, JobStatus.PENDING)

        def convert(*args, _job_id=job_id, _result=result, **kwargs):
            with TestingSessionLocal() as db:
                job = db.get(Job, _job_id)
                info = dict(job.processing_info)
                info['execution'] = {**info['execution'], 'worker_memory_mb': 812}
                job.processing_info = info
                db.commit()
            if _result is None:
                raise RuntimeError('crashed')
            return _result

        monkeypatch.setattr(tasks, 'convert_to_markdown_with_details', convert)
        _deliver(job_id, task_id=f'task-{job_id}')
        execution = _get(job_id).processing_info['execution']
        assert execution['worker_memory_mb'] == 812
        assert execution['status'] in ('finished', 'failed')


def test_attempts_are_capped(monkeypatch, events) -> None:
    kept = job_attempts.attempts_kept()
    _add_job('attempt-capped', JobStatus.PENDING)
    old = [{**_running_attempt(task_id=f'task-{i}'), 'outcome': 'lost', 'cause': 'heartbeat_stale',
            'ended_at': '2026-12-13T09:05:00+00:00'} for i in range(kept + 3)]
    _with_attempts('attempt-capped', old)
    monkeypatch.setattr(tasks, 'convert_to_markdown_with_details', lambda *a, **k: ('# ok', {'page_count': 1}))

    _deliver('attempt-capped', task_id='task-last')

    entries = _get('attempt-capped').processing_info['attempts']
    assert len(entries) == kept
    assert entries[-1]['task_id'] == 'task-last'
    assert entries[0]['task_id'] == f'task-{4}'


def test_attempts_capacity_covers_drained_cap(monkeypatch) -> None:
    # The reaper fails a job after more than 2 x job_max_recoveries drained
    # attempts and counts them in attempts: the cap must keep them all, plus
    # the loss that ends the job and the current attempt.
    for recoveries in (0, 3, 4, 10):
        monkeypatch.setattr(settings, 'job_max_recoveries', recoveries)
        assert job_attempts.attempts_kept() >= 2 * recoveries + 2
    monkeypatch.setattr(settings, 'job_max_recoveries', 3)
    assert job_attempts.attempts_kept() == 10


def test_reaper_closes_the_attempt_of_a_job_it_stops(monkeypatch, events) -> None:
    _add_job(
        'attempt-poison', JobStatus.RUNNING, heartbeat_at=_stale(), claim_token='aaaaaaaa-lost',
        recovery_count=settings.job_max_recoveries,
    )
    _with_attempts('attempt-poison', [_running_attempt()])
    monkeypatch.setattr(tasks.process_job, 'delay', lambda *args: None)

    tasks.reap_stale_running_jobs()

    job = _get('attempt-poison')
    assert job.status == JobStatus.FAILED
    [attempt] = job.processing_info['attempts']
    assert (attempt['outcome'], attempt['cause']) == ('lost', 'heartbeat_stale')
    assert job.processing_info['execution']['recoveries'] == settings.job_max_recoveries + 1


def test_failure_before_the_attempt_commit_still_records_it(monkeypatch, events) -> None:
    # The claim took the job over, then the attempt's own commit failed:
    # the failure path records the attempt (closing the one it took over).
    _add_job('attempt-early-fail', JobStatus.RUNNING, heartbeat_at=_stale(), claim_token='aaaaaaaa-lost')
    _with_attempts('attempt-early-fail', [_running_attempt()])
    real_open = job_attempts.open_attempt
    calls = {'n': 0}

    def flaky_open(*args, **kwargs):
        calls['n'] += 1
        if calls['n'] == 1:
            raise RuntimeError('database went away')
        return real_open(*args, **kwargs)

    monkeypatch.setattr(tasks.job_attempts, 'open_attempt', flaky_open)

    _deliver('attempt-early-fail', task_id='task-ef')

    job = _get('attempt-early-fail')
    assert job.status == JobStatus.FAILED
    first, second = job.processing_info['attempts']
    assert (first['outcome'], first['cause']) == ('lost', 'reclaimed')
    assert second['outcome'] == 'failed'
    assert second['task_id'] == 'task-ef'


def test_close_attempt_only_closes_the_named_claim() -> None:
    info = {'attempts': [_running_attempt(claim='aaaaaaaa'), _running_attempt(claim='bbbbbbbb')]}
    closed = job_attempts.close_attempt(info, outcome='finished', ended_at='2026-12-13T10:00:00+00:00',
                                        token='aaaaaaaa-rest-of-token')
    assert [a['outcome'] for a in closed['attempts']] == ['finished', 'running']
    # Without a token the newest running attempt is closed; nothing running: unchanged.
    newest = job_attempts.close_attempt(info, outcome='lost', cause='admin_requeue', ended_at='x')
    assert [a['outcome'] for a in newest['attempts']] == ['running', 'lost']
    assert job_attempts.close_attempt({'attempts': []}, outcome='lost', ended_at='x') == {'attempts': []}
    assert job_attempts.close_attempt({'settings': {}}, outcome='lost', ended_at='x') == {'settings': {}}
    # The input is never changed in place.
    assert [a['outcome'] for a in info['attempts']] == ['running', 'running']


# --- Hard time limit and worker death ------------------------------

from celery.exceptions import WorkerLostError  # noqa: E402
from billiard.einfo import ExceptionInfo  # noqa: E402


def _attempt_of_this_worker(claim: str, task_id: str = 'task-hl') -> dict:
    return {**_running_attempt(host=log_capture._WORKER_NAME, claim=claim, task_id=task_id)}


def _job_request(job_id: str, task_id: str = 'task-hl') -> tasks.JobRequest:
    """A JobRequest as the master builds it, without a broker message."""
    request = tasks.JobRequest.__new__(tasks.JobRequest)
    request._args = (job_id,)
    request._kwargs = {}
    request._request_dict = {'id': task_id, 'task': 'process_job', 'args': [job_id], 'kwargs': {}}
    request.id = task_id
    request._already_cancelled = False
    request._already_revoked = False
    return request


@pytest.fixture
def master_side(monkeypatch):
    """Runs _run_bounded inline and records what the master writes."""
    monkeypatch.setattr(tasks, '_master_session', TestingSessionLocal)
    monkeypatch.setattr(tasks, '_run_bounded', lambda fn, timeout=5: fn() or True)


def test_hard_time_limit_fails_the_running_job_and_the_reaper_leaves_it(monkeypatch, events, master_side) -> None:
    _add_job('hard-limit', JobStatus.RUNNING, heartbeat_at=_now(), claim_token='hlclaim1-rest')
    _with_attempts('hard-limit', [_attempt_of_this_worker('hlclaim1')])
    nudged: list[str] = []
    monkeypatch.setattr(tasks.reingest, 'nudge_for_job', lambda job: nudged.append(job.id))

    tasks._record_worker_loss('hard-limit', 'task-hl', cause='hard_time_limit', fail=True, detail='Hard time limit (1800 s) exceeded')

    job = _get('hard-limit')
    assert job.status == JobStatus.FAILED
    assert job.claim_token is None
    assert 'Hard time limit' in job.error_message
    assert job.processing_info['execution']['failure_kind'] == 'hard_time_limit'
    [attempt] = job.processing_info['attempts']
    assert (attempt['outcome'], attempt['cause']) == ('lost', 'hard_time_limit')
    assert ('hard-limit', 'job.failed') in events
    assert nudged == ['hard-limit']

    # Its heartbeat goes stale later: the reaper must not requeue a FAILED job.
    with TestingSessionLocal() as db:
        db.execute(update(Job).where(Job.id == 'hard-limit').values(heartbeat_at=_stale()))
        db.commit()
    monkeypatch.setattr(tasks.process_job, 'delay', lambda *args: pytest.fail('requeued a failed job'))
    assert tasks.reap_stale_running_jobs() == 0
    assert _get('hard-limit').status == JobStatus.FAILED


def test_worker_loss_record_is_fenced_and_never_touches_terminal_jobs(monkeypatch, events, master_side) -> None:
    # Another worker already reclaimed the job: its claim is not this attempt's.
    _add_job('loss-fenced', JobStatus.RUNNING, heartbeat_at=_now(), claim_token='newclaim-rest')
    _with_attempts('loss-fenced', [
        {**_attempt_of_this_worker('oldclaim'), 'outcome': 'lost', 'cause': 'reclaimed', 'ended_at': 'x'},
        _running_attempt(host='other-pod', claim='newclaim', task_id='task-hl'),
    ])
    tasks._record_worker_loss('loss-fenced', 'task-hl', cause='hard_time_limit', fail=True, detail='x')
    job = _get('loss-fenced')
    assert job.status == JobStatus.RUNNING
    assert job.claim_token == 'newclaim-rest'
    assert job.processing_info['attempts'][1]['outcome'] == 'running'

    # A finished job is never touched, even with a matching attempt.
    _add_job('loss-finished', JobStatus.FINISHED, claim_token='hlclaim2-rest')
    _with_attempts('loss-finished', [_attempt_of_this_worker('hlclaim2')])
    tasks._record_worker_loss('loss-finished', 'task-hl', cause='worker_died', fail=False, detail='SIGKILL')
    job = _get('loss-finished')
    assert job.status == JobStatus.FINISHED
    assert job.processing_info['attempts'][0]['outcome'] == 'running'
    assert events == []


def test_worker_death_is_recorded_and_left_to_the_reaper(monkeypatch, events, master_side) -> None:
    _add_job('worker-died', JobStatus.RUNNING, heartbeat_at=_now(), claim_token='wdclaim1-rest')
    _with_attempts('worker-died', [_attempt_of_this_worker('wdclaim1')])

    request = _job_request('worker-died')
    try:
        raise WorkerLostError('Worker exited prematurely: signal 9 (SIGKILL) Job: 3.')
    except WorkerLostError:
        einfo = ExceptionInfo()
    monkeypatch.setattr(tasks.Request, 'on_failure', lambda self, exc_info, **kw: None)
    request.on_failure(einfo)

    job = _get('worker-died')
    # Still RUNNING: the redelivered message or the reaper takes it from here.
    assert job.status == JobStatus.RUNNING
    [attempt] = job.processing_info['attempts']
    assert (attempt['outcome'], attempt['cause'], attempt['signal']) == ('lost', 'worker_died', 'SIGKILL')


def test_job_request_ignores_systemexit_of_a_revoked_task(monkeypatch, events, master_side) -> None:
    _add_job('worker-revoked', JobStatus.RUNNING, heartbeat_at=_now(), claim_token='rvclaim1-rest')
    _with_attempts('worker-revoked', [_attempt_of_this_worker('rvclaim1')])
    monkeypatch.setattr(tasks.Request, 'on_failure', lambda self, exc_info, **kw: None)

    request = _job_request('worker-revoked')
    request._already_revoked = True
    try:
        raise SystemExit(15)
    except SystemExit:
        einfo = ExceptionInfo()
    request.on_failure(einfo)

    assert _get('worker-revoked').processing_info['attempts'][0]['outcome'] == 'running'


def test_reaper_names_the_last_worker_loss_when_it_gives_up(monkeypatch, events) -> None:
    _add_job(
        'reap-named', JobStatus.RUNNING, heartbeat_at=_stale(), claim_token='aaaaaaaa-lost',
        recovery_count=settings.job_max_recoveries,
    )
    _with_attempts('reap-named', [
        {**_running_attempt(), 'outcome': 'lost', 'cause': 'worker_died', 'signal': 'SIGKILL', 'ended_at': 'x'},
    ])
    monkeypatch.setattr(tasks.process_job, 'delay', lambda *args: None)
    monkeypatch.setattr(tasks.reingest, 'nudge_for_job', lambda job: None)

    tasks.reap_stale_running_jobs()

    job = _get('reap-named')
    assert job.status == JobStatus.FAILED
    assert 'worker_died' in job.error_message and 'SIGKILL' in job.error_message


def test_reaper_fail_path_nudges_reingest(monkeypatch, events) -> None:
    _add_job(
        'reap-nudge', JobStatus.RUNNING, heartbeat_at=_stale(), claim_token='aaaaaaaa-lost',
        recovery_count=settings.job_max_recoveries,
    )
    nudged: list[str] = []
    monkeypatch.setattr(tasks.reingest, 'nudge_for_job', lambda job: nudged.append(job.id))
    monkeypatch.setattr(tasks.process_job, 'delay', lambda *args: None)

    tasks.reap_stale_running_jobs()

    assert nudged == ['reap-nudge']


def test_downgrade_stop_nudges_reingest_and_names_the_last_loss(monkeypatch, events) -> None:
    _add_job('downgrade-nudge', JobStatus.RUNNING, heartbeat_at=_stale(), recovery_count=1)
    _with_attempts('downgrade-nudge', [
        {**_running_attempt(), 'outcome': 'lost', 'cause': 'worker_died', 'signal': 'SIGKILL', 'ended_at': 'x'},
    ])
    nudged: list[str] = []
    monkeypatch.setattr(tasks.reingest, 'nudge_for_job', lambda job: nudged.append(job.id))

    _deliver('downgrade-nudge', 'ppocrv6_medium', task_id='task-dn')

    job = _get('downgrade-nudge')
    assert job.status == JobStatus.FAILED
    assert nudged == ['downgrade-nudge']
    assert 'SIGKILL' in job.error_message


def test_run_bounded_returns_on_timeout_and_swallows_errors(caplog) -> None:
    import threading

    release = threading.Event()
    assert tasks._run_bounded(lambda: release.wait(5), timeout=0.05) is False
    release.set()

    def boom():
        raise RuntimeError('db down')

    assert tasks._run_bounded(boom, timeout=1) is True
    assert 'db down' in caplog.text


def test_hard_timeout_hook_fails_the_job_only_for_a_hard_limit(monkeypatch, events, master_side) -> None:
    monkeypatch.setattr(tasks.Request, 'on_timeout', lambda self, soft, timeout: None)
    monkeypatch.setattr(tasks.reingest, 'nudge_for_job', lambda job: None)
    for job_id, claim in (('timeout-soft', 'tsclaim1'), ('timeout-hard', 'thclaim1'), ('timeout-cold', 'tcclaim1')):
        _add_job(job_id, JobStatus.RUNNING, heartbeat_at=_now(), claim_token=f'{claim}-rest')
        _with_attempts(job_id, [_attempt_of_this_worker(claim)])

    _job_request('timeout-soft').on_timeout(True, 1500)
    assert _get('timeout-soft').status == JobStatus.RUNNING

    _job_request('timeout-hard').on_timeout(False, 1800)
    job = _get('timeout-hard')
    assert job.status == JobStatus.FAILED
    assert '1800' in job.error_message
    assert job.processing_info['attempts'][0]['cause'] == 'hard_time_limit'

    # A cold shutdown: Celery skips its failure handling, and so does the hook.
    monkeypatch.setattr(tasks.worker_state, 'should_terminate', True)
    _job_request('timeout-cold').on_timeout(False, 1800)
    assert _get('timeout-cold').status == JobStatus.RUNNING


def test_worker_loss_needs_the_current_claim_of_the_attempt(monkeypatch, events, master_side) -> None:
    # Same delivery and host, but the job's claim is another one (fenced out
    # by a manual requeue and claimed again): left alone.
    _add_job('loss-other-claim', JobStatus.RUNNING, heartbeat_at=_now(), claim_token='otherclm-rest')
    _with_attempts('loss-other-claim', [_attempt_of_this_worker('hlclaim3')])
    tasks._record_worker_loss('loss-other-claim', 'task-hl', cause='hard_time_limit', fail=True, detail='x')
    job = _get('loss-other-claim')
    assert job.status == JobStatus.RUNNING
    assert job.processing_info['attempts'][0]['outcome'] == 'running'


# --- Rollout losses vs. crashes (drained_at) ----------------------


def test_reaper_requeues_a_drained_job_without_counting_a_recovery(monkeypatch, events) -> None:
    _add_job('drained-lost', JobStatus.RUNNING, heartbeat_at=_stale(), claim_token='aaaaaaaa-lost',
             recovery_count=1, drained_at=_now())
    _with_attempts('drained-lost', [_running_attempt()])
    delayed: list[tuple] = []
    monkeypatch.setattr(tasks.process_job, 'delay', lambda *args: delayed.append(args))

    assert tasks.reap_stale_running_jobs() == 1

    job = _get('drained-lost')
    assert job.status == JobStatus.PENDING
    assert job.recovery_count == 1
    assert job.claim_token is None
    [attempt] = job.processing_info['attempts']
    assert (attempt['outcome'], attempt['cause']) == ('lost', 'drained')
    assert [d[0] for d in delayed] == ['drained-lost']

    # The next claim clears the mark and counts nothing.
    monkeypatch.setattr(tasks, 'convert_to_markdown_with_details', lambda *a, **k: ('# ok', {'page_count': 1}))
    _deliver('drained-lost', task_id='task-dr')
    job = _get('drained-lost')
    assert job.status == JobStatus.FINISHED
    assert job.drained_at is None
    assert job.processing_info['execution']['recoveries'] == 1


def test_reclaim_of_a_drained_heavy_job_does_not_stop_for_downgrade(monkeypatch, events) -> None:
    # Recovery 1 already counted; a drained reclaim adds none, so the heavy
    # profile does not hit the downgrade stop at 2.
    _add_job('drained-heavy', JobStatus.RUNNING, heartbeat_at=_stale(), claim_token='aaaaaaaa-lost',
             recovery_count=1, drained_at=_now())
    _with_attempts('drained-heavy', [_running_attempt()])
    monkeypatch.setattr(tasks, 'convert_to_markdown_with_details', lambda *a, **k: ('# ok', {'page_count': 1}))

    _deliver('drained-heavy', 'ppocrv6_medium', task_id='task-dh')

    job = _get('drained-heavy')
    assert job.status == JobStatus.FINISHED
    first, second = job.processing_info['attempts']
    assert (first['outcome'], first['cause']) == ('lost', 'drained')
    assert job.drained_at is None
    assert job.processing_info['execution']['recoveries'] == 1


def test_reaper_stops_a_job_drained_too_often(monkeypatch, events) -> None:
    limit = 2 * settings.job_max_recoveries
    earlier = [{**_running_attempt(task_id=f'task-{i}'), 'outcome': 'lost', 'cause': 'drained', 'ended_at': 'x'}
               for i in range(limit)]
    _add_job('drained-often', JobStatus.RUNNING, heartbeat_at=_stale(), claim_token='aaaaaaaa-lost',
             drained_at=_now())
    _with_attempts('drained-often', [*earlier, _running_attempt()])
    monkeypatch.setattr(tasks.process_job, 'delay', lambda *args: pytest.fail('requeued'))
    monkeypatch.setattr(tasks.reingest, 'nudge_for_job', lambda job: None)

    tasks.reap_stale_running_jobs()

    job = _get('drained-often')
    assert job.status == JobStatus.FAILED
    assert str(limit + 1) in job.error_message
    assert ('drained-often', 'job.failed') in events

    # One drain fewer: still requeued.
    _add_job('drained-ok', JobStatus.RUNNING, heartbeat_at=_stale(), claim_token='aaaaaaaa-lost', drained_at=_now())
    _with_attempts('drained-ok', [*earlier[1:], _running_attempt()])
    monkeypatch.setattr(tasks.process_job, 'delay', lambda *args: None)
    tasks.reap_stale_running_jobs()
    assert _get('drained-ok').status == JobStatus.PENDING


def test_drains_are_capped_at_two_even_without_crash_recoveries(monkeypatch, events) -> None:
    """JOB_MAX_RECOVERIES=0 means: fail on the first crash. A rollout is no
    crash, so the first drained loss is still requeued uncounted;
    only more than two drains in a row end the job."""
    monkeypatch.setattr(settings, 'job_max_recoveries', 0)
    monkeypatch.setattr(tasks.reingest, 'nudge_for_job', lambda job: None)
    requeued: list = []
    monkeypatch.setattr(tasks.process_job, 'delay', lambda *args: requeued.append(args))
    drained = [{**_running_attempt(task_id=f'task-{i}'), 'outcome': 'lost', 'cause': 'drained', 'ended_at': 'x'}
               for i in range(2)]

    _add_job('drained-once', JobStatus.RUNNING, heartbeat_at=_stale(), claim_token='aaaaaaaa-lost', drained_at=_now())
    tasks.reap_stale_running_jobs()
    assert _get('drained-once').status == JobStatus.PENDING

    _add_job('drained-twice', JobStatus.RUNNING, heartbeat_at=_stale(), claim_token='aaaaaaaa-lost', drained_at=_now())
    _with_attempts('drained-twice', [drained[0], _running_attempt()])
    tasks.reap_stale_running_jobs()
    assert _get('drained-twice').status == JobStatus.PENDING

    _add_job('drained-thrice', JobStatus.RUNNING, heartbeat_at=_stale(), claim_token='aaaaaaaa-lost', drained_at=_now())
    _with_attempts('drained-thrice', [*drained, _running_attempt()])
    tasks.reap_stale_running_jobs()
    assert _get('drained-thrice').status == JobStatus.FAILED
    assert job_attempts.attempts_kept() >= 2 + 2


def _active(*items):
    from types import SimpleNamespace

    return [SimpleNamespace(name=name, args=(job_id,), id=task_id) for name, job_id, task_id in items]


def test_warm_shutdown_marks_only_active_process_jobs(monkeypatch, master_side) -> None:
    for job_id, status in (('drain-running', JobStatus.RUNNING), ('drain-finished', JobStatus.FINISHED),
                           ('drain-other', JobStatus.RUNNING), ('drain-taken', JobStatus.RUNNING)):
        _add_job(job_id, status, heartbeat_at=_now(), claim_token=f'{job_id}-t')
    _with_attempts('drain-running', [_attempt_of_this_worker('drainrun', task_id='t-run')])
    _with_attempts('drain-finished', [_attempt_of_this_worker('drainfin', task_id='t-fin')])
    _with_attempts('drain-other', [_attempt_of_this_worker('drainoth', task_id='t-oth')])
    # Reclaimed by another worker meanwhile: its open attempt is not ours.
    _with_attempts('drain-taken', [
        {**_attempt_of_this_worker('drainold', task_id='t-tak'), 'outcome': 'lost', 'cause': 'reclaimed', 'ended_at': 'x'},
        _running_attempt(host='other-pod', claim='drainnew', task_id='t-tak'),
    ])
    monkeypatch.setattr(tasks.worker_state, 'active_requests', _active(
        ('process_job', 'drain-running', 't-run'), ('process_job', 'drain-finished', 't-fin'),
        ('import_confluence', 'drain-other', 't-oth'), ('process_job', 'drain-taken', 't-tak'),
    ))

    tasks._mark_draining_jobs_on_warm_shutdown(sender='w', sig='SIGTERM', how='Cold')
    assert _get('drain-running').drained_at is None

    tasks._mark_draining_jobs_on_warm_shutdown(sender='w', sig='SIGTERM', how='Warm')
    assert _get('drain-running').drained_at is not None
    for job_id in ('drain-finished', 'drain-other', 'drain-taken'):
        assert _get(job_id).drained_at is None, job_id
    # Only the column: the master never writes processing_info of a running job.
    assert _get('drain-running').processing_info['attempts'][0]['outcome'] == 'running'


def test_warm_shutdown_marks_through_the_real_master_session(monkeypatch) -> None:
    # The production path: a bounded thread on the master's NullPool engine.
    _add_job('drain-real', JobStatus.RUNNING, heartbeat_at=_now(), claim_token='drainrea-t')
    _with_attempts('drain-real', [_attempt_of_this_worker('drainrea', task_id='t-real')])
    from conftest import TEST_DB

    monkeypatch.setattr(tasks, '_master_engine', None)
    monkeypatch.setattr(tasks.settings, 'database_url', TEST_DB)
    monkeypatch.setattr(tasks.worker_state, 'active_requests', _active(('process_job', 'drain-real', 't-real')))

    tasks._mark_draining_jobs_on_warm_shutdown(sender='w', sig='SIGTERM', how='Warm')

    assert _get('drain-real').drained_at is not None
    assert tasks._master_engine is not None and tasks._master_engine.pool.__class__.__name__ == 'NullPool'


def test_child_death_during_a_drain_counts_as_a_crash(monkeypatch, events, master_side) -> None:
    _add_job('drain-oom', JobStatus.RUNNING, heartbeat_at=_now(), claim_token='drainoom-t', recovery_count=1,
             drained_at=_now())
    _with_attempts('drain-oom', [_attempt_of_this_worker('drainoom', task_id='t-oom')])

    tasks._record_worker_loss('drain-oom', 't-oom', cause='worker_died', fail=False, detail='x', signal='SIGKILL')
    assert _get('drain-oom').drained_at is None

    with TestingSessionLocal() as db:
        db.execute(update(Job).where(Job.id == 'drain-oom').values(heartbeat_at=_stale()))
        db.commit()
    monkeypatch.setattr(tasks.process_job, 'delay', lambda *args: None)
    tasks.reap_stale_running_jobs()
    assert _get('drain-oom').recovery_count == 2


def test_drain_cap_counts_only_the_current_run(monkeypatch, events) -> None:
    # Drains from before a manual restart do not count against the new run.
    limit = 2 * settings.job_max_recoveries
    earlier = [{**_running_attempt(task_id=f'task-{i}'), 'outcome': 'lost', 'cause': 'drained', 'ended_at': 'x'}
               for i in range(limit)]
    restart = {**_running_attempt(task_id='task-r'), 'outcome': 'lost', 'cause': 'admin_requeue', 'ended_at': 'x'}
    _add_job('drained-restarted', JobStatus.RUNNING, heartbeat_at=_stale(), claim_token='aaaaaaaa-lost',
             drained_at=_now())
    # Counted over all runs these would be limit + 1 drains, enough to stop it.
    _with_attempts('drained-restarted', [*earlier, restart, _running_attempt()])
    monkeypatch.setattr(tasks.process_job, 'delay', lambda *args: None)

    tasks.reap_stale_running_jobs()

    assert _get('drained-restarted').status == JobStatus.PENDING


def test_heartbeat_stale_loss_still_counts_when_not_drained(monkeypatch, events) -> None:
    _add_job('not-drained', JobStatus.RUNNING, heartbeat_at=_stale(), claim_token='aaaaaaaa-lost', recovery_count=1)
    monkeypatch.setattr(tasks.process_job, 'delay', lambda *args: None)
    tasks.reap_stale_running_jobs()
    assert _get('not-drained').recovery_count == 2


# --- Lost PENDING messages and redispatch_job ----------------------


class _FakeQueueRedis:
    """Both OCR lanes: `length` waits in the bulk list,
    `interactive` in the interactive one."""

    def __init__(self, length=0, broken=False, interactive=0):
        self.length, self.broken, self.interactive = length, broken, interactive

    def llen(self, key):
        if self.broken:
            raise ConnectionError('redis down')
        assert key in ('weave.ingest.ocr', 'weave.ingest.ocr.interactive')
        return self.length if key == 'weave.ingest.ocr' else self.interactive


def _pending(job_id: str, *, age_seconds: int, execution: dict | None, profile_id: str | None = 'ppocrv6_tiny') -> None:
    _add_job(job_id, JobStatus.PENDING, profile_id=profile_id)
    with TestingSessionLocal() as db:
        job = db.get(Job, job_id)
        info = dict(job.processing_info)
        if execution is not None:
            info['execution'] = execution
        info['settings'] = {**info['settings'], 'mode': 'single', 'email': 'a@b.c'}
        job.processing_info = info
        db.commit()
        db.execute(update(Job).where(Job.id == job_id).values(updated_at=_now() - timedelta(seconds=age_seconds)))
        db.commit()


@pytest.fixture
def sweep(monkeypatch):
    with TestingSessionLocal() as db:
        db.query(Job).filter(Job.status == JobStatus.PENDING).delete()
        db.commit()
    sent: list[tuple] = []
    monkeypatch.setattr(tasks.process_job, 'delay', lambda *args: sent.append(args))
    state = {'redis': _FakeQueueRedis(0)}
    monkeypatch.setattr(tasks.Redis, 'from_url', lambda *a, **kw: state['redis'])
    return sent, state


def test_pending_sweep_requeues_queued_job_without_message_when_queue_is_empty(sweep) -> None:
    sent, _ = sweep
    _pending('sweep-lost', age_seconds=700, execution={'status': 'queued'})
    _pending('sweep-requeued', age_seconds=700, execution={'status': 'requeued', 'detail': 'x'})

    assert tasks.requeue_lost_pending_jobs() == 2

    assert sorted(entry[0] for entry in sent) == ['sweep-lost', 'sweep-requeued']
    assert sent[0][1:] == ('ppocrv6_tiny', 'single', 'a@b.c', None)
    # The next send waits a full window again.
    assert tasks.requeue_lost_pending_jobs() == 0


def test_pending_sweep_never_starts_jobs_awaiting_manual_start(sweep) -> None:
    sent, _ = sweep
    _pending('sweep-manual', age_seconds=99999, execution=None)
    _pending('sweep-manual-2', age_seconds=99999, execution={'status': 'pending'})
    assert tasks.requeue_lost_pending_jobs() == 0
    assert sent == []


def test_pending_sweep_waits_while_ocr_queue_has_backlog_or_redis_is_unreachable(sweep) -> None:
    sent, state = sweep
    _pending('sweep-backlog', age_seconds=700, execution={'status': 'queued'})
    state['redis'] = _FakeQueueRedis(5)
    assert tasks.requeue_lost_pending_jobs() == 0
    state['redis'] = _FakeQueueRedis(broken=True)
    assert tasks.requeue_lost_pending_jobs() == 0
    assert sent == []


def test_pending_sweep_requeues_very_old_jobs_even_with_backlog(sweep) -> None:
    sent, state = sweep
    _pending('sweep-ancient', age_seconds=7300, execution={'status': 'queued'})
    state['redis'] = _FakeQueueRedis(broken=True)
    assert tasks.requeue_lost_pending_jobs() == 1
    assert [entry[0] for entry in sent] == ['sweep-ancient']


def test_pending_sweep_skips_recent_jobs_and_duplicate_send_is_harmless(sweep, monkeypatch, events) -> None:
    sent, _ = sweep
    _pending('sweep-recent', age_seconds=60, execution={'status': 'queued'})
    assert tasks.requeue_lost_pending_jobs() == 0

    # A duplicate message of a job that already ran is a no-op at the claim.
    _add_job('sweep-dup', JobStatus.RUNNING, heartbeat_at=_now(), claim_token='live')
    calls: list[str] = []
    monkeypatch.setattr(tasks, 'convert_to_markdown_with_details', lambda *a, **k: calls.append('x') or ('# x', {}))
    _deliver('sweep-dup', task_id='dup')
    assert calls == []
    assert _get('sweep-dup').claim_token == 'live'


def test_redispatch_keeps_interactive_lane(monkeypatch, process_job_lanes) -> None:
    """A job whose last attempt came from the interactive lane goes
    back there when the reaper, the PENDING sweep or restart-pending re-send
    it; any other job goes to the bulk lane."""
    sent: list[tuple] = []
    monkeypatch.setattr(tasks.process_job, 'delay', lambda *args: sent.append(args))
    _add_job('redispatch-interactive', JobStatus.PENDING)
    _add_job('redispatch-bulk', JobStatus.PENDING)
    _with_attempts('redispatch-interactive', [{**_running_attempt(), 'queue': 'weave.ingest.ocr.interactive', 'outcome': 'lost'}])
    _with_attempts('redispatch-bulk', [{**_running_attempt(), 'queue': 'weave.ingest.ocr', 'outcome': 'lost'}])
    with TestingSessionLocal() as db:
        tasks.redispatch_job(db.get(Job, 'redispatch-interactive'))
        tasks.redispatch_job(db.get(Job, 'redispatch-bulk'))
    assert process_job_lanes == [('redispatch-interactive', 'weave.ingest.ocr.interactive')]
    assert [entry[0] for entry in sent] == ['redispatch-interactive', 'redispatch-bulk']


def test_redispatch_follows_the_lane_of_the_last_send(monkeypatch, process_job_lanes) -> None:
    """A message nobody claimed (lost before any worker took it) goes back
    to the lane it was sent to, not to the lane of an earlier attempt."""
    from app.services import job_attempts

    monkeypatch.setattr(tasks.process_job, 'delay', lambda *args: None)
    _add_job('lane-unclaimed-interactive', JobStatus.PENDING)
    _add_job('lane-bulk-after-interactive', JobStatus.PENDING)
    _with_attempts('lane-bulk-after-interactive', [{**_running_attempt(), 'queue': 'weave.ingest.ocr.interactive', 'outcome': 'succeeded'}])
    with TestingSessionLocal() as db:
        first = db.get(Job, 'lane-unclaimed-interactive')
        first.processing_info = job_attempts.with_lane(job_attempts.mark_queued(first.processing_info), True)
        second = db.get(Job, 'lane-bulk-after-interactive')
        second.processing_info = job_attempts.with_lane(second.processing_info, False)
        db.commit()
        tasks.redispatch_job(db.get(Job, 'lane-unclaimed-interactive'))
        tasks.redispatch_job(db.get(Job, 'lane-bulk-after-interactive'))
    assert process_job_lanes == [('lane-unclaimed-interactive', 'weave.ingest.ocr.interactive')]


def test_pending_sweep_counts_both_ocr_lanes_as_backlog(sweep) -> None:
    """A message waiting on the interactive lane is not lost: with it
    there, the sweep treats the queue as busy and leaves younger jobs."""
    sent, state = sweep
    _pending('sweep-two-lanes', age_seconds=900, execution={'status': 'queued'})
    state['redis'] = _FakeQueueRedis(0, interactive=1)
    assert tasks.requeue_lost_pending_jobs() == 0
    assert sent == []


def test_redispatch_translates_vl_profile(monkeypatch) -> None:
    _add_job('redispatch-vl', JobStatus.PENDING, profile_id='vl:conn-1')
    sent: list[tuple] = []
    monkeypatch.setattr(tasks.process_job, 'delay', lambda *args: sent.append(args))
    with TestingSessionLocal() as db:
        tasks.redispatch_job(db.get(Job, 'redispatch-vl'))
    assert [entry[:2] for entry in sent] == [('redispatch-vl', 'openai_vision')]


def test_pending_sweep_resends_jobs_waiting_for_a_lost_schema_retry(sweep) -> None:
    # A schema-guard retry refreshes updated_at; one older than the
    # window lost its message.
    sent, _ = sweep
    _pending('sweep-schema-lost', age_seconds=700, execution={'status': 'waiting_for_schema'})
    _pending('sweep-schema-live', age_seconds=30, execution={'status': 'waiting_for_schema'})
    assert tasks.requeue_lost_pending_jobs() == 1
    assert [entry[0] for entry in sent] == ['sweep-schema-lost']


def test_pending_sweep_keeps_going_when_a_send_fails(sweep, monkeypatch) -> None:
    sent, _ = sweep
    _pending('sweep-fail-a', age_seconds=900, execution={'status': 'queued'})
    _pending('sweep-fail-b', age_seconds=800, execution={'status': 'queued'})

    def flaky(*args):
        if args[0] == 'sweep-fail-a':
            raise ConnectionError('broker reset')
        sent.append(args)

    monkeypatch.setattr(tasks.process_job, 'delay', flaky)
    assert tasks.requeue_lost_pending_jobs() == 1
    assert [entry[0] for entry in sent] == ['sweep-fail-b']
    # The unsent one is due again on the next tick; the sent one is not.
    monkeypatch.setattr(tasks.process_job, 'delay', lambda *args: sent.append(args))
    assert tasks.requeue_lost_pending_jobs() == 1
    assert [entry[0] for entry in sent] == ['sweep-fail-b', 'sweep-fail-a']


# --- Cooperative cancel when the claim is gone -----------------------------


def test_heartbeat_signals_lost_claim_when_job_is_deleted_or_taken_over() -> None:
    _add_job('hb-lost', JobStatus.RUNNING, heartbeat_at=_now(), claim_token='mine')
    heartbeat = tasks._Heartbeat('hb-lost', 'mine')
    assert heartbeat._beat() is True and not heartbeat.lost.is_set()

    with TestingSessionLocal() as db:
        db.get(Job, 'hb-lost').claim_token = 'someone-else'
        db.commit()
    assert heartbeat._beat() is False
    assert heartbeat.lost.is_set()

    _add_job('hb-gone', JobStatus.RUNNING, heartbeat_at=_now(), claim_token='mine')
    deleted = tasks._Heartbeat('hb-gone', 'mine')
    with TestingSessionLocal() as db:
        db.query(Job).filter(Job.id == 'hb-gone').delete()
        db.commit()
    assert deleted._beat() is False and deleted.lost.is_set()


def test_heartbeat_db_error_does_not_cancel(monkeypatch) -> None:
    _add_job('hb-dberr', JobStatus.RUNNING, heartbeat_at=_now(), claim_token='mine')
    heartbeat = tasks._Heartbeat('hb-dberr', 'mine')

    class _Broken:
        def execute(self, *a, **k):
            raise RuntimeError('database unavailable')

        def rollback(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(tasks, 'SessionLocal', _Broken)
    assert heartbeat._beat() is True  # keep beating, do not give up the run
    assert not heartbeat.lost.is_set()


def test_cancelled_conversion_of_a_deleted_job_writes_nothing(monkeypatch, events, caplog) -> None:
    """A benchmark variant deleted while it converts: the heartbeat cancels
    the run, which ends quietly -- no FAILED row, no webhook, no error log."""
    import logging

    from app.services.paddle_service import ConversionCancelled

    _add_job('cancel-me', JobStatus.PENDING)
    seen = {}

    def convert(*args, cancel_event=None, **kwargs):
        seen['cancel_event'] = cancel_event
        with TestingSessionLocal() as db:
            db.query(Job).filter(Job.id == 'cancel-me').delete()
            db.commit()
        raise ConversionCancelled('claim gone')

    monkeypatch.setattr(tasks, 'convert_to_markdown_with_details', convert)
    with caplog.at_level(logging.INFO, logger=tasks.logger.name):
        tasks.process_job('cancel-me')

    assert seen['cancel_event'] is not None
    with TestingSessionLocal() as db:
        assert db.get(Job, 'cancel-me') is None
    assert events == []
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR and r.name == tasks.logger.name]
    assert 'cancelled' in caplog.text


def test_queued_message_of_a_cancelled_variant_is_a_no_op(monkeypatch, events) -> None:
    """A cancelled benchmark variant is FAILED; its message still in
    the queue claims nothing and converts nothing."""
    _add_job('cancelled-variant', JobStatus.FAILED, error_message='Cancelled')
    calls: list[str] = []
    monkeypatch.setattr(tasks, 'convert_to_markdown_with_details', lambda *a, **k: calls.append('x') or ('# x', {}))

    tasks.process_job('cancelled-variant')

    assert calls == []
    assert _get('cancelled-variant').status == JobStatus.FAILED


def test_a_cancel_between_claim_and_running_commit_is_not_overwritten(monkeypatch, events) -> None:
    """The portal cancels a variant the moment a worker claims it: the worker's
    pre-conversion writes are fenced by the claim and leave the cancel."""
    _add_job('cancel-race', JobStatus.PENDING)
    calls: list[str] = []
    monkeypatch.setattr(tasks, 'convert_to_markdown_with_details', lambda *a, **k: calls.append('x') or ('# x', {}))
    real = tasks.get_paddle_settings

    def cancel_now():
        with TestingSessionLocal() as db:
            job = db.get(Job, 'cancel-race')
            job.status = JobStatus.FAILED
            job.claim_token = None
            job.processing_info = {**job.processing_info, 'execution': {'status': 'cancelled'}}
            db.commit()
        return real()

    monkeypatch.setattr(tasks, 'get_paddle_settings', cancel_now)
    tasks.process_job('cancel-race')

    job = _get('cancel-race')
    assert calls == []
    assert job.status == JobStatus.FAILED and job.processing_info['execution']['status'] == 'cancelled'


# --- Worker memory and task index per OCR job -------------------------


def _proc_status(monkeypatch, tmp_path, rss_kb: int = 204800) -> None:
    status = tmp_path / 'proc-status'
    status.write_text(f'Name:\tcelery\nVmRSS:\t  {rss_kb} kB\nVmHWM:\t  999999 kB\n')
    monkeypatch.setattr(tasks, '_PROC_STATUS', status)


def _prerun(task) -> None:
    from celery.signals import task_prerun

    task_prerun.send(sender=task, task_id='prerun-id', task=task, args=(), kwargs={})


def test_finished_job_records_worker_memory_and_task_index(monkeypatch, events, tmp_path) -> None:
    """execution.worker_memory: the child's resident memory (rss_mb from
    /proc, rss_peak_mb from ru_maxrss), how many tasks this child process
    has run (task_prerun) and how many of them actually converted a
    document. A duplicate delivery that only no-ops counts as a task, not as
    an OCR job."""
    _proc_status(monkeypatch, tmp_path)
    _add_job('mem-1', JobStatus.PENDING, profile_id='ppocrv6_tiny')
    _add_job('mem-live', JobStatus.RUNNING, heartbeat_at=_now(), claim_token='other-worker')
    _add_job('mem-2', JobStatus.PENDING, profile_id='ppocrv6_tiny')
    monkeypatch.setattr(tasks, 'convert_to_markdown_with_details', lambda *a, **k: ('# ok', {'page_count': 1}))

    _prerun(tasks.process_job)
    tasks.process_job('mem-1', 'ppocrv6_tiny')
    _prerun(tasks.process_job)
    tasks.process_job('mem-live', 'ppocrv6_tiny')  # someone else's live job: no-op
    _prerun(tasks.process_job)
    tasks.process_job('mem-2', 'ppocrv6_tiny')

    first = _get('mem-1').processing_info['execution']['worker_memory']
    second = _get('mem-2').processing_info['execution']['worker_memory']
    assert first['rss_mb'] == 200.0
    assert isinstance(first['rss_peak_mb'], float) and first['rss_peak_mb'] > 0
    assert first['tasks_in_child'] >= 1 and first['ocr_jobs_in_child'] >= 1
    assert second['tasks_in_child'] - first['tasks_in_child'] == 2
    assert second['ocr_jobs_in_child'] - first['ocr_jobs_in_child'] == 1
    assert 'worker_memory' not in (_get('mem-live').processing_info or {}).get('execution', {})


def test_failed_job_records_worker_memory(monkeypatch, events, tmp_path) -> None:
    _proc_status(monkeypatch, tmp_path, rss_kb=102400)
    _add_job('mem-failed', JobStatus.PENDING, profile_id='ppocrv6_tiny')

    def convert(*args, **kwargs):
        raise RuntimeError('pipeline exploded')

    monkeypatch.setattr(tasks, 'convert_to_markdown_with_details', convert)

    tasks.process_job('mem-failed', 'ppocrv6_tiny')

    job = _get('mem-failed')
    assert job.status == JobStatus.FAILED
    memory = job.processing_info['execution']['worker_memory']
    assert memory['rss_mb'] == 100.0
    assert memory['rss_peak_mb'] > 0
    assert memory['ocr_jobs_in_child'] >= 1


def test_worker_memory_without_proc_reports_no_rss(monkeypatch, tmp_path) -> None:
    # macOS dev workers and any system without /proc: the peak still comes
    # from getrusage, the current RSS is unknown rather than guessed.
    monkeypatch.setattr(tasks, '_PROC_STATUS', tmp_path / 'missing')
    memory = tasks._worker_memory()
    assert memory['rss_mb'] is None
    assert memory['rss_peak_mb'] > 0
    assert set(memory) == {'rss_mb', 'rss_peak_mb', 'tasks_in_child', 'ocr_jobs_in_child'}


@pytest.mark.parametrize(('platform', 'maxrss', 'expected'), [('linux', 2048 * 1024, 2048.0), ('darwin', 3 * 1024 * 1024, 3.0)])
def test_rss_peak_reads_ru_maxrss_in_its_platform_unit(monkeypatch, platform, maxrss, expected) -> None:
    # ru_maxrss is KiB on Linux and bytes on macOS.
    import types

    monkeypatch.setattr(tasks.sys, 'platform', platform)
    monkeypatch.setattr(tasks.resource, 'getrusage', lambda who: types.SimpleNamespace(ru_maxrss=maxrss))
    assert tasks._rss_peak_mb() == expected


def _convert_ok(monkeypatch) -> None:
    monkeypatch.setattr(tasks, 'convert_to_markdown_with_details', lambda *args, **kwargs: ('# ok', {'page_count': 1}))


def _broken_connection(*args, **kwargs):
    raise OperationalError('SELECT 1', {}, Exception('server closed the connection unexpectedly'))


@pytest.mark.parametrize('step', ['enqueue', 'auto_release', 'nudge'])
def test_error_after_the_result_is_committed_leaves_the_job_finished(monkeypatch, events, step) -> None:
    from app.workers import publication_tasks

    job_id = f'after-commit-{step}'
    with TestingSessionLocal() as db:
        run = ImportRun(status=ImportRunStatus.FINISHED, scope_type='page', scope_value='1', options={'auto_release': True})
        db.add(run)
        db.commit()
        run_id = run.id
    _add_job(job_id, JobStatus.PENDING, import_run_id=run_id)
    _convert_ok(monkeypatch)
    called: list[str] = []
    for name, target, attribute in (
        ('enqueue', tasks.webhook_tasks, 'enqueue_deliveries'),
        ('auto_release', publication_tasks, 'auto_release_import_jobs'),
        ('nudge', tasks.reingest, 'nudge_for_job'),
    ):
        def _step(*args, name=name, **kwargs):
            called.append(name)
            if name == step:
                _broken_connection()
        monkeypatch.setattr(target, attribute, _step)

    _deliver(job_id)

    job = _get(job_id)
    assert job.status == JobStatus.FINISHED
    assert job.error_message is None
    assert job.result_markdown == '# ok'
    assert events == [(job_id, 'job.finished'), (job_id, 'document.processed')]
    assert called == ['enqueue', 'auto_release', 'nudge']


def test_lost_commit_confirmation_leaves_the_job_finished(monkeypatch, events) -> None:
    _add_job('commit-unconfirmed', JobStatus.PENDING)
    _convert_ok(monkeypatch)

    class _LossySession(TestingSessionLocal.class_):
        def commit(self):
            finishing = any(isinstance(row, Job) and row.status == JobStatus.FINISHED for row in self.dirty)
            super().commit()
            if finishing:
                _broken_connection()

    monkeypatch.setattr(tasks, 'SessionLocal', sessionmaker(
        class_=_LossySession, **{k: v for k, v in TestingSessionLocal.kw.items() if k != 'class_'},
    ))

    _deliver('commit-unconfirmed')

    assert _get('commit-unconfirmed').status == JobStatus.FINISHED
    assert ('commit-unconfirmed', 'job.failed') not in events


def test_conversion_error_still_fails_the_job(monkeypatch, events) -> None:
    _add_job('convert-broken', JobStatus.PENDING)
    monkeypatch.setattr(tasks, 'convert_to_markdown_with_details', _broken_connection)

    _deliver('convert-broken')

    assert _get('convert-broken').status == JobStatus.FAILED
    assert events == [('convert-broken', 'job.failed')]
