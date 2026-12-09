from pydantic import BaseModel


class HealthResponse(BaseModel):
    status: str
    # Release version of this image (WEAVE_VERSION, e.g. '0.7.39'); null
    # when unset. Lets Weave-Ingest's admin system status spot components
    # left on another release.
    version: str | None = None
