from typing import Literal

from pydantic import BaseModel


class HealthResponse(BaseModel):
    status: str
    # Release version of this image (WEAVE_VERSION, e.g. '0.7.39'); null
    # when unset. Lets Weave-Ingest's admin system status spot components
    # left on another release.
    version: str | None = None


class DeepHealthResponse(BaseModel):
    """GET /health?deep=1."""

    # 'degraded': the search answers, but without its semantic side or in the
    # fused instead of the reranker's order, or the state of the two is not
    # known. 'unavailable' (HTTP 503): no search is possible.
    status: Literal['healthy', 'degraded', 'unavailable']
    version: str | None = None
    search: Literal['ok', 'unavailable']
    # 'unknown': not asked, because the search service did not answer or is too
    # old to tell.
    embeddings: Literal['ok', 'error', 'unknown']
    # 'disabled': none is configured, which is not an error.
    reranker: Literal['ok', 'error', 'disabled', 'unknown']
