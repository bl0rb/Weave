import logging
from contextlib import asynccontextmanager

import anyio
import anyio.to_thread
from fastapi import FastAPI, HTTPException, Query, Request, Response, status
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy import text
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.api.auth import router as auth_router
from app.api.bots import router as bots_router
from app.api.branding import router as branding_router
from app.api.chat import router as chat_router
from app.api.collections import router as collections_router
from app.api.conversations import router as conversations_router
from app.api.feedback import router as feedback_router
from app.api.internal import router as internal_router
from app.api.me import router as me_router
from app.api.openai_compat import router as openai_compat_router
from app.api.portal_artifacts import router as portal_artifacts_router
from app.api.search import router as search_router
from app.api.search_statistics import router as search_statistics_router
from app.api.sources import router as sources_router
from app.core import db as db_module
from app.core import telemetry
from app.core.chat_limit import ChatLimitMiddleware, worker_threads
from app.core.config import insecure_secret_key_reason, quality_export_config_problem, settings
from app.core.request_id import RequestIdMiddleware
from app.core.technical_audit import TechnicalAuditMiddleware
from app.core.version import weave_version
from app.schemas.health import DeepHealthResponse, HealthResponse
from app.services.deep_health import search_health
from app.services.quality_event_relay import start_relay
from app.services.quality_signals import start_flush
from app.services.search_statistics import SearchStatisticsMiddleware, start_cleanup

# Fail at startup, not at the first forged login state: SECRET_KEY signs
# the OIDC state cookie (app/core/security.py), and its default is public.
_secret_key_problem = insecure_secret_key_reason(settings)
if _secret_key_problem:
    raise RuntimeError(
        f'{_secret_key_problem} -- refusing to start. Set SECRET_KEY to a random value of at least 32 '
        'characters (e.g. `openssl rand -hex 32`), or ALLOW_INSECURE_DEV_SECRET_KEY=true for a local '
        'dev server only.'
    )

_quality_export_problem = quality_export_config_problem(settings)
if _quality_export_problem:
    raise RuntimeError(f'{_quality_export_problem} -- refusing to start.')


class _BodyTooLarge(HTTPException):
    def __init__(self) -> None:
        super().__init__(status_code=status.HTTP_413_CONTENT_TOO_LARGE, detail='Request body too large')


class BodySizeLimitMiddleware:
    """Refuses request bodies over `settings.max_request_body_bytes` with
    413. Pure ASGI (not BaseHTTPMiddleware) so streaming responses -- the
    chat's SSE -- pass through untouched. A declared Content-Length is
    checked up front; a chunked body without one is counted while the
    route reads it, so it can never be buffered past the limit either."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope['type'] != 'http':
            await self.app(scope, receive, send)
            return
        # Read per request so a changed setting (tests) applies at once.
        limit = settings.max_request_body_bytes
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
                    # An HTTPException, so FastAPI's body parsing re-raises
                    # it as-is (anything else becomes a 400 there) and the
                    # exception middleware answers 413.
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
            # Only reached if the body was read outside FastAPI's own
            # exception handling; too late to answer once it has started.
            if response_started:
                raise
            await self._reject(scope, receive, send)

    @staticmethod
    async def _reject(scope: Scope, receive: Receive, send: Send) -> None:
        response = JSONResponse({'detail': 'Request body too large'}, status_code=status.HTTP_413_CONTENT_TOO_LARGE)
        await response(scope, receive, send)


def api_docs_urls(enabled: bool) -> dict[str, str | None]:
    """Swagger UI (/docs), ReDoc (/redoc) and the OpenAPI schema
    (/openapi.json): FastAPI's defaults when enabled, all three 404 otherwise.
    Off only hides the route list (admin routes included) from whoever can
    reach the service -- every route keeps its own auth either way."""
    if enabled:
        return {'docs_url': '/docs', 'redoc_url': '/redoc', 'openapi_url': '/openapi.json'}
    return {'docs_url': None, 'redoc_url': None, 'openapi_url': None}


@asynccontextmanager
async def lifespan(app: FastAPI):
    anyio.to_thread.current_default_thread_limiter().total_tokens = worker_threads()
    telemetry.init(app)
    cleanup = start_cleanup()
    relay = start_relay()
    signals = start_flush()
    yield
    cleanup.set()
    signals.set()
    if relay is not None:
        relay.set()
    telemetry.shutdown()


app = FastAPI(title=settings.app_name, lifespan=lifespan, **api_docs_urls(settings.api_docs_enabled))
app.add_middleware(ChatLimitMiddleware)
app.add_middleware(BodySizeLimitMiddleware)
app.add_middleware(TechnicalAuditMiddleware)
# The id exists before the audit line and is also on the 413 of the size limit.
app.add_middleware(RequestIdMiddleware)
# Last added = outermost: what it does comes after every kind of answer.
app.add_middleware(SearchStatisticsMiddleware)
logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s %(message)s')
if settings.oidc_issuer and settings.oidc_client_id and settings.ingest_login_url and settings.ingest_api_url:
    # app/api/auth.py's oidc_enabled(): the Ingest handoff wins (ADR 0006).
    logging.getLogger(__name__).warning(
        'OIDC_ISSUER/OIDC_CLIENT_ID are ignored: the Weave-Ingest login handoff is configured'
    )


@app.exception_handler(RequestValidationError)
async def invalid_request(request: Request, exc: RequestValidationError) -> Response:
    """FastAPI's own 422, which repeats the refused value. NaN and Infinity
    cannot be written as JSON, so they are left out instead of ending in a 500."""
    try:
        return await request_validation_exception_handler(request, exc)
    except ValueError:
        errors = [{key: error[key] for key in ('type', 'loc', 'msg')} for error in exc.errors()]
        return JSONResponse({'detail': errors}, status_code=status.HTTP_422_UNPROCESSABLE_CONTENT)


_HEALTH_LIMITER = anyio.CapacityLimiter(2)


def _ping_database() -> None:
    with db_module.SessionLocal() as db:
        # Actually round-trips to the database -- a fresh SELECT 1 catches a
        # missing/unreachable weave_api database, not just "the process is up".
        db.execute(text('SELECT 1'))


def _deep_health() -> DeepHealthResponse:
    with db_module.SessionLocal() as db:
        return search_health(db)


# Unversioned and unauthenticated on purpose -- a liveness/readiness probe
# has no bearer token to present and shouldn't have to care about API
# versioning either; contrast with the versioned, auth+ratelimit-guarded
# /v1 surface registered below.
@app.get('/health', response_model=HealthResponse | DeepHealthResponse, responses={503: {'model': DeepHealthResponse}})
async def healthcheck(
    response: Response,
    deep: bool = Query(default=False, description=(
        'Also report whether a search is possible and whether the embeddings and the reranker answer. The state can '
        'be up to about a minute old. 503 when no search is possible.'
    )),
) -> HealthResponse | DeepHealthResponse:
    if deep:
        # Never for a probe: a slow reranker must not get healthy pods restarted.
        health = await anyio.to_thread.run_sync(_deep_health)
        if health.status == 'unavailable':
            response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return health
    await anyio.to_thread.run_sync(_ping_database, limiter=_HEALTH_LIMITER)
    return HealthResponse(status='healthy', version=weave_version())


app.include_router(auth_router)
app.include_router(conversations_router)
app.include_router(bots_router)
app.include_router(chat_router)
app.include_router(openai_compat_router)
app.include_router(collections_router)
app.include_router(search_router)
app.include_router(search_statistics_router)
app.include_router(sources_router)
app.include_router(feedback_router)
app.include_router(internal_router)
app.include_router(portal_artifacts_router)
app.include_router(me_router)
# Public on purpose (the login page is branded too): no auth dependency.
app.include_router(branding_router)
