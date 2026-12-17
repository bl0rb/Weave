import logging
import re

import redis as redis_lib
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, status
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.api.auth import router_admin as auth_admin_router
from app.api.auth import router_bot_admin as auth_bot_admin_router
from app.api.auth import bootstrap_admin
from app.api.auth import router_authenticated as auth_authenticated_router
from app.api.auth import router_public as auth_public_router
from app.api.backup import router as backup_admin_router
from app.api.collection_invites import router as collection_invites_router
from app.api.collection_invites import router_authenticated as collection_invites_authenticated_router
from app.api.collection_invites import router_public as collection_invites_public_router
from app.api.branding import router_admin as branding_admin_router
from app.api.branding import router_public as branding_public_router
from app.api.runtime_config import router as runtime_config_admin_router
from app.api.chat_provider import router_admin as chat_provider_admin_router
from app.api.chat_provider import router_bot_admin as chat_provider_bot_admin_router
from app.api.chat_provider import router_internal as chat_provider_internal_router
from app.api.llm_access import router as llm_access_router
from app.api.llm_access import router_admin as llm_access_admin_router
from app.api.llm_access import router_internal as llm_access_internal_router
from app.api.managed_bots import router_admin as managed_bots_admin_router
from app.api.managed_bots import router_internal as managed_bots_internal_router
from app.api.managed_bots import router_owner as managed_bots_owner_router
from app.api.system_status import router as system_status_router
from app.api.system_status import router_admin as system_status_admin_router
from app.api.knowledge_maintenance import router as knowledge_maintenance_router
from app.api.reingest import router as reingest_admin_router
from app.api.admin_statistics import router as admin_statistics_router
from app.api.benchmark_test_runs import router as benchmark_test_runs_admin_router
from app.api.gates import router as gates_admin_router
from app.api.review_tasks import router as review_tasks_router
from app.api.document_freshness import router as document_freshness_router
from app.api.sidebar_summary import router as sidebar_summary_router
from app.api.review_tasks import router_service as quality_service_router
from app.api.knowledge_memory import router_admin as knowledge_memory_admin_router
from app.api.knowledge_memory import router_internal as knowledge_memory_internal_router
from app.api.knowledge_memory import router_maintenance as knowledge_memory_maintenance_router
from app.api.retrieval_provider import router_admin as retrieval_provider_admin_router
from app.api.retrieval_provider import router_internal as retrieval_provider_internal_router
from app.api.retrieval_provider import router_maintenance as retrieval_provider_maintenance_router
from app.api.client_certificates import router_admin as client_certificates_admin_router
from app.api.technical_identities import router_admin as technical_identities_admin_router
from app.api.technical_identities import router_internal as technical_identities_internal_router
from app.api.mcp_oauth import router as mcp_oauth_router
from app.api.deps import origin_guard, require_knowledge_access
from app.api.import_routes import router as import_router
from app.api.source_catalog import router as source_catalog_router
from app.api.glossary import router as glossary_router
from app.api.glossary import router_collections as glossary_collections_router
from app.api.glossary import router_internal as glossary_internal_router
from app.api.portal import router as portal_router
from app.api.portal import knowledge_router as knowledge_release_router
from app.api.portal_benchmark import router as portal_benchmark_router
from app.api.portal_management import router as portal_management_router
from app.api.portal_indexing import router as portal_indexing_router
from app.api.routes import router
from app.api.routes import knowledge_router as knowledge_registry_router
from app.api.vl_connections import router as vl_connections_router
from app.api.webhook_routes import router as webhook_router
from app.core.config import settings
from app.core.technical_audit import TechnicalAuditMiddleware
from app.database.session import SessionLocal, get_db
from app.schemas.jobs import HealthResponse
from app.services import benchmark_test_runs
from app.services.security import _rate_limit_redis

# Request bodies are read (form data spooled to disk, JSON into memory)
# before any route dependency -- authentication included -- runs, so the
# size limit has to sit in front of the app. JSON routes get a fixed 10 MiB
# (the largest, a 2,000,000-character markdown save, is at most 8 MB as
# UTF-8 JSON); the two document upload routes and the backup restore upload
# get their own file limit plus 1 MiB for the multipart framing and fields,
# the benchmark test run start up to MAX_UPLOADS such files.
_DEFAULT_BODY_LIMIT_BYTES = 10 * 1024 * 1024
_MULTIPART_OVERHEAD_BYTES = 1024 * 1024
_DOCUMENT_UPLOAD_PATH_RE = re.compile(r'^/api/v1/(?:collections/[^/]+/)?upload$')
_BACKUP_UPLOAD_PATH = '/api/v1/admin/backup/imports'
_BENCHMARK_TEST_RUN_START_PATH = '/api/v1/admin/benchmark/test-runs/runs'


class _BodyTooLarge(HTTPException):
    def __init__(self) -> None:
        super().__init__(status_code=status.HTTP_413_CONTENT_TOO_LARGE, detail='Request body too large')


def body_limit_for_path(path: str) -> int:
    # Settings read per request so a changed setting (tests) applies at once.
    if _DOCUMENT_UPLOAD_PATH_RE.match(path):
        return settings.max_upload_bytes + _MULTIPART_OVERHEAD_BYTES
    if path == _BACKUP_UPLOAD_PATH:
        return settings.backup_max_upload_bytes + _MULTIPART_OVERHEAD_BYTES
    if path == _BENCHMARK_TEST_RUN_START_PATH:
        return benchmark_test_runs.MAX_UPLOADS * settings.max_upload_bytes + _MULTIPART_OVERHEAD_BYTES
    return _DEFAULT_BODY_LIMIT_BYTES


class BodySizeLimitMiddleware:
    """Refuses request bodies over `body_limit_for_path` with 413, before
    any route or auth dependency runs. Pure ASGI (not BaseHTTPMiddleware)
    so streamed responses pass through untouched. A declared Content-Length
    is checked up front; a chunked body without one is counted while the
    route reads it, so it can never be spooled past the limit either."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope['type'] != 'http':
            await self.app(scope, receive, send)
            return
        limit = body_limit_for_path(scope['path'])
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
            # Only reached if a route read the body outside FastAPI's own
            # exception handling; too late to answer once it has started.
            if response_started:
                raise
            await self._reject(scope, receive, send)

    @staticmethod
    async def _reject(scope: Scope, receive: Receive, send: Send) -> None:
        response = JSONResponse({'detail': 'Request body too large'}, status_code=status.HTTP_413_CONTENT_TOO_LARGE)
        await response(scope, receive, send)


# Added to every HTTP response unless the route set the header itself.
# No frontend embeds API responses in a frame, so framing is
# denied outright. HSTS belongs to the TLS-terminating proxy, not here.
_DEFAULT_SECURITY_HEADERS = (
    (b'x-content-type-options', b'nosniff'),
    (b'referrer-policy', b'no-referrer'),
    (b'x-frame-options', b'DENY'),
)


class SecurityHeadersMiddleware:
    """Pure ASGI (not BaseHTTPMiddleware) so streamed responses pass
    through untouched; only the response start message is amended."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope['type'] != 'http':
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message['type'] == 'http.response.start':
                headers = list(message.get('headers', []))
                present = {name.lower() for name, _ in headers}
                headers.extend((name, value) for name, value in _DEFAULT_SECURITY_HEADERS if name not in present)
                message = {**message, 'headers': headers}
            await send(message)

        await self.app(scope, receive, send_with_headers)


def api_docs_urls(enabled: bool) -> dict[str, str | None]:
    """Swagger UI (/docs), ReDoc (/redoc) and the OpenAPI schema
    (/openapi.json): FastAPI's defaults when enabled, all three 404 otherwise.
    Off only hides the route list (admin routes included) from whoever can
    reach the service -- every route keeps its own auth either way.
    scripts/export_openapi.py calls app.openapi() directly and is unaffected."""
    if enabled:
        return {'docs_url': '/docs', 'redoc_url': '/redoc', 'openapi_url': '/openapi.json'}
    return {'docs_url': None, 'redoc_url': None, 'openapi_url': None}


app = FastAPI(title=settings.app_name, **api_docs_urls(settings.api_docs_enabled))
logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s %(message)s')
# Added first, so CORS stays outermost and a 413 still carries its headers.
app.add_middleware(BodySizeLimitMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=['*'],
    allow_headers=['*'],
)
# Outermost, so CORS preflights and 413s carry the headers too.
app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(TechnicalAuditMiddleware)


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    """FastAPI's own 422, also for a value that JSON cannot carry: Python reads
    NaN and Infinity in a body, but the answer repeats the rejected input and
    would end in a 500."""
    try:
        return await request_validation_exception_handler(request, exc)
    except ValueError:
        errors = [{key: value for key, value in error.items() if key != 'input'} for error in exc.errors()]
        return await request_validation_exception_handler(request, RequestValidationError(errors))


@app.on_event('startup')
def startup() -> None:
    with SessionLocal() as db:
        bootstrap_admin(db)
    # Restore temp files of a process that died mid-run.
    from app.services.backup import clear_incoming

    clear_incoming()


# Public, unauthenticated router: liveness/readiness probes have no session
# to present, so /health lives outside the auth system entirely rather than
# under /auth (which is reserved for the actual public auth surface below).
public_router = APIRouter(prefix='/api/v1')


@public_router.get('/health', response_model=HealthResponse)
def healthcheck() -> HealthResponse:
    return HealthResponse(status='healthy')


# AV-03: readiness observes the actual dependencies /health deliberately
# doesn't touch, so Helm's readiness probe (unlike liveness) can flip
# NotReady on a dead DB/broker without restart-looping the process.
@public_router.get('/ready')
def readiness(db: Session = Depends(get_db)) -> JSONResponse:
    try:
        db.execute(text('SELECT 1'))
    except SQLAlchemyError:
        logging.getLogger(__name__).warning('readiness: database unavailable', exc_info=True)
        return JSONResponse(status_code=503, content={'status': 'unavailable', 'reason': 'database'})
    try:
        _rate_limit_redis().ping()
    except redis_lib.RedisError:
        logging.getLogger(__name__).warning('readiness: broker unavailable', exc_info=True)
        return JSONResponse(status_code=503, content={'status': 'unavailable', 'reason': 'broker'})
    return JSONResponse(status_code=200, content={'status': 'ready'})


app.include_router(public_router)

# Branding (colours, logo, busy animation): public on purpose -- the login
# pages of portal and chat need it before a session exists. Rate-limited
# per handler; the admin writes are a separate router below.
app.include_router(branding_public_router)

# Public auth surface: setup, login, provider discovery, OIDC redirect --
# these must stay reachable before a session exists. origin_guard is applied
# at the router level (see app/api/auth.py) so the CSRF check still covers
# these state-changing POSTs even though get_current_user does not.
app.include_router(auth_public_router)
app.include_router(auth_authenticated_router)
app.include_router(auth_admin_router)
# Invitation links, invitee side (app/api/collection_invites.py): inspect and
# register need no session, join and the own request list a plain one --
# the invitee holds no knowledge-space grant yet.
app.include_router(collection_invites_public_router)
app.include_router(collection_invites_authenticated_router)
app.include_router(auth_bot_admin_router)
app.include_router(chat_provider_admin_router)
app.include_router(chat_provider_bot_admin_router)
app.include_router(chat_provider_internal_router)
app.include_router(llm_access_router)
app.include_router(llm_access_admin_router)
app.include_router(llm_access_internal_router)
app.include_router(managed_bots_admin_router)
app.include_router(managed_bots_internal_router)
# Effective space glossary for the bot prompt: runtime service bearer only.
app.include_router(glossary_internal_router)
# Own bots ("Meine Bots" in the portal): portal surface, same access gate.
app.include_router(managed_bots_owner_router, dependencies=[Depends(require_knowledge_access)])
app.include_router(system_status_router)
app.include_router(system_status_admin_router)
app.include_router(retrieval_provider_admin_router)
app.include_router(retrieval_provider_internal_router)
app.include_router(retrieval_provider_maintenance_router)
app.include_router(knowledge_memory_admin_router)
app.include_router(knowledge_memory_internal_router)
app.include_router(knowledge_memory_maintenance_router)
app.include_router(knowledge_maintenance_router)
app.include_router(reingest_admin_router)
app.include_router(admin_statistics_router)
app.include_router(gates_admin_router)
app.include_router(benchmark_test_runs_admin_router)
app.include_router(technical_identities_admin_router)
app.include_router(technical_identities_internal_router)
app.include_router(client_certificates_admin_router)
app.include_router(mcp_oauth_router)
app.include_router(backup_admin_router)
app.include_router(runtime_config_admin_router)
app.include_router(branding_admin_router)
app.include_router(knowledge_registry_router)
app.include_router(knowledge_release_router)
# Service-to-service quality-signal intake (POST /api/v1/quality/signals):
# service bearer only (require_service_caller per route), no session.
app.include_router(quality_service_router)

# Secure-by-default: every other /api/v1 route (jobs, folders, collections,
# paddle settings, ...) now requires a valid session. Step 3 layers
# per-row visibility scoping (owner/team) on top of this; this is just the
# authentication gate itself.
app.include_router(router, dependencies=[Depends(require_knowledge_access), Depends(origin_guard)])

# Confluence import surface (/api/v1/import/...): same session + CSRF gate as
# the main router; the module itself adds the IMPORT_ENABLED kill-switch.
app.include_router(import_router, dependencies=[Depends(require_knowledge_access), Depends(origin_guard)])

# Shared source catalog (/api/v1/source-catalog): readable by every signed-in
# user, managed by admins (checked inside the module).
app.include_router(source_catalog_router, dependencies=[Depends(require_knowledge_access), Depends(origin_guard)])
# Customer glossary in the source catalog (/api/v1/glossary) and a space's
# selection (/api/v1/collections/{id}/glossary): lookup and proposals for
# every portal user, review by admins, selection by space owners.
app.include_router(glossary_router, dependencies=[Depends(require_knowledge_access), Depends(origin_guard)])
app.include_router(glossary_collections_router, dependencies=[Depends(require_knowledge_access), Depends(origin_guard)])

# User-facing VL-connections list: same session + CSRF gate as the main
# router, no separate kill-switch.
app.include_router(vl_connections_router, dependencies=[Depends(require_knowledge_access), Depends(origin_guard)])

# Outbound webhook surface (/api/v1/webhooks/...): same session + CSRF gate
# as the main router; the module itself adds the WEBHOOKS_ENABLED kill-switch
# (mirrors import_router's registration).
app.include_router(webhook_router, dependencies=[Depends(require_knowledge_access), Depends(origin_guard)])

# Knowledge portal publication surface: authenticated reads and approvals,
# with the same CSRF guard as the other state-changing API routers.
app.include_router(portal_router, dependencies=[Depends(require_knowledge_access), Depends(origin_guard)])
app.include_router(portal_management_router, dependencies=[Depends(require_knowledge_access), Depends(origin_guard)])
app.include_router(portal_indexing_router, dependencies=[Depends(require_knowledge_access), Depends(origin_guard)])
# 'Profile vergleichen' (/api/v1/portal/documents/{id}/benchmark): same gate as reprocess.
app.include_router(portal_benchmark_router, dependencies=[Depends(require_knowledge_access), Depends(origin_guard)])
# Prüfaufgaben inbox + quality summary (/api/v1/portal/review-tasks,
# /api/v1/portal/quality/summary): per-space visibility inside the module.
app.include_router(review_tasks_router, dependencies=[Depends(require_knowledge_access), Depends(origin_guard)])
# Aktualität & Änderungen: review dates, version diff, topic subscriptions
# and the change feed (app/api/document_freshness.py).
app.include_router(document_freshness_router, dependencies=[Depends(require_knowledge_access), Depends(origin_guard)])
# Sidebar badges + activity in one request (app/api/sidebar_summary.py):
# same gates as the routers whose counts it reuses.
app.include_router(sidebar_summary_router, dependencies=[Depends(require_knowledge_access), Depends(origin_guard)])
# Invitation links and join requests, owner side: owner checks per space
# inside the module (app/api/collection_invites.py).
app.include_router(collection_invites_router, dependencies=[Depends(require_knowledge_access), Depends(origin_guard)])
