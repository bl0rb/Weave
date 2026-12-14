"""Fork-safety of the worker's DB engine (see _reset_db_pool_after_fork).

The real failure mode (two prefork processes sharing one inherited TLS
connection) cannot be reproduced in-process, so these tests pin the two
load-bearing facts instead: the handler is connected to worker_process_init,
and it disposes the engine pool with close=False (forgetting inherited
connections without closing the parent's sockets).
"""
import json
import re
from pathlib import Path

from celery.signals import worker_process_init

from app.workers import tasks as worker_tasks


def test_reset_db_pool_handler_is_connected_to_worker_process_init():
    receivers = [ref() for _, ref in worker_process_init.receivers]
    assert worker_tasks._reset_db_pool_after_fork in receivers


def test_reset_db_pool_disposes_engine_without_closing_parent_sockets(monkeypatch):
    calls = []
    monkeypatch.setattr(
        worker_tasks.engine, 'dispose', lambda close=True: calls.append(close)
    )
    worker_tasks._reset_db_pool_after_fork(sender=None)
    assert calls == [False]


def test_worker_image_execs_celery_as_pid_1():
    """The shell must hand PID 1 to celery: only then does a pod deletion's
    SIGTERM reach celery and trigger its warm shutdown within the grace
    period."""
    dockerfile = Path(__file__).resolve().parents[1] / 'worker.Dockerfile'
    match = re.search(r'^CMD (\[.*\])\s*$', dockerfile.read_text(), re.MULTILINE)
    assert match is not None
    cmd = json.loads(match.group(1))
    assert cmd[:2] == ['sh', '-c']
    assert cmd[2].startswith('exec celery ')


def test_mark_draining_jobs_handler_is_connected_to_worker_shutting_down():
    from celery.signals import worker_shutting_down

    receivers = [ref() for _, ref in worker_shutting_down.receivers]
    assert worker_tasks._mark_draining_jobs_on_warm_shutdown in receivers


# --- P3-07: tick-chain watchdog -------------------------------------------------


class _WatchdogPipeline:
    def __init__(self, redis) -> None:
        self._redis = redis
        self._keys: list[str] = []

    def exists(self, key):
        self._keys.append(key)
        return self

    def execute(self):
        self._redis.roundtrips += 1
        self._redis.checked.extend(self._keys)
        if self._redis.error is not None:
            raise self._redis.error
        return [1 if key in self._redis.alive else 0 for key in self._keys]


class _WatchdogRedis:
    def __init__(self, alive=(), error=None) -> None:
        self.alive = set(alive)
        self.error = error
        self.roundtrips = 0
        self.checked: list[str] = []

    def pipeline(self, transaction=True):
        return _WatchdogPipeline(self)


def _all_chain_locks() -> dict[str, str]:
    from app.workers import freshness_tasks, publication_tasks, refresh_tasks, session_cleanup_tasks

    return {
        'publication_tick': publication_tasks._LOCK_KEY,
        'confluence_refresh_tick': refresh_tasks._REFRESH_LOCK_KEY,
        'session_cleanup_tick': session_cleanup_tasks._CLEANUP_LOCK_KEY,
        'document_review_tick': freshness_tasks._LOCK_KEYS['document_review_tick'],
        'change_notification_tick': freshness_tasks._LOCK_KEYS['change_notification_tick'],
    }


def _watchdog_env(monkeypatch, fake, *, failing_send: str | None = None):
    clients: list[dict] = []
    sent: list[tuple[str, list]] = []

    def from_url(url, **kwargs):
        clients.append(kwargs)
        return fake

    def send_task(name, args=None, **kwargs):
        if name == failing_send:
            raise ConnectionError('broker down')
        # Its own broker connection with socket timeouts: the pooled ones
        # have none and could hang the check forever.
        options = kwargs['connection'].transport_options
        assert options['socket_timeout'] == 2 and options['socket_connect_timeout'] == 2
        sent.append((name, list(args or [])))

    monkeypatch.setattr(worker_tasks.Redis, 'from_url', from_url)
    monkeypatch.setattr(worker_tasks.celery_app, 'send_task', send_task)
    return clients, sent


def test_watchdog_kickstarts_only_chains_without_a_live_lock(monkeypatch):
    locks = _all_chain_locks()
    fake = _WatchdogRedis(alive={locks['publication_tick'], locks['confluence_refresh_tick']})
    clients, sent = _watchdog_env(monkeypatch, fake)

    started = worker_tasks.kickstart_dead_tick_chains()

    dead = ['session_cleanup_tick', 'document_review_tick', 'change_notification_tick']
    assert sorted(started) == sorted(dead)
    # Token-less kickstart, exactly what worker_ready sends.
    assert sorted(sent) == sorted((name, [None]) for name in dead)
    # All five locks in one roundtrip, on a client that cannot hang the master.
    assert sorted(fake.checked) == sorted(locks.values())
    assert fake.roundtrips == 1
    assert clients and all(kw.get('socket_timeout') == 2 and kw.get('socket_connect_timeout') == 2 for kw in clients)


def test_watchdog_kickstarts_nothing_while_every_chain_is_alive(monkeypatch):
    fake = _WatchdogRedis(alive=_all_chain_locks().values())
    _, sent = _watchdog_env(monkeypatch, fake)

    assert worker_tasks.kickstart_dead_tick_chains() == []
    assert sent == []


def test_watchdog_survives_redis_errors(monkeypatch):
    import redis

    fake = _WatchdogRedis(error=redis.exceptions.ConnectionError('redis down'))
    _, sent = _watchdog_env(monkeypatch, fake)

    # Redis unreachable: nothing is known, nothing is sent, nothing raises.
    assert worker_tasks.kickstart_dead_tick_chains() == []
    assert sent == []

    # No broker connection: nothing raises either.
    fake = _WatchdogRedis()
    _watchdog_env(monkeypatch, fake)

    def no_broker(**kwargs):
        raise ConnectionError('broker down')

    monkeypatch.setattr(worker_tasks.celery_app, 'connection_for_write', no_broker)
    assert worker_tasks.kickstart_dead_tick_chains() == []
    monkeypatch.undo()

    # One failed send does not stop the other kickstarts.
    fake = _WatchdogRedis()
    _, sent = _watchdog_env(monkeypatch, fake, failing_send='session_cleanup_tick')
    started = worker_tasks.kickstart_dead_tick_chains()
    assert 'session_cleanup_tick' not in started
    assert len(started) == 4 and len(sent) == 4


def test_watchdog_check_never_blocks_the_master(monkeypatch):
    """The timer callback runs on the master's event loop (K13): a check
    stuck on Redis or the broker is abandoned after the bound, and the next
    callback does not pile a second check on top of it."""
    import threading
    import time

    release = threading.Event()
    calls: list[int] = []

    def stuck():
        calls.append(1)
        release.wait(5)
        return []

    monkeypatch.setattr(worker_tasks, 'kickstart_dead_tick_chains', stuck)
    monkeypatch.setattr(worker_tasks, '_TICK_WATCHDOG_TIMEOUT_SECONDS', 0.2)
    try:
        started_at = time.monotonic()
        worker_tasks._watch_tick_chains()
        assert time.monotonic() - started_at < 2
        worker_tasks._watch_tick_chains()
        assert calls == [1]
    finally:
        release.set()
    deadline = time.monotonic() + 5
    while worker_tasks._TICK_WATCHDOG_BUSY.locked() and time.monotonic() < deadline:
        time.sleep(0.01)
    worker_tasks._watch_tick_chains()
    assert calls == [1, 1]


def test_watchdog_covers_every_tick_chain():
    """A new self-re-enqueuing *_tick task must join the watchdog too."""
    from app.workers.celery_app import celery_app

    ticks = {name for name in celery_app.tasks if name.endswith('_tick')}
    assert ticks == {name for name, _ in worker_tasks._tick_chains()}
    assert {name for name, _ in worker_tasks._tick_chains()} == set(_all_chain_locks())


# --- P3-20: interactive OCR lane --------------------------------------------


class _Queues:
    def __init__(self, consumed):
        self.consume_from = {name: object() for name in consumed}
        self.added: list[str] = []

    def select_add(self, name):
        self.added.append(name)
        self.consume_from[name] = object()


def _worker_instance(consumed):
    from types import SimpleNamespace

    queues = _Queues(consumed)
    return SimpleNamespace(app=SimpleNamespace(amqp=SimpleNamespace(queues=queues))), queues


def test_worker_adds_interactive_lane_when_consuming_ocr():
    """A worker started with an older queue list (CELERY_QUEUES=weave.ingest.ocr)
    still serves the interactive lane; an IO worker does not."""
    from celery.signals import celeryd_after_setup

    receivers = [ref() for _, ref in celeryd_after_setup.receivers]
    assert worker_tasks._add_interactive_lane in receivers

    instance, queues = _worker_instance(['weave.ingest.ocr'])
    worker_tasks._add_interactive_lane(sender='w', instance=instance)
    assert queues.added == ['weave.ingest.ocr.interactive']

    instance, queues = _worker_instance(['weave.ingest.ocr', 'weave.ingest.ocr.interactive'])
    worker_tasks._add_interactive_lane(sender='w', instance=instance)
    assert queues.added == []

    instance, queues = _worker_instance(['weave.ingest.default'])
    worker_tasks._add_interactive_lane(sender='w', instance=instance)
    assert queues.added == []


def test_worker_image_default_consumes_all_ingest_queues():
    dockerfile = Path(__file__).resolve().parents[1] / 'worker.Dockerfile'
    default = re.search(r'CELERY_QUEUES:-([^}]+)}', dockerfile.read_text()).group(1)
    assert set(default.split(',')) == {'weave.ingest.ocr', 'weave.ingest.ocr.interactive', 'weave.ingest.default'}
