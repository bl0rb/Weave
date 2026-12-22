import json
import logging
import threading
import time
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from fastapi import Depends, FastAPI, HTTPException, status
from fastapi.responses import JSONResponse
from redis import Redis
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.api.events import router as events_router
from app.api.indexing import STATUS_BODY_LIMIT
from app.api.indexing import router as indexing_router
from app.api.inventory import router as inventory_router
from app.api.memory import router as memory_router
from app.api.reindex import router as reindex_router
from app.api.routes import router
from app.api.stats import router as stats_router
from app.core import telemetry
from app.core.auth import require_admin_token
from app.core.config import settings
from app.core.db import get_db
from app.core.version import weave_version
from app.schemas.health import HealthResponse
from app.workers.celery_app import BACKGROUND_QUEUE_NAME, ENQUEUED_AT_HEADER, INDEX_QUEUE, celery_app
from app.workers.collection_sync_tasks import keep_mirror_fresh

# Events carry release metadata only (the markdown itself is fetched from
# Ingest), so 2 MiB leaves ample room; the signed status/diagnostics lookups
# are bounded far lower. Fixed on purpose -- no sender needs more.
MAX_REQUEST_BODY_BYTES = 2 * 1024 * 1024
_PATH_BODY_LIMITS = (('/api/v1/indexing/', STATUS_BODY_LIMIT),)
_MIRROR_REFRESH_STOP_SECONDS = 5.0


def _body_limit(path: str) -> int:
    for prefix, limit in _PATH_BODY_LIMITS:
        if path.startswith(prefix):
            return limit
    return MAX_REQUEST_BODY_BYTES


class _BodyTooLarge(HTTPException):
    def __init__(self) -> None:
        super().__init__(status_code=status.HTTP_413_CONTENT_TOO_LARGE, detail='Request body too large')


class BodySizeLimitMiddleware:
    """Refuses oversized request bodies with 413 before any route -- and so
    before the HMAC check -- buffers them. Same pure-ASGI shape
    as Weave-API's middleware: a declared Content-Length is checked up
    front, a chunked body is counted while the route reads it."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope['type'] != 'http':
            await self.app(scope, receive, send)
            return
        limit = _body_limit(scope['path'])
        for name, value in scope['headers']:
            if name == b'content-length' and value.isdigit() and int(value) > limit:
                await self._reject(scope, receive, send)
                return

        received = 0
        response_started = False

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            if message['type'] == 'http.request':
                received += len(message.get('body', b''))
                if received > limit:
                    # An HTTPException, so FastAPI answers it as a 413
                    # from inside the route's own body read.
                    raise _BodyTooLarge()
            return message

        async def tracking_send(message: Message) -> None:
            nonlocal response_started
            if message['type'] == 'http.response.start':
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracking_send)
        except _BodyTooLarge:
            if response_started:
                raise
            await self._reject(scope, receive, send)

    @staticmethod
    async def _reject(scope: Scope, receive: Receive, send: Send) -> None:
        response = JSONResponse({'detail': 'Request body too large'}, status_code=status.HTTP_413_CONTENT_TOO_LARGE)
        await response(scope, receive, send)


# Internal service: no interactive API docs or OpenAPI schema (404).
@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    telemetry.init(app)
    stop = threading.Event()
    mirror_refresh = threading.Thread(target=keep_mirror_fresh, args=(stop,), name='weave-mirror-refresh', daemon=True)
    mirror_refresh.start()
    try:
        yield
    finally:
        stop.set()
        mirror_refresh.join(_MIRROR_REFRESH_STOP_SECONDS)
        telemetry.shutdown()


app = FastAPI(title=settings.app_name, docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
app.add_middleware(BodySizeLimitMiddleware)
logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s %(message)s')


# Unversioned and unauthenticated on purpose -- a liveness/readiness probe
# has no session/token to present and shouldn't have to care about API
# versioning either; contrast with the versioned /api/v1/documents surface
# registered below.
# AV-03: no I/O here -- this is what Helm now uses for liveness only, so an
# ongoing DB outage no longer restart-loops the process. /ready below is the
# dependency-aware endpoint for readiness.
@app.get('/health', response_model=HealthResponse)
def healthcheck() -> HealthResponse:
    return HealthResponse(status='healthy', version=weave_version())


# AV-03: the actual DB round-trip Weave-Ingest's own /health never did --
# a fresh SELECT 1 catches a missing/unreachable weave_knowledge database,
# which is exactly what an index-pipeline readiness probe needs, without
# restarting a process that a DB outage can't fix anyway.
@app.get('/ready')
def readiness(db: Session = Depends(get_db)) -> JSONResponse:
    try:
        db.execute(text('SELECT 1'))
    except SQLAlchemyError:
        logging.getLogger(__name__).warning('readiness: database unavailable', exc_info=True)
        return JSONResponse(status_code=503, content={'status': 'unavailable', 'reason': 'database', 'version': weave_version()})
    return JSONResponse(status_code=200, content={'status': 'ready', 'version': weave_version()})



# Worker liveness for Weave-Ingest's system status page: one broadcast of
# the `weave_version` control command (app/workers/celery_app.py) over the
# broker. Deliberately NOT part of /ready -- a stopped worker must not take
# this API out of rotation; the queue simply waits for it. Only Ingest calls
# it, with its internal admin credential; the broadcast result is shared for
# _WORKERS_CACHE_SECONDS so repeated calls cannot fan out one blocking broker
# broadcast each. The lock is held while broadcasting on purpose: concurrent
# callers wait for the one broadcast in flight.
# One broadcast, not a ping plus a version broadcast: each waits out its full
# timeout, and two in a row would exceed Ingest's 2 s probe timeout. Every
# live worker answers it -- one predating the command with
# {'error': "KeyError('weave_version')"}, which still proves it alive.
# `versions` maps every answering worker to its release version, or null.
# `queues` lists both queues with their depth and the age of the
# oldest waiting message, read alongside the broadcast; reported only when
# the broadcast did not fail and the broker answered. The read is connect,
# handshake and one pipelined round trip, each bounded by
# _QUEUE_READ_TIMEOUT (no retries), so running next to the 1 s broadcast
# keeps the whole call below Ingest's 2 s probe timeout.
_WORKERS_CACHE_SECONDS = 5.0
_QUEUE_READ_TIMEOUT = 0.3
_workers_lock = threading.Lock()
_workers_cached: tuple[float, int, dict] | None = None


def _ping_workers() -> tuple[int, dict]:
    with ThreadPoolExecutor(max_workers=1) as pool:
        snapshot = pool.submit(_queue_snapshot)
        try:
            replies = celery_app.control.broadcast('weave_version', reply=True, timeout=1.0) or []
        except Exception:
            logging.getLogger(__name__).warning('workers: broker unavailable', exc_info=True)
            return 503, {'status': 'unavailable', 'workers': 0, 'versions': {}}
        waiting = snapshot.result()
    versions = _worker_versions(replies)
    if not versions:
        return 503, _with_queues({'status': 'unavailable', 'workers': 0, 'versions': {}}, waiting)
    # A background-pool worker answers too, but only the index pool
    # indexes new releases. A worker that does not report its queues
    # (older release, consumer still starting) counts as an index worker.
    queues = _worker_queues(replies)
    index_workers = sum(1 for names in queues.values() if names is None or INDEX_QUEUE in names)
    background_workers = sum(1 for names in queues.values() if names and BACKGROUND_QUEUE_NAME in names)
    content = {
        'status': 'ok' if index_workers else 'unavailable', 'workers': len(versions), 'versions': versions,
        'index_workers': index_workers, 'background_workers': background_workers,
    }
    return (200 if index_workers else 503), _with_queues(content, waiting)


def _with_queues(content: dict, queues: list[dict] | None) -> dict:
    return content if queues is None else {**content, 'queues': queues}


_QUEUES = (INDEX_QUEUE, BACKGROUND_QUEUE_NAME)


def _queue_snapshot() -> list[dict] | None:
    """Depth and oldest age of the index and background queue; None if the broker did not answer.

    Kombu's Redis transport keeps a queue as a list under its name, LPUSHes
    on publish and BRPOPs on delivery: LINDEX -1 is the next message out.
    A message a lost worker child rejects back (acks_late with
    reject_on_worker_lost) is LPUSHed again, to the far end, LINDEX 0, with
    its old publish stamp; a message restored after the visibility timeout
    goes to the head. The older stamp of both ends is the reported age; an
    old message somewhere in the middle is only seen once it reaches an end.
    """
    try:
        with Redis.from_url(
            settings.redis_url, socket_timeout=_QUEUE_READ_TIMEOUT, socket_connect_timeout=_QUEUE_READ_TIMEOUT,
        ) as client:
            pipe = client.pipeline(transaction=False)
            for name in _QUEUES:
                pipe.llen(name)
                pipe.lindex(name, -1)
                pipe.lindex(name, 0)
            answers = pipe.execute()
    except Exception:
        logging.getLogger(__name__).warning('workers: queue depth unavailable', exc_info=True)
        return None
    now = datetime.now(timezone.utc)
    snapshot = []
    for index, name in enumerate(_QUEUES):
        depth, head, tail = answers[3 * index:3 * index + 3]
        ages = [age for age in (_stamp_age(head, now), _stamp_age(tail, now)) if age is not None]
        snapshot.append({'name': name, 'depth': int(depth), 'oldest_age_seconds': max(ages, default=None)})
    return snapshot


def _stamp_age(raw, now: datetime) -> int | None:
    """Whole seconds since the message was published; None without a readable stamp."""
    if raw is None:
        return None
    try:
        message = json.loads(raw)
        stamp = datetime.fromisoformat(message['headers'][ENQUEUED_AT_HEADER])
    except (TypeError, ValueError, KeyError):
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return max(0, int((now - stamp).total_seconds()))


def _worker_queues(replies: list[dict]) -> dict[str, list[str] | None]:
    queues: dict[str, list[str] | None] = {}
    for reply in replies:
        if not isinstance(reply, dict):
            continue
        for hostname, answer in reply.items():
            names = answer.get('queues') if isinstance(answer, dict) else None
            queues[hostname] = [str(n) for n in names] if isinstance(names, list) else None
    return queues


def _worker_versions(replies: list[dict]) -> dict[str, str | None]:
    versions: dict[str, str | None] = {}
    for reply in replies:
        if not isinstance(reply, dict):
            continue
        for hostname, answer in reply.items():
            version = answer.get('version') if isinstance(answer, dict) else None
            versions[hostname] = version if isinstance(version, str) and version else None
    return versions


@app.get('/workers', dependencies=[Depends(require_admin_token)])
def workers() -> JSONResponse:
    global _workers_cached
    with _workers_lock:
        now = time.monotonic()
        if _workers_cached is None or now - _workers_cached[0] >= _WORKERS_CACHE_SECONDS:
            _workers_cached = (now, *_ping_workers())
        _, status_code, content = _workers_cached
    return JSONResponse(status_code=status_code, content=content)


app.include_router(router)
app.include_router(events_router)
app.include_router(indexing_router)
app.include_router(reindex_router)
app.include_router(memory_router)
app.include_router(inventory_router)
app.include_router(stats_router)
