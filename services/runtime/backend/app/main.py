import logging
from contextlib import asynccontextmanager

import anyio
import anyio.to_thread
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.api.internal import UpstreamUnavailable
from app.api.internal import ingest_router as internal_ingest_router
from app.api.internal import router as internal_router
from app.core import telemetry
from app.core.chat_limit import ChatLimitMiddleware, worker_threads
from app.core.config import settings
from app.core.version import weave_version
from app.schemas.health import HealthResponse
from app.services.botconfig import BotConfigError, count_invalid_local_bots, list_local_bots
from app.services.chat_config_client import ChatConfigUnavailable
from app.services.stream_bridge import stream_error


@asynccontextmanager
async def lifespan(app: FastAPI):
    anyio.to_thread.current_default_thread_limiter().total_tokens = worker_threads()
    telemetry.init(app)
    yield
    telemetry.shutdown()


# Internal service: no interactive API docs or OpenAPI schema (404).
app = FastAPI(title=settings.app_name, lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(ChatLimitMiddleware)
logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s %(message)s')
logger = logging.getLogger(__name__)

_HEALTH_LIMITER = anyio.CapacityLimiter(2)


@app.exception_handler(UpstreamUnavailable)
async def upstream_unavailable(request: Request, exc: UpstreamUnavailable) -> JSONResponse:
    return JSONResponse({'detail': exc.detail, **exc.error}, status_code=exc.status_code)


@app.exception_handler(Exception)
async def internal_error(request: Request, exc: Exception) -> JSONResponse:
    return JSONResponse({'detail': 'Internal Server Error', **stream_error(exc)}, status_code=500)


# Unversioned and unauthenticated on purpose -- a liveness/readiness probe
# has no service token to present and shouldn't have to care about API
# versioning either, same reasoning as Weave-Retrieval's own /health.
#
# Actually parses every bot YAML under BOTS_DIR (via list_local_bots(), see
# app/services/botconfig.py) rather than merely checking the directory
# exists -- a broken bot file is exactly the kind of misconfiguration a
# health probe exists to catch, not something that should only surface the
# next time GET /internal/bots happens to be called. Returns 200 either way:
# a bad bot file degrades the bot roster, but the process itself is still up
# and every other route keeps working, so this is reported via the `status`
# field for an operator/dashboard, not by refusing the health check itself.
# The response carries only counts: error texts echo bot
# configuration values and paths, so they go to the server log only.
@app.get('/health', response_model=HealthResponse)
async def healthcheck() -> HealthResponse:
    return await anyio.to_thread.run_sync(_health, limiter=_HEALTH_LIMITER)


def _health() -> HealthResponse:
    try:
        bots = list_local_bots()
    except OSError:
        logger.exception('BOTS_DIR (%s) is not readable', settings.bots_dir)
        return HealthResponse(status='degraded', version=weave_version())
    except BotConfigError:
        logger.exception('invalid bot configuration')
        try:
            invalid = count_invalid_local_bots()
        except OSError:  # BOTS_DIR vanished between the two reads
            invalid = 0
        return HealthResponse(status='degraded', invalid_bot_configs=invalid, version=weave_version())
    except ChatConfigUnavailable:
        logger.exception('managed bot control plane unavailable')
        return HealthResponse(status='degraded', version=weave_version())
    return HealthResponse(status='healthy', bots=len(bots), version=weave_version())


app.include_router(internal_router)
app.include_router(internal_ingest_router)
