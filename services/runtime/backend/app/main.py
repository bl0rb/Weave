import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api.internal import ingest_router as internal_ingest_router
from app.api.internal import router as internal_router
from app.core import telemetry
from app.core.config import settings
from app.core.version import weave_version
from app.schemas.health import HealthResponse
from app.services.botconfig import BotConfigError, count_invalid_local_bots, list_local_bots
from app.services.chat_config_client import ChatConfigUnavailable


@asynccontextmanager
async def lifespan(app: FastAPI):
    telemetry.init(app)
    yield
    telemetry.shutdown()


# Internal service: no interactive API docs or OpenAPI schema (404).
app = FastAPI(title=settings.app_name, lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s %(message)s')
logger = logging.getLogger(__name__)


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
def healthcheck() -> HealthResponse:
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
