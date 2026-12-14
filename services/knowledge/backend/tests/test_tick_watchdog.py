"""The collection-sync chain's watchdog (review after v0.7.39, mirrors
Weave-Ingest's P3-07): a chain whose next tick was lost -- Celery 5.7 drops
reserved countdown messages on a broker connection loss, and Redis gives
them back only after the visibility timeout (now at least 2 h) -- is
restarted within one check interval after its lock expired, instead of
leaving the permission mirror stale for hours."""

import threading
import time

import pytest

from app.workers import collection_sync_tasks
from app.workers import tasks as worker_tasks


class _FakeRedis:
    def __init__(self, *, alive: bool = False, error: Exception | None = None) -> None:
        self.alive = alive
        self.error = error
        self.checked: list[str] = []

    def exists(self, key):
        if self.error is not None:
            raise self.error
        self.checked.append(key)
        return 1 if self.alive else 0


def _env(monkeypatch, fake, *, failing_send=False):
    clients: list[dict] = []
    sent: list[tuple[str, list]] = []

    def from_url(url, **kwargs):
        clients.append(kwargs)
        return fake

    def send_task(name, args=None, **kwargs):
        if failing_send:
            raise ConnectionError('broker down')
        # Its own broker connection with socket timeouts: the pooled ones
        # have none and could hang the check forever.
        options = kwargs['connection'].transport_options
        assert options['socket_timeout'] == 2 and options['socket_connect_timeout'] == 2
        sent.append((name, list(args or [])))

    monkeypatch.setattr(worker_tasks.Redis, 'from_url', from_url)
    monkeypatch.setattr(worker_tasks.celery_app, 'send_task', send_task)
    return clients, sent


def test_watchdog_kickstarts_the_chain_once_its_lock_is_gone(monkeypatch):
    fake = _FakeRedis(alive=False)
    clients, sent = _env(monkeypatch, fake)

    assert worker_tasks.kickstart_dead_sync_chain() is True

    # Token-less kickstart, exactly what worker_ready sends.
    assert sent == [(collection_sync_tasks.TICK_TASK_NAME, [None])]
    assert fake.checked == [collection_sync_tasks._SYNC_LOCK_KEY]
    assert clients and all(kw.get('socket_timeout') == 2 and kw.get('socket_connect_timeout') == 2 for kw in clients)


def test_watchdog_leaves_a_live_chain_alone(monkeypatch):
    _, sent = _env(monkeypatch, _FakeRedis(alive=True))

    assert worker_tasks.kickstart_dead_sync_chain() is False
    assert sent == []


def test_watchdog_survives_redis_and_broker_errors(monkeypatch):
    import redis

    _, sent = _env(monkeypatch, _FakeRedis(error=redis.exceptions.ConnectionError('redis down')))
    assert worker_tasks.kickstart_dead_sync_chain() is False
    assert sent == []

    _env(monkeypatch, _FakeRedis(alive=False), failing_send=True)
    assert worker_tasks.kickstart_dead_sync_chain() is False

    def no_broker(**kwargs):
        raise ConnectionError('broker down')

    _env(monkeypatch, _FakeRedis(alive=False))
    monkeypatch.setattr(worker_tasks.celery_app, 'connection_for_write', no_broker)
    assert worker_tasks.kickstart_dead_sync_chain() is False


def test_watchdog_check_never_blocks_the_master(monkeypatch):
    """The timer callback runs on the master's event loop: a check stuck on
    Redis or the broker is abandoned after the bound, and the next callback
    does not pile a second check on top of it."""
    release = threading.Event()
    calls: list[int] = []

    def stuck():
        calls.append(1)
        release.wait(5)
        return False

    monkeypatch.setattr(worker_tasks, 'kickstart_dead_sync_chain', stuck)
    monkeypatch.setattr(worker_tasks, '_TICK_WATCHDOG_TIMEOUT_SECONDS', 0.2)
    try:
        started_at = time.monotonic()
        worker_tasks._watch_sync_chain()
        assert time.monotonic() - started_at < 2
        worker_tasks._watch_sync_chain()
        assert calls == [1]
    finally:
        release.set()
    deadline = time.monotonic() + 5
    while worker_tasks._TICK_WATCHDOG_BUSY.locked() and time.monotonic() < deadline:
        time.sleep(0.01)
    worker_tasks._watch_sync_chain()
    assert calls == [1, 1]


def test_watchdog_runs_in_every_worker_and_checks_within_the_lock_ttl():
    assert worker_tasks.TickWatchdog in worker_tasks.celery_app.steps['worker']
    # A dead chain is noticed at most one interval after its lock expired.
    assert worker_tasks._TICK_WATCHDOG_SECONDS <= collection_sync_tasks._sync_lock_ttl_seconds()


@pytest.mark.parametrize('retried', [False, True])
def test_kickstart_finding_the_lock_held_stands_down_and_sends_nothing(monkeypatch, retried):
    """No self-resent retry any more (old workers could not read its
    second argument): the watchdog restarts a dead chain once its lock
    expired. A queued retry from an older worker is still accepted."""
    monkeypatch.setattr(collection_sync_tasks, '_try_acquire_sync_lock', lambda: None)
    sent: list = []
    monkeypatch.setattr(collection_sync_tasks.celery_app, 'send_task', lambda *a, **kw: sent.append((a, kw)))

    collection_sync_tasks.collection_sync_tick(None, retried)

    assert sent == []


def test_a_thread_that_cannot_start_never_locks_the_watchdog(monkeypatch):
    class _NoThread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(worker_tasks.threading, 'Thread', _NoThread)
    with pytest.raises(RuntimeError):
        worker_tasks._watch_sync_chain()
    assert not worker_tasks._TICK_WATCHDOG_BUSY.locked()
