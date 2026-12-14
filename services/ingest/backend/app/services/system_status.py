"""System status for the portal sidebar and the admin page.

Weave-Ingest probes the platform over the network it already has -- the
services' health endpoints, its own database and broker, a Celery ping to
its workers -- instead of docker.sock/kubectl, which the Kubernetes
deployment has no portable equivalent for (same reasoning as the worker log
capture). One probe round is cached for a few seconds, so every open
sidebar polling never turns into a probe storm against the other services.

The same round collects the release version every component reports
(WEAVE_VERSION, see app/core/version.py) and the database's migration
state; ``version_report`` turns that into the admin page's mismatch warning.
All images of one release share one version, so a component behind the
others is a half-finished update (e.g. a backend without the worker's
newest migration).

P4-05: the round also counts what waits in each broker queue and how old the
oldest waiting message is, plus the RUNNING jobs and how many of them lost
their worker (admin page only).
"""

import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Literal

import httpx
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.version import app_version, code_db_head, normalize, parse_release
from app.models.models import Job, JobStatus
from app.services.backup import _current_alembic_revision, _revision_ordinal
from app.services.knowledge_admin import knowledge_admin_headers
from app.services.security import _rate_limit_redis
from app.workers.celery_app import (
    DEFAULT_QUEUE,
    ENQUEUED_AT_HEADER,
    OCR_INTERACTIVE_QUEUE,
    OCR_QUEUE,
    celery_app,
    parse_utc,
)
from app.workers.tasks import lost_running_job_filter

Status = Literal['ok', 'degraded', 'down']
Area = Literal['portal', 'processing', 'chat']
VersionState = Literal['ok', 'outdated', 'dev', 'unknown']
DatabaseState = Literal['ok', 'pending', 'ahead', 'unknown']

logger = logging.getLogger(__name__)

AREAS: tuple[Area, ...] = ('portal', 'processing', 'chat')
_RANK = {'ok': 0, 'degraded': 1, 'down': 2}
_CACHE_SECONDS = 15.0
_HTTP_TIMEOUT = httpx.Timeout(2.0, connect=1.0)
# Broker queues on the admin page, in display order (ADR-0001).
INGEST_QUEUES: tuple[str, ...] = (OCR_INTERACTIVE_QUEUE, OCR_QUEUE, DEFAULT_QUEUE)


@dataclass(frozen=True)
class HttpComponent:
    key: str
    area: Area
    # Health path on the target; None only checks reachability (any HTTP
    # answer below 500 -- frontends and the MCP endpoint have no health route).
    path: str | None
    # Probed through another component's address (the Knowledge worker has
    # no port of its own; Weave-Knowledge answers for it).
    via: str | None = None
    # Credential for a probe that is not public (Knowledge's /workers needs
    # KNOWLEDGE_ADMIN_TOKEN); None sends no Authorization header.
    auth: Callable[[], dict[str, str]] | None = None


# Display order on the admin page, after the fixed checks below.
HTTP_COMPONENTS: tuple[HttpComponent, ...] = (
    HttpComponent('ingest-frontend', 'portal', None),
    HttpComponent('knowledge', 'processing', '/ready'),
    HttpComponent('knowledge-worker', 'processing', '/workers', via='knowledge', auth=knowledge_admin_headers),
    HttpComponent('embeddings', 'processing', '/ready'),
    HttpComponent('retrieval', 'chat', '/health'),
    HttpComponent('reranker', 'chat', '/health'),
    HttpComponent('runtime', 'chat', '/health'),
    HttpComponent('api', 'chat', '/health'),
    HttpComponent('tools', 'chat', '/health'),
    HttpComponent('tools-mcp', 'chat', None),
    HttpComponent('chat', 'chat', None),
)


@dataclass
class ComponentStatus:
    key: str
    area: Area
    status: Status
    latency_ms: int | None = None
    detail: str | None = None
    target: str | None = None


def targets() -> dict[str, str]:
    """``system_status_targets`` as component -> base URL; malformed entries are skipped."""
    parsed: dict[str, str] = {}
    for entry in settings.system_status_targets:
        key, sep, url = entry.partition('=')
        if sep and key.strip() and url.strip():
            parsed[key.strip()] = url.strip().rstrip('/')
    return parsed


def _timed(check: Callable[[], tuple[Status, str | None]]) -> tuple[Status, str | None, int]:
    started = time.monotonic()
    try:
        status, detail = check()
    except Exception as exc:  # a probe must never take the status page down with it
        status, detail = 'down', type(exc).__name__
    return status, detail, int((time.monotonic() - started) * 1000)


def _http_check(
    url: str, path: str | None, headers: dict[str, str] | None = None, reported: dict | None = None,
) -> tuple[Status, str | None]:
    """``reported`` receives the body's ``version`` (and Knowledge /workers' per-worker ``versions``)."""
    try:
        response = httpx.get(f'{url}{path or "/"}', headers=headers, timeout=_HTTP_TIMEOUT, follow_redirects=False)
    except httpx.TimeoutException:
        return 'down', 'timeout'
    except httpx.HTTPError:
        return 'down', 'unreachable'
    if path is None:
        return ('ok', None) if response.status_code < 500 else ('down', f'HTTP {response.status_code}')
    try:
        body = response.json()
    except ValueError:
        body = {}
    if reported is not None and isinstance(body, dict):
        reported['version'] = body.get('version')
        reported['versions'] = body.get('versions')
        reported['queues'] = body.get('queues')
    state = body.get('status') if isinstance(body, dict) else None
    workers = body.get('workers') if isinstance(body, dict) else None
    if state == 'starting':
        return 'degraded', 'starting'
    if response.is_success and state != 'error':
        return 'ok', f'{workers} worker' if isinstance(workers, int) else None
    return 'down', state if isinstance(state, str) and state not in ('ok', 'healthy') else f'HTTP {response.status_code}'


def _database_check(db: Session) -> tuple[Status, str | None]:
    db.execute(text('SELECT 1'))
    return 'ok', None


def _broker_check() -> tuple[Status, str | None]:
    _rate_limit_redis().ping()
    return 'ok', None


def _worker_check() -> tuple[Status, str | None]:
    replies = celery_app.control.ping(timeout=1.0) or []
    return ('ok', f'{len(replies)} worker') if replies else ('down', 'no worker answered')


def _worker_versions() -> dict[str, str | None]:
    """Hostname -> release of every ingest worker that answered (see celery_app.weave_version).

    A worker predating the command still answers, with an error instead of a
    version: alive, version None.
    """
    replies = celery_app.control.broadcast('weave_version', reply=True, timeout=1.0) or []
    versions: dict[str, str | None] = {}
    for reply in replies:
        if not isinstance(reply, dict):
            continue
        for hostname, answer in reply.items():
            versions[str(hostname)] = normalize(answer.get('version')) if isinstance(answer, dict) else None
    return versions


def _safe_worker_versions() -> dict[str, str | None]:
    try:
        return _worker_versions()
    except Exception:  # broker down: already reported by the broker/worker rows, versions stay unknown
        return {}


def _queue_snapshot() -> list[dict]:
    """Depth and oldest age of every Ingest queue, read in one pipelined round trip.

    Kombu's Redis transport keeps a queue as a list under its name (the
    broker is settings.redis_url, the same Redis as this client), LPUSHes on
    publish and BRPOPs on delivery: LINDEX -1 is the next message out. A
    message a lost worker child rejects back (acks_late with
    reject_on_worker_lost) is LPUSHed again, to the far end, LINDEX 0, with
    its old P3-01 stamp; one restored after the visibility timeout goes to
    the head. The older stamp of both ends is the reported age; an old
    message somewhere in the middle is only seen once it reaches an end.
    task.retry() publishes anew with a fresh stamp; a countdown message
    counts from when it was sent. Messages a worker has already fetched are
    not in the list.
    """
    pipe = _rate_limit_redis().pipeline(transaction=False)
    for name in INGEST_QUEUES:
        pipe.llen(name)
        pipe.lindex(name, -1)
        pipe.lindex(name, 0)
    answers = pipe.execute()
    now = datetime.now(timezone.utc)
    snapshot = []
    for index, name in enumerate(INGEST_QUEUES):
        depth, head, tail = answers[3 * index:3 * index + 3]
        ages = [age for age in (_stamp_age(head, now), _stamp_age(tail, now)) if age is not None]
        snapshot.append({
            'service': 'ingest', 'name': name, 'depth': int(depth), 'oldest_age_seconds': max(ages, default=None),
        })
    return snapshot


def _safe_queue_snapshot() -> list[dict]:
    try:
        return _queue_snapshot()
    except Exception:
        # Usually the broker is down (the broker row says so); logged, so a
        # bug here does not hide behind it. The depths stay unknown.
        logger.warning('system status: queue depths unavailable', exc_info=True)
        return [{'service': 'ingest', 'name': name, 'depth': None, 'oldest_age_seconds': None} for name in INGEST_QUEUES]


def _stamp_age(raw, now: datetime) -> int | None:
    """Whole seconds since the message was published; None without a readable stamp."""
    if raw is None:
        return None
    try:
        message = json.loads(raw)
    except (TypeError, ValueError):
        return None
    headers = message.get('headers') if isinstance(message, dict) else None
    stamp = parse_utc(headers.get(ENQUEUED_AT_HEADER)) if isinstance(headers, dict) else None
    return None if stamp is None else max(0, int((now - stamp).total_seconds()))


def _knowledge_queues(body: dict | None) -> list[dict]:
    """The ``queues`` of Knowledge's /workers answer; entries of any other shape are dropped."""
    entries = (body or {}).get('queues')
    if not isinstance(entries, list):
        return []
    rows = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        name, depth, age = entry.get('name'), entry.get('depth'), entry.get('oldest_age_seconds')
        if not isinstance(name, str) or not name or not _count(depth) or not (age is None or _count(age)):
            continue
        rows.append({'service': 'knowledge', 'name': name, 'depth': depth, 'oldest_age_seconds': age})
    return rows


def _count(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _job_activity(db: Session) -> dict:
    """RUNNING jobs, and how many of them stopped heartbeating (the reaper's next candidates)."""
    now = datetime.now(timezone.utc)
    running, stale = db.execute(
        select(func.count(Job.id), func.count(Job.id).filter(lost_running_job_filter(now)))
        .where(Job.status == JobStatus.RUNNING)
    ).one()
    return {'running': running, 'stale': stale}


def _collect(db: Session) -> dict:
    configured = targets()
    # The database check runs on the request's session, in this thread.
    results: list[ComponentStatus] = []
    status, detail, latency = _timed(lambda: _database_check(db))
    results.append(ComponentStatus('database', 'portal', status, latency, detail))
    revision = _current_alembic_revision(db) if status == 'ok' else None
    if revision is None:
        # A failed read (no alembic_version table) aborts the transaction on
        # PostgreSQL; leave the request's session usable.
        db.rollback()
    job_activity = None
    if status == 'ok':
        try:
            job_activity = _job_activity(db)
        except Exception:  # the counts are extra; their failure must not take the page down
            logger.warning('system status: running job count failed', exc_info=True)
            db.rollback()
    results.append(ComponentStatus('ingest-backend', 'portal', 'ok', 0))

    jobs: list[tuple[ComponentStatus, Callable[[], tuple[Status, str | None]]]] = [
        (ComponentStatus('broker', 'portal', 'down'), _broker_check),
        (ComponentStatus('ingest-worker', 'processing', 'down'), _worker_check),
    ]
    # Component key -> what its health body reported (filled by the probe).
    reported: dict[str, dict] = {}
    for component in HTTP_COMPONENTS:
        url = configured.get(component.via or component.key)
        if not url:
            continue
        reported[component.key] = {}
        jobs.append((
            ComponentStatus(component.key, component.area, 'down', target=url),
            lambda url=url, path=component.path, auth=component.auth, sink=reported[component.key]: _http_check(
                url, path, auth() if auth else None, sink,
            ),
        ))
    with ThreadPoolExecutor(max_workers=len(jobs) + 2) as pool:
        worker_versions = pool.submit(_safe_worker_versions)
        queues = pool.submit(_safe_queue_snapshot)
        outcomes = list(pool.map(lambda job: _timed(job[1]), jobs))
    for (entry, _), (status, detail, latency) in zip(jobs, outcomes):
        entry.status, entry.detail, entry.latency_ms = status, detail, latency
        results.append(entry)

    areas = {area: _worst(entry.status for entry in results if entry.area == area) for area in AREAS}
    return {
        'status': _worst(areas.values()),
        'checked_at': datetime.now(timezone.utc),
        'areas': [{'key': area, 'status': status} for area, status in areas.items()],
        'components': results,
        # Admin only (AdminSystemStatusResponse); the public model drops them.
        'queues': queues.result() + _knowledge_queues(reported.get('knowledge-worker')),
        'jobs': job_activity,
        # Raw material for version_report; not part of any response model.
        'version_sources': {
            'ingest_workers': worker_versions.result(),
            'reported': reported,
            'database': {'revision': revision, 'head': code_db_head()},
        },
    }


def _worst(statuses) -> Status:
    return max(statuses, key=_RANK.__getitem__, default='ok')


def version_report(result: dict, frontend_version: str | None = None) -> dict:
    """The admin page's version overview for one probe round (``result`` stays untouched).

    ``expected`` is the highest release any component reports. A component
    below it is outdated; so is one that is reachable but reports no version
    at all (it predates version reporting). Dev builds ("dev", no release
    number) are listed but never count as a mismatch.
    """
    sources = result.get('version_sources') or {}
    reported: dict[str, dict] = sources.get('reported') or {}
    status_by_key = {entry.key: entry.status for entry in result['components']}

    # (key, instance, version, reachable)
    rows: list[tuple[str, str | None, str | None, bool]] = [
        ('ingest-backend', None, app_version(), True),
        ('ingest-frontend', None, frontend_version, False),
    ]
    ingest_workers = sources.get('ingest_workers') or {}
    if ingest_workers:
        rows.extend(('ingest-worker', hostname, version, True) for hostname, version in sorted(ingest_workers.items()))
    else:
        rows.append(('ingest-worker', None, None, False))
    for component in HTTP_COMPONENTS:
        if component.path is None or component.key not in reported:
            continue
        body = reported[component.key]
        reachable = status_by_key.get(component.key) not in (None, 'down')
        if component.key == 'knowledge-worker':
            versions = body.get('versions')
            if isinstance(versions, dict) and versions:
                rows.extend(
                    (component.key, str(hostname), version, True) for hostname, version in sorted(versions.items())
                )
            else:
                # No "versions" at all: a Knowledge predating version reporting
                # with live workers; an empty dict: no worker answered.
                rows.append((component.key, None, None, reachable and not isinstance(versions, dict)))
            continue
        rows.append((component.key, None, body.get('version'), reachable))

    normalized = [(key, instance, normalize(version), reachable) for key, instance, version, reachable in rows]
    releases = [(parse_release(version), version) for _, _, version, _ in normalized if parse_release(version)]
    expected_key, expected = max(releases, key=lambda item: item[0]) if releases else (None, None)

    components = []
    for key, instance, version, reachable in normalized:
        components.append({
            'key': key,
            'instance': instance,
            'version': version,
            'state': _version_state(version, reachable, expected_key),
        })
    database = _database_version(**(sources.get('database') or {}))
    return {
        'expected': expected,
        'mismatch': any(row['state'] == 'outdated' for row in components) or database['state'] in ('pending', 'ahead'),
        'components': components,
        'database': database,
    }


def _version_state(version: str | None, reachable: bool, expected_key: tuple | None) -> VersionState:
    if version is None:
        return 'outdated' if reachable and expected_key is not None else 'unknown'
    release = parse_release(version)
    if release is None:
        return 'dev'
    return 'ok' if release == expected_key else 'outdated'


def _database_version(revision: str | None = None, head: str | None = None) -> dict:
    """Applied migration vs. the newest one this backend ships."""
    state: DatabaseState = 'unknown'
    applied, newest = _revision_ordinal(revision), _revision_ordinal(head)
    if applied is not None and newest is not None:
        if applied < newest:
            state = 'pending'
        elif applied > newest or revision != head:
            state = 'ahead'
        else:
            state = 'ok'
    return {'revision': revision, 'head': head, 'state': state}


_lock = threading.Lock()
_cached: tuple[float, dict] | None = None


def system_status(db: Session, *, refresh: bool = False) -> dict:
    """The latest probe round, at most ``_CACHE_SECONDS`` old unless ``refresh``.

    The lock is held while probing on purpose: concurrent callers wait for
    the one round in flight instead of starting their own.
    """
    global _cached
    with _lock:
        if not refresh and _cached is not None and time.monotonic() - _cached[0] < _CACHE_SECONDS:
            return _cached[1]
        result = _collect(db)
        _cached = (time.monotonic(), result)
        return result


def clear_cache() -> None:
    global _cached
    with _lock:
        _cached = None
