from pydantic import BaseModel


class HealthResponse(BaseModel):
    status: str
    model: str
    threads: int
    warm: bool
    max_documents: int
    # WEAVE_VERSION of this image, None when unset (app/core/version.py).
    version: str | None = None
