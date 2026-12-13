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
