"""Scheduling and lock hand-over shared by the self-re-enqueuing tick chains
(publication_tick, confluence_refresh_tick, session_cleanup_tick,
document_review_tick, change_notification_tick).

Each chain holds a Redis lock whose value is the token its next message
carries. Two things kept the chains from multiplying:

1. No countdown longer than the broker can hold. Redis hands an unacked
   message out again once it waited longer than the visibility_timeout
   (Ingest: at least the hard time limit, 30 min by default), although the
   worker that reserved it still holds it -- once per timeout, so a 24 h
   countdown became about 48 copies due at the same moment. A chain whose
   interval is longer than half the timeout therefore re-enqueues every
   cadence() seconds and carries the moment its work is due in the message
   (schedule()); the ticks in between only pass the lock on. Its lock TTL
   follows the cadence too (three cadences, at least 60 s), so the tick
   watchdog revives a dead chain within that, not within days.

2. The lock moves to a fresh token on every re-enqueue (continue_chain):
   the tick sends its successor carrying its next token (and its own, as a
   message header), then
   swaps the lock from its token to the next in one atomic step. A copy of
   a message that still turns up (a worker lost with a reserved tick, a
   pool so busy that a tick waits past the timeout) carries a token that
   no longer holds the lock and stands down. If the tick dies or Redis
   fails between the send and the swap, the successor completes the swap
   itself (renew_or_take_over), so the chain never waits for a lock that
   no message carries.
"""

from __future__ import annotations

import logging
import math
import uuid
from datetime import datetime, timedelta, timezone
from typing import Callable

from app.workers.celery_app import celery_app, parse_utc

logger = logging.getLogger(__name__)

# KEYS[1] lock key; ARGV[1] expected token, ARGV[2] new token, ARGV[3] TTL s.
HAND_OVER_SCRIPT = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  redis.call('SET', KEYS[1], ARGV[2], 'EX', tonumber(ARGV[3]))
  return 1
end
return 0
"""

_TTL_CADENCES = 3
_TTL_FLOOR_SECONDS = 60

# The predecessor's token and the due time ride as message headers, not as
# task arguments: a worker of an older release reads the same one-argument
# message (args=[token]) and ignores them, so mixed versions during a
# rollout or a rollback never break a chain with a TypeError.
PREV_HEADER = 'weave_tick_prev'
DUE_HEADER = 'weave_tick_due'


def headers(prev_token: str | None, due_at: str | None) -> dict:
    return {PREV_HEADER: prev_token, DUE_HEADER: due_at}


def from_request(request, prev_token: str | None, due_at: str | None) -> tuple[str | None, str | None]:
    """Predecessor token and due time of the running tick: explicit values
    (direct calls), else the message headers (Celery exposes custom headers
    as request attributes)."""
    return (
        prev_token if prev_token is not None else getattr(request, PREV_HEADER, None),
        due_at if due_at is not None else getattr(request, DUE_HEADER, None),
    )


def cadence(interval: int) -> int:
    """Seconds between two ticks of a chain with this interval: the
    interval, but never more than half the broker's visibility_timeout."""
    visibility = int(celery_app.conf.broker_transport_options.get('visibility_timeout') or 3600)
    return max(1, min(int(interval), visibility // 2))


def lock_ttl(interval: int) -> int:
    """A live chain renews its lock every cadence; three cadences, at least
    60 s, leave room for late ticks."""
    return max(cadence(interval) * _TTL_CADENCES, _TTL_FLOOR_SECONDS)


def schedule(interval: int, due_at: str | None, now: datetime | None = None) -> tuple[bool, str | None, int]:
    """(run the chain's work now, due time to carry on, countdown of the
    next tick). Work runs when no due time is carried (a kickstart, a
    message from before this release) or it has passed; the next run is
    then `interval` later. A chain that ticks once per interval anyway
    runs every tick and carries no due time (clock skew between hosts must
    not cost it a round)."""
    step = cadence(interval)
    if int(interval) <= step:
        return True, None, step
    now = now or datetime.now(timezone.utc)
    due = parse_utc(due_at)
    if due is not None and now < due:
        wait = math.ceil((due - now).total_seconds())
        return False, due.isoformat(), max(1, min(wait, step))
    return True, (now + timedelta(seconds=int(interval))).isoformat(), step


def hand_over(client, key: str, token: str, next_token: str, ttl: int) -> bool:
    """Atomically replace `token` by `next_token` (new TTL) if `token` still
    holds the lock. False: another token holds it, or nobody."""
    return bool(client.eval(HAND_OVER_SCRIPT, 1, key, token, next_token, int(ttl)))


def renew_or_take_over(client, key: str, token: str, prev_token: str | None, ttl: int) -> bool:
    """Start-of-tick check: `token` holds the lock (renewed), or its
    predecessor `prev_token` still does because the predecessor's swap
    never happened (swapped here)."""
    if client.get(key) == token:
        client.expire(key, int(ttl))
        return True
    return bool(prev_token) and hand_over(client, key, prev_token, token, ttl)


def continue_chain(
    name: str,
    token: str,
    send: Callable[[str], bool],
    swap: Callable[[str, str], bool],
) -> None:
    """Re-enqueue the next tick of a chain whose lock `token` holds.

    send(next_token) publishes the next tick -- carrying `token` as its
    predecessor -- and says whether that worked; swap(token, next_token) is
    hand_over for the chain's lock. Nothing is swapped if the send failed:
    the lock stays with `token`, whose message is redelivered or whose lock
    expires for the watchdog. A failed swap is completed by the successor."""
    next_token = str(uuid.uuid4())
    if not send(next_token):
        return
    try:
        if not swap(token, next_token):
            logger.info(
                '%s: the lock no longer belongs to this tick (a second copy of it, or the lock expired during '
                'the tick); its successor stands down unless the lock is free', name,
            )
    except Exception:
        logger.warning('%s: lock hand-over failed; the next tick completes it', name, exc_info=True)
