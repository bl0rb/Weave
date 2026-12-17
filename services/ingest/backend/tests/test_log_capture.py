"""Proves WORKER_LOG_CAPTURE_LEVEL does what config.py/values.yaml/
docker-compose.yml document: a capture floor independent of the worker's
--loglevel, able to go MORE verbose than --loglevel without also making
the console noisier.

Exercises `_attach_db_log_handler` (the `after_setup_logger` receiver in
app.workers.log_capture) the same way Celery's own
`Logging.setup_logging_subsystem` invokes it -- see
celery.app.log.Logging.setup_logging_subsystem / _configure_logger /
setup_handlers, which by the time the signal fires has already done
`root.setLevel(loglevel)` and attached a level-less (NOTSET) console/stream
handler to the root logger.

A throwaway named logger stands in for the real root logger so these tests
don't mutate process-wide logging state (pytest's own log capture included);
Python's logging hierarchy works the same way for any dotted name, not just
the unnamed root, so `<fake_root>.child` faithfully models how a real
`app.workers.tasks` (NOTSET, propagate=True) logger inherits its effective
level from the actual root.
"""

import logging

from sqlalchemy import select

from app.core.config import settings
from app.models.models import WorkerLogEntry
from app.workers import log_capture as log_capture_module
from tests.conftest import TestingSessionLocal

_FAKE_ROOT_NAME = 'test_log_capture_fake_root'


def _fake_root() -> tuple[logging.Logger, logging.StreamHandler]:
    """A fresh stand-in root logger with one NOTSET console/stream handler,
    matching exactly what Celery's setup_handlers() leaves behind right
    before after_setup_logger fires."""
    logger = logging.getLogger(_FAKE_ROOT_NAME)
    logger.handlers.clear()
    logger.propagate = False  # this IS the top of its own hierarchy in the test
    logger.setLevel(logging.INFO)
    console_handler = logging.StreamHandler()
    logger.addHandler(console_handler)
    return logger, console_handler


def test_capture_more_verbose_than_loglevel_lowers_root_and_pins_console(monkeypatch):
    logger, console_handler = _fake_root()
    monkeypatch.setattr(settings, 'worker_log_capture_level', 'DEBUG')

    log_capture_module._attach_db_log_handler(logger=logger, loglevel=logging.INFO)

    assert logger.level == logging.DEBUG
    # was NOTSET before the call -- must be pinned to the original
    # --loglevel, not left to inherit the newly-lowered root level.
    assert console_handler.level == logging.INFO
    db_handlers = [h for h in logger.handlers if isinstance(h, log_capture_module.WorkerLogDBHandler)]
    assert len(db_handlers) == 1
    assert db_handlers[0].level == logging.DEBUG


def test_capture_no_more_verbose_than_loglevel_leaves_root_and_console_untouched(monkeypatch):
    logger, console_handler = _fake_root()
    monkeypatch.setattr(settings, 'worker_log_capture_level', 'WARNING')

    log_capture_module._attach_db_log_handler(logger=logger, loglevel=logging.INFO)

    assert logger.level == logging.INFO  # untouched -- --loglevel is already verbose enough
    assert console_handler.level == logging.NOTSET  # never pinned -- nothing to protect against

    db_handlers = [h for h in logger.handlers if isinstance(h, log_capture_module.WorkerLogDBHandler)]
    assert db_handlers[0].level == logging.WARNING


def test_capture_equal_to_loglevel_leaves_root_and_console_untouched(monkeypatch):
    logger, console_handler = _fake_root()
    monkeypatch.setattr(settings, 'worker_log_capture_level', 'INFO')

    log_capture_module._attach_db_log_handler(logger=logger, loglevel=logging.INFO)

    assert logger.level == logging.INFO
    assert console_handler.level == logging.NOTSET


def test_debug_capture_reaches_db_handler_while_console_stays_at_info(monkeypatch):
    """End to end: capture=DEBUG + loglevel=INFO must let a DEBUG record
    from an app.* logger (a) actually get constructed and land in
    worker_log_entries, and (b) never reach the console handler pinned at
    INFO -- the exact bug: previously the DB handler's own level=DEBUG was
    irrelevant because the record never got past the root logger's INFO
    floor to reach any handler at all."""
    logger, console_handler = _fake_root()
    monkeypatch.setattr(settings, 'worker_log_capture_level', 'DEBUG')
    # Redirect the module's real (module-owned, non-test) DB engine at the
    # shared sqlite test DB so the write is verifiable without touching the
    # on-disk weave_ingest.db the module normally writes to.
    monkeypatch.setattr(log_capture_module, '_SessionLocal', TestingSessionLocal)

    log_capture_module._attach_db_log_handler(logger=logger, loglevel=logging.INFO)

    child_name = f'{_FAKE_ROOT_NAME}.app.workers.tasks'
    child = logging.getLogger(child_name)
    child.setLevel(logging.NOTSET)
    child.propagate = True
    child.handlers.clear()
    try:
        child.debug('debug marker %s', 'from worker task')
        child.info('info marker')
    finally:
        child.handlers.clear()

    db = TestingSessionLocal()
    try:
        rows = db.execute(
            select(WorkerLogEntry).where(WorkerLogEntry.logger_name == child_name)
        ).scalars().all()
    finally:
        db.close()

    levels_seen = {row.level for row in rows}
    assert 'DEBUG' in levels_seen, 'DEBUG record from an app.* logger did not land in worker_log_entries'
    assert 'INFO' in levels_seen
    debug_row = next(row for row in rows if row.level == 'DEBUG')
    assert 'debug marker' in debug_row.message

    # And it must not have leaked out to the pinned console handler.
    assert console_handler.level == logging.INFO


def test_db_handler_passes_the_soft_time_limit_on_to_the_task(monkeypatch):
    """emit() swallows DB errors, but not Celery's soft time limit: it fires
    once, wherever the task is, and must reach the task even mid-write."""
    import pytest
    from celery.exceptions import SoftTimeLimitExceeded

    handler = log_capture_module.WorkerLogDBHandler()

    def slow_write(record):
        raise SoftTimeLimitExceeded()

    monkeypatch.setattr(handler, '_write', slow_write)
    record = logging.LogRecord('x', logging.WARNING, __file__, 1, 'fallback', None, None)

    with pytest.raises(SoftTimeLimitExceeded):
        handler.emit(record)
    assert getattr(log_capture_module._reentrant, 'active', False) is False

    def broken_write(record):
        raise RuntimeError('db down')

    monkeypatch.setattr(handler, '_write', broken_write)
    monkeypatch.setattr(handler, 'handleError', lambda record: None)
    handler.emit(record)  # ordinary DB errors stay swallowed



def _task(name, args=(), kwargs=None):
    import types

    return types.SimpleNamespace(name=name, request=types.SimpleNamespace(id=f'{name}-id', args=list(args), kwargs=kwargs or {}))


def test_process_job_logs_carry_job_id(monkeypatch):
    """Every record a job's task writes carries its job_id, so the admin can
    follow one job across pods (a reclaim on another worker): process_job
    and deliver_knowledge_withdrawal take it as their first argument, any
    task may pass it as kwargs['job_id']. Other tasks and records outside a
    task (the Celery master, a helper thread) leave it empty."""
    monkeypatch.setattr(log_capture_module, '_SessionLocal', TestingSessionLocal)
    handler = log_capture_module.WorkerLogDBHandler()
    cases = [
        (_task('process_job', ['job-positional', 'ppocrv6_tiny']), 'job-positional'),
        (_task('process_job', kwargs={'job_id': 'job-keyword'}), 'job-keyword'),
        (_task('deliver_knowledge_withdrawal', ['job-withdrawn']), 'job-withdrawn'),
        (_task('deliver_document_metadata', ['job-metadata']), 'job-metadata'),
        (_task('deliver_webhook', ['delivery-1']), None),
        (_task('publication_tick', kwargs={'lock_token': 'x'}), None),
        (None, None),
    ]
    for index, (task, _expected) in enumerate(cases):
        monkeypatch.setattr(log_capture_module, 'get_current_task', lambda task=task: task)
        handler._write(logging.LogRecord('job.capture.test', logging.INFO, __file__, 1, f'job capture {index}', None, None))

    with TestingSessionLocal() as db:
        rows = {
            row.message: row.job_id
            for row in db.execute(select(WorkerLogEntry).where(WorkerLogEntry.logger_name == 'job.capture.test')).scalars()
        }
    assert rows == {f'job capture {index}': expected for index, (_task_, expected) in enumerate(cases)}


def test_job_id_that_is_not_a_string_is_not_stored(monkeypatch):
    monkeypatch.setattr(log_capture_module, '_SessionLocal', TestingSessionLocal)
    monkeypatch.setattr(log_capture_module, 'get_current_task', lambda: _task('process_job', [123]))
    log_capture_module.WorkerLogDBHandler()._write(
        logging.LogRecord('job.capture.int', logging.INFO, __file__, 1, 'int id', None, None)
    )
    with TestingSessionLocal() as db:
        row = db.execute(select(WorkerLogEntry).where(WorkerLogEntry.logger_name == 'job.capture.int')).scalar_one()
    assert row.job_id is None


def test_records_are_kept_on_a_table_without_job_id(monkeypatch, tmp_path):
    """A worker that starts before the backend has applied 0079: a record
    outside a job is stored as before, one of a job is stored without its
    job_id instead of being lost."""
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import sessionmaker

    engine = create_engine(f'sqlite:///{tmp_path / "pre_0079.db"}', future=True)
    with engine.begin() as connection:
        connection.execute(text(
            'CREATE TABLE worker_log_entries (id VARCHAR(36) PRIMARY KEY, created_at DATETIME NOT NULL, '
            'level VARCHAR(16) NOT NULL, service VARCHAR(64) NOT NULL, logger_name VARCHAR(255) NOT NULL, '
            'worker_name VARCHAR(255) NOT NULL, task_id VARCHAR(64), task_name VARCHAR(255), '
            'message TEXT NOT NULL, exc_text TEXT)'
        ))
    monkeypatch.setattr(log_capture_module, '_SessionLocal', sessionmaker(bind=engine, future=True))
    handler = log_capture_module.WorkerLogDBHandler()
    for task, message in ((None, 'outside a job'), (_task('process_job', ['job-old-schema']), 'inside a job')):
        monkeypatch.setattr(log_capture_module, 'get_current_task', lambda task=task: task)
        handler._write(logging.LogRecord('old.schema', logging.INFO, __file__, 1, message, None, None))

    with engine.connect() as connection:
        stored = [row[0] for row in connection.execute(text('SELECT message FROM worker_log_entries ORDER BY message'))]
    engine.dispose()
    assert stored == ['inside a job', 'outside a job']


def test_an_unrelated_database_error_is_not_retried(monkeypatch):
    from sqlalchemy.exc import OperationalError

    calls = []

    def failing_insert(row):
        calls.append(row)
        raise OperationalError('INSERT ...', {}, Exception('connection refused'))

    handler = log_capture_module.WorkerLogDBHandler()
    monkeypatch.setattr(handler, '_insert', failing_insert)
    monkeypatch.setattr(log_capture_module, 'get_current_task', lambda: _task('process_job', ['job-db-down']))
    import pytest

    with pytest.raises(OperationalError):
        handler._write(logging.LogRecord('db.down', logging.INFO, __file__, 1, 'x', None, None))
    assert len(calls) == 1
