"""Automatic restart of Confluence import runs: the periodic stale-run reaper
(app/workers/tasks.py's reap_stale_import_runs), transient-failure deferral
and per-page retries in app/workers/import_tasks.py, and the continuation
send that must never fail a run. Reuses test_import_tasks' fake client and
DB helpers."""

from datetime import datetime, timedelta, timezone

import pytest
from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError

from app.core.config import settings
from app.models.models import ImportRun, ImportRunStatus, Job
from app.services.confluence import ConfluenceError, is_transient
from app.services.safe_fetch import SafeFetchError
from app.workers import import_tasks, publication_tasks
from app.workers import tasks as worker_tasks
from app.workers.celery_app import celery_app
from app.workers.import_tasks import import_confluence
from conftest import TestingSessionLocal
from test_import_tasks import (  # noqa: F401 -- `sent`/`client_holder` are fixtures
    PDF_BYTES,
    _attachment,
    _db,
    _drain_continuations,
    _get_run,
    _make_owner,
    _make_run,
    _make_source,
    _page,
    _run_jobs,
    _three_page_tree,
    client_holder,
    sent,
)


def _stale() -> datetime:
    return datetime.now(timezone.utc) - timedelta(seconds=settings.import_stale_run_seconds * 2)


def _set_run(run_id: str, **values) -> None:
    db = _db()
    try:
        db.execute(update(ImportRun).where(ImportRun.id == run_id).values(**values))
        db.commit()
    finally:
        db.close()


def _drain_run(sent: list, run_id: str, max_rounds: int = 20) -> None:
    """Replay only this run's captured continuations (other test modules
    leave stale runs of their own in the shared DB, which the reaper picks
    up too)."""
    rounds = 0
    while True:
        mine = [entry for entry in sent if entry[0] == 'import_confluence' and entry[1][0] == run_id]
        if not mine:
            return
        sent.remove(mine[0])
        rounds += 1
        assert rounds <= max_rounds, 'continuation loop did not terminate'
        import_confluence(*mine[0][1])


@pytest.fixture(autouse=True)
def _no_stale_runs_left_behind():
    """Every test here leaves deliberately stale runs in the shared DB; a
    later module calling requeue_running_jobs_after_restart (test_api) would
    otherwise re-send them through the real broker."""
    yield
    db = _db()
    try:
        db.execute(
            update(ImportRun)
            .where(ImportRun.status.in_([ImportRunStatus.PENDING, ImportRunStatus.RUNNING]))
            .values(status=ImportRunStatus.CANCELLED)
        )
        db.commit()
    finally:
        db.close()


@pytest.fixture()
def sent_with_kwargs(monkeypatch):
    """Like `sent`, but keeps the send_task kwargs (countdown)."""
    monkeypatch.setattr(import_tasks, 'SessionLocal', TestingSessionLocal)
    monkeypatch.setattr(worker_tasks, 'SessionLocal', TestingSessionLocal)
    captured: list[tuple[str, list, dict]] = []
    monkeypatch.setattr(celery_app, 'send_task', lambda name, args=None, **kw: captured.append((name, list(args or []), kw)))
    return captured


# --- classification -------------------------------------------------------------


def test_transient_classification() -> None:
    assert is_transient(ConfluenceError('x', status_code=429))
    assert is_transient(ConfluenceError('x', status_code=503))
    assert is_transient(ConfluenceError('x', transient=True))
    assert not is_transient(ConfluenceError('x', status_code=404))
    assert not is_transient(ConfluenceError('x'))
    assert not is_transient(ValueError('x'))
    assert SafeFetchError('request failed', transient=True).transient
    assert not SafeFetchError('blocked').transient


# --- reaper ---------------------------------------------------------------------


def test_reaper_requeues_stale_runs_and_skips_live_and_in_flight_ones(sent) -> None:
    owner = _make_owner()
    source = _make_source(owner.id)
    stale_running = _make_run(owner.id, source)
    _set_run(stale_running, status=ImportRunStatus.RUNNING, chunk_seq=2, updated_at=_stale())
    stale_pending = _make_run(owner.id, source)
    _set_run(stale_pending, status=ImportRunStatus.PENDING, chunk_seq=0, updated_at=_stale())
    live = _make_run(owner.id, source)
    _set_run(live, status=ImportRunStatus.RUNNING, chunk_seq=3, updated_at=datetime.now(timezone.utc))
    in_flight = _make_run(owner.id, source)
    _set_run(
        in_flight, status=ImportRunStatus.RUNNING, chunk_seq=2, updated_at=_stale(),
        state={'frontier': [], 'visited': {}, 'errors': [], 'requeued_at': datetime.now(timezone.utc).isoformat()},
    )

    mine = {stale_running, stale_pending, live, in_flight}

    def _my_sends() -> list[tuple[str, list]]:
        # Other test modules leave stale runs of their own in the shared DB;
        # only this test's runs are asserted on.
        return [entry for entry in sent if entry[1][0] in mine]

    assert worker_tasks.reap_stale_import_runs() >= 2

    assert sorted(_my_sends()) == sorted([('import_confluence', [stale_running, 1]), ('import_confluence', [stale_pending, 0])])
    requeued = _get_run(stale_running)
    assert requeued.status == ImportRunStatus.RUNNING
    assert requeued.state['requeued_at']
    assert 'recoveries' not in requeued.state  # the reaper never counts; the reclaim does
    # updated_at must NOT be refreshed: the replay relies on the run still
    # looking stale for import_confluence's lease reclaim.
    assert requeued.updated_at.replace(tzinfo=timezone.utc) < datetime.now(timezone.utc) - timedelta(
        seconds=settings.import_stale_run_seconds
    )
    assert 'requeued_at' not in _get_run(live).state
    assert _get_run(in_flight).state['requeued_at'] != requeued.state['requeued_at']

    # The runs just requeued are now "in flight" -- a second tick leaves them alone.
    sent.clear()
    worker_tasks.reap_stale_import_runs()
    assert _my_sends() == []


def test_reaper_skips_a_run_that_moved_under_it(sent, monkeypatch) -> None:
    # A slow-but-alive worker commits between the reaper's read and its
    # UPDATE: the guarded UPDATE must not clobber the newer state, and no
    # replay is sent for that run. Simulated by handing the reaper rows that
    # are one chunk BEHIND what the database holds.
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id))
    _set_run(
        run_id, status=ImportRunStatus.RUNNING, chunk_seq=3, updated_at=_stale(),
        state={'frontier': [], 'visited': {'100': None}, 'errors': []},
    )

    class _Rows:
        def __init__(self, rows):
            self._rows = rows

        def all(self):
            return self._rows

    def _session_with_stale_reads():
        db = TestingSessionLocal()
        real_scalars = db.scalars

        def scalars(statement, *args, **kwargs):
            rows = real_scalars(statement, *args, **kwargs).all()
            for row in rows:
                if isinstance(row, ImportRun) and row.id == run_id:
                    db.expunge(row)
                    row.chunk_seq -= 1  # what the reaper "read" before the worker moved on
            return _Rows(rows)

        db.scalars = scalars
        return db

    monkeypatch.setattr(worker_tasks, 'SessionLocal', _session_with_stale_reads)
    sent.clear()
    worker_tasks.reap_stale_import_runs()

    assert [entry for entry in sent if entry[1][0] == run_id] == []
    run = _get_run(run_id)
    assert run.chunk_seq == 3
    assert run.state['visited'] == {'100': None}
    assert 'requeued_at' not in run.state


def test_reclaim_fails_a_run_beyond_max_consecutive_lost_workers(sent, client_holder) -> None:
    client_holder['client'] = _three_page_tree()
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id))
    _set_run(
        run_id, status=ImportRunStatus.RUNNING, chunk_seq=1, updated_at=_stale(), error_message='boom (automatic restart pending)',
        state={'frontier': [['100', 0]], 'visited': {}, 'errors': [], 'recoveries': settings.import_max_recoveries},
    )

    assert worker_tasks.reap_stale_import_runs() >= 1
    _drain_run(sent, run_id)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FAILED
    assert f'worker was lost {settings.import_max_recoveries} times in a row' in run.error_message
    assert 'last error: boom' in run.error_message
    assert run.finished_at is not None


def test_lost_worker_budget_counts_consecutive_losses_only(sent, client_holder) -> None:
    client_holder['client'] = _three_page_tree()
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id))
    _set_run(
        run_id, status=ImportRunStatus.RUNNING, chunk_seq=1, updated_at=_stale(),
        state={'frontier': [['100', 0]], 'visited': {}, 'errors': [], 'recoveries': settings.import_max_recoveries - 1},
    )

    assert worker_tasks.reap_stale_import_runs() >= 1
    _drain_run(sent, run_id)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FINISHED
    assert run.state['recoveries'] == 0  # the chunk got through -> budget reset


def test_reaper_replay_resumes_a_lost_run_to_completion(sent, client_holder) -> None:
    client_holder['client'] = _three_page_tree()
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id))
    # The worker claimed chunk 0 (seq -> 1) and died before importing anything.
    _set_run(run_id, status=ImportRunStatus.RUNNING, chunk_seq=1, started_at=_stale(), updated_at=_stale())

    assert worker_tasks.reap_stale_import_runs() >= 1
    _drain_run(sent, run_id)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FINISHED
    assert run.pages_imported == 3
    assert run.state['recoveries'] == 0  # counted at the reclaim, reset once the chunk completed
    assert 'requeued_at' in run.state


def _record_housekeeping(monkeypatch, *, failing: str | None = None) -> list[str]:
    from app.services import reingest
    from app.workers import webhook_tasks

    calls: list[str] = []

    def _step(name):
        def run(*args, **kwargs):
            calls.append(name)
            if name == failing:
                raise RuntimeError(f'{name} broke')
        return run

    monkeypatch.setattr(worker_tasks, 'reap_stale_running_jobs', _step('jobs'))
    monkeypatch.setattr(worker_tasks, 'requeue_lost_pending_jobs', _step('pending'))
    monkeypatch.setattr(worker_tasks, 'reap_stale_import_runs', _step('runs'))
    monkeypatch.setattr(webhook_tasks, 'reconcile_pending_webhooks', _step('webhooks'))
    monkeypatch.setattr(publication_tasks, 'sweep_auto_release', _step('auto_release'))
    monkeypatch.setattr(publication_tasks.object_store, 'collect_garbage', _step('gc'))
    monkeypatch.setattr(reingest, 'nudge_active_runs', _step('reingest'))
    return calls


def test_housekeeping_runs_both_reapers(monkeypatch) -> None:
    calls = _record_housekeeping(monkeypatch)

    publication_tasks._housekeeping()

    # Fixed order: job reaper, PENDING sweep, run reaper,
    # webhook reconciler, auto-release sweep, then the rest.
    assert calls == ['jobs', 'pending', 'runs', 'webhooks', 'auto_release', 'gc', 'reingest']


@pytest.mark.parametrize('failing', ['jobs', 'pending', 'runs', 'webhooks', 'auto_release', 'gc'])
def test_one_failing_housekeeping_step_never_skips_the_others(monkeypatch, failing) -> None:
    calls = _record_housekeeping(monkeypatch, failing=failing)

    publication_tasks._housekeeping()

    assert calls == ['jobs', 'pending', 'runs', 'webhooks', 'auto_release', 'gc', 'reingest']


# --- transient setup failures ---------------------------------------------------


def test_transient_setup_failure_defers_the_chunk_with_backoff(sent_with_kwargs, monkeypatch) -> None:
    def _unavailable(**kwargs):
        raise ConfluenceError('Confluence API request returned HTTP 503', status_code=503)

    monkeypatch.setattr(import_tasks, 'create_client', _unavailable)
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id))

    import_confluence(run_id, 0)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.RUNNING
    assert run.state['transient_retries'] == 1
    assert 'automatic retry in 60s' in run.error_message
    # Replayed with the CURRENT seq (an ordinary continuation, claimable
    # right away despite the fresh heartbeat) after the first backoff step.
    assert sent_with_kwargs == [('import_confluence', [run_id, 1], {'countdown': 60})]

    # Second failure doubles the backoff; once Confluence is back, the
    # replayed message proceeds and the run finishes.
    import_confluence(*sent_with_kwargs.pop()[1])
    assert _get_run(run_id).state['transient_retries'] == 2
    assert sent_with_kwargs[-1][2] == {'countdown': 120}
    monkeypatch.setattr(import_tasks, 'create_client', lambda **kwargs: _three_page_tree())
    name, args, _ = sent_with_kwargs.pop()
    import_confluence(*args)
    while sent_with_kwargs:
        name, args, _ = sent_with_kwargs.pop(0)
        if name == 'import_confluence':
            import_confluence(*args)
    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FINISHED
    assert run.pages_imported == 3
    assert run.error_message is None
    assert run.state['transient_retries'] == 0  # reset by the first successful page fetch


def test_transient_setup_failure_gives_up_after_max_recoveries(sent_with_kwargs, monkeypatch) -> None:
    def _unavailable(**kwargs):
        raise ConfluenceError('Confluence API request returned HTTP 429', status_code=429)

    monkeypatch.setattr(import_tasks, 'create_client', _unavailable)
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id))
    _set_run(
        run_id,
        state={'frontier': [['100', 0]], 'visited': {}, 'errors': [], 'transient_retries': settings.import_max_recoveries},
    )

    import_confluence(run_id, 0)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FAILED
    assert 'gave up after' in run.error_message
    assert sent_with_kwargs == []


def test_non_transient_setup_failure_still_fails_immediately(sent, monkeypatch) -> None:
    def _broken(**kwargs):
        raise ConfluenceError('unknown auth type')

    monkeypatch.setattr(import_tasks, 'create_client', _broken)
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id))

    import_confluence(run_id, 0)

    assert _get_run(run_id).status == ImportRunStatus.FAILED
    assert sent == []


# --- transient per-page failures ------------------------------------------------


def test_transient_page_failure_requeues_the_page_and_defers_the_chunk(sent_with_kwargs, client_holder) -> None:
    client = _three_page_tree()
    failures = {'101': 2}

    def _flaky(page_id: str) -> None:
        if failures.get(page_id, 0) > 0:
            failures[page_id] -= 1
            raise ConfluenceError('Confluence API request returned HTTP 429', status_code=429)

    client.on_fetch = _flaky
    client_holder['client'] = client
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id))

    import_confluence(run_id, 0)
    # The chunk ended at the first transient failure with a BACKED-OFF
    # continuation (never an immediate re-pop of the same page).
    assert sent_with_kwargs[-1][2] == {'countdown': 60}
    mid = _get_run(run_id)
    assert mid.status == ImportRunStatus.RUNNING
    assert mid.state['frontier'][-1][0] == '101'
    assert 'automatic retry in 60s' in mid.error_message

    countdowns: list[int | None] = []
    while sent_with_kwargs:
        name, args, kwargs = sent_with_kwargs.pop(0)
        if name == 'import_confluence':
            countdowns.append(kwargs.get('countdown'))
            import_confluence(*args)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FINISHED
    assert run.pages_imported == 3
    assert run.pages_failed == 0
    assert run.state['page_retries'] == {'101': 2}
    assert run.state['errors'] == []
    assert run.error_message is None
    # Retried at the END of the frontier, each time after a backoff; the
    # successful import of 102 in between reset the deferral budget, so the
    # second deferral starts over at 60s.
    assert client.fetched == ['100', '101', '102', '101', '101']
    assert countdowns[:2] == [60, 60]


def test_transient_page_failure_counts_as_failed_after_the_retry_budget(sent, client_holder) -> None:
    client = _three_page_tree()

    def _always_down(page_id: str) -> None:
        if page_id == '102':
            raise ConfluenceError('Confluence API request returned HTTP 502', status_code=502)

    client.on_fetch = _always_down
    client_holder['client'] = client
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id))

    import_confluence(run_id, 0)
    _drain_continuations(sent)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FINISHED
    assert run.pages_imported == 2
    assert run.pages_failed == 1
    assert run.state['page_retries'] == {'102': import_tasks._PAGE_TRANSIENT_RETRIES}
    assert [entry['page_id'] for entry in run.state['errors']] == ['102']
    assert client.fetched.count('102') == import_tasks._PAGE_TRANSIENT_RETRIES + 1


# --- lost continuation / retryable crash -----------------------------------------


def test_continuation_send_failure_leaves_the_run_running_for_the_reaper(sent, client_holder, monkeypatch) -> None:
    client_holder['client'] = _three_page_tree()
    monkeypatch.setattr(settings, 'import_chunk_pages', 1)
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id))

    def _broker_down(name, args=None, **kw):
        raise RuntimeError('broker unreachable')

    monkeypatch.setattr(celery_app, 'send_task', _broker_down)
    import_confluence(run_id, 0)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.RUNNING  # never failed by a lost continuation
    assert run.pages_imported == 1
    assert run.state['frontier']

    # Once its heartbeat is stale the reaper replays it, and the run finishes.
    _set_run(run_id, updated_at=_stale())
    monkeypatch.setattr(celery_app, 'send_task', lambda name, args=None, **kw: sent.append((name, list(args or []))))
    assert worker_tasks.reap_stale_import_runs() >= 1
    _drain_run(sent, run_id)
    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FINISHED
    assert run.pages_imported == 3


def test_retryable_crash_leaves_the_run_running_instead_of_failing_it(sent, client_holder, monkeypatch) -> None:
    client_holder['client'] = _three_page_tree()
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id))

    def _db_gone(*args, **kwargs):
        raise OperationalError('COMMIT', {}, Exception('server closed the connection unexpectedly'))

    monkeypatch.setattr(import_tasks, '_finalize_run', _db_gone)
    before = _get_run(run_id)
    import_confluence(run_id, 0)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.RUNNING
    assert 'server closed the connection' in run.error_message
    assert run.error_message.endswith('(automatic restart pending)')
    # The note must not refresh the heartbeat the reaper waits for.
    assert run.updated_at == _get_run(run_id).updated_at


def _record_outcomes(monkeypatch) -> list:
    recorded: list = []
    real = import_tasks._record_refresh_outcome

    def _spy(db, run, *, error):
        recorded.append((run.id, error))
        real(db, run, error=error)

    monkeypatch.setattr(import_tasks, '_record_refresh_outcome', _spy)
    return recorded


def test_non_retryable_crash_fails_the_run_while_the_lease_is_owned(sent, client_holder, monkeypatch) -> None:
    """The fenced terminal write still fails a run this execution
    owns, and records the sync outcome."""
    client_holder['client'] = _three_page_tree()
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id))
    recorded = _record_outcomes(monkeypatch)

    def _bug(*args, **kwargs):
        raise ValueError('programming error')

    monkeypatch.setattr(import_tasks, '_finalize_run', _bug)
    import_confluence(run_id, 0)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FAILED
    assert run.error_message == 'programming error'
    assert run.finished_at is not None
    assert recorded == [(run_id, 'programming error')]


def test_non_retryable_crash_after_lease_loss_does_not_fail_the_new_owners_run(
    sent, client_holder, monkeypatch
) -> None:
    """An execution superseded by a stale reclaim (chunk_seq moved
    on) that then hits a non-retryable error must not flip the run, which
    another execution now owns, to FAILED."""
    client_holder['client'] = _three_page_tree()
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id))
    recorded = _record_outcomes(monkeypatch)

    def _reclaimed_then_bug(db, run, state, claimed_seq):
        db.rollback()
        other = _db()
        try:
            other.execute(
                update(ImportRun).where(ImportRun.id == run_id).values(chunk_seq=ImportRun.chunk_seq + 1)
            )
            other.commit()
        finally:
            other.close()
        raise ValueError('programming error')

    monkeypatch.setattr(import_tasks, '_finalize_run', _reclaimed_then_bug)
    import_confluence(run_id, 0)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.RUNNING
    assert run.finished_at is None
    assert run.error_message in (None, '')
    assert recorded == []


def test_non_retryable_failure_inside_the_claim_fails_an_unclaimed_run(sent, monkeypatch) -> None:
    """Failure before the claim: no lease is held yet, so the run
    is failed only while it still sits at the seq this delivery was sent to
    claim."""
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id))

    def _bug(*args, **kwargs):
        raise ValueError('claim bug')

    monkeypatch.setattr(import_tasks, '_claim_chunk', _bug)
    import_confluence(run_id, 0)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FAILED
    assert run.error_message == 'claim bug'


def test_non_retryable_failure_inside_the_claim_leaves_a_run_claimed_elsewhere(sent, monkeypatch) -> None:
    """Failure before the claim: if another execution already
    claimed the run (chunk_seq moved past this delivery's seq), the failing
    delivery must not touch it."""
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id))
    _set_run(run_id, status=ImportRunStatus.RUNNING, chunk_seq=1)

    def _bug(*args, **kwargs):
        raise ValueError('claim bug')

    monkeypatch.setattr(import_tasks, '_claim_chunk', _bug)
    import_confluence(run_id, 0)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.RUNNING
    assert run.finished_at is None


def test_local_os_errors_are_not_retryable() -> None:
    assert not import_tasks._is_retryable_failure(PermissionError('read-only tmp dir'))
    assert not import_tasks._is_retryable_failure(FileNotFoundError('gone'))
    assert import_tasks._is_retryable_failure(ConnectionResetError('peer reset'))
    assert import_tasks._is_retryable_failure(TimeoutError('timed out'))
    assert import_tasks._is_retryable_failure(ConfluenceError('x', status_code=503))


def _down(page_ids: set[str], status_code: int = 500):
    def fail(page_id: str) -> None:
        if page_id in page_ids:
            raise ConfluenceError(f'HTTP {status_code}', status_code=status_code)

    return fail


def _wide_tree(count: int):
    client = _three_page_tree()
    children = [str(number) for number in range(101, 101 + count)]
    client.pages.update({page_id: _page(page_id, f'Child {page_id}', '<p>body</p>') for page_id in children})
    client.children = {'100': children}
    client.attachments = {}
    return client


@pytest.mark.parametrize('broken', [
    {'103', '106', '107'},
    {str(number) for number in range(101, 109)},
    {str(number) for number in range(103, 111)},
])
def test_permanently_failing_pages_do_not_fail_the_run(sent, client_holder, broken) -> None:
    client = client_holder['client'] = _wide_tree(10)
    client.on_fetch = _down(broken)
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id))

    import_confluence(run_id, 0)
    _drain_continuations(sent, max_rounds=60)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FINISHED
    assert run.pages_imported == 11 - len(broken)
    assert run.pages_failed == len(broken)
    assert {entry['page_id'] for entry in run.state['errors']} == broken
    assert run.error_message is None


def test_an_outage_fails_the_run_after_a_bounded_number_of_requests(sent, client_holder) -> None:
    client = client_holder['client'] = _wide_tree(45)
    client.on_fetch = lambda page_id: _down(set(client.pages))(page_id) if len(client.fetched) > 1 else None
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id))

    import_confluence(run_id, 0)
    _drain_continuations(sent, max_rounds=60)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FAILED
    assert 'failures in a row' in run.error_message
    assert len(client.fetched) == 1 + import_tasks._MAX_PAGE_FAILURES_IN_A_ROW + 2


def test_a_large_broken_section_does_not_block_the_pages_behind_it(sent, client_holder) -> None:
    client = client_holder['client'] = _wide_tree(45)
    broken = set(client.children['100'][:40])
    client.on_fetch = _down(broken)
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id))

    import_confluence(run_id, 0)
    _drain_continuations(sent, max_rounds=60)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FINISHED
    assert run.pages_imported == 6
    assert run.pages_failed == len(broken)


@pytest.mark.parametrize('status_code, expected', [(404, ImportRunStatus.FINISHED), (503, ImportRunStatus.FAILED)])
def test_any_answer_of_the_source_rules_out_an_outage(sent, client_holder, status_code, expected) -> None:
    client = client_holder['client'] = _wide_tree(30)
    down = _down(set(client.children['100']))

    def fetch(page_id: str) -> None:
        down(page_id)
        if len(client.fetched) > 1:
            raise ConfluenceError(f'HTTP {status_code}', status_code=status_code)

    client.on_fetch = fetch
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id))

    import_confluence(run_id, 0)
    _drain_continuations(sent, max_rounds=60)
    assert _get_run(run_id).status == expected


def test_a_transient_failure_to_list_children_is_retried(sent_with_kwargs, client_holder) -> None:
    client = client_holder['client'] = _three_page_tree()
    real = client.iter_children
    failures = [429, 503]

    def flaky(page_id: str):
        if page_id == '100' and failures:
            raise ConfluenceError('busy', status_code=failures.pop(0))
        return real(page_id)

    client.iter_children = flaky
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id))

    import_confluence(run_id, 0)
    countdowns = []
    while sent_with_kwargs:
        name, args, kwargs = sent_with_kwargs.pop(0)
        if name == 'import_confluence':
            countdowns.append(kwargs.get('countdown'))
            import_confluence(*args)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FINISHED
    assert run.pages_imported == 3
    assert run.state['errors'] == []
    assert countdowns == [60, 120]
    assert client.fetched == ['100', '101', '102']


def test_children_that_stay_unlistable_are_recorded_after_the_retries(sent, client_holder) -> None:
    client = client_holder['client'] = _three_page_tree()
    calls = []

    def down(page_id: str):
        calls.append(page_id)
        raise ConfluenceError('busy', status_code=503)

    client.iter_children = down
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id))

    import_confluence(run_id, 0)
    _drain_continuations(sent)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FINISHED
    assert len(calls) == import_tasks._PAGE_TRANSIENT_RETRIES + 1
    assert [entry['page_id'] for entry in run.state['errors']] == ['100']


class _WorkerKilled(BaseException):
    pass


def _kill_and_reclaim(sent, run_id: str) -> None:
    with pytest.raises(_WorkerKilled):
        import_confluence(run_id, 0)
    _set_run(run_id, updated_at=_stale())
    import_confluence(run_id, 0)
    _drain_continuations(sent)


def test_a_worker_lost_while_listing_children_loses_no_page(sent, client_holder) -> None:
    client = client_holder['client'] = _three_page_tree()
    real = client.iter_children

    def killed(page_id: str):
        client.iter_children = real
        raise _WorkerKilled()

    client.iter_children = killed
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id))
    _kill_and_reclaim(sent, run_id)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FINISHED
    assert run.pages_imported == 3
    assert run.state['errors'] == []
    assert client.fetched == ['100', '101', '102']


def test_a_worker_lost_between_attachments_leaves_a_note_and_loses_no_page(sent, client_holder) -> None:
    client = client_holder['client'] = _three_page_tree()

    def killed() -> bytes:
        raise _WorkerKilled()

    lost = _attachment('100', 'lost.pdf', PDF_BYTES)
    lost._fetch = killed
    client.attachments['100'].append(lost)
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id))
    _kill_and_reclaim(sent, run_id)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FINISHED
    assert run.pages_imported == 3
    assert [entry['page_id'] for entry in run.state['errors']] == ['100']
    assert 'attachments' in run.state['errors'][0]['error']
    assert run.state['discovery_complete'] is True
    assert sorted(client.fetched) == ['100', '101', '102']


def test_a_soft_time_limit_between_attachments_loses_no_child_page(sent, client_holder) -> None:
    client = client_holder['client'] = _three_page_tree()

    def limit() -> bytes:
        raise SoftTimeLimitExceeded()

    late = _attachment('100', 'late.pdf', PDF_BYTES)
    late._fetch = limit
    client.attachments['100'].append(late)
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id))
    import_confluence(run_id, 0)
    _drain_continuations(sent)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FINISHED
    assert run.pages_imported == 3
    assert [entry['page_id'] for entry in run.state['errors']] == ['100']


def test_a_broker_error_for_attachment_ocr_does_not_fail_the_page(client_holder, monkeypatch) -> None:
    client = client_holder['client'] = _three_page_tree()
    client.attachments['100'].append(_attachment('100', 'root.pdf', PDF_BYTES))
    monkeypatch.setattr(import_tasks, 'SessionLocal', TestingSessionLocal)
    continuations = []

    def send(name, args=None, **kwargs):
        if name == 'process_job':
            raise OperationalError('redis is gone', None, Exception('redis is gone'))
        continuations.append((name, list(args or [])))

    monkeypatch.setattr(celery_app, 'send_task', send)
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id), options={'ocr_attachments': True, 'ocr_profile_id': 'ppocrv6_small'})
    import_confluence(run_id, 0)
    _drain_continuations(continuations)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FINISHED
    assert (run.pages_imported, run.pages_failed) == (3, 0)
    with _db() as db:
        assert db.scalar(select(Job.id).where(Job.id == run.state['visited']['100'])) is not None
    assert len(_run_jobs(run_id)) == 5
