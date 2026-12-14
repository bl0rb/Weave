"""Run one gate of the catalog (app/services/gate_catalog.py) and keep its last result.

A measurement is a handful of read-only queries over the Ingest database's
JSON columns; nothing is indexed for them, so one can take seconds on a
large installation. It therefore runs on its own session that is
- READ ONLY (set before its first statement),
- bounded by a statement timeout (GATE_MEASURE_STATEMENT_TIMEOUT_MS), and
- serialized across all backend pods by a transaction-scoped advisory lock:
  a second measurement while one runs answers "busy" instead of piling up
  scans on the primary.
The last result of each gate is kept in Redis (the rate limiter's client)
for the admin page; a broken cache never stops a measurement.
"""

from __future__ import annotations

import json
import logging
import time
from datetime import date, datetime, timezone
from decimal import Decimal

from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, SQLAlchemyError

from app.core.config import settings
from app.database.session import SessionLocal
from app.schemas.gates import GateResultResponse
from app.services.gate_catalog import GATES_BY_ID
from app.services.security import _rate_limit_redis

logger = logging.getLogger(__name__)

# Fixed pg_advisory keys of Ingest: 7302000101 (re-ingest and backup restore), 7302000102,
# 7302000103, 7302000201 (quality tasks), 918273645 (first setup) and the S3 deletion key in
# object_store.py; routes.py hashes its own keys with hashtextextended.
LOCK_KEY = 7302000104
MEASURE_PER_MINUTE = 20
CACHE_TTL_SECONDS = 30 * 24 * 3600
# A result row list is cut here; the page shows a table, not an export.
MAX_ROWS = 200
_QUERY_CANCELED = '57014'
_READ_ONLY_TRANSACTION = '25006'

# The tests point this at their own PostgreSQL database.
_session_factory = SessionLocal


class NotMeasurable(Exception):
    """The gate has no query here (its data is outside Ingest)."""


def cache_key(gate_id: str) -> str:
    return f'weave:gates:{gate_id}'


def statement_timeout_ms() -> int:
    return max(100, int(settings.gate_measure_statement_timeout_ms))


def _plain(value):
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value


def measure(gate_id: str) -> dict:
    """Run the gate's queries and evaluate them; the result is also cached.

    Raises KeyError for an unknown gate and NotMeasurable for one without
    queries. Failures (database, pool, an evaluation bug) come back as a
    result with status timeout, error or busy, never as an exception; a
    failure replaces the gate's cached result, so the page shows that the
    last attempt did not succeed.
    """
    gate = GATES_BY_ID[gate_id]
    if not gate.queries or gate.evaluate is None:
        raise NotMeasurable(gate_id)
    started = time.monotonic()
    result = {'gate_id': gate_id, 'status': 'error', 'values': {}, 'rows': [], 'detail': None}
    db = _session_factory()
    try:
        if db.get_bind().dialect.name != 'postgresql':
            result['status'] = 'unsupported'
            result['detail'] = 'gate queries need PostgreSQL'
        else:
            db.execute(text('SET TRANSACTION READ ONLY'))
            db.execute(text("SELECT set_config('statement_timeout', :ms, true)"), {'ms': str(statement_timeout_ms())})
            if not db.execute(text('SELECT pg_try_advisory_xact_lock(:key)'), {'key': LOCK_KEY}).scalar():
                result['status'] = 'busy'
                result['detail'] = 'another measurement is running'
            else:
                rows = [[_plain(dict(row)) for row in db.execute(text(query)).mappings()] for query in gate.queries]
                verdict = gate.evaluate(rows)
                result.update(status=verdict.status, values=_plain(verdict.values),
                              rows=[part[:MAX_ROWS] for part in rows])
    except DBAPIError as exc:
        state = getattr(exc.orig, 'sqlstate', None)
        if state == _QUERY_CANCELED:
            result.update(status='timeout', detail=f'statement timeout ({statement_timeout_ms()} ms)')
        else:
            logger.warning('gate measurement %s failed', gate_id, exc_info=True)
            detail = 'read-only transaction' if state == _READ_ONLY_TRANSACTION else type(exc.orig).__name__
            result.update(status='error', detail=detail)
    except SQLAlchemyError as exc:  # pool exhausted, connection closed: not a DBAPIError
        logger.warning('gate measurement %s failed', gate_id, exc_info=True)
        result.update(status='error', detail=type(exc).__name__)
    except Exception as exc:  # an evaluation bug must not turn the page into a 500
        logger.exception('gate measurement %s could not be evaluated', gate_id)
        result.update(status='error', detail=type(exc).__name__)
    finally:
        db.rollback()
        db.close()
    result['measured_at'] = datetime.now(timezone.utc).isoformat()
    result['duration_ms'] = int((time.monotonic() - started) * 1000)
    if result['status'] not in ('busy', 'unsupported'):
        _store(result)
    return result


def _store(result: dict) -> None:
    try:
        _rate_limit_redis().set(cache_key(result['gate_id']), json.dumps(result), ex=CACHE_TTL_SECONDS)
    except Exception:  # the result is still returned; only the page's memory of it is lost
        logger.warning('gate result %s not cached', result['gate_id'], exc_info=True)


def cached_results(gate_ids: list[str]) -> dict[str, dict | None]:
    """The last stored result per gate; all None when the cache cannot be read."""
    try:
        raw = _rate_limit_redis().mget([cache_key(gate_id) for gate_id in gate_ids])
    except Exception:
        logger.warning('gate results not readable from the cache', exc_info=True)
        return {gate_id: None for gate_id in gate_ids}
    results: dict[str, dict | None] = {}
    for gate_id, value in zip(gate_ids, raw):
        results[gate_id] = None
        if not value:
            continue
        try:
            # An entry of another image version or a foreign write must not break the list.
            results[gate_id] = GateResultResponse.model_validate(json.loads(value)).model_dump(mode='json')
        except (TypeError, ValueError, ValidationError):
            logger.warning('cached result of gate %s is unreadable; ignored', gate_id)
    return results
