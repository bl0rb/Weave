"""Step 4 ride-along: Celery task hard/soft time limits + the matching
broker visibility_timeout.

Long CPU-bound OCR tasks shouldn't hang a worker slot forever, and if
Redis's visibility_timeout is shorter than the hard time limit a
still-running task can be considered lost and redelivered to another
worker -- duplicating the OCR work -- before the original attempt's hard
limit even fires. These tests assert both are actually wired into
celery_app.conf, and that the invariant (visibility_timeout >= hard limit)
holds even if someone misconfigures the two independently via env/settings.
"""

import importlib

from app.core.config import settings


def _reload_celery_app():
    """celery_app.py reads settings.celery_* at import time, so exercising a
    different configuration requires a fresh import rather than reusing the
    module-level `celery_app` singleton other modules already imported."""
    import app.workers.celery_app as celery_app_module

    return importlib.reload(celery_app_module)


def test_celery_conf_has_soft_and_hard_time_limits() -> None:
    celery_app_module = _reload_celery_app()

    conf = celery_app_module.celery_app.conf
    assert conf.task_soft_time_limit == settings.celery_task_soft_time_limit_seconds
    assert conf.task_time_limit == settings.celery_task_time_limit_seconds


def test_celery_conf_soft_limit_is_less_than_hard_limit_by_default() -> None:
    celery_app_module = _reload_celery_app()

    conf = celery_app_module.celery_app.conf
    assert conf.task_soft_time_limit < conf.task_time_limit


def test_broker_visibility_timeout_at_least_matches_hard_time_limit() -> None:
    celery_app_module = _reload_celery_app()

    conf = celery_app_module.celery_app.conf
    visibility_timeout = conf.broker_transport_options['visibility_timeout']
    assert visibility_timeout >= conf.task_time_limit


def test_visibility_timeout_is_clamped_up_if_configured_below_hard_limit(monkeypatch) -> None:
    # A misconfiguration (e.g. someone bumps the hard limit in one place but
    # forgets the broker visibility_timeout) must not silently reintroduce
    # the "task redelivered mid-flight" bug -- celery_app.py should clamp it
    # rather than trust the configured value blindly.
    monkeypatch.setattr(settings, 'celery_task_time_limit_seconds', 3600)
    monkeypatch.setattr(settings, 'celery_task_soft_time_limit_seconds', 3000)
    monkeypatch.setattr(settings, 'celery_broker_visibility_timeout_seconds', 600)

    celery_app_module = _reload_celery_app()

    conf = celery_app_module.celery_app.conf
    assert conf.task_time_limit == 3600
    assert conf.broker_transport_options['visibility_timeout'] >= 3600


def test_task_acks_late_and_reject_on_worker_lost_still_set() -> None:
    # Pre-existing crash-recovery semantics (Step 4 must not regress these):
    # a worker killed mid-task should not silently ack the message.
    celery_app_module = _reload_celery_app()

    conf = celery_app_module.celery_app.conf
    assert conf.task_acks_late is True
    assert conf.task_reject_on_worker_lost is True


def test_ocr_runs_on_its_own_queue_everything_else_on_the_default_queue() -> None:
    # ADR-0001: the OCR pool (-Q weave.ingest.ocr) must only ever receive
    # process_job, and every other task must reach the I/O pool.
    celery_app_module = _reload_celery_app()
    router = celery_app_module.celery_app.amqp.router

    assert router.route({}, 'process_job')['queue'].name == 'weave.ingest.ocr'
    for name in ('import_confluence', 'deliver_webhook', 'publication_tick', 'deliver_release'):
        assert router.route({}, name)['queue'].name == 'weave.ingest.default'


def test_interactive_jobs_go_to_their_own_ocr_lane(monkeypatch) -> None:
    """A single upload, a restart or a comparison variant does not
    wait behind a bulk collection start: enqueue_process_job sends it to
    the interactive lane, which every OCR worker also consumes."""
    from app.workers import celery_app as celery_app_module
    from app.workers import tasks

    assert celery_app_module.OCR_INTERACTIVE_QUEUE == 'weave.ingest.ocr.interactive'
    published: list[tuple] = []
    monkeypatch.setattr(
        tasks.process_job, 'apply_async',
        lambda args=None, kwargs=None, **options: published.append((tuple(args), options.get('queue'))),
    )
    tasks.enqueue_process_job('j1', 'ppocrv6_tiny', 'single', None, None, interactive=True)
    tasks.enqueue_process_job('j2', 'ppocrv6_tiny', 'collection', None, None)
    assert published == [
        (('j1', 'ppocrv6_tiny', 'single', None, None), 'weave.ingest.ocr.interactive'),
        (('j2', 'ppocrv6_tiny', 'collection', None, None), None),
    ]


def test_publish_stamps_enqueued_at_once() -> None:
    # Every message carries the moment it was first published, so a
    # worker can tell queue wait from run time. The receiver hangs on
    # before_task_publish (connected at import, also in the API process),
    # and setdefault keeps an existing stamp.
    from datetime import datetime, timedelta, timezone

    from celery.signals import before_task_publish

    from app.workers.celery_app import ENQUEUED_AT_HEADER

    headers = {'id': 'task-1', 'task': 'process_job'}
    before_task_publish.send(sender='process_job', headers=headers, body=((), {}, {}))
    stamped = headers[ENQUEUED_AT_HEADER]
    parsed = datetime.fromisoformat(stamped)
    assert parsed.tzinfo is not None
    assert abs(datetime.now(timezone.utc) - parsed) < timedelta(seconds=60)

    before_task_publish.send(sender='process_job', headers=headers, body=((), {}, {}))
    assert headers[ENQUEUED_AT_HEADER] == stamped


def test_enqueued_at_reads_header() -> None:
    from datetime import datetime, timezone

    from celery.app.task import Context

    from app.workers.celery_app import ENQUEUED_AT_HEADER, enqueued_at

    assert ENQUEUED_AT_HEADER == 'weave_enqueued_at'
    request = Context({ENQUEUED_AT_HEADER: '2026-12-13T10:00:00+00:00'})
    assert enqueued_at(request) == datetime(2026, 12, 13, 10, 0, tzinfo=timezone.utc)
    # A naive stamp is UTC; a missing or unreadable one is unknown.
    assert enqueued_at(Context({ENQUEUED_AT_HEADER: '2026-12-13T10:00:00'})) == datetime(
        2026, 12, 13, 10, 0, tzinfo=timezone.utc
    )
    assert enqueued_at(Context()) is None
    assert enqueued_at(Context({ENQUEUED_AT_HEADER: 'yesterday'})) is None
    assert enqueued_at(None) is None



def test_publish_path_stamps_new_and_retried_messages() -> None:
    # The publish stamp through Celery's real publish path (in-memory broker): a new
    # message is stamped; a caller's stamp is kept; a retry (Celery's
    # retries header > 0, which carries the old request's headers along)
    # gets a fresh one.
    from datetime import datetime, timedelta, timezone

    from app.workers.celery_app import ENQUEUED_AT_HEADER, celery_app

    old = '2026-01-01T00:00:00+00:00'

    def publish(conn, **options) -> dict:
        celery_app.send_task('process_job', args=['x'], connection=conn, ignore_result=True, **options)
        message = conn.SimpleQueue('weave.ingest.ocr').get(timeout=2)
        message.ack()
        return message.headers

    with celery_app.connection_for_write('memory://') as conn:
        fresh = publish(conn)
        kept = publish(conn, headers={ENQUEUED_AT_HEADER: old})
        retried = publish(conn, headers={ENQUEUED_AT_HEADER: old}, retries=1)

    stamp = datetime.fromisoformat(fresh[ENQUEUED_AT_HEADER])
    assert abs(datetime.now(timezone.utc) - stamp) < timedelta(seconds=60)
    assert kept[ENQUEUED_AT_HEADER] == old
    assert retried[ENQUEUED_AT_HEADER] != old
    assert abs(datetime.now(timezone.utc) - datetime.fromisoformat(retried[ENQUEUED_AT_HEADER])) < timedelta(seconds=60)


def test_process_job_uses_the_job_request_class() -> None:
    # The hard-limit and worker-death hooks live on process_job's
    # Request class and rely on Celery 5.7 internals (Request.on_timeout /
    # on_failure signatures, _already_cancelled / _already_revoked,
    # worker.state.should_terminate). celery is pinned; an upgrade must
    # re-check them, and this test says so.
    import inspect

    import celery
    from celery.worker import state as worker_state
    from celery.worker.request import Request

    from app.workers import tasks

    assert tasks.process_job.Request is tasks.JobRequest
    assert issubclass(tasks.JobRequest, Request)
    assert celery.__version__.startswith('5.7.'), 'celery upgraded: re-check JobRequest against celery/worker/request.py'
    assert list(inspect.signature(Request.on_timeout).parameters) == ['self', 'soft', 'timeout']
    assert list(inspect.signature(Request.on_failure).parameters)[:2] == ['self', 'exc_info']
    assert hasattr(Request, '_already_cancelled') and hasattr(Request, '_already_revoked')
    assert hasattr(worker_state, 'should_terminate')


def test_tick_watchdog_is_registered_as_worker_bootstep() -> None:
    """Every worker's master checks the tick chains every 120 s on its
    timer and restarts the ones without a live lock."""
    from app.workers import tasks

    # tasks.celery_app: other tests here reload the celery_app module.
    assert tasks.TickWatchdog in tasks.celery_app.steps['worker']
    assert 'celery.worker.components:Timer' in tasks.TickWatchdog.requires

    class _Timer:
        def __init__(self) -> None:
            self.scheduled = []
            self.cancelled = False

        def call_repeatedly(self, secs, fun, args=(), kwargs=None, priority=0):
            self.scheduled.append((secs, fun))
            timer = self

            class _Ref:
                def cancel(self_inner) -> None:
                    timer.cancelled = True

            return _Ref()

    class _Worker:
        timer = _Timer()

    worker = _Worker()
    step = tasks.TickWatchdog(worker)
    step.start(worker)
    assert worker.timer.scheduled == [(120, tasks._watch_tick_chains)]
    step.stop(worker)
    assert worker.timer.cancelled


def test_ocr_status_command_names_the_workers_that_serve_an_ocr_lane(monkeypatch) -> None:
    from types import SimpleNamespace

    from celery.worker.control import Panel

    from app.workers import log_capture, tasks

    def state(*names, consumer=True):
        queues = [SimpleNamespace(name=name) for name in names]
        return SimpleNamespace(consumer=SimpleNamespace(task_consumer=SimpleNamespace(queues=queues) if consumer else None))

    assert Panel.data['weave_ocr_status'] is tasks.ocr_status
    monkeypatch.setattr(tasks, 'is_paddle_available', lambda: True)
    assert tasks.ocr_status(state('weave.ingest.ocr', 'weave.ingest.ocr.interactive')) == {
        'host': log_capture._WORKER_NAME, 'serves_ocr': True, 'paddle_available': True,
    }
    assert tasks.ocr_status(state('weave.ingest.ocr.interactive'))['serves_ocr'] is True
    assert tasks.ocr_status(state('weave.ingest.default'))['serves_ocr'] is False
    assert tasks.ocr_status(state(consumer=False))['serves_ocr'] is False
