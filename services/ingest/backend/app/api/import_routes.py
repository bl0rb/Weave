"""Confluence-import API surface: sources (owner-private connections with
write-only credentials), runs (chunked crawl executions processed by the
`import_confluence` Celery task, enqueued here by name only -- this module
never imports the worker task module).

Registered in app/main.py under the same get_current_user + origin_guard
dependencies as the main job router. Artifact serving lives in
app/api/routes.py next to the other /jobs endpoints.
"""

import hashlib
import json
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.orm import Session, aliased, defer

from app.api.deps import _aware_utc, get_current_user
from app.api.routes import (
    _JOB_BLOB_DEFER_OPTIONS,
    _can_manage_collection,
    _collection_control_filter,
    _job_visible,
    _parse_tags,
    _require_collection_control,
    _require_visible_collection,
    _sanitize_storage_path,
    _validated_webhook_connection,
    _withdraw_and_delete_job,
    dispatch_withdrawals,
)
from app.core.config import settings
from app.database.session import get_db
from app.models.models import (
    IMPORT_AUTH_TYPES_BY_KIND,
    Collection,
    ImportAuthType,
    ImportPageState,
    ImportRun,
    ImportRunStatus,
    ImportSource,
    ImportSync,
    Job,
    JobArtifact,
    JobStatus,
    KnowledgeWithdrawal,
    SourceCatalogEntry,
    User,
    UserRole,
)
from app.schemas.import_ import (
    ApiConnectionConfig,
    ApiEndpointConfig,
    ApiPresetListResponse,
    ApiPresetResponse,
    ApiPreviewRequest,
    ApiPreviewResponse,
    ImportRunCancelResponse,
    ImportRunCreateRequest,
    ImportRunDeleteResponse,
    ImportRunDetailResponse,
    ImportRunError,
    ImportRunJobSummary,
    ImportRunListResponse,
    ImportRunOptions,
    ImportRunResponse,
    ImportWithdrawalRequest,
    ImportSourceCreateRequest,
    ImportSourceListResponse,
    ImportSourceResponse,
    ImportSourceTestResponse,
    ImportSourceUpdateRequest,
    ImportSyncLastRun,
    ImportSyncListResponse,
    ImportSyncResponse,
    ImportSyncSchedule,
    ImportSyncUpdateRequest,
)
from app.services.confluence import (
    PRIVATE_TARGET_BLOCKED,
    ConfluenceError,
    _extract_display_parts,
    create_client,
    detect_server_kind,
    extract_page_id,
)
from app.services.import_syncs import sync_options
from app.services.paddle_service import resolve_profile_selection
from app.services import api_presets, api_source, website
# Module-object access (security.encrypt_import_credential /
# security.decrypt_import_credential) rather than from-imports: the helpers
# live in the services slice of this feature and late binding keeps them
# monkeypatchable in tests.
from app.services import security
from app.services.security import enforce_rate_limit
from app.workers.celery_app import celery_app

# Exact Celery task name contract (see app/workers/import_tasks.py); enqueued
# via celery_app.send_task so the API process never imports the worker module.
IMPORT_TASK_NAME = 'import_confluence'


def _require_import_enabled(request: Request) -> None:
    # Disabling imports stops new work, but must not hide stored history.
    history_read = request.method == 'GET' and bool(re.search(r'/import/runs(?:/[^/]+)?/?$', request.url.path))
    if not settings.import_enabled and not history_read:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Not found')


router = APIRouter(prefix='/api/v1/import', dependencies=[Depends(_require_import_enabled)])

# Sync route handlers run in the threadpool, so a threading semaphore (not the
# asyncio one) is the per-process cap on concurrent outbound test probes. It
# deliberately does not read settings lazily: the cap is fixed at import time.
_probe_semaphore = threading.BoundedSemaphore(settings.import_probe_concurrency)


def _acquire_probe_slot() -> None:
    """Take a probe slot without waiting: when all are busy, answer 429 at
    once instead of parking a threadpool thread for up to a fetch timeout.
    The caller releases `_probe_semaphore` in `finally`. Shared
    by the import probes, the run-creation title lookup and the webhook
    connection test."""
    if not _probe_semaphore.acquire(blocking=False):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail='Too many concurrent connection tests; try again shortly',
        )


# Space-key extraction from pasted space URLs (/wiki/spaces/KEY/...) and
# from TITLE-LESS /display/KEY overview links only. A /display/KEY/Title
# value is unambiguously a PAGE link -- treating it as its space would
# silently import the whole space when someone pastes a page URL into the
# space-scope field (or switches scope type after pasting), so it falls
# through to the normal invalid-space error instead. Page-id extraction
# lives in app.services.confluence.extract_page_id; title-only page
# resolution lives in app.services.confluence._extract_display_parts.
_SPACE_KEY_URL_PATTERN = re.compile(r'/spaces/([^/?#]+)')
_SPACE_KEY_DISPLAY_PATTERN = re.compile(r'/display/([^/?#]+)/?(?:[?#]|$)')


# --- Shared helpers -----------------------------------------------------------

def _normalize_base_url(raw: str) -> str:
    value = raw.strip()
    try:
        parts = urlsplit(value)
        if parts.port == 0 or parts.netloc.endswith(':'):
            raise ValueError
    except ValueError:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail='base_url has an invalid port') from None
    if parts.scheme not in ('http', 'https'):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail='base_url must use http or https')
    if not parts.hostname:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail='base_url must include a host')
    if parts.username or parts.password:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail='base_url must not embed credentials'
        )
    if parts.query or parts.fragment:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail='base_url must not contain a query or fragment'
        )
    return f"{parts.scheme}://{parts.netloc}{parts.path.rstrip('/')}"


def _get_owned_source(db: Session, source_id: str, user: User) -> ImportSource:
    """Sources are strictly owner-private (a credential is a personal
    Confluence identity): any non-owner -- including admins -- gets a 404,
    never a 403, so cross-user source ids are unprobeable."""
    source = db.get(ImportSource, source_id)
    if source is None or source.owner_id != user.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Import source not found')
    return source


def _visible_run_filter(user: User, db: Session | None = None):
    # Mirrors routes._visible_job_filter: a run into a knowledge space follows
    # only that space's roles (ADR 0008) -- its members see it, whoever
    # started it; readers and former members see neither the run nor the
    # titles of the documents it lists. Any other run: own + current-teammates
    # + admin-all; legacy NULL-owner runs stay admin-only.
    if user.role == UserRole.ADMIN:
        return None
    conditions = [ImportRun.owner_id == user.id]
    if user.team_ids:
        teammate_ids = select(User.id).where(User.team_id.in_(user.team_ids))
        conditions.append(ImportRun.owner_id.in_(teammate_ids))
    if db is None:
        return or_(*conditions)
    collection_id_expr = ImportRun.options['collection_id'].as_string()
    space = aliased(Collection)
    outside_any_collection = ~select(space.id).where(space.id == collection_id_expr).correlate_except(space).exists()
    member_collection_ids = select(Collection.id).where(_collection_control_filter(db, user))
    return or_(and_(outside_any_collection, or_(*conditions)), collection_id_expr.in_(member_collection_ids))


def _get_visible_run(db: Session, run_id: str, user: User) -> ImportRun:
    query = select(ImportRun).where(ImportRun.id == run_id)
    visible_filter = _visible_run_filter(user, db)
    if visible_filter is not None:
        query = query.where(visible_filter)
    run = db.scalar(query)
    if run is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Import run not found')
    return run


def _run_finished_and_owned(run: ImportRun, user: User) -> bool:
    return (settings.import_enabled
            and run.status not in (ImportRunStatus.PENDING, ImportRunStatus.RUNNING)
            and (run.owner_id == user.id or user.role == UserRole.ADMIN))


def _can_edit_run(run: ImportRun, user: User) -> bool:
    # "Edit & run again" is the Confluence wizard (/imports/new); website
    # imports are edited on their sync (PATCH /import/syncs/{id}).
    return run.kind == 'confluence' and _run_finished_and_owned(run, user)


def _can_sync_run(db: Session, run: ImportRun, user: User) -> bool:
    if run.kind not in ('confluence', 'website', 'api') or not _run_finished_and_owned(run, user) or not run.source_id:
        return False
    source = db.get(ImportSource, run.source_id)
    return source is not None and source.owner_id == run.owner_id and run.sync_id is not None


def _run_collection(db: Session, run: ImportRun) -> Collection | None:
    collection_id = (run.options if isinstance(run.options, dict) else {}).get('collection_id')
    return db.get(Collection, collection_id) if isinstance(collection_id, str) and collection_id else None


def _can_control_run(db: Session, run: ImportRun, user: User) -> bool:
    # Teammates may read a run but not control it (read != control). A run
    # into a knowledge space additionally needs member rights there at
    # request time (ADR 0008): a revoked grant ends control over its pages.
    if user.role != UserRole.ADMIN and run.owner_id != user.id:
        return False
    collection = _run_collection(db, run)
    return collection is None or _can_manage_collection(db, collection, user)


def _can_withdraw_missing(db: Session, run: ImportRun, user: User) -> bool:
    # Withdrawing documents is a member right on the space (ADR 0008), so
    # any member of the synced space may act on its findings, not only the
    # importer; a run outside any space stays with its owner or an admin.
    collection = _run_collection(db, run)
    return _can_manage_collection(db, collection, user) if collection is not None else _can_control_run(db, run, user)


def _require_run_control(db: Session, run: ImportRun, user: User) -> None:
    if not _can_control_run(db, run, user):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail='Only the run owner or an admin can do this')


def _is_stale_active(run: ImportRun, now: datetime) -> bool:
    """A healthy chunk loop touches updated_at at least once per page, so a
    'running' run whose heartbeat is older than IMPORT_STALE_RUN_SECONDS has
    lost its worker. A 'pending' run that old never had its creation message
    processed (send_task failed / message lost -- updated_at is the creation
    time until the first chunk claim) and is equally dead; without this it
    would count against the active-run cap forever."""
    if run.status not in (ImportRunStatus.PENDING, ImportRunStatus.RUNNING):
        return False
    return _aware_utc(run.updated_at) < now - timedelta(seconds=settings.import_stale_run_seconds)


def _extract_space_key(value: str) -> str | None:
    candidate = value.strip()
    if '://' in candidate:
        match = _SPACE_KEY_URL_PATTERN.search(candidate) or _SPACE_KEY_DISPLAY_PATTERN.search(candidate)
        if match is None:
            return None
        candidate = match.group(1)
    if not candidate or len(candidate) > 255 or '/' in candidate or any(ch.isspace() for ch in candidate):
        return None
    return candidate


def _source_to_response(db: Session, source: ImportSource) -> ImportSourceResponse:
    response = ImportSourceResponse.model_validate(source)
    response.has_credential = source.auth_type != ImportAuthType.NONE
    response.sync_count = db.scalar(select(func.count()).select_from(ImportSync).where(ImportSync.source_id == source.id)) or 0
    return response


def _validate_source_auth(kind: str, auth_type: ImportAuthType, auth_username: str, *, has_credential: bool) -> str:
    """The auth type must fit the connection kind (a Confluence PAT on a
    website and vice versa are refused, as are the methods neither supports:
    form logins, SSO/OAuth, Kerberos/NTLM never reach this enum). Returns the
    username to store."""
    if auth_type not in IMPORT_AUTH_TYPES_BY_KIND.get(kind, frozenset()):
        allowed = ', '.join(sorted(item.value for item in IMPORT_AUTH_TYPES_BY_KIND.get(kind, frozenset())))
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f'auth_type {auth_type.value!r} is not supported for {kind} connections (supported: {allowed})',
        )
    if auth_type == ImportAuthType.CLOUD_BASIC and not auth_username:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail='auth_username (Atlassian account email) is required for cloud_basic',
        )
    if auth_type == ImportAuthType.HTTP_BASIC and not auth_username:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail='auth_username is required for http_basic')
    if auth_type == ImportAuthType.TOKEN_LOGIN and not auth_username:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail='auth_username is required for token_login')
    if auth_type == ImportAuthType.OAUTH2_CLIENT and not auth_username:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail='auth_username (the OAuth client id) is required for oauth2_client',
        )
    if auth_type != ImportAuthType.NONE and not has_credential:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail='credential is required for this auth_type')
    if auth_type in (ImportAuthType.PAT_BEARER, ImportAuthType.BEARER, ImportAuthType.NONE, ImportAuthType.API_KEY):
        return ''
    return auth_username


# Kinds whose connection an admin may release for a private-network host.
_PRIVATE_TARGET_KINDS = ('website', 'api')


def _require_header_safe(field: str, value: str, *, latin1: bool = True) -> None:
    """API connections send username and credential in an HTTP header, a
    login body, a form or the query: control characters (CR/LF ...) are
    refused for every auth type. A value sent verbatim as a header value
    (`latin1`: bearer, api_key in a header) must also be latin-1, or
    http.client would fail the request -- and echo the value in its error.
    Refused without echoing the value."""
    if any(ord(char) < 0x20 or ord(char) == 0x7F or (latin1 and ord(char) > 0xFF) for char in value):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f'{field} contains control or non-latin-1 characters' if latin1 else f'{field} contains control characters',
        )


def _credential_in_header(auth_type: ImportAuthType, api_config: dict | None) -> bool:
    """Whether an API connection sends its credential verbatim as a header
    value (app/services/api_source.py's _auth_headers). http_basic
    base64-encodes UTF-8, token_login sends it in a JSON body or URL-encoded
    query, oauth2_client form-encodes it, an api_key in the query is
    URL-encoded."""
    if auth_type == ImportAuthType.BEARER:
        return True
    if auth_type == ImportAuthType.API_KEY:
        api_key = (api_config or {}).get('api_key') if isinstance(api_config, dict) else None
        return isinstance(api_key, dict) and api_key.get('location', 'header') == 'header'
    return False


def _validated_api_config(auth_type: ImportAuthType, config: ApiConnectionConfig | dict | None) -> dict:
    """The connection details an API source stores: present, and carrying the
    sub-configuration its auth type needs."""
    if config is None:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail='api_config is required for API connections')
    if isinstance(config, dict):
        try:
            config = ApiConnectionConfig.model_validate(config)
        except ValueError:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail='stored api_config is invalid; send a new one') from None
    required = {
        ImportAuthType.API_KEY: ('api_key', config.api_key),
        ImportAuthType.TOKEN_LOGIN: ('token_login', config.token_login),
        ImportAuthType.OAUTH2_CLIENT: ('oauth2', config.oauth2),
    }.get(auth_type)
    if required is not None and required[1] is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f'api_config.{required[0]} is required for auth_type {auth_type.value!r}',
        )
    return config.model_dump(mode='json')


def _oauth_token_url(config: dict | None) -> str | None:
    oauth2 = (config or {}).get('oauth2') if isinstance(config, dict) else None
    return oauth2.get('token_url') if isinstance(oauth2, dict) else None


def _require_private_target_admin(user: User) -> None:
    # Releasing an intranet target is an explicit, per-connection admin
    # decision (SSRF boundary) -- never something an owner grants themselves.
    if user.role != UserRole.ADMIN:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='Only an administrator can release an internal (private-network) target for a connection',
        )


def _private_hosts_for(source: ImportSource) -> frozenset[str]:
    return website.private_hosts_for(
        kind=source.kind, base_url=source.base_url, allow_private_target=source.allow_private_target,
        global_allowlist=settings.import_private_host_allowlist,
    )


def _api_client(source: ImportSource, credential: str, endpoint: ApiEndpointConfig | None = None, **overrides):
    """An ApiClient for /test and /api-preview, built exactly like the
    worker builds its own (app/workers/import_tasks.py)."""
    token_url = _oauth_token_url(source.api_config)
    return api_source.create_api_client(
        base_url=source.base_url,
        endpoint=endpoint,
        connection=source.api_config or {},
        auth_type=source.auth_type,
        auth_username=source.auth_username,
        credential=credential,
        allowed_private_hosts=_private_hosts_for(source),
        token_private_hosts=api_source.oauth_private_hosts(
            token_url=token_url, base_url=source.base_url, allow_private_target=source.allow_private_target,
            global_allowlist=settings.import_private_host_allowlist,
        ) if token_url else frozenset(),
        timeout=float(settings.import_fetch_timeout_seconds),
        max_response_bytes=settings.import_fetch_max_bytes,
        max_attachment_bytes=settings.import_attachment_max_bytes,
        connection_name=source.name,
        **overrides,
    )


def _api_scope_value(api: ApiEndpointConfig) -> str:
    """The stored scope of an API import: '<METHOD> <path> #<hash>', the hash
    over the canonical list request (method, path, query, body and extra
    headers such as Accept-Language). Distinct filters are distinct imports;
    an identical request upserts the same one. The hash is always kept, the
    readable part shortened if needed."""
    request = api.list.request
    identity = {'method': request.method, 'path': request.path, 'query': request.query, 'body': request.body}
    if request.headers:
        # Only when present, so requests without headers keep their hash.
        # Header names are case-insensitive.
        identity['headers'] = {name.lower(): value for name, value in request.headers.items()}
    canonical = json.dumps(identity, sort_keys=True, separators=(',', ':'))
    digest = hashlib.sha256(canonical.encode('utf-8')).hexdigest()[:12]
    return f'{f"{request.method} {request.path}"[:512 - 14]} #{digest}'


def _claim_test_slot(db: Session, source: ImportSource) -> None:
    """DB-backed cooldown: anchored on last_test_at (set by EVERY attempt), so
    the outbound-probe floor holds even when the Redis rate limiter fails
    open during an outage. Claimed with a single guarded UPDATE (not
    read-check-then-write) so N parallel requests can never all pass the
    check before any of them commits -- exactly one claims the slot. Shared
    by /test and /api-preview."""
    now = datetime.now(timezone.utc)
    cooldown_cutoff = now - timedelta(seconds=settings.import_test_cooldown_seconds)
    claimed = db.execute(
        update(ImportSource)
        .where(ImportSource.id == source.id)
        .where(or_(ImportSource.last_test_at.is_(None), ImportSource.last_test_at < cooldown_cutoff))
        .values(last_test_at=now),
        # The ORM 'evaluate' synchronizer cannot compare the naive datetime
        # on the loaded `source` against the aware cutoff (sqlite); the row
        # is re-read after commit anyway.
        execution_options={'synchronize_session': False},
    )
    db.commit()
    if not claimed.rowcount:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail='Connection was tested too recently; wait a few seconds and try again',
        )


# --- Sources ------------------------------------------------------------------

@router.post('/sources', response_model=ImportSourceResponse, status_code=status.HTTP_201_CREATED)
def create_import_source(
    request: Request,
    payload: ImportSourceCreateRequest,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> ImportSourceResponse:
    enforce_rate_limit(request)

    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail='name is required')
    credential = payload.credential
    api_config = None
    if payload.kind == 'api':
        credential = credential.strip()
        api_config = _validated_api_config(payload.auth_type, payload.api_config)
        _require_header_safe('credential', credential, latin1=_credential_in_header(payload.auth_type, api_config))
        # Never a verbatim header value (base64, JSON body, form or query).
        _require_header_safe('auth_username', payload.auth_username.strip(), latin1=False)
    elif payload.api_config is not None:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail='api_config applies to API connections only')
    auth_username = _validate_source_auth(
        payload.kind, payload.auth_type, payload.auth_username.strip(), has_credential=bool(credential),
    )
    if payload.allow_private_target:
        if payload.kind not in _PRIVATE_TARGET_KINDS:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail='allow_private_target applies to website and API connections only',
            )
        _require_private_target_admin(user)

    source = ImportSource(
        owner_id=user.id,
        name=name,
        kind=payload.kind,
        allow_private_target=bool(payload.allow_private_target),
        base_url=_normalize_base_url(payload.base_url),
        auth_type=payload.auth_type,
        auth_username=auth_username,
        # Write-only from here on: encrypted at rest, never logged, never in
        # any response schema. An empty credential (auth 'none') is stored
        # encrypted too, so the column stays uniform.
        credential_encrypted=security.encrypt_import_credential(credential or ''),
        api_config=api_config,
    )
    db.add(source)
    db.commit()
    return _source_to_response(db, source)


@router.get('/sources', response_model=ImportSourceListResponse)
def list_import_sources(
    db: Session = Depends(get_db), user: User = Depends(get_current_user)
) -> ImportSourceListResponse:
    sources = db.scalars(
        select(ImportSource).where(ImportSource.owner_id == user.id).order_by(ImportSource.created_at.desc())
    ).all()
    return ImportSourceListResponse(items=[_source_to_response(db, source) for source in sources])


@router.patch('/sources/{source_id}', response_model=ImportSourceResponse)
def update_import_source(
    source_id: str,
    payload: ImportSourceUpdateRequest,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> ImportSourceResponse:
    enforce_rate_limit(request)
    source = _get_owned_source(db, source_id, user)

    connection_changed = False
    # The stored credential was issued for the current base URL / OAuth
    # token URL: it never follows a retargeted connection on its own.
    target_changed = False
    if payload.name is not None:
        name = payload.name.strip()
        if not name:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail='name cannot be empty')
        source.name = name
    if payload.base_url is not None:
        new_base_url = _normalize_base_url(payload.base_url)
        if new_base_url != source.base_url:
            # The private-target release is bound to the host an admin
            # looked at: a changed base URL drops it unless an admin makes
            # the change (retargeting the exemption is never an owner's call).
            if source.allow_private_target and user.role != UserRole.ADMIN:
                source.allow_private_target = False
            source.base_url = new_base_url
            connection_changed = True
            target_changed = True
    if payload.auth_type is not None and payload.auth_type != source.auth_type:
        source.auth_type = payload.auth_type
        connection_changed = True
    if payload.auth_username is not None:
        source.auth_username = payload.auth_username.strip()
        if source.kind == 'api':
            _require_header_safe('auth_username', source.auth_username, latin1=False)
    credential = payload.credential
    if credential and source.kind == 'api':
        credential = credential.strip()
        # The latin-1 rule depends on the final auth type and api_config:
        # checked below, once both are known.
        _require_header_safe('credential', credential, latin1=False)
    scheme_changed = payload.auth_type is not None or payload.api_config is not None
    # Write-only update contract: omitted or empty credential keeps the
    # stored one.
    if credential:
        source.credential_encrypted = security.encrypt_import_credential(credential)
        connection_changed = True
    elif payload.auth_type is not None and payload.auth_type == ImportAuthType.NONE:
        source.credential_encrypted = security.encrypt_import_credential('')
    if source.kind == 'api':
        # Re-validated on every update: a changed auth type needs its own
        # sub-configuration even when api_config itself is not sent.
        new_config = _validated_api_config(
            source.auth_type, payload.api_config if payload.api_config is not None else source.api_config,
        )
        if _credential_in_header(source.auth_type, new_config):
            if credential:
                _require_header_safe('credential', credential)
            elif scheme_changed:
                # Switched to a header-borne scheme with the stored
                # credential (an undecryptable one is reported by /test).
                try:
                    stored = security.decrypt_import_credential(source.credential_encrypted)
                except ValueError:
                    stored = ''
                _require_header_safe('credential', stored)
        if new_config != source.api_config:
            # Like a changed base URL: the private-target release does not
            # follow a retargeted OAuth token URL unless an admin makes the
            # change.
            token_url_changed = _oauth_token_url(new_config) != _oauth_token_url(source.api_config)
            if token_url_changed and source.allow_private_target and user.role != UserRole.ADMIN:
                source.allow_private_target = False
            target_changed = target_changed or token_url_changed
            source.api_config = new_config
            connection_changed = True
    elif payload.api_config is not None:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail='api_config applies to API connections only')
    if payload.allow_private_target is not None and payload.allow_private_target != source.allow_private_target:
        if source.kind not in _PRIVATE_TARGET_KINDS:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail='allow_private_target applies to website and API connections only',
            )
        _require_private_target_admin(user)
        source.allow_private_target = payload.allow_private_target
        connection_changed = True
    if target_changed and not credential:
        # Neither carried over silently nor cleared silently: the caller
        # re-enters it (an undecryptable stored one counts as present).
        try:
            stored_credential = security.decrypt_import_credential(source.credential_encrypted)
        except ValueError:
            stored_credential = 'undecryptable'
        if stored_credential:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail='credential must be entered again when the base URL or OAuth token URL changes',
            )

    # A credentialed scheme needs a credential on file: the one just sent,
    # or the stored one (an undecryptable stored one still counts as
    # present here -- /test is where that problem is reported).
    if credential or payload.auth_type is None:
        has_credential = True  # unchanged scheme keeps whatever is on file; a rename never decrypts
    else:
        try:
            has_credential = bool(security.decrypt_import_credential(source.credential_encrypted))
        except ValueError:
            has_credential = True
    source.auth_username = _validate_source_auth(source.kind, source.auth_type, source.auth_username, has_credential=has_credential)

    if connection_changed:
        # A changed URL/auth invalidates the previous detection result until
        # the next successful /test.
        source.server_kind = ''
        source.api_base_path = ''
        source.last_validated_at = None

    db.commit()
    return _source_to_response(db, source)


@router.delete('/sources/{source_id}')
def delete_import_source(
    source_id: str,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, str]:
    enforce_rate_limit(request)
    source = _get_owned_source(db, source_id, user)
    if db.scalar(select(ImportRun.id).where(
        ImportRun.source_id == source.id, ImportRun.status.in_([ImportRunStatus.PENDING, ImportRunStatus.RUNNING])
    ).limit(1)):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail='An import of this connection is running; cancel it or wait for it to finish',
        )
    # Runs keep their history: the ORM relationship nulls import_runs.source_id
    # on flush (sqlite never enables PRAGMA foreign_keys, so the DB-level
    # SET NULL cannot be relied on).
    db.delete(source)
    db.commit()
    return {'status': 'deleted'}


@router.post('/sources/{source_id}/test', response_model=ImportSourceTestResponse)
def test_import_source(
    source_id: str,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> ImportSourceTestResponse:
    enforce_rate_limit(request)
    source = _get_owned_source(db, source_id, user)
    _claim_test_slot(db, source)

    try:
        credential = security.decrypt_import_credential(source.credential_encrypted)
    except ValueError:
        return ImportSourceTestResponse(
            ok=False,
            detail='Stored credential can no longer be decrypted (SECRET_KEY changed?); the credential must be re-entered',
            server_kind=None,
        )

    _acquire_probe_slot()
    try:
        if source.kind == 'api':
            ok, detail, code = _api_client(source, credential).test_connection()
            if not ok:
                return ImportSourceTestResponse(ok=False, detail=detail, server_kind=None, code=code)
            source.server_kind = 'api'
            source.api_base_path = ''
            source.last_validated_at = datetime.now(timezone.utc)
            db.commit()
            return ImportSourceTestResponse(ok=True, detail=detail, server_kind='api')
        if source.kind == 'website':
            ok, detail, code = website.probe(
                source.base_url,
                auth_type=source.auth_type,
                auth_username=source.auth_username,
                credential=credential,
                allowed_private_hosts=_private_hosts_for(source),
                timeout=float(settings.import_fetch_timeout_seconds),
                max_bytes=settings.import_fetch_max_bytes,
            )
            if not ok:
                return ImportSourceTestResponse(ok=False, detail=detail, server_kind=None, code=code)
            source.server_kind = 'website'
            source.api_base_path = ''
            source.last_validated_at = datetime.now(timezone.utc)
            db.commit()
            return ImportSourceTestResponse(ok=True, detail=detail, server_kind='website')
        server_kind, api_base_path = detect_server_kind(
            source.base_url,
            auth_type=source.auth_type,
            auth_username=source.auth_username,
            credential=credential,
            allowed_private_hosts=frozenset(settings.import_private_host_allowlist),
            timeout=float(settings.import_fetch_timeout_seconds),
            max_bytes=settings.import_fetch_max_bytes,
        )
    except ConfluenceError as exc:
        # ConfluenceError messages carry URLs/statuses, never headers or the
        # credential.
        return ImportSourceTestResponse(
            ok=False,
            detail=str(exc),
            server_kind=None,
            code=PRIVATE_TARGET_BLOCKED if exc.blocked_target else None,
        )
    finally:
        _probe_semaphore.release()

    source.server_kind = server_kind
    source.api_base_path = api_base_path
    source.last_validated_at = datetime.now(timezone.utc)
    db.commit()
    label = 'Confluence Cloud' if server_kind == 'cloud' else 'Confluence Server/Data Center'
    return ImportSourceTestResponse(ok=True, detail=f'Connected ({label})', server_kind=server_kind)


# Preview limits: one list page of at most 10 items, 3 records, 6 outbound
# requests (login included) and a 45 s overall deadline.
_PREVIEW_PAGE_SIZE = 10
_PREVIEW_RECORDS = 3
_PREVIEW_REQUEST_BUDGET = 6
_PREVIEW_DEADLINE_SECONDS = 45.0


@router.post('/sources/{source_id}/api-preview', response_model=ApiPreviewResponse)
def preview_api_source(
    source_id: str,
    payload: ApiPreviewRequest,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> ApiPreviewResponse:
    """Dry run of an API import configuration against the connection: the
    first list page plus detail and conversion of the first records, with no
    attachment calls. Never writes jobs; failures are ok=false (HTTP 200),
    like /test. Shares /test's cooldown and probe semaphore."""
    enforce_rate_limit(request)
    source = _get_owned_source(db, source_id, user)
    if source.kind != 'api':
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='Preview is only available for API connections')
    try:
        connection = ApiConnectionConfig.model_validate(source.api_config or {})
    except ValueError:  # pydantic's ValidationError
        return ApiPreviewResponse(ok=False, detail='Stored api_config of the connection is invalid; save the connection again')
    conflict = api_source.conflicting_auth_name(payload.api, connection, source.auth_type)
    if conflict is not None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f'{conflict!r} is the connection\'s own credential name and cannot be set in the import configuration',
        )
    _claim_test_slot(db, source)
    try:
        credential = security.decrypt_import_credential(source.credential_encrypted)
    except ValueError:
        return ApiPreviewResponse(
            ok=False, detail='Stored credential can no longer be decrypted (SECRET_KEY changed?); the credential must be re-entered',
        )
    _acquire_probe_slot()
    try:
        try:
            client = _api_client(
                source, credential, payload.api,
                request_budget=_PREVIEW_REQUEST_BUDGET,
                deadline=time.monotonic() + _PREVIEW_DEADLINE_SECONDS,
                list_page_size_cap=_PREVIEW_PAGE_SIZE,
            )
        except ConfluenceError as exc:
            return ApiPreviewResponse(ok=False, detail=str(exc))
        result = api_source.run_preview(client, max_records=_PREVIEW_RECORDS)
    finally:
        _probe_semaphore.release()
    return ApiPreviewResponse.model_validate(result)


@router.get('/api-presets', response_model=ApiPresetListResponse)
def list_api_presets(user: User = Depends(get_current_user)) -> ApiPresetListResponse:
    """Static preset data for API connections (app/services/api_presets.py)."""
    return ApiPresetListResponse(items=[ApiPresetResponse.model_validate(item) for item in api_presets.list_presets()])


# --- Runs ---------------------------------------------------------------------

def _resolve_page_by_title_via_source(source: ImportSource, space_key: str, title: str) -> str:
    """Resolve a title-only page link (/display/SPACEKEY/Title,
    viewpage.action?spaceKey=&title=) to a numeric page id at run-creation
    time, using the same create_client factory the worker uses to build its
    client (app/workers/import_tasks.py) -- creation otherwise makes no
    outbound requests, but a title-only scope has no id to seed the frontier
    with until one is looked up. Any failure (undecryptable credential,
    space/page not found, network/auth error) becomes a 422 with the
    ConfluenceError's message -- never a 500."""
    try:
        credential = security.decrypt_import_credential(source.credential_encrypted)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail='Stored credential can no longer be decrypted (SECRET_KEY changed?); re-enter it on the source',
        ) from None
    _acquire_probe_slot()
    try:
        client = create_client(
            base_url=source.base_url,
            server_kind=source.server_kind,
            auth_type=source.auth_type,
            auth_username=source.auth_username,
            credential=credential,
            allowed_private_hosts=frozenset(settings.import_private_host_allowlist),
            timeout=float(settings.import_fetch_timeout_seconds),
            max_response_bytes=settings.import_fetch_max_bytes,
        )
        return client.resolve_page_by_title(space_key, title)
    except ConfluenceError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    finally:
        _probe_semaphore.release()


def _require_tested_source(source: ImportSource) -> None:
    if not source.server_kind:
        # The worker selects the v1/v2 client by the persisted server_kind, so
        # a run can only start against a source that passed /test.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail='Source connection has not been tested successfully yet; test the connection first',
        )


def _validated_run_options(
    db: Session, user: User, requested: ImportRunOptions, *, source_kind: str = 'confluence', stored_webhook_connection_id: str | None = None,
) -> tuple[Collection | None, dict]:
    """Validate and normalise run options -- shared by POST /runs and
    PATCH /syncs/{id}. Returns the target collection and the options dict
    stored on runs (collection_* included)."""
    # Raises 422 only for an unknown/disabled 'vl:<connection_id>' selection
    # (see resolve_profile_selection); a bad *static* ocr_profile_id stays
    # un-validated here, same as upload/collections-start. Fails fast,
    # before any run-cap bookkeeping below.
    if requested.ocr_profile_id:
        resolve_profile_selection(db, requested.ocr_profile_id)

    # Same 422 semantics as routes.py's helper (unknown/foreign/disabled ->
    # 422 'Unknown webhook connection' / 'Webhook connection is disabled',
    # never a 404 -- see _validated_webhook_connection's docstring).
    # Imported from app.api.routes rather than reimplemented here: no
    # circular import, this module already imports several helpers from
    # that one.
    if requested.webhook_connection_id and requested.webhook_connection_id != stored_webhook_connection_id:
        _validated_webhook_connection(db, user, requested.webhook_connection_id)

    # options.api is the whole import configuration of an API source and
    # meaningless for any other kind.
    if source_kind == 'api' and requested.api is None:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail='options.api is required for API connections')
    if source_kind != 'api' and requested.api is not None:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail='options.api applies to API connections only')

    collection = None
    if requested.collection_id is not None:
        collection = db.get(Collection, requested.collection_id.strip())
        if collection is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Collection not found')
        # Visibility and control are deliberately separate: a teammate may
        # read a collection, but only its owner or an admin may write into it.
        _require_visible_collection(db, collection, user)
        _require_collection_control(db, collection, user)

    # Server-side clamps: client values can lower the caps, never raise them.
    max_pages = min(requested.max_pages or settings.import_max_pages, settings.import_max_pages)
    if requested.max_depth is None:
        max_depth = settings.import_max_depth
    else:
        max_depth = min(requested.max_depth, settings.import_max_depth)

    options = {
        'max_pages': max_pages,
        'max_depth': max_depth,
        'collection_id': collection.id if collection is not None else None,
        'collection_slug': collection.slug if collection is not None else None,
        'collection_name': collection.name if collection is not None else None,
        # Linked documents are opt-in for websites: left out, a website
        # import follows none (Confluence keeps its attachments-on default).
        # API imports follow their own attachments switch.
        'include_attachments': (
            requested.api.attachments.enabled if source_kind == 'api'
            else requested.include_attachments if source_kind != 'website' or 'include_attachments' in requested.model_fields_set
            else False
        ),
        'ocr_attachments': requested.ocr_attachments,
        'ocr_profile_id': requested.ocr_profile_id,
        'folder': _sanitize_storage_path(requested.folder),
        'subfolder': _sanitize_storage_path(requested.subfolder),
        'tags': _parse_tags(','.join(requested.tags)),
        'email': requested.email.strip(),
        'path_tags': requested.path_tags,
        'auto_release': requested.auto_release,
        'webhook_connection_id': requested.webhook_connection_id,
        'crawl_scope': requested.crawl_scope,
        'legal_source': requested.legal_source,
        'catalog_entry_id': None,
    }
    if requested.catalog_entry_id:
        # A reference to the template only: an entry deleted since (a sync
        # PATCH echoes the stored options) simply no longer resolves.
        entry = db.get(SourceCatalogEntry, requested.catalog_entry_id.strip())
        options['catalog_entry_id'] = entry.id if entry is not None else None
    if source_kind == 'api':
        # Nothing secret in it by construction (ApiEndpointConfig refuses
        # secret-looking names); stored as sent.
        options['api'] = requested.api.model_dump(mode='json')
    return collection, options


def _require_api_identity_free(
    db: Session, source_id: str, collection_id: str | None, scope_value: str, options: dict | None,
) -> None:
    """API imports of one connection and knowledge space share the record
    state per record id: they may differ in their list request only, not in
    how a record is read and versioned (import_tasks.api_record_identity).
    `options` are the run/sync options ('api', 'include_attachments')."""
    # Imported lazily: the API process otherwise never loads the worker.
    from app.workers.import_tasks import api_identity_conflict_message, conflicting_api_sync

    conflict = conflicting_api_sync(
        db, source_id=source_id, collection_id=collection_id, scope_value=scope_value, options=options or {},
    )
    if conflict is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=api_identity_conflict_message(conflict))


def _require_api_names_free(source: ImportSource, api: ApiEndpointConfig | None) -> None:
    """At run time: options.api must not set the connection's own api-key
    or token header name (it would shadow -- or leak -- the credential)."""
    if api is None or source.kind != 'api':
        return
    try:
        connection = ApiConnectionConfig.model_validate(source.api_config or {})
    except ValueError:
        return  # reported by /test and the worker
    conflict = api_source.conflicting_auth_name(api, connection, source.auth_type)
    if conflict is not None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f'{conflict!r} is the connection\'s own credential name and cannot be set in the import configuration',
        )


# Which scope types each connection kind accepts.
_SCOPE_TYPES_BY_KIND: dict[str, tuple[str, ...]] = {
    'confluence': ('space', 'page'),
    'website': ('url',),
    'api': ('api',),
}


def _website_start_url(source: ImportSource, raw: str) -> str:
    """The start page of a website import: a normalized http(s) URL on the
    connection's own host (the credential and the private-target release
    are bound to that host; a run never crawls another)."""
    start_url = website.normalize_page_url(raw)
    if start_url is None or len(start_url) > website.MAX_START_URL_CHARS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail='scope.value must be an http(s) page address of at most 512 characters',
        )
    # Same scheme, host and port: that origin is what the credential and
    # the private-target release are bound to.
    if not website.same_origin(start_url, source.base_url):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f'The start page must be on the connection\'s origin ({source.base_url})',
        )
    return start_url


def _clamped_interval(interval_seconds: int | None, kind: str = 'confluence') -> int:
    # A client value can only raise the interval, never lower it below the
    # configured floor (clamp-never-widen, like max_pages/max_depth). API
    # sources have a higher floor (a full enumeration per run).
    floor = settings.confluence_refresh_min_interval_seconds
    if kind == 'api':
        floor = max(floor, settings.import_api_min_interval_seconds)
    return max(interval_seconds or floor, floor)


def _upsert_sync(
    db: Session, source: ImportSource, user: User, scope_type: str, scope_value: str,
    collection: Collection | None, options: dict, schedule: ImportSyncSchedule | None,
) -> ImportSync:
    """The import configuration of (source, scope, space): created on first
    use, otherwise its options follow this run (an edit via the wizard).
    The schedule changes only when the request carries one."""
    collection_id = collection.id if collection is not None else None
    sync = db.scalar(select(ImportSync).where(
        ImportSync.source_id == source.id,
        ImportSync.scope_type == scope_type,
        ImportSync.scope_value == scope_value,
        ImportSync.collection_id.is_(None) if collection_id is None else ImportSync.collection_id == collection_id,
    ))
    if sync is None:
        sync = ImportSync(
            source_id=source.id, owner_id=user.id, scope_type=scope_type, scope_value=scope_value,
            collection_id=collection_id,
        )
        db.add(sync)
    sync.options = sync_options(options)
    if schedule is not None:
        sync.enabled = schedule.enabled
        if schedule.interval_seconds is not None or schedule.enabled:
            sync.interval_seconds = _clamped_interval(schedule.interval_seconds or sync.interval_seconds, source.kind)
    db.flush()
    return sync


@router.post('/runs', response_model=ImportRunResponse, status_code=status.HTTP_201_CREATED)
def create_import_run(
    request: Request,
    payload: ImportRunCreateRequest,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> ImportRunResponse:
    enforce_rate_limit(request)
    # Owner check via the source helper: importing with a teammate's stored
    # credential is forbidden, and non-owned ids 404.
    source = _get_owned_source(db, payload.source_id, user)
    _require_tested_source(source)

    collection, options = _validated_run_options(db, user, payload.options, source_kind=source.kind)
    _require_api_names_free(source, payload.options.api)

    if payload.scope.type not in _SCOPE_TYPES_BY_KIND.get(source.kind, ()):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail='scope.type must be "page" or "space" for Confluence, "url" for a website and "api" for an API connection',
        )
    if payload.scope.type == 'api':
        # Always derived from the list request, whatever label the client sent.
        scope_value = _api_scope_value(payload.options.api)
        _require_api_identity_free(db, source.id, collection.id if collection is not None else None, scope_value, options)
    elif payload.scope.type == 'url':
        scope_value = _website_start_url(source, payload.scope.value)
    elif payload.scope.type == 'page':
        scope_value = extract_page_id(payload.scope.value)
        if scope_value is None:
            # No numeric id in the value -- try the title-only /display and
            # viewpage.action?spaceKey=&title= forms, resolved against the
            # source's own API right here (see
            # _resolve_page_by_title_via_source). A source that isn't cloud
            # or datacenter can't reach this: server_kind is required above.
            display_parts = _extract_display_parts(payload.scope.value)
            if display_parts is None:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail='scope.value must be a numeric page id or a Confluence page URL containing one',
                )
            space_key, title = display_parts
            # Outbound HTTP: end the read transaction first so neither a row
            # lock nor a pool connection waits on the network.
            db.commit()
            scope_value = _resolve_page_by_title_via_source(source, space_key, title)
    else:
        scope_value = _extract_space_key(payload.scope.value)
        if scope_value is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail='scope.value must be a space key or a Confluence space URL containing one',
            )

    # Serialise run creation per source from here on (the checks and inserts
    # below) -- taken only now, never across the title lookup above. The
    # refresh re-reads the row, so re-check what may have changed meanwhile.
    db.refresh(source, with_for_update=True)
    _require_tested_source(source)

    now = datetime.now(timezone.utc)
    # Active-run cap. A wedged (worker-lost) 'running'/'pending' run still
    # counts: the stale-run reaper (app/workers/tasks.py's
    # reap_stale_import_runs, every publication tick and at worker start)
    # resumes it from its persisted frontier within about
    # import_stale_run_seconds, and two runs of one owner must never crawl
    # the same space at once. Cancelling it (POST /runs/{id}/cancel, which
    # force-terminates a stale run) frees the slot immediately.
    active_count = db.scalar(
        select(func.count()).select_from(ImportRun).where(
            ImportRun.owner_id == user.id,
            ImportRun.status.in_([ImportRunStatus.PENDING, ImportRunStatus.RUNNING]),
        )
    )
    if active_count >= settings.import_max_active_runs_per_user:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail='An import run is already active; wait for it to finish or cancel it first',
        )

    sync = _upsert_sync(db, source, user, payload.scope.type, scope_value, collection, options, payload.sync)
    # Page/url scope seeds the frontier directly; space scope leaves it
    # empty -- run creation makes no outbound requests, so the worker
    # resolves the space homepage (resolve_space_root) on its first chunk
    # when the frontier is empty and nothing has been discovered yet. An
    # API scope starts empty too: the worker enumerates the list endpoint.
    frontier = [[scope_value, 0]] if payload.scope.type in ('page', 'url') else []
    run = ImportRun(
        source_id=source.id,
        sync_id=sync.id,
        owner_id=user.id,
        kind=source.kind,
        scope_type=payload.scope.type,
        scope_value=scope_value,
        options=options,
        state={'frontier': frontier, 'visited': {}, 'errors': []},
    )
    db.add(run)
    db.commit()

    # TOCTOU recheck: two parallel creates can each count zero active runs
    # above and both insert. After committing, only the first `cap` active
    # runs in (created_at, id) order survive; a run outside that window is
    # removed again. Because each racer's recheck runs after its own commit,
    # at least one of any two racers sees both rows here -- the cap holds
    # without DB-level locking, and the task is only enqueued for survivors.
    surviving_ids = db.scalars(
        select(ImportRun.id)
        .where(
            ImportRun.owner_id == user.id,
            ImportRun.status.in_([ImportRunStatus.PENDING, ImportRunStatus.RUNNING]),
        )
        .order_by(ImportRun.created_at.asc(), ImportRun.id.asc())
        .limit(settings.import_max_active_runs_per_user)
    ).all()
    if run.id not in surviving_ids:
        db.delete(run)
        db.flush()
        if not db.scalar(select(func.count()).select_from(ImportRun).where(ImportRun.sync_id == sync.id)):
            db.delete(sync)  # created for this refused run only
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail='An import run is already active; wait for it to finish or cancel it first',
        )

    celery_app.send_task(IMPORT_TASK_NAME, args=[run.id, 0])
    return ImportRunResponse.model_validate(run)


@router.get('/runs', response_model=ImportRunListResponse)
def list_import_runs(
    active: bool = False,
    offset: int = Query(0, ge=0),
    limit: int = Query(200, ge=1, le=500),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> ImportRunListResponse:
    # `active=true` limits the list to runs still pending/running (the
    # sidebar's activity poll); the full history grows without bound.
    conditions = []
    if active:
        conditions.append(ImportRun.status.in_([ImportRunStatus.PENDING, ImportRunStatus.RUNNING]))
    visible_filter = _visible_run_filter(user, db)
    if visible_filter is not None:
        conditions.append(visible_filter)
    rows = db.execute(
        select(ImportRun, func.coalesce(func.json_array_length(ImportRun.state['missing_pages']), 0))
        .where(*conditions)
        .order_by(ImportRun.created_at.desc(), ImportRun.id.desc())
        .offset(offset).limit(limit)
        .options(defer(ImportRun.state), defer(ImportRun.options))
    ).all()
    return ImportRunListResponse(
        items=[ImportRunResponse.model_validate(run).model_copy(update={
            'can_sync': _can_sync_run(db, run, user),
            'can_edit': _can_edit_run(run, user),
            'missing_page_count': missing_page_count,
        }) for run, missing_page_count in rows],
        total=db.scalar(select(func.count()).select_from(ImportRun).where(*conditions)) or 0,
    )


@router.get('/runs/{run_id}', response_model=ImportRunDetailResponse)
def get_import_run(
    run_id: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)
) -> ImportRunDetailResponse:
    run = _get_visible_run(db, run_id, user)

    jobs = db.scalars(
        select(Job)
        .where(Job.import_run_id == run.id)
        .order_by(Job.created_at.asc())
        .options(*_JOB_BLOB_DEFER_OPTIONS)
    ).all()

    state = run.state if isinstance(run.state, dict) else {}
    raw_errors = state.get('errors') if isinstance(state.get('errors'), list) else []
    errors = [
        ImportRunError(
            page_id=str(entry.get('page_id', '')),
            title=str(entry.get('title') or ''),
            error=str(entry.get('error', '')),
        )
        for entry in raw_errors
        if isinstance(entry, dict)
    ]

    base = ImportRunResponse.model_validate(run)
    base.can_sync = _can_sync_run(db, run, user)
    base.can_edit = _can_edit_run(run, user)
    base.missing_page_count = len(state.get('missing_pages') or [])
    stored_options = run.options if isinstance(run.options, dict) else {}
    missing_pages = [dict(entry) for entry in state.get('missing_pages') or []]
    for entry in missing_pages:
        withdrawal_ids = entry.get('withdrawal_job_ids') or []
        if withdrawal_ids:
            withdrawals = db.scalars(select(KnowledgeWithdrawal).where(KnowledgeWithdrawal.job_id.in_(withdrawal_ids))).all()
            entry['withdrawal_status'] = 'sent' if len(withdrawals) == len(withdrawal_ids) and all(item.status == 'sent' for item in withdrawals) else 'pending'
            entry['withdrawal_error'] = next((item.error_message for item in withdrawals if item.error_message), None)
    return ImportRunDetailResponse(
        **base.model_dump(),
        missing_pages=missing_pages,
        can_remove_missing=_can_withdraw_missing(db, run, user) and run.status == ImportRunStatus.FINISHED,
        source_id=run.source_id,
        # Extra keys in the stored dict (e.g. is_refresh) are ignored here.
        options=ImportRunOptions.model_validate(stored_options),
        current_page_title=run.current_page_title,
        error_message=run.error_message,
        cancel_requested=run.cancel_requested,
        errors=errors,
        jobs=[ImportRunJobSummary(id=job.id, title=job.original_filename, status=job.status) for job in jobs],
        # SH-04: reuses the `jobs` query above, no extra DB round-trip.
        pending_attachment_jobs=sum(1 for job in jobs if job.status == JobStatus.PENDING),
    )


def _start_sync(db: Session, sync: ImportSync) -> ImportRun:
    from app.workers.refresh_tasks import start_sync_run

    if sync.scope_type == 'api':
        # Syncs saved before this check existed (the worker refuses such a
        # run too, for the scheduler).
        _require_api_identity_free(
            db, sync.source_id, sync.collection_id, sync.scope_value, sync.options if isinstance(sync.options, dict) else {},
        )
    try:
        run = start_sync_run(db, sync)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except Exception:
        raise HTTPException(status_code=503, detail='Sync could not be queued; please retry') from None
    if run is None:
        raise HTTPException(status_code=409, detail='A synchronization is already running for this source')
    return run


@router.post('/runs/{run_id}/sync', response_model=ImportRunResponse, status_code=202)
def sync_import_run(
    run_id: str, request: Request, db: Session = Depends(get_db), user: User = Depends(get_current_user),
) -> ImportRunResponse:
    """"Sync now" from a run: starts a run of that run's import configuration.

    The run owner or an admin may do this. For admins it is the deliberate
    exception to the owner-private rule for sources and syncs: an admin may
    re-run a configuration the owner set up (it exposes no credential and the
    scheduler runs it anyway), but cannot view or edit it (those lookups 404).
    """
    enforce_rate_limit(request)
    template = _get_visible_run(db, run_id, user)
    _require_run_control(db, template, user)
    if template.kind not in ('confluence', 'website', 'api') or template.status in (ImportRunStatus.PENDING, ImportRunStatus.RUNNING):
        raise HTTPException(status_code=409, detail='Only completed import runs can be synchronized')
    source = db.get(ImportSource, template.source_id) if template.source_id else None
    if source is None or source.owner_id != template.owner_id:
        raise HTTPException(status_code=404, detail='Import source not found')
    sync = db.get(ImportSync, template.sync_id) if template.sync_id else None
    if sync is None:
        raise HTTPException(status_code=409, detail='This run no longer belongs to an import configuration')
    return ImportRunResponse.model_validate(_start_sync(db, sync))


# --- Import configurations (syncs) ------------------------------------------------

def _get_owned_sync(db: Session, sync_id: str, user: User) -> ImportSync:
    """Same owner-private rule as sources: a sync runs on its owner's
    stored Confluence credential, so only the source owner sees and
    controls it (non-owned ids 404, admins included)."""
    sync = db.get(ImportSync, sync_id)
    if sync is None or sync.source is None or sync.source.owner_id != user.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Import configuration not found')
    return sync


def _sync_to_response(db: Session, sync: ImportSync) -> ImportSyncResponse:
    from app.workers.refresh_tasks import next_refresh_at

    collection = db.get(Collection, sync.collection_id) if sync.collection_id else None
    last_run = db.scalar(
        select(ImportRun).where(ImportRun.sync_id == sync.id).order_by(ImportRun.created_at.desc(), ImportRun.id.desc()).limit(1)
    )
    options = dict(sync.options) if isinstance(sync.options, dict) else {}
    options['collection_id'] = sync.collection_id
    return ImportSyncResponse(
        id=sync.id,
        source_id=sync.source_id,
        source_name=sync.source.name if sync.source is not None else '',
        source_kind=sync.source.kind if sync.source is not None else 'confluence',
        scope_type=sync.scope_type,
        scope_value=sync.scope_value,
        root_page_title=sync.root_page_title,
        collection_id=sync.collection_id,
        collection_name=collection.name if collection is not None else None,
        options=ImportRunOptions.model_validate(options),
        enabled=sync.enabled,
        interval_seconds=sync.interval_seconds,
        last_success_at=sync.last_success_at,
        last_error=sync.last_error,
        next_refresh_at=next_refresh_at(sync),
        last_run=ImportSyncLastRun(
            id=last_run.id,
            status=last_run.status,
            is_refresh=bool((last_run.options or {}).get('is_refresh')),
            created_at=last_run.created_at,
            finished_at=last_run.finished_at,
            pages_imported=last_run.pages_imported,
            pages_failed=last_run.pages_failed,
        ) if last_run is not None else None,
        created_at=sync.created_at,
    )


@router.get('/syncs', response_model=ImportSyncListResponse)
def list_import_syncs(
    source_id: str | None = None, db: Session = Depends(get_db), user: User = Depends(get_current_user),
) -> ImportSyncListResponse:
    query = (
        select(ImportSync)
        .join(ImportSource, ImportSource.id == ImportSync.source_id)
        .where(ImportSource.owner_id == user.id)
        .order_by(ImportSync.created_at.asc(), ImportSync.id.asc())
    )
    if source_id:
        query = query.where(ImportSync.source_id == source_id)
    return ImportSyncListResponse(items=[_sync_to_response(db, sync) for sync in db.scalars(query).all()])


@router.get('/syncs/{sync_id}', response_model=ImportSyncResponse)
def get_import_sync(sync_id: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)) -> ImportSyncResponse:
    return _sync_to_response(db, _get_owned_sync(db, sync_id, user))


@router.patch('/syncs/{sync_id}', response_model=ImportSyncResponse)
def update_import_sync(
    sync_id: str,
    payload: ImportSyncUpdateRequest,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> ImportSyncResponse:
    enforce_rate_limit(request)
    sync = _get_owned_sync(db, sync_id, user)
    if payload.options is not None:
        requested_collection = (payload.options.collection_id or '').strip() or None
        if requested_collection is not None and requested_collection != sync.collection_id:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail='The knowledge space of an import cannot be changed; create a new import instead',
            )
        source_kind = sync.source.kind if sync.source is not None else 'confluence'
        _collection, options = _validated_run_options(
            db, user, payload.options.model_copy(update={'collection_id': sync.collection_id}),
            source_kind=source_kind,
            stored_webhook_connection_id=(sync.options or {}).get('webhook_connection_id'),
        )
        if source_kind == 'api':
            # The list request IS the import's identity (its scope): mapping,
            # detail and attachments may change, the request may not.
            if _api_scope_value(payload.options.api) != sync.scope_value:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail='Listen-Abfrage ändern = neue Quelle anlegen (the list request of an API import cannot be changed)',
                )
            _require_api_names_free(sync.source, payload.options.api)
            _require_api_identity_free(db, sync.source_id, sync.collection_id, sync.scope_value, options)
        sync.options = sync_options(options)
    kind = sync.source.kind if sync.source is not None else 'confluence'
    if payload.enabled is not None:
        sync.enabled = payload.enabled
    if payload.interval_seconds is not None:
        sync.interval_seconds = _clamped_interval(payload.interval_seconds, kind)
    if sync.enabled and sync.interval_seconds is None:
        sync.interval_seconds = _clamped_interval(None, kind)
    db.commit()
    return _sync_to_response(db, sync)


@router.post('/syncs/{sync_id}/run', response_model=ImportRunResponse, status_code=202)
def run_import_sync(
    sync_id: str, request: Request, db: Session = Depends(get_db), user: User = Depends(get_current_user),
) -> ImportRunResponse:
    enforce_rate_limit(request)
    sync = _get_owned_sync(db, sync_id, user)
    if sync.collection_id:
        collection = db.get(Collection, sync.collection_id)
        if collection is not None:
            _require_collection_control(db, collection, user)
    return ImportRunResponse.model_validate(_start_sync(db, sync))


@router.delete('/syncs/{sync_id}')
def delete_import_sync(
    sync_id: str, request: Request, db: Session = Depends(get_db), user: User = Depends(get_current_user),
) -> dict[str, str]:
    """Remove the configuration: no further syncs. Runs keep their history
    (sync_id goes NULL) and imported documents stay in their space."""
    enforce_rate_limit(request)
    sync = _get_owned_sync(db, sync_id, user)
    if db.scalar(select(ImportRun.id).where(
        ImportRun.sync_id == sync.id, ImportRun.status.in_([ImportRunStatus.PENDING, ImportRunStatus.RUNNING])
    ).limit(1)):
        raise HTTPException(status_code=409, detail='This import is running; cancel it or wait for it to finish')
    db.execute(update(ImportRun).where(ImportRun.sync_id == sync.id).values(sync_id=None))
    db.delete(sync)
    db.commit()
    return {'status': 'deleted'}


# `page_id:path`: a website page is keyed by its URL, slashes included.
@router.post('/runs/{run_id}/missing/{page_id:path}/withdraw', status_code=202)
def withdraw_missing_page(
    run_id: str, page_id: str, payload: ImportWithdrawalRequest, request: Request,
    db: Session = Depends(get_db), user: User = Depends(get_current_user),
) -> dict:
    from app.services.publications import publication_configured
    from app.workers.refresh_tasks import _has_active_run

    enforce_rate_limit(request)
    run = _get_visible_run(db, run_id, user)
    if not _can_withdraw_missing(db, run, user):
        raise HTTPException(status_code=403, detail='Only space members, the import owner or an admin can withdraw missing pages')
    if not payload.confirm:
        raise HTTPException(status_code=422, detail='Explicit removal confirmation is required')
    if run.status != ImportRunStatus.FINISHED or not (run.options or {}).get('is_refresh'):
        raise HTTPException(status_code=409, detail='Only completed sync findings can be removed')
    if not publication_configured():
        raise HTTPException(status_code=503, detail='Knowledge publication is not configured')
    source = db.scalar(select(ImportSource).where(ImportSource.id == run.source_id).with_for_update())
    if source is None or source.owner_id != run.owner_id:
        raise HTTPException(status_code=404, detail='Import source not found')
    if _has_active_run(db, source.id):
        raise HTTPException(status_code=409, detail='Wait for the active synchronization to finish')
    state = dict(run.state or {})
    missing = [dict(entry) for entry in state.get('missing_pages') or []]
    candidate = next((entry for entry in missing if entry.get('page_id') == page_id), None)
    if candidate is None:
        raise HTTPException(status_code=404, detail='Missing page finding not found')
    if candidate.get('withdrawal_job_ids'):
        return {'status': 'pending', 'job_ids': candidate['withdrawal_job_ids']}
    # Only the synced space's copy of the page: the same page imported into
    # another space is another document (ADR 0008).
    collection_id = (run.options or {}).get('collection_id') or None
    in_space = ImportPageState.collection_id.is_(None) if collection_id is None else ImportPageState.collection_id == collection_id
    tracked = db.scalar(select(ImportPageState).where(ImportPageState.source_id == source.id, in_space, ImportPageState.page_id == page_id))
    if tracked is None or tracked.job_id != candidate.get('job_id'):
        raise HTTPException(status_code=409, detail='Page changed since this sync; synchronize again')
    newer_visited = db.scalars(
        select(ImportRun.state['visited']).where(ImportRun.source_id == source.id, ImportRun.created_at > run.created_at),
        execution_options={'yield_per': 1},
    )
    if any(page_id in (visited or {}) for visited in newer_visited):
        raise HTTPException(status_code=409, detail='Page was seen by a newer sync; synchronize again')
    # Imported lazily: the API process otherwise never loads the worker.
    from app.workers.import_tasks import ids_delivered_elsewhere

    if ids_delivered_elsewhere(db, run, {page_id}):
        raise HTTPException(status_code=409, detail=(
            'Record is still delivered by another API import of this connection; removal refused'
            if run.scope_type == 'api'
            else 'Page is still delivered by another import of this connection; removal refused'
        ))
    jobs = db.scalars(select(Job).where(Job.import_run_id.in_(select(ImportRun.id).where(ImportRun.source_id == source.id))).options(*_JOB_BLOB_DEFER_OPTIONS)).all()
    matching = [
        job for job in jobs
        if str((((job.processing_info or {}).get('settings') or {}).get('import') or {}).get('source_page_id') or '') == page_id
        and ((((job.processing_info or {}).get('settings') or {}).get('collection_id')) or None) == collection_id
    ]
    if not matching or any(job.owner_id != run.owner_id for job in matching):
        raise HTTPException(status_code=409, detail='Page ownership changed; removal refused')
    job_ids = [job.id for job in matching]
    for job in matching:
        if db.get(KnowledgeWithdrawal, job.id) is None:
            db.add(KnowledgeWithdrawal(job_id=job.id))
    tracked.job_id = None
    candidate['withdrawal_job_ids'] = job_ids
    state['missing_pages'] = missing
    run.state = state
    db.commit()
    for job_id in job_ids:
        try:
            celery_app.send_task('deliver_knowledge_withdrawal', args=[job_id])
        except Exception:
            pass
    return {'status': 'pending', 'job_ids': job_ids}


@router.post('/runs/{run_id}/cancel', response_model=ImportRunCancelResponse)
def cancel_import_run(
    run_id: str,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> ImportRunCancelResponse:
    enforce_rate_limit(request)
    run = _get_visible_run(db, run_id, user)
    _require_run_control(db, run, user)

    now = datetime.now(timezone.utc)
    if run.status == ImportRunStatus.PENDING:
        # No chunk has claimed the run yet; the queued task's lease claim
        # requires status pending/running, so flipping here also neutralizes
        # the already-enqueued message.
        run.status = ImportRunStatus.CANCELLED
        run.cancel_requested = True
        run.finished_at = now
    elif run.status == ImportRunStatus.RUNNING:
        if _is_stale_active(run, now):
            # Worker lost: no chunk will ever observe cancel_requested, so
            # force-terminate directly -- users can always unstick their run.
            run.status = ImportRunStatus.CANCELLED
            run.cancel_requested = True
            run.finished_at = now
        else:
            run.cancel_requested = True  # worker flips status between pages
    elif run.status == ImportRunStatus.CANCELLED:
        pass  # idempotent
    else:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='Run already finished')
    db.commit()

    return ImportRunCancelResponse(id=run.id, status=run.status, cancel_requested=run.cancel_requested)


@router.delete('/runs/{run_id}', response_model=ImportRunDeleteResponse)
def delete_import_run(
    run_id: str,
    request: Request,
    delete_jobs: bool = False,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> ImportRunDeleteResponse:
    enforce_rate_limit(request)
    run = _get_visible_run(db, run_id, user)
    _require_run_control(db, run, user)
    if run.status in (ImportRunStatus.PENDING, ImportRunStatus.RUNNING):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail='Cancel the run before deleting it'
        )

    deleted_jobs = 0
    withdrawn: list[str] = []
    if delete_jobs:
        jobs = db.scalars(
            select(Job).where(Job.import_run_id == run.id).options(*_JOB_BLOB_DEFER_OPTIONS)
        ).all()
        # The same rules as deleting the documents one by one (ADR 0008):
        # only documents the caller may operate, a password-protected one
        # only with its password, and a released one is withdrawn from
        # Knowledge on the way.
        if any(not _job_visible(db, job, user) for job in jobs):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail='The run contains documents you cannot delete'
            )
        if any(job.password_hash for job in jobs):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail='The run contains password-protected documents; delete them one by one first',
            )
        # Bulk-delete the artifact rows first so the ORM's delete-orphan
        # cascade never has to load their BYTEA payloads into memory; the
        # per-job ORM delete then handles markdown versions and tag links.
        if jobs:
            db.execute(delete(JobArtifact).where(JobArtifact.job_id.in_([job.id for job in jobs])))
        for job in jobs:
            if _withdraw_and_delete_job(db, job):
                withdrawn.append(job.id)
            deleted_jobs += 1
    else:
        # Explicit SQL instead of the DB-level SET NULL cascade: sqlite never
        # enables PRAGMA foreign_keys, so this is the one behavior identical
        # on both dialects.
        db.execute(update(Job).where(Job.import_run_id == run.id).values(import_run_id=None))

    db.delete(run)
    db.commit()
    dispatch_withdrawals(withdrawn)
    return ImportRunDeleteResponse(id=run_id, deleted_jobs=deleted_jobs)
