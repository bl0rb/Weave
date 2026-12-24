from pydantic import Field, IPvAnyInterface
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_SECRET_KEY = 'dev-only-insecure-secret-key-do-not-use-in-production'
MIN_SECRET_KEY_LENGTH = 32
MIN_SECRET_KEY_DISTINCT_CHARS = 8


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file='.env', env_file_encoding='utf-8', extra='ignore', hide_input_in_errors=True)

    app_name: str = 'Weave API'

    # --- Database (see app/core/db.py + app/models/models.py). Weave-API
    # owns its own `weave_api` database (ADR-0004's one-database-per-service
    # split: `users`/`api_tokens`/`conversations`/`messages`, never a table
    # shared with another service). sqlite is the zero-setup default for
    # local dev and the pytest suite, same as every other Weave backend.
    database_url: str = 'sqlite:///./weave_api.db'

    # Signs/encrypts whatever this service persists at rest. Per ADR-0003
    # every service holds its own SECRET_KEY -- never shared across
    # services, even though nothing in this skeleton stage actually
    # encrypts anything with it yet (reserved for a future OIDC/session
    # layer at this gateway, see ADR-0002).
    #
    # It signs the OIDC login state cookie (app/core/security.py's
    # sign_value), so anyone who knows it can forge that state -- and the
    # default below is public. app/main.py therefore refuses to start with
    # the default or anything shorter than 32 characters (see
    # `insecure_secret_key_reason`) unless `allow_insecure_dev_secret_key`
    # opts in, which is meant for a local dev server only.
    secret_key: str = DEFAULT_SECRET_KEY
    allow_insecure_dev_secret_key: bool = False

    # --- Weave-Runtime client (app/services/runtime_client.py). Weave-API
    # is a trusted internal caller of Weave-Runtime's `/internal/bots`
    # surface (GET /v1/bots, GET /v1/bots/{id} in app/api/bots.py proxy
    # straight through) -- a single shared service token, same
    # service-to-service pattern ADR-0002 describes for Weave-Retrieval.
    # Deliberately no empty-token 503 guard here (unlike Weave-Retrieval's
    # own RETRIEVAL_API_TOKEN): Weave-Runtime is the one validating this
    # token on ITS side, not this service -- an empty value here just means
    # every proxied call gets Weave-Runtime's own 401, surfaced to our
    # caller as the usual 502 (see runtime_client.RuntimeClientError).
    runtime_base_url: str = 'http://localhost:8003'
    runtime_api_token: str = ''

    # --- Weave-Retrieval client (app/services/retrieval_client.py, used by
    # GET /v1/collections in app/api/collections.py). Weave-API is a
    # trusted, service-token-authenticated caller of Weave-Retrieval's own
    # Collections read-authority surface (GET /api/v1/collections, that
    # service's app/api/collections.py) -- same service-to-service pattern
    # as `runtime_api_token` above, just towards a different backend.
    # Unlike `runtime_api_token`, an empty value here needs no explicit
    # guard on THIS side either: Weave-Retrieval's own `require_service_token`
    # already refuses an unauthenticated/mismatched caller with its own
    # 401/503, which `retrieval_client.list_collections` surfaces to our
    # caller as the usual 502 -- see that module's docstring.
    retrieval_base_url: str = 'http://localhost:8002'
    retrieval_api_token: str = ''

    # --- POST /internal/tokens/introspect (app/api/internal.py). A SEPARATE
    # secret from `runtime_api_token`/`retrieval_api_token` above -- those
    # authenticate Weave-API calling OUT to another service, this one
    # authenticates another service calling IN to ask "is this Personal-API-
    # Token still valid, and whose is it". Treat it like a master key (see
    # README): anyone holding it can resolve the identity behind ANY
    # Personal-API-Token in this database. Empty by default so a deployment
    # that never sets it gets a hard 503 on that endpoint rather than a
    # silently-open one (see app/core/auth.py's
    # require_introspection_service_token, mirroring Weave-Retrieval's own
    # require_service_token empty-token guard).
    introspection_service_token: str = ''

    # --- Rate limiting (app/core/ratelimit.py). Fixed-window requests per
    # authenticated user per rolling minute -- see that module's docstring
    # for why fixed-window/in-process is enough for a single-instance
    # skeleton and what a multi-replica deployment needs instead.
    rate_limit_per_minute: int = Field(30, ge=1)
    trusted_proxy_ips: list[IPvAnyInterface] = []
    trusted_proxy_hops: int = Field(1, ge=1)
    weave_api_public_base_url: str = ''

    # --- Chat history (used once app/api/chat.py's POST /v1/chat is filled
    # in, see README's Status). Caps how many of a conversation's most
    # recent messages are replayed to Weave-Runtime as context on the next
    # turn -- unbounded history would make every request's payload (and
    # Weave-Runtime's own context-window usage) grow linearly with
    # conversation length. At most 100: Weave-Runtime refuses longer histories.
    history_max_messages: int = Field(20, ge=0, le=100)

    # --- DB connection pool (SQLAlchemy QueuePool; see app/core/db.py).
    # Only applied for a real server backend (postgres) -- sqlite's default
    # pool implementation doesn't accept these kwargs at all, so they're
    # skipped entirely for any sqlite database_url (local dev, the pytest
    # suite). Same defaults and reasoning as every other Weave backend's
    # app/core/config.py.
    db_pool_size: int = 10
    db_max_overflow: int = 10
    db_pool_recycle_seconds: int = 3600
    db_pool_timeout_seconds: int = 10

    # --- HTTP timeouts for outbound calls to Weave-Runtime (see
    # app/services/runtime_client.py). Split connect/read rather than one
    # blanket timeout: a slow-to-accept-connections Weave-Runtime and a
    # slow-to-respond one are different failure modes worth tuning
    # separately, and httpx.Timeout takes them as separate knobs anyway.
    http_connect_timeout_seconds: float = 5.0
    http_read_timeout_seconds: float = 10.0

    # --- Read timeout for the chat calls (runtime_client.chat(), POST
    # /internal/chat, and runtime_client.chat_stream(), POST
    # /internal/chat/stream -- app/services/runtime_client.py). A
    # long-running n8n agent flow (Weave-Runtime's n8n bots, see that
    # service's contracts/n8n-flow.md) can legitimately take far longer than
    # `http_read_timeout_seconds` (10s) to answer a single blocking turn,
    # and the stream's response headers are held until bot preparation and
    # retrieval are done, with an agent flow possibly quiet between
    # keepalives for longer than 10s as well. The 10s value stays as-is for
    # every OTHER call this client makes (list_bots/get_bot/
    # conversation_title) -- only the two chat calls get this much longer
    # allowance.
    chat_read_timeout_seconds: float = 900.0
    chat_max_concurrent: int = Field(64, ge=1)

    # --- POST /v1/chat request body (app/schemas/chat.py's ChatRequest).
    # Caps a single chat message's length -- both to keep one request's
    # outbound payload to Weave-Runtime bounded and to give a caller sending
    # a pasted-in novel a clear 422 instead of an oversized request that
    # only fails once it hits Weave-Runtime's own limits.
    # At most 32,000: Weave-Runtime refuses longer messages.
    chat_message_max_length: int = Field(8000, ge=1, le=32_000)

    # --- Request body cap (app/main.py's BodySizeLimitMiddleware). Any
    # request body larger than this is refused with 413 before a route
    # parses it -- otherwise one authenticated (or not yet authenticated)
    # caller could make this process buffer an arbitrarily large JSON body
    # in memory. 1 MiB leaves ample room for every legitimate body here: a
    # chat message is capped at `chat_message_max_length` characters (at
    # most 4 bytes each in UTF-8, plus JSON escaping). The OpenAI-compatible
    # endpoint is the exception: its clients replay the whole history (each
    # turn up to 32,000 characters, at most 200 turns; only the last
    # `history_max_messages` are forwarded), so a long replay can hit 413 --
    # raise MAX_REQUEST_BODY_BYTES (weave.yaml) for such clients.
    max_request_body_bytes: int = 1024 * 1024

    # --- OIDC browser-session login (app/api/auth.py, app/services/oidc.py,
    # ADR-0002). Follows Weave-Ingest's own approach and libraries (authlib
    # for the state/PKCE/nonce authorize dance, joserfc for ID-token
    # verification against the provider's JWKS -- see that service's
    # app/services/oidc.py) but simplified to ONE statically-configured
    # provider via these env vars, not Weave-Ingest's own admin-managed,
    # DB-backed multi-provider table (that service's AuthProvider model) --
    # this gateway has exactly one identity provider to talk to per
    # deployment, not a tenant-configurable list.
    #
    # OIDC is considered ENABLED exactly when both `oidc_issuer` and
    # `oidc_client_id` are non-empty and the Weave-Ingest handoff below is
    # not configured (app/api/auth.py's `oidc_enabled()`, ADR 0006).
    # When disabled, every `/v1/auth/oidc/*` endpoint and `/v1/auth/logout`
    # behaves as if it were never registered (404) and a Personal-API-Token
    # (app/cli.py) remains the only way for anything -- human or machine --
    # to authenticate against this gateway.
    oidc_issuer: str = ''
    oidc_client_id: str = ''
    oidc_client_secret: str = ''
    # Must be registered with the provider verbatim (README's OIDC-setup
    # section) -- sent as `redirect_uri` on both the initial authorize
    # request (GET /v1/auth/oidc/login) and the subsequent token exchange
    # (GET /v1/auth/oidc/callback), which per the OAuth2 spec must match
    # exactly or the provider rejects the code exchange outright.
    oidc_redirect_url: str = ''
    oidc_scopes: str = 'openid email profile'
    # No team claim: a direct-OIDC account never gets
    # team rights from its IdP group names; team rights come only through
    # the Weave-Ingest login (ADR 0006).

    # --- Cross-origin post-login handoff (app/api/auth.py's `return_to`
    # handling on GET /v1/auth/oidc/login + GET /v1/auth/oidc/callback,
    # README's "OIDC-Anmeldung einrichten"). The chat UI this gateway serves
    # can live on a DIFFERENT origin than this gateway itself, so the
    # gateway's own session cookie -- scoped to ITS origin -- never reaches
    # the UI's browser storage on its own; a UI that wants its own cookie
    # asks to be redirected back here with `?return_to=<its own URL>` and
    # gets a one-time code (POST /v1/auth/session/exchange trades it for a
    # real session token) instead.
    #
    # `return_to` is attacker-adjacent input (an unauthenticated query
    # parameter on GET /v1/auth/oidc/login) -- an open redirect there would
    # let a phishing link start a REAL login against this gateway's own
    # configured provider and land the browser (carrying the one-time code)
    # on an attacker-controlled origin instead. Every candidate is therefore
    # checked against this allowlist (scheme/host/port compared EXACTLY,
    # path as a boundary-respecting prefix only afterwards -- same
    # discipline as Weave-Runtime's own N8N_ALLOWED_BASE_URLS/
    # `_base_url_matches`, see app/api/auth.py's `_return_to_matches_base`)
    # and, if it matches no entry, silently IGNORED -- falling back to the
    # fixed `_POST_LOGIN_REDIRECT` exactly as if `return_to` had never been
    # given at all, never an error response that would tell a caller
    # whether their candidate URL was well-formed or merely disallowed.
    #
    # JSON list env value, same convention as N8N_ALLOWED_BASE_URLS above.
    # Empty (the default) disables the handoff outright: no candidate can
    # ever match an empty allowlist, so `return_to` is always ignored and
    # this gateway's behaviour is byte-for-byte what it was before this
    # setting existed. Every entry here is a UI ORIGIN this gateway will
    # hand a live, freshly-issued session's one-time code to -- list only
    # UIs you trust as much as this gateway's own frontend, never a
    # third party's.
    oidc_post_login_allowed_urls: list[str] = []

    # --- Native-app login (RFC 8252), e.g. the Weave desktop tray app.
    # A desktop app cannot be listed above: it listens on a loopback port
    # the OS picks per login. When enabled, `return_to` may ALSO be exactly
    # `http://127.0.0.1:<port>/callback` (or `http://[::1]:<port>/callback`)
    # -- but only together with a PKCE `code_challenge` (S256). The one-time
    # code is then bound to that challenge, and POST /v1/auth/session/exchange
    # only redeems it with the matching `code_verifier`, so another local
    # process that sees the redirect cannot use the code. Off by default.
    native_login_enabled: bool = False

    # --- Self-service personal API tokens (GET/POST/DELETE /v1/me/tokens,
    # the web chat's "API-Zugang" dialog). Off by default: the endpoints
    # then answer 403 and GET /v1/me reports `api_tokens_enabled: false`,
    # so the chat hides the button. Tokens issued earlier keep working.
    self_service_api_tokens_enabled: bool = False

    # --- Interactive API docs: Swagger UI (/docs), ReDoc (/redoc) and the
    # OpenAPI schema (/openapi.json). Off by default (404 on all three, see
    # app/main.py's api_docs_urls) so a production host does not list its
    # routes; true enables them, e.g. for local development.
    api_docs_enabled: bool = False

    # --- Federated login via Weave-Ingest (app/api/auth.py's
    # /v1/auth/ingest/login + /callback, app/services/ingest_identity.py).
    #
    # The alternative to the single statically-configured OIDC provider
    # above, and the one an operator should normally pick: instead of
    # configuring an identity provider HERE a second time, this gateway
    # borrows Weave-Ingest's -- which already has admin-managed local
    # users, teams, and a whole TABLE of OIDC connections with a test
    # button. Whoever can sign in there can then sign in to the chat, by
    # whichever method, without this service learning that any of those
    # methods exist.
    #
    # INGEST_LOGIN_URL is BROWSER-reachable (the login page a person is
    # sent to); INGEST_API_URL is this container's own server-to-server
    # address for redeeming the code afterwards. They are separate because
    # in a real deployment they usually are: an internal Docker service
    # name no browser could resolve, versus a public URL.
    #
    # Enabled exactly when both are non-empty -- otherwise
    # /v1/auth/ingest/* answers 404, exactly like an unconfigured OIDC.
    ingest_login_url: str = ''
    ingest_api_url: str = ''
    # The web chat's browser-reachable origin (its APP_BASE_URL), handed to
    # native clients via GET /v1/me so they can link a conversation there.
    # Empty: clients offer no link.
    chat_public_url: str = ''
    # Shared with Weave-Ingest (HANDOFF_SECRET there). Presented on the
    # server-to-server exchange; without it a leaked code out of an access
    # log would be enough to impersonate the person it was issued for.
    # Missing while the rest is configured is a 503, never a silent
    # unauthenticated attempt.
    ingest_handoff_secret: str = ''
    # This service's own bearer towards Weave-Ingest (API_INGEST_TOKEN
    # there). Opens exactly three Ingest routes: release artifacts --
    # /v1/portal/releases/{id}/artifacts/{filename} fetches release image
    # bytes on a chat user's behalf without exposing this token to the
    # browser --, POST /api/v1/quality/signals and the introspection of
    # technical identities (app/services/technical_identity.py). Not the
    # registry, not the release download, not Weave-Knowledge's token.
    ingest_service_token: str = ''
    # How long an introspected technical identity (`wti_...`) is trusted
    # before Weave-Ingest is asked again -- also how long a revocation or a
    # removed right may take to act here. Same name, default and bounds as in
    # Weave-Tools; 0 asks on every request.
    technical_identity_cache_seconds: int = Field(default=45, ge=0, le=60)

    # --- Quality signals to Weave-Ingest (app/services/quality_signals.py):
    # a chat user's answer feedback (PUT /v1/messages/{id}/feedback,
    # app/api/feedback.py) and every unanswered (`no_context` guard) turn
    # are queued, anonymously, in `quality_signal_outbox` and forwarded
    # best-effort to Weave-Ingest's POST /api/v1/quality/signals, which
    # turns them into review tasks for the knowledge owners. Forwarding
    # uses `ingest_api_url` + `ingest_service_token` above and is a no-op
    # while either is empty (rows simply wait in the outbox). False: the
    # feedback is still stored for the user, but nothing is queued at all.
    quality_signals_enabled: bool = True

    quality_export_enabled: bool = False
    quality_export_profile: str = 'quality'
    quality_export_endpoint: str = ''
    quality_export_token: str = ''
    quality_export_tenant_id: str = ''
    quality_export_installation_id: str = ''
    quality_export_collections: list[str] = []
    quality_export_metadata_allowlist: list[str] = []
    quality_export_outbox_max_age_hours: int = Field(24, ge=1)
    quality_export_erasure_retention_days: int = Field(90, ge=1)

    otel_exporter_otlp_endpoint: str = ''
    otel_exporter_otlp_headers: str = ''
    otel_traces_sampler_arg: float = Field(1.0, ge=0.0, le=1.0)
    otel_deployment_environment: str = ''
    otel_sdk_disabled: bool = False
    otel_trust_incoming_traceparent: bool = False


QUALITY_EXPORT_PROFILES = ('quality',)
QUALITY_EXPORT_METADATA_FIELDS = ('document_type', 'language', 'tags', 'classification')
QUALITY_EXPORT_ID_MAX_LENGTH = 200


def quality_export_config_problem(config: Settings) -> str | None:
    if config.quality_export_profile == 'full':
        return 'QUALITY_EXPORT_PROFILE=full is not supported yet; use quality'
    if config.quality_export_profile not in QUALITY_EXPORT_PROFILES:
        return f'QUALITY_EXPORT_PROFILE must be one of: {", ".join(QUALITY_EXPORT_PROFILES)}'
    unknown_fields = sorted(set(config.quality_export_metadata_allowlist) - set(QUALITY_EXPORT_METADATA_FIELDS))
    if unknown_fields:
        return (
            f'QUALITY_EXPORT_METADATA_ALLOWLIST names unknown fields {unknown_fields}; '
            f'allowed: {", ".join(QUALITY_EXPORT_METADATA_FIELDS)}'
        )
    for slug in config.quality_export_collections:
        if not slug.strip() or slug != slug.strip() or len(slug) > QUALITY_EXPORT_ID_MAX_LENGTH or slug == '*':
            return 'QUALITY_EXPORT_COLLECTIONS must list collection slugs (no blanks, no wildcard, at most 200 characters)'
    if not config.quality_export_enabled:
        return None
    missing = [
        name
        for name, value in (
            ('QUALITY_EXPORT_ENDPOINT', config.quality_export_endpoint),
            ('QUALITY_EXPORT_TOKEN', config.quality_export_token),
            ('QUALITY_EXPORT_TENANT_ID', config.quality_export_tenant_id),
            ('QUALITY_EXPORT_INSTALLATION_ID', config.quality_export_installation_id),
        )
        if not value.strip()
    ]
    if missing:
        return f'QUALITY_EXPORT_ENABLED=true requires {", ".join(missing)}'
    if not config.quality_export_endpoint.startswith(('https://', 'http://')):
        return 'QUALITY_EXPORT_ENDPOINT must be an http(s) URL'
    for name, value in (
        ('QUALITY_EXPORT_TENANT_ID', config.quality_export_tenant_id),
        ('QUALITY_EXPORT_INSTALLATION_ID', config.quality_export_installation_id),
    ):
        if len(value) > QUALITY_EXPORT_ID_MAX_LENGTH:
            return f'{name} must be at most {QUALITY_EXPORT_ID_MAX_LENGTH} characters'
    return None


def insecure_secret_key_reason(config: Settings) -> str | None:
    """Why `config.secret_key` must not be used, or None if it is fine
    (or the local-dev opt-in is set)."""
    if config.allow_insecure_dev_secret_key:
        return None
    # Stripped: the default with a stray trailing newline (a secret file,
    # a heredoc) is still the public default, and blanks add no entropy.
    key = config.secret_key.strip()
    if key == DEFAULT_SECRET_KEY:
        return 'SECRET_KEY is the public built-in default'
    if len(key) < MIN_SECRET_KEY_LENGTH:
        return f'SECRET_KEY is shorter than {MIN_SECRET_KEY_LENGTH} characters'
    # A cheap floor against placeholders like 'a' * 32 -- not an entropy
    # estimate: `openssl rand -hex 32` always clears it by far.
    if len(set(key)) < MIN_SECRET_KEY_DISTINCT_CHARS:
        return f'SECRET_KEY has fewer than {MIN_SECRET_KEY_DISTINCT_CHARS} distinct characters'
    return None


settings = Settings()
