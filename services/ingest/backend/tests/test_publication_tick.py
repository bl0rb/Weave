"""SH-01: publication_tick's leadership-lock recovery and self-re-enqueue
robustness (app/workers/publication_tasks.py).

publication_tasks._acquire_or_renew talks to Redis directly (no separate
_try_acquire_lock/_renew_lock split like refresh_tasks.py /
session_cleanup_tasks.py), so exercising its lost-token fallback for real
needs a tiny fake Redis client -- same GET/SET-NX-EX/EXPIRE idiom as
tests/conftest.py's _FakeRedis, extended with GET since this lock reads it
directly (the rate limiter that fake backs never does).
"""

from app.workers import publication_tasks
from app.workers.celery_app import celery_app
from app.workers.publication_tasks import _acquire_or_renew, publication_tick


class _FakeLockRedis:
    def __init__(self, value: str | None = None) -> None:
        self._value = value

    def get(self, key):
        return self._value

    def set(self, key, value, nx: bool = False, ex=None):
        if nx and self._value is not None:
            return None
        self._value = value
        return True

    def expire(self, key, seconds):
        return True

    def eval(self, script, numkeys, key, token, next_token, ttl):
        # tick_lock.HAND_OVER_SCRIPT: compare-and-set.
        if self._value == token:
            self._value = next_token
            return 1
        return 0


def test_acquire_or_renew_reclaims_a_lost_lock_when_nobody_else_holds_it(monkeypatch) -> None:
    """SH-01: the carried token is no longer the current holder (expired,
    Redis restart/eviction) and the key is free -- a fresh NX acquisition
    must succeed, returning a new token rather than None."""
    fake = _FakeLockRedis(value=None)
    monkeypatch.setattr(publication_tasks.Redis, 'from_url', lambda *a, **kw: fake)

    token = _acquire_or_renew('stale-token')

    assert token is not None
    assert token != 'stale-token'
    assert fake.get('worker:portal-publication:tick-lock') == token


def test_acquire_or_renew_stands_down_when_lock_is_lost_to_another_holder(monkeypatch) -> None:
    """SH-01: the carried token is lost AND another replica's chain already
    holds the lock live -- must stand down (None), not steal it."""
    fake = _FakeLockRedis(value='other-token')
    monkeypatch.setattr(publication_tasks.Redis, 'from_url', lambda *a, **kw: fake)

    token = _acquire_or_renew('stale-token')

    assert token is None
    assert fake.get('worker:portal-publication:tick-lock') == 'other-token'


def test_tick_reclaims_a_lost_lock_and_reenqueues_with_a_new_token(monkeypatch) -> None:
    fake = _FakeLockRedis(value=None)
    monkeypatch.setattr(publication_tasks.Redis, 'from_url', lambda *a, **kw: fake)
    reconciled: list[bool] = []
    monkeypatch.setattr(publication_tasks, 'reconcile_due_releases', lambda: reconciled.append(True))
    monkeypatch.setattr(publication_tasks, '_housekeeping', lambda: None)
    captured: list[tuple[str, list]] = []
    monkeypatch.setattr(celery_app, 'send_task', lambda name, args=None, **kw: captured.append((name, list(args or []))))

    publication_tick('stale-token')

    assert reconciled == [True]
    assert len(captured) == 1
    name, args = captured[0]
    assert name == 'publication_tick'
    # The next tick carries the token the lock was handed to, and the one it
    # was handed from (tick_lock).
    assert args[0] == fake.get('worker:portal-publication:tick-lock')
    assert args[0] != 'stale-token'


def test_tick_stands_down_without_reconciling_when_lock_is_lost_to_another_holder(monkeypatch) -> None:
    fake = _FakeLockRedis(value='other-token')
    monkeypatch.setattr(publication_tasks.Redis, 'from_url', lambda *a, **kw: fake)
    reconciled: list[bool] = []
    monkeypatch.setattr(publication_tasks, 'reconcile_due_releases', lambda: reconciled.append(True))
    monkeypatch.setattr(publication_tasks, '_housekeeping', lambda: None)
    captured: list[tuple[str, list]] = []
    monkeypatch.setattr(celery_app, 'send_task', lambda name, args=None, **kw: captured.append((name, list(args or []))))

    publication_tick('stale-token')

    assert reconciled == []
    assert captured == []


def test_tick_reenqueue_retries_a_transient_send_task_failure_and_succeeds(monkeypatch) -> None:
    """SH-01: the self-re-enqueue must survive a transient broker error
    instead of ending the chain on the first failure."""
    monkeypatch.setattr(publication_tasks, '_acquire_or_renew', lambda lock_token, prev_token=None: 'token-xyz')
    monkeypatch.setattr(publication_tasks, '_hand_over', lambda token, next_token: True)
    monkeypatch.setattr(publication_tasks, 'reconcile_due_releases', lambda: None)
    monkeypatch.setattr(publication_tasks, '_housekeeping', lambda: None)
    monkeypatch.setattr(publication_tasks.time, 'sleep', lambda seconds: None)

    attempts: list[int] = []

    def _flaky_send_task(name, args=None, **kw):
        attempts.append(1)
        if len(attempts) < 3:
            raise Exception('transient broker error')

    monkeypatch.setattr(celery_app, 'send_task', _flaky_send_task)

    publication_tick(None)

    assert len(attempts) == 3


def test_tick_lateness_parses_iso_eta() -> None:
    # P3-01: a countdown tick is late against its eta; a kickstarted tick
    # (no eta) against its publish stamp. Naive values are UTC.
    from datetime import datetime, timezone

    from celery.app.task import Context

    from app.workers.publication_tasks import _tick_lateness

    now = datetime(2026, 12, 13, 10, 0, 45, tzinfo=timezone.utc)
    assert _tick_lateness(Context(eta='2026-12-13T10:00:00+00:00'), now) == 45.0
    assert _tick_lateness(Context(eta='2026-12-13T10:00:00'), now) == 45.0
    assert _tick_lateness(Context({'eta': None, 'weave_enqueued_at': '2026-12-13T10:00:30+00:00'}), now) == 15.0
    assert _tick_lateness(Context(), now) is None
    # A countdown tick was published a full interval before it was due: the
    # eta counts, not the publish stamp.
    both = Context({'eta': '2026-12-13T10:00:40+00:00', 'weave_enqueued_at': '2026-12-13T10:00:10+00:00'})
    assert _tick_lateness(both, now) == 5.0
    assert _tick_lateness(Context(eta='soon'), now) is None
    # Early (clock skew between hosts) is not late.
    assert _tick_lateness(Context(eta='2026-12-13T10:01:00+00:00'), now) == 0.0


def test_late_tick_logs_a_warning(monkeypatch, caplog) -> None:
    import logging

    from app.core.config import settings

    leader = {'token': 'token-1'}
    monkeypatch.setattr(publication_tasks, '_acquire_or_renew', lambda lock_token, prev_token=None: leader['token'])
    monkeypatch.setattr(publication_tasks, '_hand_over', lambda token, next_token: True)
    monkeypatch.setattr(publication_tasks, 'reconcile_due_releases', lambda: None)
    monkeypatch.setattr(publication_tasks, '_housekeeping', lambda: None)
    monkeypatch.setattr(celery_app, 'send_task', lambda *a, **kw: None)
    monkeypatch.setattr(settings, 'publication_tick_seconds', 30)
    late = {'seconds': 31.0}
    monkeypatch.setattr(publication_tasks, '_tick_lateness', lambda request, now: late['seconds'])

    with caplog.at_level(logging.WARNING, logger=publication_tasks.logger.name):
        publication_tick(None)
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING and 'late' in r.getMessage()]
    assert len(warnings) == 1
    assert '31' in warnings[0].getMessage()

    caplog.clear()
    late['seconds'] = 30.0
    with caplog.at_level(logging.WARNING, logger=publication_tasks.logger.name):
        publication_tick(None)
    assert not [r for r in caplog.records if 'late' in r.getMessage()]
    late['seconds'] = None
    with caplog.at_level(logging.WARNING, logger=publication_tasks.logger.name):
        publication_tick(None)
    assert not [r for r in caplog.records if 'late' in r.getMessage()]
    # A duplicate tick that stands down (another chain leads) stays quiet.
    late['seconds'] = 300.0
    leader['token'] = None
    with caplog.at_level(logging.WARNING, logger=publication_tasks.logger.name):
        publication_tick(None)
    assert not [r for r in caplog.records if 'late' in r.getMessage()]


def test_kickstart_while_chain_alive_is_a_noop(monkeypatch) -> None:
    """P3-07: the watchdog (and worker_ready) send a token-less tick; while a
    live chain holds the lock it stands down -- no work, no second chain."""
    fake = _FakeLockRedis(value='live-chain-token')
    monkeypatch.setattr(publication_tasks.Redis, 'from_url', lambda *a, **kw: fake)
    reconciled: list[bool] = []
    monkeypatch.setattr(publication_tasks, 'reconcile_due_releases', lambda: reconciled.append(True))
    monkeypatch.setattr(publication_tasks, '_housekeeping', lambda: reconciled.append(True))
    captured: list = []
    monkeypatch.setattr(celery_app, 'send_task', lambda *a, **kw: captured.append(a))

    publication_tick(None)

    assert reconciled == []
    assert captured == []
    assert fake.get('worker:portal-publication:tick-lock') == 'live-chain-token'
