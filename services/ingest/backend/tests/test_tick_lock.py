"""Tick chains: cadence below the broker's visibility timeout, the due time
carried in the message, and the lock hand-over between ticks
(app/workers/tick_lock.py)."""

from datetime import datetime, timedelta, timezone

import pytest

from app.workers import tick_lock
from app.workers.celery_app import celery_app


class _ChainRedis:
    """One lock key's worth of Redis: GET, SET NX EX, EXPIRE and the
    hand-over script (evaluated in Python)."""

    def __init__(self, value=None) -> None:
        self.value = value
        self.fail_eval = 0
        self.ttls: list[int] = []

    def get(self, key):
        return self.value

    def set(self, key, value, nx=False, ex=None):
        if nx and self.value is not None:
            return None
        self.value = value
        self.ttls.append(ex)
        return True

    def expire(self, key, seconds):
        self.ttls.append(seconds)
        return True

    def eval(self, script, numkeys, key, token, next_token, ttl):
        assert script == tick_lock.HAND_OVER_SCRIPT and numkeys == 1
        if self.fail_eval:
            self.fail_eval -= 1
            raise ConnectionError('redis down')
        if self.value == token:
            self.value = next_token
            self.ttls.append(ttl)
            return 1
        return 0


@pytest.fixture
def visibility(monkeypatch):
    """Broker visibility timeout of 1800 s (the default): cadence <= 900 s."""
    monkeypatch.setitem(celery_app.conf.broker_transport_options, 'visibility_timeout', 1800)
    return 1800


# --- unit -------------------------------------------------------------------------


def test_cadence_and_lock_ttl_stay_below_the_visibility_timeout(visibility):
    assert tick_lock.cadence(30) == 30
    assert tick_lock.cadence(300) == 300
    assert tick_lock.cadence(3600) == 900
    assert tick_lock.cadence(86400) == 900
    assert tick_lock.lock_ttl(30) == 90
    assert tick_lock.lock_ttl(10) == 60
    # A daily chain's lock lapses within 45 min, not 3 days, once its
    # chain is gone: the watchdog revives it within that.
    assert tick_lock.lock_ttl(86400) == 2700


def test_schedule_runs_when_due_and_waits_in_steps_below_the_timeout(visibility):
    now = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
    # No due time carried (kickstart, message from before this release): run.
    run, due, countdown = tick_lock.schedule(86400, None, now)
    assert run and due == (now + timedelta(days=1)).isoformat() and countdown == 900
    # Not yet due: pass the lock on, every 900 s at most, then exactly to it.
    assert tick_lock.schedule(86400, due, now + timedelta(hours=1)) == (False, due, 900)
    assert tick_lock.schedule(86400, due, now + timedelta(days=1) - timedelta(seconds=100)) == (False, due, 100)
    # Due: run, next run one interval later.
    run, next_due, countdown = tick_lock.schedule(86400, due, now + timedelta(days=1, seconds=3))
    assert run and next_due == (now + timedelta(days=2, seconds=3)).isoformat()
    # A chain ticking once per interval anyway runs every tick, no due time.
    assert tick_lock.schedule(30, None, now) == (True, None, 30)
    assert tick_lock.schedule(900, (now + timedelta(seconds=5)).isoformat(), now) == (True, None, 900)


def test_continue_chain_sends_first_then_hands_over():
    redis = _ChainRedis('held')
    sent = []

    def send(token):
        assert redis.value == 'held'  # the swap comes after the send
        sent.append(token)
        return True

    tick_lock.continue_chain('t', 'held', send, lambda a, b: tick_lock.hand_over(redis, 'k', a, b, 60))
    assert len(sent) == 1 and sent[0] != 'held' and redis.value == sent[0]


def test_continue_chain_keeps_the_lock_when_the_send_failed():
    redis = _ChainRedis('held')
    tick_lock.continue_chain('t', 'held', lambda token: False, lambda a, b: tick_lock.hand_over(redis, 'k', a, b, 60))
    assert redis.value == 'held'


def test_renew_or_take_over():
    redis = _ChainRedis('t1')
    assert tick_lock.renew_or_take_over(redis, 'k', 't1', None, 60)
    # The predecessor's swap never happened: the successor completes it.
    assert tick_lock.renew_or_take_over(redis, 'k', 't2', 't1', 60) and redis.value == 't2'
    # Neither token holds the lock: no.
    assert not tick_lock.renew_or_take_over(redis, 'k', 't3', 't1', 60)
    assert not tick_lock.renew_or_take_over(redis, 'k', 't3', None, 60)


# --- every chain, end to end through its tick task -------------------------------


def _chains():
    from app.workers import freshness_tasks, publication_tasks, refresh_tasks, session_cleanup_tasks

    return {
        'publication_tick': (publication_tasks, publication_tasks.publication_tick, ['reconcile_due_releases', '_housekeeping'], 'publication_tick_seconds'),
        'confluence_refresh_tick': (refresh_tasks, refresh_tasks.confluence_refresh_tick, ['_dispatch_due_refreshes'], 'confluence_refresh_tick_seconds'),
        'session_cleanup_tick': (session_cleanup_tasks, session_cleanup_tasks.session_cleanup_tick, ['delete_expired_sessions'], 'session_cleanup_tick_seconds'),
        'document_review_tick': (freshness_tasks, freshness_tasks.document_review_tick, ['run_document_review_pass'], 'document_review_tick_seconds'),
        'change_notification_tick': (freshness_tasks, freshness_tasks.change_notification_tick, ['run_change_notification_pass'], 'change_notification_tick_seconds'),
    }


def _harness(chain, monkeypatch, value=None):
    module, task, bodies, _ = _chains()[chain]
    redis = _ChainRedis(value)
    monkeypatch.setattr(module.Redis, 'from_url', lambda *a, **kw: redis)
    monkeypatch.setattr(module.time, 'sleep', lambda seconds: None)
    work: list[str] = []
    for body in bodies:
        monkeypatch.setattr(
            module, body,
            lambda *a, _b=body, **kw: work.append(_b) or ({'created': [], 'dismissed': 0, 'webhooks': 0} if _b == 'run_document_review_pass' else 0),
        )
    sent: list[tuple[list, int, dict]] = []
    monkeypatch.setattr(
        celery_app, 'send_task',
        lambda name, args=None, countdown=None, headers=None, **kw: sent.append((list(args or []), countdown, dict(headers or {}))),
    )
    return task, redis, work, sent, len(bodies)


def _deliver(task, message):
    """Run a sent tick as the worker would: its one argument, and the
    predecessor and due time from its headers (Celery exposes them as
    request attributes; a direct call passes them explicitly)."""
    args, _, headers = message
    task(*args, headers.get(tick_lock.PREV_HEADER), headers.get(tick_lock.DUE_HEADER))


@pytest.mark.parametrize('chain', sorted(_chains()))
def test_a_second_copy_of_a_tick_stands_down(chain, monkeypatch, visibility):
    """Redis hands a waiting countdown message out again after the
    visibility timeout. Before, both copies held the chain's token and both
    re-enqueued -- the chain multiplied every round."""
    task, redis, work, sent, per_run = _harness(chain, monkeypatch)

    task(None)  # kickstart: takes the lock, runs, sends the next tick
    assert len(sent) == 1
    # One argument, as in every earlier release: an older worker in a mixed
    # rollout runs it too. Predecessor and due time ride as headers.
    assert len(sent[0][0]) == 1 and set(sent[0][2]) == {tick_lock.PREV_HEADER, tick_lock.DUE_HEADER}
    assert redis.value == sent[0][0][0] and len(work) == per_run

    _deliver(task, sent[0])  # the tick as scheduled
    _deliver(task, sent[0])  # a second copy of it
    assert len(sent) == 2, 'the second copy must not re-enqueue'
    assert redis.value == sent[1][0][0]


@pytest.mark.parametrize('chain', sorted(_chains()))
def test_the_successor_completes_a_hand_over_that_never_happened(chain, monkeypatch, visibility):
    """The tick sent its successor but died, or Redis failed, before the
    swap: the lock still holds its token. The successor, carrying that
    token as its predecessor, swaps it itself instead of standing down."""
    task, redis, work, sent, per_run = _harness(chain, monkeypatch)
    task(None)
    held = redis.value
    redis.fail_eval = 1  # the swap of the next tick fails

    _deliver(task, sent[0])
    assert redis.value == held  # not swapped
    successor = sent[1]
    assert successor[2][tick_lock.PREV_HEADER] == held  # carries its predecessor

    _deliver(task, successor)
    assert redis.value == sent[2][0][0]
    assert len(sent) == 3


@pytest.mark.parametrize('chain', sorted(_chains()))
def test_a_tick_whose_next_tick_could_not_be_sent_keeps_its_lock(chain, monkeypatch, visibility):
    """No hand-over to a tick that does not exist: the lock stays with the
    current token, whose redelivery (or the watchdog, after the TTL)
    carries on."""
    module, *_ = _chains()[chain]
    task, redis, *_ = _harness(chain, monkeypatch, value='held')

    def broker_down(*args, **kwargs):
        raise ConnectionError('broker down')

    monkeypatch.setattr(celery_app, 'send_task', broker_down)
    task('held')
    assert redis.value == 'held'


@pytest.mark.parametrize('chain', sorted(_chains()))
def test_a_long_interval_ticks_below_the_visibility_timeout_and_works_when_due(chain, monkeypatch, visibility):
    from app.core.config import settings

    *_, interval_setting = _chains()[chain]
    monkeypatch.setattr(settings, interval_setting, 86400)
    task, redis, work, sent, per_run = _harness(chain, monkeypatch)

    task(None)
    assert len(work) == per_run
    args, countdown, headers = sent[0]
    assert countdown == 900  # never a countdown Redis would hand out twice
    due = datetime.fromisoformat(headers[tick_lock.DUE_HEADER])
    assert timedelta(hours=23) < due - datetime.now(timezone.utc) <= timedelta(days=1)
    # The lock outlives three ticks, not three days.
    assert set(redis.ttls) == {tick_lock.lock_ttl(86400)} == {2700}

    _deliver(task, sent[0])  # 15 min later: not due -- only the lock moves on
    assert len(work) == per_run
    assert sent[1][2][tick_lock.DUE_HEADER] == headers[tick_lock.DUE_HEADER] and sent[1][1] == 900

    overdue = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    task(sent[1][0][0], sent[1][2][tick_lock.PREV_HEADER], overdue)
    assert len(work) == 2 * per_run


def test_from_request_reads_the_tick_headers():
    from celery.app.task import Context

    request = Context({tick_lock.PREV_HEADER: 'p', tick_lock.DUE_HEADER: 'd'})
    assert tick_lock.from_request(request, None, None) == ('p', 'd')
    assert tick_lock.from_request(request, 'x', 'y') == ('x', 'y')
    assert tick_lock.from_request(Context(), None, None) == (None, None)
