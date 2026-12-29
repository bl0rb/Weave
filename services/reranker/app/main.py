"""The reranker service's ASGI app: GET /health, GET /ready plus POST /rerank
(app/api/rerank.py). See that module and README.md for the full contract
this service implements for Weave-Retrieval's HttpReranker.
"""

import logging
import threading
from contextlib import asynccontextmanager

from fastapi import FastAPI, status
from fastapi.responses import JSONResponse

from app.api.rerank import router as rerank_router
from app.core.body_limit import BodySizeLimitMiddleware
from app.core.config import settings
from app.core.version import weave_version
from app.schemas.health import HealthResponse
from app.services.model import reranker_model

logger = logging.getLogger(__name__)


_LOAD_RETRY_SECONDS = 10.0
_LOAD_RETRY_MAX_SECONDS = 300.0


def _load_model_in_background(stop: threading.Event) -> None:
    """Run on the daemon loader thread started by `lifespan`. A failure is
    recorded (and logged) instead of dying silently with the thread, so
    GET /health can report it."""
    pause = _LOAD_RETRY_SECONDS
    while not stop.is_set():
        try:
            reranker_model.load()
            reranker_model.load_error = None
            return
        except Exception as exc:  # any failure must set load_error, not vanish with the thread
            reranker_model.load_error = str(exc)
            logger.exception('failed to load reranker model %r, next attempt in %.0f s', settings.reranker_model, pause)
        stop.wait(pause)
        pause = min(pause * 2, _LOAD_RETRY_MAX_SECONDS)


@asynccontextmanager
async def lifespan(app: FastAPI):
    if not settings.reranker_api_token:
        logger.warning(
            'RERANKER_API_TOKEN is unset -- POST /rerank will answer 503 for every request until it is set'
        )
    # Loaded on a background thread, NOT awaited here -- GET /health must
    # answer immediately (see below), including while the model's
    # weights are still downloading/loading on a cold cache,
    # rather than uvicorn's own startup blocking for however long that
    # takes. POST /rerank (app/api/rerank.py) is the one route that
    # actually waits on `reranker_model.warm`.
    stop = threading.Event()
    threading.Thread(target=_load_model_in_background, args=(stop,), name='reranker-model-loader', daemon=True).start()
    yield
    stop.set()


# Internal service: no interactive API docs or OpenAPI schema (404).
app = FastAPI(title='Weave Reranker', lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(BodySizeLimitMiddleware)
logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s %(message)s')


@app.get('/health', response_model=HealthResponse)
def healthcheck() -> HealthResponse:
    # Answers immediately no matter what -- including mid-load (see
    # lifespan above) -- so an orchestrator's liveness probe passes as soon
    # as the PROCESS is up. `warm` is the separate, honest signal for "can
    # this thing actually serve a rerank request yet"; see README.md's
    # "Betriebshinweis" for why that distinction matters here specifically.
    # `status` mirrors weave-embeddings: "error" while the last load attempt
    # failed, "starting" while the first is still running, "ok" when warm.
    if reranker_model.load_error is not None:
        health_status = 'error'
    elif reranker_model.warm:
        health_status = 'ok'
    else:
        health_status = 'starting'
    return HealthResponse(
        status=health_status,
        model=settings.reranker_model,
        threads=settings.reranker_threads,
        warm=reranker_model.warm,
        max_documents=settings.reranker_max_documents,
        version=weave_version(),
    )


# Readiness (the chart's readinessProbe): 503 until the model is warm, unlike
# /health above which answers 200 mid-download and after a failed load.
@app.get('/ready')
def ready():
    if not reranker_model.warm:
        body = {'status': 'error' if reranker_model.load_error is not None else 'starting', 'version': weave_version()}
        return JSONResponse(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, content=body)
    return JSONResponse(status_code=status.HTTP_200_OK, content={'status': 'ready', 'version': weave_version()})


app.include_router(rerank_router)
