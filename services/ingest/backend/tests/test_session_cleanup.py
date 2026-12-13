"""AUFGABE 2/Punkt 1: the periodic session-cleanup sweep in
app/workers/session_cleanup_tasks.py.

Same testing approach as tests/test_confluence_refresh.py (SessionLocal
monkeypatched to the shared sqlite test DB; celery_app.send_task captured
rather than actually dispatched; the tick's real Redis leadership lock is
not exercised here -- _acquire_or_renew is monkeypatched directly for the
tick-control-flow tests, same as that file's
test_tick_still_reenqueues_next_tick_when_lock_acquire_raises).
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.models.models import LoginHandoffCode
from app.models.models import Session as SessionModel
from app.workers import session_cleanup_tasks
from app.workers.celery_app import celery_app
from app.workers.session_cleanup_tasks import delete_expired_sessions, session_cleanup_tick
from tests.conftest import TestingSessionLocal, create_test_user


def _db():
    return TestingSessionLocal()


def _make_owner():
    # Unique per call (the sqlite test DB persists across every test in the
    # session, not just this file), mirroring test_confluence_refresh._make_owner.
    suffix = uuid.uuid4().hex[:8]
    return create_test_user(username=f'session-owner-{suffix}', email=f'session-owner-{suffix}@example.com')


def _make_session(owner_id: str, *, expires_at: datetime) -> str:
    db = _db()
    try:
        now = datetime.now(timezone.utc)
        session = SessionModel(
            token_hash=uuid.uuid4().hex,
            user_id=owner_id,
            created_at=now,
            last_seen_at=now,
            expires_at=expires_at,
        )
        db.add(session)
        db.commit()
        db.refresh(session)
        return session.id
    finally:
        db.close()


def _session_exists(session_id: str) -> bool:
    db = _db()
    try:
        return db.get(SessionModel, session_id) is not None
    finally:
        db.close()


@pytest.fixture(autouse=True)
def handed(monkeypatch):
    """The lock hand-over to the next tick's token (app/workers/tick_lock.py);
    records (held token, next token) instead of talking to Redis."""
    calls: list[tuple[str, str]] = []

    def hand_over(token, next_token):
        calls.append((token, next_token))
        return True

    monkeypatch.setattr(session_cleanup_tasks, '_hand_over', hand_over)
    return calls


@pytest.fixture()
def sent(monkeypatch):
    monkeypatch.setattr(session_cleanup_tasks, 'SessionLocal', TestingSessionLocal)
    captured: list[tuple[str, list]] = []
    monkeypatch.setattr(celery_app, 'send_task', lambda name, args=None, **kw: captured.append((name, list(args or []))))
    return captured


# --- delete_expired_sessions -------------------------------------------------

def test_delete_expired_sessions_removes_only_expired_rows(sent) -> None:
    owner = _make_owner()
    now = datetime.now(timezone.utc)

    expired_id = _make_session(owner.id, expires_at=now - timedelta(days=1))
    active_id = _make_session(owner.id, expires_at=now + timedelta(days=1))

    deleted = delete_expired_sessions()

    assert deleted == 1
    assert not _session_exists(expired_id)
    assert _session_exists(active_id)


def test_delete_expired_sessions_is_a_noop_when_nothing_is_expired(sent) -> None:
    owner = _make_owner()
    now = datetime.now(timezone.utc)
    active_id = _make_session(owner.id, expires_at=now + timedelta(days=1))

    deleted = delete_expired_sessions()

    assert deleted == 0
    assert _session_exists(active_id)


def test_delete_expired_sessions_counts_every_expired_row(sent) -> None:
    owner = _make_owner()
    now = datetime.now(timezone.utc)
    for _ in range(3):
        _make_session(owner.id, expires_at=now - timedelta(seconds=1))

    deleted = delete_expired_sessions()

    assert deleted == 3


def _make_handoff_code(owner_id: str, *, expires_at: datetime, used: bool = False) -> str:
    db = _db()
    try:
        now = datetime.now(timezone.utc)
        code = LoginHandoffCode(
            code_hash=uuid.uuid4().hex,
            user_id=owner_id,
            created_at=now,
            expires_at=expires_at,
            used_at=now if used else None,
        )
        db.add(code)
        db.commit()
        db.refresh(code)
        return code.id
    finally:
        db.close()


def _handoff_code_exists(code_id: str) -> bool:
    db = _db()
    try:
        return db.get(LoginHandoffCode, code_id) is not None
    finally:
        db.close()


def test_delete_expired_sessions_also_removes_expired_login_handoff_codes(sent) -> None:
    """Expired login handoff codes (used or not) are swept with
    the sessions, so login_handoff_codes does not grow without bound; a
    still-valid code survives the sweep."""
    owner = _make_owner()
    now = datetime.now(timezone.utc)

    expired_unused = _make_handoff_code(owner.id, expires_at=now - timedelta(minutes=5))
    expired_used = _make_handoff_code(owner.id, expires_at=now - timedelta(minutes=5), used=True)
    still_valid = _make_handoff_code(owner.id, expires_at=now + timedelta(minutes=1))

    delete_expired_sessions()

    assert not _handoff_code_exists(expired_unused)
    assert not _handoff_code_exists(expired_used)
    assert _handoff_code_exists(still_valid)


# --- session_cleanup_tick control flow --------------------------------------

def test_tick_sweeps_and_hands_the_lock_to_the_next_tick(sent, handed, monkeypatch) -> None:
    monkeypatch.setattr(session_cleanup_tasks, '_acquire_or_renew', lambda lock_token, prev_token=None: 'token-xyz')
    owner = _make_owner()
    _make_session(owner.id, expires_at=datetime.now(timezone.utc) - timedelta(days=1))

    session_cleanup_tick(None)

    assert len(sent) == 1
    name, args = sent[0]
    assert name == 'session_cleanup_tick'
    # The next tick carries a fresh token the held one was swapped for, so a
    # second copy of this message (redelivered by Redis) stands down.
    assert handed == [('token-xyz', args[0])] and args[0] != 'token-xyz'


def test_tick_stands_down_without_reenqueuing_when_lock_unavailable(sent, monkeypatch) -> None:
    monkeypatch.setattr(session_cleanup_tasks, '_acquire_or_renew', lambda lock_token, prev_token=None: None)

    session_cleanup_tick(None)

    assert sent == []


def test_tick_still_reenqueues_next_tick_when_lock_acquire_raises(sent, monkeypatch) -> None:
    """A Redis error out of _acquire_or_renew (e.g. a connection blip) must
    not kill the self-re-enqueuing chain: the next tick is still sent, with
    the SAME token this execution was called with -- mirrors
    test_confluence_refresh.py's identically-named test for the confluence-
    refresh chain."""

    def _boom(_lock_token, _prev_token=None):
        raise Exception('redis blip')

    monkeypatch.setattr(session_cleanup_tasks, '_acquire_or_renew', _boom)

    session_cleanup_tick('token-abc')

    assert len(sent) == 1
    name, args = sent[0]
    assert name == 'session_cleanup_tick'
    assert args == ['token-abc']


def test_tick_reclaims_a_lost_lock_and_reenqueues_with_a_new_token(sent, handed, monkeypatch) -> None:
    """SH-01: the carried token is no longer the current holder (expired,
    Redis restart/eviction) but nobody else has taken it -- the tick must
    reclaim the lock with a fresh token, run the sweep, re-enqueue and hand
    that token over to the next tick's, instead of silently ending the
    chain."""
    monkeypatch.setattr(session_cleanup_tasks, '_renew_cleanup_lock', lambda token, prev_token=None: False)
    monkeypatch.setattr(session_cleanup_tasks, '_try_acquire_cleanup_lock', lambda: 'new-token')
    swept: list[bool] = []
    monkeypatch.setattr(session_cleanup_tasks, 'delete_expired_sessions', lambda: swept.append(True) or 0)

    session_cleanup_tick('stale-token')

    assert swept == [True]
    assert len(sent) == 1
    name, args = sent[0]
    assert name == 'session_cleanup_tick'
    assert handed == [('new-token', args[0])]


def test_tick_stands_down_when_lock_is_lost_to_another_holder(sent, monkeypatch) -> None:
    """SH-01: the carried token is lost AND another replica's chain already
    holds the lock live -- this execution must not sweep and must not
    re-enqueue, so exactly one chain survives."""
    monkeypatch.setattr(session_cleanup_tasks, '_renew_cleanup_lock', lambda token, prev_token=None: False)
    monkeypatch.setattr(session_cleanup_tasks, '_try_acquire_cleanup_lock', lambda: None)
    swept: list[bool] = []
    monkeypatch.setattr(session_cleanup_tasks, 'delete_expired_sessions', lambda: swept.append(True) or 0)

    session_cleanup_tick('stale-token')

    assert swept == []
    assert sent == []


def test_tick_reenqueue_retries_a_transient_send_task_failure_and_succeeds(monkeypatch) -> None:
    """SH-01: the self-re-enqueue must survive a transient broker error
    instead of ending the chain on the first failure."""
    monkeypatch.setattr(session_cleanup_tasks, '_acquire_or_renew', lambda lock_token, prev_token=None: 'token-xyz')
    monkeypatch.setattr(session_cleanup_tasks, 'delete_expired_sessions', lambda: 0)
    monkeypatch.setattr(session_cleanup_tasks.time, 'sleep', lambda seconds: None)

    attempts: list[int] = []

    def _flaky_send_task(name, args=None, **kw):
        attempts.append(1)
        if len(attempts) < 3:
            raise Exception('transient broker error')

    monkeypatch.setattr(celery_app, 'send_task', _flaky_send_task)

    session_cleanup_tick(None)

    assert len(attempts) == 3


def test_tick_still_reenqueues_when_the_sweep_itself_raises(sent, handed, monkeypatch) -> None:
    """A failure inside the sweep (e.g. a DB blip) must not kill the chain
    either -- the tick logs, re-enqueues and hands the lock it just
    acquired/renewed over to the next tick's token."""
    monkeypatch.setattr(session_cleanup_tasks, '_acquire_or_renew', lambda lock_token, prev_token=None: 'token-xyz')

    def _boom():
        raise Exception('db blip')

    monkeypatch.setattr(session_cleanup_tasks, 'delete_expired_sessions', _boom)

    session_cleanup_tick(None)

    assert len(sent) == 1
    name, args = sent[0]
    assert name == 'session_cleanup_tick'
    assert handed == [('token-xyz', args[0])]
