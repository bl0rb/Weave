"""Attempt history of an OCR job: processing_info.attempts (P3-02).

One entry per claim of process_job, oldest first, capped at attempts_kept().
Every writer that ends or abandons an attempt closes it here, so the history
explains each loss instead of only counting it (Job.recovery_count):

    {
      "host": "weave-ingest-worker-7f9c-abcde",  # pod or container name
      "claim": "3f2a9c1e",                       # first 8 chars of claim_token
      "task_id": "…", "queue": "weave.ingest.ocr",
      "queued_at": "…",       # first publish time of the message (P3-01)
      "redelivered": false,   # same task_id as an earlier attempt
      "started_at": "…", "ended_at": "…",
      "outcome": "running" | "finished" | "fallback" | "failed" | "stopped" | "lost",
      "cause": "heartbeat_stale" | "reclaimed" | "admin_requeue" | …  # only when lost
    }

A redelivered message keeps its publish stamp, so started_at - queued_at
would include the previous attempt: such attempts get queued_at None.

Pure functions on the processing_info dict: callers assign the result back
to job.processing_info (a new dict, so SQLAlchemy sees the change) and
commit themselves.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from app.core.config import settings

RUNNING = 'running'
LOST = 'lost'

# Loss causes.
CAUSE_HEARTBEAT_STALE = 'heartbeat_stale'
CAUSE_DRAINED = 'drained'
CAUSE_RECLAIMED = 'reclaimed'
CAUSE_ADMIN_REQUEUE = 'admin_requeue'
CAUSE_WORKER_DIED = 'worker_died'
CAUSE_HARD_TIME_LIMIT = 'hard_time_limit'
# P3-14: a benchmark variant cancelled from the portal.
CAUSE_CANCELLED = 'cancelled'

_MIN_KEPT = 10

# P3-05: execution.status of a PENDING job whose process_job message was
# sent ('queued' at creation, 'requeued' by every requeue). Only such jobs
# may be re-sent by the PENDING sweep: a PENDING job without it waits for a
# manual start (collection uploads, e-mail uploads).
QUEUED = 'queued'
DISPATCHED_STATES = ('queued', 'requeued')
# What the sweep re-sends: dispatched jobs plus those whose message waits
# for a migration (schema_guard.note_waiting; each retry refreshes
# updated_at, so a live retry never falls into the sweep's window).
SWEEP_STATES = (*DISPATCHED_STATES, 'waiting_for_schema')


def mark_queued(info: Any) -> dict:
    """processing_info of a job whose process_job message is about to be
    sent. Set before the commit that precedes the send."""
    base = dict(info) if isinstance(info, dict) else {}
    base['execution'] = {'status': QUEUED}
    return base


LANE_INTERACTIVE = 'interactive'
LANE_BULK = 'bulk'


def with_lane(info: Any, interactive: bool) -> dict:
    """processing_info with the OCR lane (P3-20) the job's next message goes
    to, in execution.lane. Set with the queued/requeued marker before the
    commit that precedes the send, so a re-send of a message nobody claimed
    (PENDING sweep, restart-pending) goes to the same lane. A claim replaces
    execution; from then on the attempt's queue tells the lane."""
    base = dict(info) if isinstance(info, dict) else {}
    execution = dict(base['execution']) if isinstance(base.get('execution'), dict) else {}
    execution['lane'] = LANE_INTERACTIVE if interactive else LANE_BULK
    base['execution'] = execution
    return base


def lane_is_interactive(info: Any, interactive_queue: str) -> bool:
    """The lane of a job's last send: execution.lane while its message was
    not claimed, else the queue of its last attempt."""
    execution = info.get('execution') if isinstance(info, dict) and isinstance(info.get('execution'), dict) else {}
    lane = execution.get('lane')
    if lane in (LANE_INTERACTIVE, LANE_BULK):
        return lane == LANE_INTERACTIVE
    entries = attempts(info)
    return bool(entries) and entries[-1].get('queue') == interactive_queue


def attempts_kept() -> int:
    """Entries kept per job. At least every attempt the drained cap (P3-04,
    more than 2 x job_max_recoveries drained attempts) has to see, plus the
    loss that ends the job and the current attempt."""
    return max(_MIN_KEPT, 2 * max(1, int(settings.job_max_recoveries)) + 2)


def attempts(info: Any) -> list[dict]:
    if not isinstance(info, dict):
        return []
    entries = info.get('attempts')
    return [dict(entry) for entry in entries if isinstance(entry, dict)] if isinstance(entries, list) else []


def _iso(value: datetime | str | None) -> str | None:
    if isinstance(value, datetime):
        return value.isoformat()
    return value if isinstance(value, str) and value else None


def _close(entry: dict, outcome: str, cause: str | None, ended_at: str | None, extra: dict | None = None) -> dict:
    closed = {**entry, **(extra or {}), 'outcome': outcome, 'ended_at': ended_at}
    if cause:
        closed['cause'] = cause
    return closed


def running_attempt(info: Any, *, task_id: str | None, host: str | None) -> dict | None:
    """The open attempt of one delivery (task id) on one host, if any."""
    if not task_id:
        return None
    for entry in reversed(attempts(info)):
        if entry.get('outcome') == RUNNING and entry.get('task_id') == task_id and entry.get('host') == host:
            return entry
    return None


def last_loss(info: Any) -> dict | None:
    for entry in reversed(attempts(info)):
        if entry.get('outcome') == LOST:
            return entry
    return None


def drains_in_a_row(info: Any) -> int:
    """Newest attempts lost to a warm shutdown, counted back to the first
    attempt that ended otherwise (finished, failed, a crash, a manual
    requeue): the drain cap of P3-04 is per run, like recovery_count."""
    count = 0
    for entry in reversed(attempts(info)):
        if entry.get('outcome') != LOST or entry.get('cause') != CAUSE_DRAINED:
            break
        count += 1
    return count


def describe_loss(entry: dict | None) -> str:
    """'worker_died (SIGKILL)' for messages; '' without a recorded loss."""
    if not entry or not entry.get('cause'):
        return ''
    signal = entry.get('signal')
    return f"{entry['cause']} ({signal})" if signal else str(entry['cause'])


def open_attempt(
    info: Any,
    *,
    token: str,
    host: str | None,
    task_id: str | None,
    queue: str | None,
    queued_at: datetime | str | None,
    started_at: datetime | str,
    taken_over_cause: str = CAUSE_RECLAIMED,
) -> dict:
    """processing_info with a new running attempt appended. An attempt still
    running is one this claim took over from a lost worker: it is closed as
    lost with taken_over_cause first (reclaimed; drained when its worker
    had marked it in a warm shutdown)."""
    base = dict(info) if isinstance(info, dict) else {}
    started = _iso(started_at)
    entries = [
        _close(entry, LOST, taken_over_cause, started) if entry.get('outcome') == RUNNING else entry
        for entry in attempts(base)
    ]
    redelivered = bool(task_id) and any(entry.get('task_id') == task_id for entry in entries)
    entries.append({
        'host': host,
        'claim': token[:8],
        'task_id': task_id,
        'queue': queue,
        'queued_at': None if redelivered else _iso(queued_at),
        'redelivered': redelivered,
        'started_at': started,
        'ended_at': None,
        'outcome': RUNNING,
    })
    base['attempts'] = entries[-attempts_kept():]
    return base


def close_attempt(
    info: Any,
    *,
    outcome: str,
    ended_at: datetime | str,
    cause: str | None = None,
    token: str | None = None,
    extra: dict | None = None,
) -> dict:
    """processing_info with the running attempt closed. With token, only the
    attempt of that claim; without, the newest running one (writers that
    fence the attempt out: reaper, restart-pending, re-ingest). extra adds
    fields such as the signal of a dead worker. No running attempt:
    unchanged."""
    base = dict(info) if isinstance(info, dict) else {}
    entries = attempts(base)
    for index in range(len(entries) - 1, -1, -1):
        entry = entries[index]
        if entry.get('outcome') != RUNNING:
            continue
        if token is not None and entry.get('claim') != token[:8]:
            continue
        entries[index] = _close(entry, outcome, cause, _iso(ended_at), extra)
        base['attempts'] = entries
        return base
    return base
