"""FastAPI app for Weave's OpenAI-compatible embedding server.

Startup does NOT block on loading the model. This matters for one concrete
operational reason (see the task this service was built against, and
README's "Erster Start"): the very first start of a fresh deployment has to
download ~470MB of ONNX weights from HuggingFace, which can take anywhere
from a few seconds to a couple of minutes depending on the network. If that
download ran inline during ASGI startup, a container orchestrator's
healthcheck (Docker's own HEALTHCHECK, a Kubernetes readiness probe, ...)
would see nothing answer on the port at all during that window and, on a
short probe timeout, conclude the container is unhealthy and restart it --
which would abandon the in-progress download and restart it from scratch,
potentially forever.

Instead: `lifespan` starts a daemon background thread that calls
build_embedder() and returns immediately, so uvicorn starts accepting
connections right away. GET /health answers 200 immediately, with
`warm=false` (and `status="starting"`) until that thread finishes -- a
healthcheck that only checks for "the process answers HTTP at all" (which
is the right thing for a liveness probe to check) never sees a blocked
port, and one that specifically wants readiness can poll `warm`/`status`
instead of the HTTP status code. POST /v1/embeddings answers 503 for the
same window (see create_embeddings below) -- the model genuinely isn't
ready yet, and 503 is the correct way to say so to a client rather than
hanging the request until it is.
"""

import asyncio
import logging
import threading
import time
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Response, status
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from app.core.auth import require_api_token
from app.core.body_limit import BodySizeLimitMiddleware
from app.core.config import settings
from app.core.version import weave_version
from app.schemas.embeddings import (
    EmbeddingItem,
    EmbeddingsRequest,
    EmbeddingsResponse,
    HealthResponse,
    ModelInfo,
    ModelsResponse,
    Usage,
)
from app.services import encoder as encoder_module
from app.services.state import encoder_state

logger = logging.getLogger(__name__)

# 2026-09-22 OOM incident: bounds how many encodes run at once (see
# app/core/config.py's embeddings_max_concurrent_requests). Created lazily
# -- not at import time -- because asyncio.Semaphore binds to whichever
# event loop first touches it, and this module is imported before uvicorn's
# loop exists; a semaphore created here would be bound to the wrong loop
# (or none). tests/test_concurrency.py resets this to None between runs so
# each TestClient's own loop gets its own semaphore.
_encode_semaphore: asyncio.Semaphore | None = None


def _get_encode_semaphore() -> asyncio.Semaphore:
    global _encode_semaphore
    if _encode_semaphore is None:
        _encode_semaphore = asyncio.Semaphore(settings.embeddings_max_concurrent_requests)
    return _encode_semaphore


# The reserved query lane (config.py's embeddings_query_max_concurrent):
# small search queries encode beside the shared slots above instead of
# queueing behind passage batches. Lazy for the same reason.
_query_semaphore: asyncio.Semaphore | None = None


def _get_query_semaphore() -> asyncio.Semaphore:
    global _query_semaphore
    if _query_semaphore is None:
        _query_semaphore = asyncio.Semaphore(settings.embeddings_query_max_concurrent)
    return _query_semaphore


def _uses_query_lane(input_type: str | None, count: int) -> bool:
    """Only an explicit search query with few inputs. A request without
    input_type counts as "passage" and uses the shared queue."""
    return (
        settings.embeddings_query_max_concurrent > 0
        and input_type == 'query'
        and count <= settings.embeddings_query_lane_max_inputs
    )


_LOAD_RETRY_SECONDS = 10.0
_LOAD_RETRY_MAX_SECONDS = 300.0


def _load_model_in_background(stop: threading.Event) -> None:
    """Run on a daemon thread started by `lifespan` below. Looks up
    `encoder_module.build_embedder` (a module attribute, not a value bound
    as this function's own default argument) EVERY time it's called, so
    tests can monkeypatch `app.main.encoder_module.build_embedder` (or
    patch the reference this module holds) with a fast fake before
    triggering startup, without needing to touch this function itself --
    see tests/test_startup.py.
    """
    pause = _LOAD_RETRY_SECONDS
    while not stop.is_set():
        try:
            encoder_state.embedder = encoder_module.build_embedder(settings)
            encoder_state.load_error = None
            encoder_state.warm = True
            return
        except Exception as exc:  # noqa: BLE001 -- any failure here must set load_error, not crash a daemon thread silently
            encoder_state.load_error = str(exc)
            logger.exception('failed to load embeddings model %r, next attempt in %.0f s', settings.embeddings_model, pause)
        stop.wait(pause)
        pause = min(pause * 2, _LOAD_RETRY_MAX_SECONDS)


@asynccontextmanager
async def lifespan(app: FastAPI):
    stop = threading.Event()
    thread = threading.Thread(target=_load_model_in_background, args=(stop,), name='embeddings-model-loader', daemon=True)
    thread.start()
    yield
    stop.set()
    # Nothing to release on shutdown: the onnxruntime session and tokenizer
    # are freed when the process exits, and the loader thread is a daemon
    # (never blocks process exit even mid-download).


# Internal service: no interactive API docs or OpenAPI schema (404).
app = FastAPI(title=settings.app_name, lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(BodySizeLimitMiddleware)
logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s %(message)s')


@app.get('/health', response_model=HealthResponse)
def health() -> HealthResponse:
    embedder = encoder_state.embedder
    if encoder_state.load_error is not None:
        health_status = 'error'
    elif encoder_state.warm:
        health_status = 'ok'
    else:
        health_status = 'starting'

    return HealthResponse(
        status=health_status,
        model=settings.embeddings_model,
        dimension=embedder.dimension if embedder is not None else None,
        threads=embedder.threads if embedder is not None else encoder_module.resolve_thread_count(settings.embeddings_threads),
        warm=encoder_state.warm,
        version=weave_version(),
    )


# AV-03: /health answers 200 during model load (see module docstring above),
# so it can't be used to prove readiness -- this endpoint is 503 until
# `warm` is actually set.
@app.get('/ready')
def ready():
    if not encoder_state.warm:
        return JSONResponse(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, content={'status': 'starting', 'version': weave_version()})
    return JSONResponse(status_code=status.HTTP_200_OK, content={'status': 'ready', 'version': weave_version()})


@app.get('/v1/models', response_model=ModelsResponse, dependencies=[Depends(require_api_token)])
def list_models() -> ModelsResponse:
    return ModelsResponse(data=[ModelInfo(id=settings.embeddings_model)])


@app.post('/v1/embeddings', response_model=EmbeddingsResponse, dependencies=[Depends(require_api_token)])
async def create_embeddings(payload: EmbeddingsRequest, response: Response) -> EmbeddingsResponse:
    if not encoder_state.warm or encoder_state.embedder is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail='model is still loading')

    embedder = encoder_state.embedder

    # A single-model server: `model` is accepted (and echoed back verbatim
    # below, per the chunk-store contract's "the model name stays exactly
    # the same in request and response" -- see app/services/encoder.py's
    # module docstring) but must name the one model actually loaded, the
    # same way a self-hosted single-model OpenAI-compatible server (vLLM,
    # Ollama's compat mode) rejects a request for a model it doesn't have.
    if payload.model != embedder.model_name:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f'unknown model {payload.model!r}; this deployment serves {embedder.model_name!r}',
        )

    texts = payload.input if isinstance(payload.input, list) else [payload.input]
    if len(texts) > settings.embeddings_max_inputs:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail=(
                f'input contains {len(texts)} item(s), exceeding '
                f'EMBEDDINGS_MAX_INPUTS={settings.embeddings_max_inputs}'
            ),
        )

    # Missing input_type behaves exactly like "passage" -- this is where
    # that default is actually applied (the request schema itself leaves
    # it as None so a caller's absence-of-opinion is observable), which is
    # what keeps an ordinary OpenAI client (which has never heard of
    # input_type) working unchanged: see app/schemas/embeddings.py and this
    # service's README.
    input_type = payload.input_type or 'passage'

    # onnxruntime inference is a blocking, CPU-bound call -- running it
    # inline in this `async def` handler would block the whole event loop
    # (and therefore every other in-flight request, including /health) for
    # its entire duration. run_in_threadpool hands it to a worker thread
    # instead, the same tool Starlette's own sync-route support uses
    # internally.
    #
    # 2026-09-22 OOM incident: run_in_threadpool alone has no concurrency
    # bound of its own (Starlette's default pool is 40 threads), so a burst
    # of concurrent callers could all encode in parallel and OOM this pod.
    # The semaphore below serializes (or otherwise caps) encodes; a caller
    # that can't get a slot within embeddings_queue_timeout_seconds gets a
    # 503 with Retry-After instead of piling up behind an already-saturated
    # encoder.
    #
    # A small search query takes the reserved query lane instead (its own
    # semaphore and a short wait), so a reindex holding the shared slots
    # does not push searches past Weave-Retrieval's embedding budget.
    if _uses_query_lane(input_type, len(texts)):
        lane = 'query'
        semaphore = _get_query_semaphore()
        wait_seconds = settings.embeddings_query_queue_timeout_seconds
        retry_after = '1'
    else:
        lane = 'shared'
        semaphore = _get_encode_semaphore()
        wait_seconds = settings.embeddings_queue_timeout_seconds
        retry_after = '5'
    # queue_ms (waiting for a slot) and encode_ms (the model run) go into
    # one log line per request and into Server-Timing, so a saturated
    # encoder shows up in `kubectl logs | grep queue_ms` without metrics.
    queued = time.monotonic()
    try:
        await asyncio.wait_for(semaphore.acquire(), timeout=wait_seconds)
    except TimeoutError as exc:
        logger.warning(
            'embeddings busy, rejected lane=%s input_type=%s inputs=%d queue_ms=%.1f',
            lane, input_type, len(texts), (time.monotonic() - queued) * 1000,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail='embeddings busy',
            headers={'Retry-After': retry_after},
        ) from exc
    started = time.monotonic()
    queue_ms = (started - queued) * 1000
    try:
        result = await run_in_threadpool(embedder.encode, texts, input_type=input_type)
    finally:
        semaphore.release()
    encode_ms = (time.monotonic() - started) * 1000
    logger.info(
        'embeddings encoded lane=%s input_type=%s inputs=%d queue_ms=%.1f encode_ms=%.1f',
        lane, input_type, len(texts), queue_ms, encode_ms,
    )
    response.headers['Server-Timing'] = f'queue;dur={queue_ms:.1f}, encode;dur={encode_ms:.1f}'

    data = [EmbeddingItem(index=index, embedding=vector) for index, vector in enumerate(result.vectors)]
    total_tokens = sum(result.token_counts)
    return EmbeddingsResponse(
        data=data,
        model=payload.model,
        usage=Usage(prompt_tokens=total_tokens, total_tokens=total_tokens),
    )
