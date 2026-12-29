import email.utils
import logging
import random
import threading
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import ColumnElement, case, delete, func, select, update
from sqlalchemy.orm import Session

from app.core import db as db_module
from app.core.config import settings
from app.models.models import QualityEventOutbox
from app.services.answer_events import (
    ERASURE_REQUESTED,
    FEEDBACK_DELETED,
    STATUS_DELIVERED,
    STATUS_ISOLATED,
    STATUS_PENDING,
    configured_identity,
    count,
    now,
)

logger = logging.getLogger(__name__)

BATCH_SIZE = 50
LEASE = timedelta(seconds=120)
IDLE_INTERVAL_SECONDS = 5.0
BASE_BACKOFF_SECONDS = 5.0
MAX_BACKOFF_SECONDS = 3600.0
AUTH_PAUSE = timedelta(minutes=5)
DELIVERED_RETENTION = timedelta(hours=1)
LAST_ERROR_MAX_LENGTH = 500

DELIVERED_STATUSES = frozenset({200, 202})
ACKNOWLEDGEMENTS = ('accepted', 'duplicate', 'suppressed')
ISOLATE_STATUSES = frozenset({400, 409, 413, 415, 422})
PAUSE_STATUSES = frozenset({401, 403})
TENANT_MISMATCH_STATUS = 422
TENANT_MISMATCH_CODE = 'tenant_mismatch'

DELIVERED = 'delivered'
ISOLATE = 'isolate'
PAUSE = 'pause'
RETRY = 'retry'
RETRY_TARGET = 'retry_target'

_pause_lock = threading.Lock()
_paused_until: datetime | None = None


def paused_until() -> datetime | None:
    with _pause_lock:
        return _paused_until


def _pause(until: datetime) -> None:
    global _paused_until
    with _pause_lock:
        if _paused_until is None or until > _paused_until:
            _paused_until = until


def resume() -> None:
    global _paused_until
    with _pause_lock:
        _paused_until = None


def _client() -> httpx.Client:
    timeout = httpx.Timeout(
        connect=settings.http_connect_timeout_seconds,
        read=settings.http_read_timeout_seconds,
        write=settings.http_read_timeout_seconds,
        pool=settings.http_read_timeout_seconds,
    )
    headers = {'Authorization': f'Bearer {settings.quality_export_token}'}
    return httpx.Client(headers=headers, timeout=timeout)


def backoff(attempts: int) -> timedelta:
    delay = min(MAX_BACKOFF_SECONDS, BASE_BACKOFF_SECONDS * 2 ** max(attempts - 1, 0))
    return timedelta(seconds=random.uniform(delay / 2, delay))


def retry_after(response: httpx.Response | None, current: datetime) -> timedelta | None:
    value = response.headers.get('Retry-After', '').strip() if response is not None else ''
    if not value:
        return None
    if value.isdigit():
        seconds = float(value)
    else:
        try:
            moment = email.utils.parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        seconds = (moment - current).total_seconds()
    return timedelta(seconds=min(max(seconds, 0.0), MAX_BACKOFF_SECONDS))


def _unlocked(*conditions: ColumnElement[bool]) -> ColumnElement[bool]:
    return QualityEventOutbox.event_id.in_(
        select(QualityEventOutbox.event_id).where(*conditions).with_for_update(skip_locked=True)
    )


def _delete_unlocked(db: Session, *conditions: ColumnElement[bool]) -> int:
    return db.execute(
        delete(QualityEventOutbox).where(_unlocked(*conditions)).execution_options(synchronize_session=False)
    ).rowcount or 0


def prune(db: Session, current: datetime) -> int:
    _delete_unlocked(
        db,
        QualityEventOutbox.status == STATUS_DELIVERED,
        QualityEventOutbox.event_name != ERASURE_REQUESTED,
        QualityEventOutbox.delivered_at < current - DELIVERED_RETENTION,
    )
    erasure_retention = timedelta(days=settings.quality_export_erasure_retention_days)
    _delete_unlocked(
        db,
        QualityEventOutbox.status == STATUS_DELIVERED,
        QualityEventOutbox.event_name == ERASURE_REQUESTED,
        QualityEventOutbox.delivered_at < current - erasure_retention,
    )
    cutoff = current - timedelta(hours=settings.quality_export_outbox_max_age_hours)
    dropped = _delete_unlocked(
        db,
        QualityEventOutbox.status == STATUS_PENDING,
        QualityEventOutbox.event_name != ERASURE_REQUESTED,
        QualityEventOutbox.created_at < case(
            (QualityEventOutbox.event_name == FEEDBACK_DELETED, min(cutoff, current - erasure_retention)), else_=cutoff
        ),
    )
    _delete_unlocked(
        db,
        QualityEventOutbox.status == STATUS_ISOLATED,
        QualityEventOutbox.event_name != ERASURE_REQUESTED,
        QualityEventOutbox.created_at < cutoff,
    )
    db.commit()
    if dropped:
        count('dropped', 'max_age', dropped)
        logger.warning(
            'quality export: dropped %d undelivered event(s) older than %d hour(s)',
            dropped, settings.quality_export_outbox_max_age_hours,
        )
    return dropped


def _requeue_erasures(db: Session, *conditions: ColumnElement[bool]) -> int:
    requeued = db.execute(
        update(QualityEventOutbox)
        .where(QualityEventOutbox.event_name == ERASURE_REQUESTED, *conditions)
        .values(status=STATUS_PENDING, attempts=0, next_attempt_at=now(), delivered_at=None, last_error=None)
        .execution_options(synchronize_session=False)
    ).rowcount or 0
    db.commit()
    return requeued


def requeue_isolated_erasures(db: Session) -> int:
    return _requeue_erasures(db, QualityEventOutbox.status == STATUS_ISOLATED)


def requeue_delivered_erasures(db: Session, since: datetime) -> int:
    return _requeue_erasures(
        db, QualityEventOutbox.status == STATUS_DELIVERED, QualityEventOutbox.delivered_at >= since
    )


def claim(db: Session, current: datetime) -> list[tuple[uuid.UUID, dict, int]]:
    rows = db.scalars(
        select(QualityEventOutbox)
        .where(QualityEventOutbox.status == STATUS_PENDING, QualityEventOutbox.next_attempt_at <= current)
        .order_by(QualityEventOutbox.created_at, QualityEventOutbox.event_id)
        .limit(BATCH_SIZE)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    ).all()
    claimed = [(row.event_id, row.payload, row.attempts) for row in rows]
    for row in rows:
        row.next_attempt_at = current + LEASE
    db.commit()
    return claimed


def _json_body(response: httpx.Response) -> dict:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _is_erasure(payload: dict) -> bool:
    return payload.get('event_name') == ERASURE_REQUESTED


def deliver(client: httpx.Client, event_id: uuid.UUID, payload: dict) -> tuple[str, str | None, httpx.Response | None]:
    try:
        response = client.post(
            settings.quality_export_endpoint, json=payload, headers={'Idempotency-Key': str(event_id)}
        )
    except httpx.TimeoutException:
        return RETRY_TARGET, 'timeout', None
    except httpx.RequestError as exc:
        logger.warning('quality export: endpoint unreachable: %r', exc)
        return RETRY_TARGET, 'unreachable', None
    status = response.status_code
    if status in DELIVERED_STATUSES:
        body = _json_body(response)
        returned = body.get('event_id')
        if returned is not None and returned != str(event_id):
            return RETRY, f'HTTP {status} acknowledged another event_id', response
        if returned is None and body.get('status') not in ACKNOWLEDGEMENTS:
            return RETRY_TARGET, f'HTTP {status} unexpected acknowledgement', response
        return DELIVERED, None, response
    if status == TENANT_MISMATCH_STATUS and _json_body(response).get('code') == TENANT_MISMATCH_CODE:
        currently_configured = (payload.get('tenant_id'), payload.get('installation_id')) == configured_identity()
        return PAUSE if currently_configured else RETRY, f'HTTP {status} {TENANT_MISMATCH_CODE}', response
    if status in ISOLATE_STATUSES:
        return RETRY if _is_erasure(payload) else ISOLATE, f'HTTP {status}', response
    if status in PAUSE_STATUSES:
        return PAUSE, f'HTTP {status}', response
    return RETRY_TARGET, f'HTTP {status}', response


def _update(db: Session, event_id: uuid.UUID, **values) -> None:
    db.execute(
        update(QualityEventOutbox)
        .where(QualityEventOutbox.event_id == event_id, QualityEventOutbox.status == STATUS_PENDING)
        .values(**values)
        .execution_options(synchronize_session=False)
    )


def _release(db: Session, event_ids: list[uuid.UUID], next_attempt_at: datetime) -> None:
    db.execute(
        update(QualityEventOutbox)
        .where(_unlocked(QualityEventOutbox.event_id.in_(event_ids), QualityEventOutbox.status == STATUS_PENDING))
        .values(next_attempt_at=next_attempt_at)
        .execution_options(synchronize_session=False)
    )


def relay_once(db: Session, clock: Callable[[], datetime] = now) -> int:
    current = clock()
    prune(db, current)
    if not settings.quality_export_enabled:
        return 0
    until = paused_until()
    if until is not None and current < until:
        return 0
    claimed = claim(db, current)
    if not claimed:
        return 0
    attempted = 0
    with _client() as client:
        for index, (event_id, payload, attempts) in enumerate(claimed):
            attempted = index + 1
            outcome, error, response = deliver(client, event_id, payload)
            current = clock()
            error = error[:LAST_ERROR_MAX_LENGTH] if error else None
            remaining = [remaining_id for remaining_id, _payload, _attempts in claimed[index + 1:]]
            if outcome == DELIVERED:
                _update(db, event_id, status=STATUS_DELIVERED, delivered_at=current, last_error=None)
                db.commit()
                continue
            if outcome == ISOLATE:
                _update(db, event_id, status=STATUS_ISOLATED, attempts=attempts + 1, last_error=error)
                db.commit()
                count('isolated', 'rejected')
                logger.error('quality export: event %s rejected permanently (%s), isolated', event_id, error)
                continue
            if outcome == PAUSE:
                _pause(current + AUTH_PAUSE)
                _update(db, event_id, attempts=attempts + 1, last_error=error, next_attempt_at=current)
                _release(db, remaining, current)
                db.commit()
                logger.error(
                    'quality export: endpoint refused the credential (%s), paused for %s', error, AUTH_PAUSE
                )
                break
            requested = retry_after(response, current)
            delay = max(backoff(attempts + 1), requested or timedelta(0))
            _update(db, event_id, attempts=attempts + 1, last_error=error, next_attempt_at=current + delay)
            if outcome == RETRY_TARGET:
                target_delay = requested or backoff(1)
                _pause(current + target_delay)
                _release(db, remaining, current + target_delay)
                db.commit()
                logger.warning('quality export: delivery deferred by %s (%s)', target_delay, error)
                break
            db.commit()
            logger.log(
                logging.ERROR if _is_erasure(payload) else logging.WARNING,
                'quality export: %s %s deferred by %s (%s)', payload.get('event_name'), event_id, delay, error,
            )
    return attempted


def _relay_until(stopped: threading.Event) -> None:
    erasures_requeued = False
    while True:
        busy = False
        try:
            with db_module.SessionLocal() as db:
                if not erasures_requeued:
                    requeue_isolated_erasures(db)
                    erasures_requeued = True
                busy = relay_once(db) >= BATCH_SIZE
        except Exception as exc:  # noqa: BLE001
            logger.warning('quality export: relay round failed: %r', exc)
        if stopped.wait(0 if busy else IDLE_INTERVAL_SECONDS):
            return


def _report_waiting_deletions() -> None:
    try:
        with db_module.SessionLocal() as db:
            prune(db, now())
            waiting = dict(
                db.execute(
                    select(QualityEventOutbox.event_name, func.count())
                    .where(
                        QualityEventOutbox.status != STATUS_DELIVERED,
                        QualityEventOutbox.event_name.in_((ERASURE_REQUESTED, FEEDBACK_DELETED)),
                    )
                    .group_by(QualityEventOutbox.event_name)
                ).all()
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning('quality export: waiting deletions not checked: %r', exc)
        return
    if waiting:
        logger.warning(
            'quality export is disabled: %d erasure request(s) and %d feedback deletion(s) are waiting and are not '
            'sent until QUALITY_EXPORT_ENABLED=true',
            waiting.get(ERASURE_REQUESTED, 0), waiting.get(FEEDBACK_DELETED, 0),
        )


def start_relay() -> threading.Event | None:
    if not settings.quality_export_enabled:
        threading.Thread(target=_report_waiting_deletions, name='quality-event-report', daemon=True).start()
        return None
    stopped = threading.Event()
    threading.Thread(target=_relay_until, args=(stopped,), name='quality-event-relay', daemon=True).start()
    return stopped
