from pydantic import BaseModel


class HealthResponse(BaseModel):
    status: str
    # Number of bot YAML files under BOTS_DIR that parsed and validated
    # successfully -- 0 whenever `status` is 'degraded' via an exception
    # (see app/main.py's healthcheck: BOTS_DIR unreadable or the FIRST
    # invalid file both abort list_bots() before any count is known).
    bots: int = 0
    # Number of invalid bot configurations when `status` is 'degraded' by
    # one; never their error text (logged server-side instead).
    invalid_bot_configs: int = 0
    # Release version of this image (WEAVE_VERSION, e.g. '0.7.39'); null
    # when unset. Lets Weave-Ingest's admin system status spot components
    # left on another release.
    version: str | None = None
