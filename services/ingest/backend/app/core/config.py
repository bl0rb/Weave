import ipaddress
import tempfile
from pathlib import Path
from typing import Literal
from urllib.parse import quote_plus, urlsplit

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.services.safe_fetch import parse_allowlist_entry

MIN_SECRET_KEY_LENGTH = 32
MIN_SECRET_KEY_DISTINCT_CHARS = 8
# Fragments of the documented placeholders (.env.example, docs); a key
# containing one was copied, not generated.
_PLACEHOLDER_MARKERS = ('generate-me', 'change-me', 'changeme', 'replace-me', 'insecure', 'placeholder')


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file='.env', env_file_encoding='utf-8', extra='ignore', hide_input_in_errors=True)

    app_name: str = 'Weave Ingest API'
    # Interactive API docs: Swagger UI (/docs), ReDoc (/redoc) and the
    # OpenAPI schema (/openapi.json). Off by default (404 on all three, see
    # app/main.py's api_docs_urls) so a production host does not list its
    # routes; true enables them, e.g. for local development.
    api_docs_enabled: bool = False

    database_url: str = ''
    postgres_host: str = ''
    postgres_port: int = 5432
    postgres_db: str = ''
    postgres_user: str = ''
    postgres_password: str = ''
    redis_url: str = 'redis://redis:6379/0'
    cors_origins: list[str] = ['http://localhost:3000']
    max_upload_bytes: int = 100 * 1024 * 1024
    rate_limit_per_minute: int = 60
    # Reverse-proxy trust for X-Forwarded-For/X-Real-IP (used to key the
    # rate limiter -- see app/services/security.py:_client_id_from_request).
    # Those headers are attacker-controlled unless the direct TCP peer is
    # itself one of our own proxies, so they're only honored when the peer
    # matches an entry here. Individual IPs or CIDR ranges (e.g. the
    # in-cluster pod CIDR an ingress-controller/LB connects from). Empty
    # (the default) means never trust the headers -- the limiter falls back
    # to keying on the direct TCP peer, which is safe but coarse (shared
    # bucket per proxy) until this is configured for the deployment.
    trusted_proxy_ips: list[str] = []
    # How many trusted-proxy hops are expected to have appended to
    # X-Forwarded-For (e.g. 1 for a single ingress-controller/ALB in front
    # of the pod). The limiter reads the hop this many positions in from
    # the right of the comma-separated chain, not the leftmost (client-
    # supplied, spoofable) entry.
    trusted_proxy_hops: int = Field(1, ge=1)
    # Per-pod scratch space for running tasks: one subdirectory per task,
    # removed when the task ends (app/workers/tasks.py). Durable data lives
    # in PostgreSQL or S3 (app/services/object_store.py); in Kubernetes this
    # is an emptyDir.
    worker_tmp_dir: Path = Path(tempfile.gettempdir()) / 'weave-ingest-tasks'
    # Chunk size for binary objects (uploads, artifacts) in PostgreSQL, and
    # the part size of S3 multipart transfers.
    object_chunk_bytes: int = 4 * 1024 * 1024
    # Where new originals, artifacts and generated markdown go: 'db'
    # (PostgreSQL chunks/columns) or 's3' (any S3-compatible store). Existing
    # data keeps its backend and stays readable; `python -m app.cli storage
    # migrate --to s3|db` moves it (app/services/storage_migration.py).
    object_storage_backend: Literal['db', 's3'] = 'db'
    s3_bucket: str = ''
    # Empty = AWS; e.g. http://minio:9000 for MinIO/Ceph.
    s3_endpoint_url: str = ''
    s3_region: str = ''
    # Empty = the default credential chain (IAM role / IRSA, env, profile).
    s3_access_key_id: str = ''
    s3_secret_access_key: str = ''
    s3_key_prefix: str = 'weave-ingest/'
    s3_addressing_style: Literal['auto', 'path', 'virtual'] = 'auto'
    # Server-side encryption header on every write (PutObject and
    # CreateMultipartUpload): empty = none (bucket default applies), 'AES256'
    # or 'aws:kms'. Needed when a bucket policy or SCP checks the header in
    # the request. S3_KMS_KEY_ID (key ID or ARN) requires 'aws:kms'; empty =
    # the AWS managed key aws/s3.
    s3_sse: Literal['', 'AES256', 'aws:kms'] = ''
    s3_kms_key_id: str = ''
    # Where backup archives are written (app/services/backup.py).
    backup_dir: Path = Path('backend/storage/backups')
    paddle_default_profile: str = 'ppocrv6_tiny'
    worker_concurrency: int = 1
    service_name: str = 'ingest-worker'

    # Celery task hard/soft time limits. Long OCR jobs on CPU can legitimately
    # run for many minutes, but a hung/stuck task (e.g. a wedged onnxruntime
    # call) should eventually be killed rather than block a worker slot
    # forever. Soft raises SoftTimeLimitExceeded inside the task (catchable:
    # import_tasks.py hands the run to a continuation; process_job fails the
    # job with failure_kind 'soft_time_limit' -- paddle_service's
    # _NEVER_FALLBACK keeps it out of the pypdf/spreadsheet fallback);
    # hard: the Celery master fails the job right away (tasks.JobRequest.
    # on_timeout, failure_kind 'hard_time_limit') and then terminates the
    # child (SIGTERM, SIGKILL after 0.1 s) instead of leaving the job to the
    # reaper, which would only run it into the limit again; the child's
    # writes are fenced by claim_token. Prefork pool only: the solo pool
    # enforces neither limit. Defaults: 25min/30min.
    celery_task_soft_time_limit_seconds: int = 1500
    celery_task_time_limit_seconds: int = 1800
    # Redis broker visibility_timeout: how long a task can be "invisible"
    # (claimed by a worker) before Redis assumes the worker died and
    # redelivers it to another worker. Must be >= celery_task_time_limit_seconds
    # -- otherwise a still-running long OCR task gets redelivered and
    # processed a second time before the first attempt's hard limit even
    # fires. celery_app.py also clamps this defensively at startup.
    celery_broker_visibility_timeout_seconds: int = 1800
    # Job ownership across workers (app/workers/tasks.py): a running
    # process_job refreshes jobs.heartbeat_at every job_heartbeat_seconds; a
    # RUNNING job whose heartbeat is older than job_stale_seconds counts as
    # lost and may be reclaimed. Keep job_stale_seconds >= 3x the heartbeat.
    job_heartbeat_seconds: int = 30
    job_stale_seconds: int = 120
    # Consecutive lost-worker recoveries before the reaper fails a job
    # instead of requeueing it again (poison documents, OOM loops): the
    # (job_max_recoveries + 1)th loss fails it. Heavy ppocrv6 medium/small
    # profiles stop earlier, after 2 losses (tasks.py
    # _PROFILE_DOWNGRADE_AFTER_RECOVERIES).
    job_max_recoveries: int = 3
    openai_api_base_url: str = ''
    openai_api_bearer_token: str = ''
    # `host:port` entries of private-network VL endpoints
    # (self-hosted vLLM/Ollama/LiteLLM) that outbound benchmark and test
    # requests may reach. Same mechanism and parsing as
    # import_private_host_allowlist: passed into safe_fetch as
    # allowed_private_hosts and re-checked on every redirect hop, while
    # cloud-metadata addresses stay blocked regardless. Empty (the default)
    # means public endpoints only.
    vl_private_host_allowlist: list[str] = []

    # Central OpenAI-compatible provider configured in the Admin UI. Private
    # endpoints must be named explicitly; safe_fetch still blocks metadata
    # targets and revalidates every redirect hop.
    chat_llm_private_host_allowlist: list[str] = []
    # Service-to-service bearer tokens this service ACCEPTS (one per
    # caller, app/api/deps.py `require_service_caller`; matrix in
    # contracts/technical-identities.md). Each opens only its caller's
    # routes; empty fails those routes closed with 503.
    # Weave-Runtime: /internal/chat-provider (+ /endpoints), /internal/bots.
    chat_config_service_token: str = ''
    embedding_provider: str = 'fake'
    embedding_base_url: str = ''
    embedding_api_key: str = ''
    embedding_model: str = 'fake-embed'
    embedding_dimension: int = 1536
    embedding_batch_size: int = 64
    rerank_provider: str = 'none'
    rerank_base_url: str = ''
    rerank_api_key: str = ''
    rerank_model: str = ''
    rerank_max_documents: int = 50
    rerank_batch_size: int = 16
    rerank_threads: int = 4
    # Weave-Knowledge: collection registry, release download, POST
    # /quality/contradictions, /internal/{chat-provider, retrieval-provider,
    # knowledge-memory}.
    knowledge_ingest_api_token: str = ''
    # Weave-API: release artifacts, POST /quality/signals and
    # /internal/technical-identities/introspect.
    api_ingest_token: str = ''
    # Weave-Retrieval: /internal/retrieval-provider only.
    retrieval_ingest_token: str = ''
    # Presented (never accepted) as `Authorization: Bearer` on Weave-
    # Knowledge's internal admin routes (reindex, documents, stats, memory),
    # app/services/knowledge_admin.py. Not the publication webhook secret.
    knowledge_admin_token: str = ''
    # Service-to-service credential for POST /api/v1/internal/technical-
    # identities/introspect (app/api/technical_identities.py): the SAME
    # value Weave-Tools presents as its own TOOLS_INTROSPECTION_TOKEN
    # setting when resolving a technical-identity bearer token.
    # Same fail-closed discipline as knowledge_ingest_api_token above -- left
    # empty, the endpoint answers 503 rather than accepting an empty match.
    tools_introspection_token: str = ''
    # Optional MCP OAuth access-token validation against an existing,
    # enabled AuthProvider. No account provisioning or IdP group grants.
    mcp_oauth_provider_slug: str = ''
    mcp_oauth_audience: str = ''
    mcp_oauth_required_scopes: list[str] = ['mcp.read']
    mcp_oauth_subject_claim: Literal['sub', 'oid'] = 'sub'
    bootstrap_admin_username: str = ''
    bootstrap_admin_email: str = ''
    bootstrap_admin_password: str = ''
    runtime_bots_base_url: str = 'http://weave-runtime:8000'
    # Presented to Weave-Runtime's GET /internal/bot-configs, the only
    # Runtime route that accepts it. Not Runtime's RUNTIME_API_TOKEN.
    ingest_runtime_token: str = ''
    # System status (app/services/system_status.py): one "component=base URL"
    # entry per Weave service Weave-Ingest probes for the portal sidebar and
    # the admin page. A component left out is not part of this installation
    # and not shown; database, broker and the Ingest worker are always checked.
    system_status_targets: list[str] = []
    # Admin Benchmark area (app/services/gate_measurements.py): one gate
    # measurement scans JSON columns of the jobs table without an index; it
    # ends at this statement timeout instead of loading the primary.
    gate_measure_statement_timeout_ms: int = 10000

    # Celery worker log capture into worker_log_entries (see
    # app/workers/log_capture.py) -- lets the admin UI tail worker container
    # logs without docker.sock/kubectl access, which the EKS/k8s deployment
    # has no portable equivalent for. Only the worker process wires the
    # handler (celery_app.py); these two settings are inert in the backend.
    # Minimum stdlib logging level mirrored to the DB -- independent of
    # --loglevel (stdout, still CELERY_LOG_LEVEL in worker.Dockerfile): if
    # this is set MORE verbose than --loglevel, log_capture.py lowers the
    # worker's root logger floor to match so records actually get
    # constructed, while pinning --loglevel's own console/stream handler(s)
    # so console verbosity doesn't change.
    worker_log_capture_level: str = 'INFO'
    # Row-count retention cap, enforced opportunistically by the handler
    # itself on write (there is no beat/cron worker in this deployment to
    # run a scheduled prune job).
    worker_log_retention_max_rows: int = 20000
    # Connection pool of the log mirror's own engine, per worker process
    # (the main process included): small on purpose -- every pod counts
    # against the database's max_connections.
    worker_log_db_pool_size: int = 1
    worker_log_db_max_overflow: int = 0

    # OIDC state cookie HMAC and the key material every purpose-bound Fernet
    # key for stored credentials is derived from (see app/services/security.py;
    # session cookies are opaque DB-backed tokens and do not use it).
    # Always required, whatever the database -- see _resolve_secret_key
    # below, which fails fast rather than silently running with a guessable
    # key. Changing it is a manual procedure (docs/betrieb.md, ADR-0003).
    secret_key: str = ''
    # Base URL the API is publicly reachable at; used to build the OIDC
    # redirect_uri (`{public_api_url}/api/v1/auth/oidc/{slug}/callback`).
    public_api_url: str = 'http://localhost:8000'
    # Fixed Weave-Knowledge publication target. Both values must be present
    # before the portal release API mutates the durable outbox. The same
    # address/secret sign the bounded indexing-status lookup (separate HMAC
    # context), so the portal does not need Knowledge corpus-read access.
    portal_knowledge_base_url: str = ''
    portal_knowledge_webhook_secret: str = ''
    publication_tick_seconds: int = 30
    publication_lease_seconds: int = 120
    publication_max_attempts: int = 5

    # --- Cross-service login handoff (app/api/auth.py's /auth/handoff/*) ---
    #
    # This service is the platform's identity provider: Weave-API -- and
    # through it the chat UI -- has no user database of its own and asks
    # here instead, so users, teams and OIDC connections are administered
    # in exactly one place.
    #
    # HANDOFF_CALLBACK_URL is the ONE address a handoff code may ever be
    # delivered to (Weave-API's `/v1/auth/ingest/callback`). It is a fixed
    # configuration value on purpose, never anything a request can steer:
    # that leaves this service with no open-redirect surface at all, and
    # keeps the URL-allowlist parsing -- the part that is genuinely easy to
    # get wrong -- on Weave-API's side alone, where the variable target
    # (which chat instance to return to) actually belongs. Empty disables
    # the whole handoff surface with a 404, exactly like an unconfigured
    # OIDC provider.
    handoff_callback_url: str = ''
    # Shared with Weave-API (WEAVE_HANDOFF_SECRET there too). Presented by
    # Weave-API when it exchanges a code for the identity behind it; must
    # be non-empty whenever the handoff is enabled, or the exchange fails
    # closed with a 503 rather than comparing every caller's empty header
    # equal and turning into an open identity oracle.
    handoff_secret: str = ''
    # How long a freshly minted handoff code stays valid. Seconds: the code
    # is redeemed by a redirect that happens immediately, so this only has
    # to cover the browser hop, not any human hesitation.
    handoff_code_ttl_seconds: int = 60

    # --- Confluence import (app/services/confluence*.py, safe_fetch,
    # app/workers/import_tasks.py). The caps are hard server-side clamps:
    # client-supplied values can only lower them, never raise them.
    # Kill-switch: when False the /import API surface returns 404s.
    import_enabled: bool = True
    # `host:port` entries of private-network Confluence servers
    # outbound import fetches may reach. Passed into safe_fetch as
    # allowed_private_hosts and enforced per redirect hop; cloud-metadata IPs
    # remain blocked unconditionally, allowlist or not. JSON list env value
    # (IMPORT_PRIVATE_HOST_ALLOWLIST), same parsing as cors_origins.
    import_private_host_allowlist: list[str] = []
    import_max_pages: int = 200
    import_max_depth: int = 10
    # Pages processed per chunked task execution before re-enqueueing, so a
    # long crawl never holds one worker slot for the whole run (where one
    # worker consumes both queues, as in compose, queued OCR jobs interleave).
    import_chunk_pages: int = 25
    # Time budget for a chunk's page loop: once it is used up, the chunk ends
    # at the next page boundary and hands over to a continuation (at least one
    # page per chunk). So a chunk holds its worker slot for at most this plus
    # one page, and ticks and deliveries queued behind it on the IO pool get
    # their turn. Capped at 40 % of the Celery soft time limit. The IO pool's
    # Helm grace (ingestWorkerIo.terminationGracePeriodSeconds, 360 s) is
    # sized to this plus a reserve.
    import_chunk_budget_seconds: int = 300
    import_fetch_timeout_seconds: int = 30
    # safe_fetch max_bytes for JSON/HTML responses.
    import_fetch_max_bytes: int = 5 * 1024 * 1024
    # Per-attachment download cap; larger attachments are skipped, not fatal.
    import_attachment_max_bytes: int = 20 * 1024 * 1024
    # Cap on artifact_bytes + content_bytes accumulated by a single run
    # (stored page HTML counts too); reaching it ends discovery gracefully.
    import_run_max_total_bytes: int = 500 * 1024 * 1024
    import_max_active_runs_per_user: int = 1
    # A 'running' run whose updated_at is older than this is stale (worker
    # lost) -- drives the lease reclaim, requeue-on-worker-ready, force-cancel
    # and active-run-cap reaping paths.
    import_stale_run_seconds: int = 600
    # Automatic restarts of one import run after its worker was lost, its
    # continuation message got lost, or Confluence answered with a transient
    # error (429/5xx/network) -- counted per run across the stale-run reaper
    # (app/workers/tasks.py) and the worker's own transient-retry deferrals
    # (app/workers/import_tasks.py); beyond this the run is failed with a
    # clear message instead of looping forever (single pages: counted as
    # failed without a further retry).
    import_max_recoveries: int = 5
    # DB-backed cooldown between /import/sources/{id}/test probes (429 inside
    # the window); holds even when the Redis rate limiter fails open.
    import_test_cooldown_seconds: int = 10
    # Per-process asyncio semaphore capping concurrent outbound test probes.
    import_probe_concurrency: int = 4
    # Records one API-source run imports at most (app/services/api_source.py);
    # replaces import_max_pages for kind 'api', whose records are flat, not a
    # page tree. A sync's own api.max_items can only lower it.
    import_api_max_items: int = 5000
    # Floor for the refresh interval of API-source syncs, on top of
    # confluence_refresh_min_interval_seconds: a full API enumeration is
    # expensive, so the scheduler never re-runs one more often than this.
    # For large APIs a daily interval is recommended.
    import_api_min_interval_seconds: int = 3600

    # --- Individual .eml uploads (app/services/mail_ingest.py).
    # Inline Content-ID parts such as signature images stay out of the
    # combined document by default. MAX_UPLOAD_BYTES covers the .eml itself.
    ocr_inline_images: bool = False

    # --- Outbound webhooks (app/services/webhooks.py, app/api/webhook_routes.py,
    # app/workers/webhook_tasks.py). Kill-switch: when False the /webhooks API
    # surface returns 404s, mirroring IMPORT_ENABLED.
    webhooks_enabled: bool = True
    # DB-backed cooldown, per connection_id, between POST
    # /webhooks/connections/{id}/test probes (429 + Retry-After inside the
    # window) -- Redis-backed because WebhookConnection has no last-tested
    # timestamp column.
    webhook_test_cooldown_seconds: int = 10
    # Cap on pending WebhookDelivery rows per user, enforced by POST
    # /webhooks/send so one unreachable receiver cannot queue unbounded work.
    webhook_max_pending_deliveries_per_user: int = 50
    # Delivery lease and reconciler (app/workers/webhook_tasks.py). Code
    # defaults only, not declared in weave.yaml. The lease must outlive one
    # send (safe_fetch total timeout 30 s); the publication tick's
    # housekeeping re-sends a pending row whose message was lost once its
    # due time (scheduled retry, or creation) is older than the grace, at
    # most once per grace window, and fails rows pending longer than the
    # max age as 'expired: queue message lost'.
    webhook_delivery_lease_seconds: int = 120
    webhook_reconcile_grace_seconds: int = 180
    webhook_pending_max_age_seconds: int = 86400
    # `host:port` entries of private-network webhook receivers
    # outbound deliveries may reach. Passed into safe_fetch as
    # allowed_private_hosts and re-checked per redirect hop; cloud-metadata
    # IPs stay blocked unconditionally. JSON list env value
    # (WEBHOOK_PRIVATE_HOST_ALLOWLIST), same parsing as the import allowlist.
    webhook_private_host_allowlist: list[str] = []

    # --- Confluence refresh (periodic re-crawl of an ImportSource to pick up
    # upstream edits; the tick/dispatch worker itself is built separately --
    # these are just the shared cadence knobs it and PATCH /import/sources/{id}
    # both read).
    # How often the refresh scheduler checks for sources due a re-crawl.
    confluence_refresh_tick_seconds: int = 300
    # Server-side floor for ImportSource.refresh_interval_seconds: a
    # client-supplied value can only raise it, never lower it below this,
    # same clamp-never-raise-the-cap discipline as import_max_pages.
    confluence_refresh_min_interval_seconds: int = 900

    # --- Session cleanup (app/workers/session_cleanup_tasks.py). Sessions are
    # already lazily deleted one-at-a-time when a request presents an expired
    # cookie (app/api/deps.get_current_user), but a session nobody ever
    # presents again (an abandoned browser tab, a revoked machine) is never
    # touched by that path and would otherwise accumulate in the `sessions`
    # table forever. How often the self-re-enqueuing sweep tick runs --
    # default once/day, same "cadence knob read by the tick" role as
    # confluence_refresh_tick_seconds above. These *_tick_seconds are how
    # often the work runs; a chain whose interval exceeds half the broker
    # visibility timeout ticks more often in between and only passes its
    # lock on until the work is due (app/workers/tick_lock.py).
    session_cleanup_tick_seconds: int = 86400

    # --- Document freshness (app/workers/freshness_tasks.py, same
    # self-re-enqueuing tick pattern as session_cleanup_tick above).
    # document_review_tick: opens a `review_due` Prüfaufgabe (+ webhook
    # event document.review_due) for every current released version due
    # within `document_review_lead_days`.
    document_review_tick_seconds: int = 3600
    document_review_lead_days: int = 7
    # change_notification_tick: matches new releases against the users'
    # topic subscriptions (app/services/change_feed.py).
    change_notification_tick_seconds: int = 300

    # --- DB connection pool (SQLAlchemy QueuePool; see
    # app/database/session.py). Only applied for a real server backend
    # (postgres) -- sqlite's default pool implementation doesn't accept these
    # kwargs at all, so they're skipped entirely for any sqlite database_url
    # (local dev, the pytest suite). Defaults sized for a single backend
    # replica talking to a small/medium postgres instance; bump alongside
    # replica count in a multi-pod deployment.
    db_pool_size: int = 10
    db_max_overflow: int = 10
    db_pool_recycle_seconds: int = 3600
    db_pool_timeout_seconds: int = 10

    # --- Disaster recovery (app/services/backup.py, app/api/backup.py).
    # Upload cap for an import through the admin UI (and from S3). A restore
    # needs up to 2 x this on the pod's scratch space: the upload spool plus
    # the decrypted, verified plaintext. Larger archives (migrations between
    # installations) go through the CLI instead (python -m app.cli backup
    # import). Lost runs are recognised by their missing run holder, not by
    # age (app/services/backup.py, "Run liveness").
    backup_max_upload_bytes: int = 2 * 1024 * 1024 * 1024

    # --- Admin re-ingest (app/services/reingest.py). Documents being
    # re-converted at the same time: the OCR queue is FIFO and shared with
    # user uploads, so this bounds how long an upload waits behind the run.
    reingest_max_in_flight: int = 2
    # Lease of one advance step of a run; a step that dies keeps the run
    # blocked at most this long before the publication tick resumes it.
    reingest_lease_seconds: int = 300

    @field_validator(
        'vl_private_host_allowlist',
        'chat_llm_private_host_allowlist',
        'import_private_host_allowlist',
        'webhook_private_host_allowlist',
    )
    @classmethod
    def _host_port_entries(cls, value: list[str]) -> list[str]:
        # A grant names exactly one port; a bare host would open every
        # service on it (app/services/safe_fetch.py).
        invalid = [entry for entry in value if parse_allowlist_entry(entry) is None]
        if invalid:
            raise ValueError('entries must be host:port or [ipv6]:port')
        return value

    @field_validator('cors_origins')
    @classmethod
    def _explicit_origins(cls, value: list[str]) -> list[str]:
        # Credentialed CORS: only explicit http(s) origins, never '*'/'null'.
        for origin in value:
            parts = urlsplit(origin)
            if (parts.scheme not in ('http', 'https') or not parts.hostname or parts.port == 0
                    or parts.netloc.endswith(':') or '*' in parts.hostname or parts.username is not None
                    or parts.path or '?' in origin or '#' in origin or any(c.isspace() for c in origin)):
                raise ValueError('CORS origins must be scheme://host[:port]')
        return value

    @field_validator('trusted_proxy_ips')
    @classmethod
    def _proxy_addresses(cls, value: list[str]) -> list[str]:
        # A typo was skipped silently before, leaving the proxy untrusted.
        for entry in value:
            try:
                ipaddress.ip_network(entry, strict=False)
            except ValueError:
                raise ValueError(f'TRUSTED_PROXY_IPS entries must be IPs or CIDR ranges, got {entry!r}') from None
        return value


def _build_database_url(settings: Settings) -> str:
    if settings.database_url:
        return settings.database_url

    if settings.postgres_host and settings.postgres_db and settings.postgres_user:
        user = quote_plus(settings.postgres_user)
        password = quote_plus(settings.postgres_password)
        db = quote_plus(settings.postgres_db)
        if settings.postgres_password:
            auth = f'{user}:{password}'
        else:
            auth = user
        return f'postgresql+psycopg://{auth}@{settings.postgres_host}:{settings.postgres_port}/{db}'

    raise RuntimeError('DATABASE_URL or POSTGRES_HOST/POSTGRES_DB/POSTGRES_USER is required')


def insecure_secret_key_reason(key: str) -> str | None:
    """Why `key` must not be SECRET_KEY, or None if it is acceptable. Same
    floor as Weave-API (app/core/config.py there) plus the placeholders."""
    key = key.strip()
    if len(key) < MIN_SECRET_KEY_LENGTH:
        return f'shorter than {MIN_SECRET_KEY_LENGTH} characters'
    if len(set(key)) < MIN_SECRET_KEY_DISTINCT_CHARS:
        return f'fewer than {MIN_SECRET_KEY_DISTINCT_CHARS} distinct characters'
    if any(marker in key.lower() for marker in _PLACEHOLDER_MARKERS):
        return 'a documented placeholder'
    return None


def _resolve_secret_key(settings: Settings) -> str:
    """SECRET_KEY signs session and OIDC state cookies and derives the key
    that encrypts stored credentials; there is no built-in fallback."""
    reason = insecure_secret_key_reason(settings.secret_key)
    if reason:
        raise RuntimeError(f'SECRET_KEY is {reason}; generate one with `openssl rand -hex 32`')
    return settings.secret_key


settings = Settings()
settings.database_url = _build_database_url(settings)
settings.secret_key = _resolve_secret_key(settings)
