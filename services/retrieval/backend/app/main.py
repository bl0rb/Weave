import logging
from contextlib import asynccontextmanager

import anyio
import anyio.to_thread
from fastapi import FastAPI, HTTPException, status
from fastapi.responses import JSONResponse
from sqlalchemy import text
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.api.collections import router as collections_router
from app.api.health import router as health_router
from app.api.memory import router as memory_router
from app.api.search import router as search_router
from app.core import db as db_module
from app.core import telemetry
from app.core.config import settings
from app.core.search_limit import SearchLimitMiddleware, worker_threads
from app.core.version import weave_version
from app.schemas.health import HealthResponse

# Largest accepted request body. Every route takes a small JSON body (a
# query plus scope lists, see app/schemas/search.py's caps), so 1 MiB is far
# above any legitimate request and still bounds what one call can buffer.
MAX_REQUEST_BODY_BYTES = 1024 * 1024


class _BodyTooLarge(HTTPException):
    def __init__(self) -> None:
        super().__init__(status_code=status.HTTP_413_CONTENT_TOO_LARGE, detail='Request body too large')


class BodySizeLimitMiddleware:
    """Refuses request bodies over MAX_REQUEST_BODY_BYTES with 413 (same
    shape as Weave-API's middleware). Pure ASGI, before auth and routing: a
    declared Content-Length is checked up front; a chunked body without one
    is counted while the route reads it, so it is never buffered past the
    limit either."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope['type'] != 'http':
            await self.app(scope, receive, send)
            return
        for name, value in scope['headers']:
            if name == b'content-length' and value.isdigit() and int(value) > MAX_REQUEST_BODY_BYTES:
                await self._reject(scope, receive, send)
                return

        received = 0
        response_started = False

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            if message['type'] == 'http.request':
                received += len(message.get('body', b''))
                if received > MAX_REQUEST_BODY_BYTES:
                    # An HTTPException, so FastAPI's body parsing re-raises
                    # it as-is (anything else becomes a 400 there).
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


@asynccontextmanager
async def lifespan(app: FastAPI):
    anyio.to_thread.current_default_thread_limiter().total_tokens = worker_threads()
    telemetry.init(app)
    yield
    telemetry.shutdown()


# Internal service: no interactive API docs or OpenAPI schema (404).
app = FastAPI(title=settings.app_name, docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
app.add_middleware(SearchLimitMiddleware)
app.add_middleware(BodySizeLimitMiddleware)
logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s %(message)s')

_HEALTH_LIMITER = anyio.CapacityLimiter(2)


def _ping_database() -> None:
    with db_module.SessionLocal() as db:
        # Actually round-trips to the database -- a fresh SELECT 1 catches a
        # missing/unreachable weave_knowledge database (or a misconfigured
        # read-only role with no CONNECT grant), not just "the process is up".
        db.execute(text('SELECT 1'))


# Unversioned and unauthenticated on purpose -- a liveness/readiness probe
# has no service token to present and shouldn't have to care about API
# versioning either; contrast with the versioned, auth-guarded /api/v1
# surface registered below.
@app.get('/health', response_model=HealthResponse)
async def healthcheck() -> HealthResponse:
    await anyio.to_thread.run_sync(_ping_database, limiter=_HEALTH_LIMITER)
    return HealthResponse(status='healthy', version=weave_version())


app.include_router(search_router)
app.include_router(collections_router)
app.include_router(memory_router)
app.include_router(health_router)
