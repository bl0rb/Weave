"""Response shape for GET /health (app/main.py)."""

from pydantic import BaseModel


class HealthResponse(BaseModel):
    status: str
    # WEAVE_VERSION of this image, None when unset (app/core/version.py).
    version: str | None = None
