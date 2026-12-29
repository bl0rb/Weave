import httpx

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.orm import Session

from app.api.deps import origin_guard, require_admin, require_service_caller
from app.core.config import settings
from app.database.session import get_db
from app.models.models import RetrievalProviderConfig, User
from app.schemas.retrieval_provider import (
    ReindexStartRequest,
    ReindexStartResponse,
    ReindexStatusResponse,
    RetrievalProviderAdminResponse,
    RetrievalProviderInternalResponse,
    RetrievalProviderUpdateRequest,
)
from app.services.chat_provider import normalize_base_url
from app.services.knowledge_admin import knowledge_admin_headers
from app.services.security import (
    decrypt_retrieval_provider_api_key,
    encrypt_retrieval_provider_api_key,
    enforce_rate_limit,
)

router_admin = APIRouter(prefix='/api/v1/auth/admin/retrieval-provider', dependencies=[Depends(require_admin), Depends(origin_guard)])
router_internal = APIRouter(prefix='/api/v1/internal/retrieval-provider')
# 'Index-Wartung' manual admin actions (see retrieval-provider-tab.tsx) --
# a separate prefix from router_admin's '/auth/admin/...' because these are
# actions, not the config resource itself, mirroring app/api/backup.py's
# '/api/v1/admin/...' shape.
router_maintenance = APIRouter(prefix='/api/v1/admin/retrieval-provider', dependencies=[Depends(require_admin), Depends(origin_guard)])


def _row(db: Session) -> RetrievalProviderConfig:
    row = db.get(RetrievalProviderConfig, 'default')
    if row is None:
        row = RetrievalProviderConfig(id='default')
        db.add(row)
        db.flush()
    return row


def _managed(row: RetrievalProviderConfig) -> bool:
    return row.managed or row.updated_by_id is not None


_EMBEDDING_FIELDS = ('embedding_provider', 'embedding_base_url', 'embedding_model', 'embedding_dimension', 'embedding_batch_size')


def _effective_embedding(row: RetrievalProviderConfig) -> dict[str, object]:
    """The embedding values in effect: the admin override, or the environment
    while nobody has saved one -- what the admin UI shows and sends back,
    so a save compares against the same values (a raw row of an install
    never saved through the UI holds column defaults, e.g. dimension 1536)."""
    override = _managed(row)
    return {field: getattr(row, field) if override else getattr(settings, field) for field in _EMBEDDING_FIELDS}


def _normalized_url(value: str) -> str | None:
    """`normalize_base_url` for comparisons; None for a value it rejects."""
    if not value.strip():
        return ''
    try:
        return normalize_base_url(value)
    except HTTPException:
        return None


def _same_target(a: str, b: str) -> bool:
    """Whether two provider URLs address the same endpoint. An unparseable
    value only matches itself verbatim."""
    if a.strip() == b.strip():
        return True
    normalized_a = _normalized_url(a)
    return normalized_a is not None and normalized_a == _normalized_url(b)


def _effective_url(row: RetrievalProviderConfig, field: str) -> str:
    return getattr(row, field) if _managed(row) else getattr(settings, field)


def _key(encrypted: str | None, env_key: str) -> tuple[str, str]:
    if not encrypted:
        return env_key, 'env/vault' if env_key else 'none'
    try:
        return decrypt_retrieval_provider_api_key(encrypted), 'admin'
    except ValueError:
        return '', 'unreadable'


def _effective(row: RetrievalProviderConfig) -> dict[str, object]:
    override = _managed(row)
    values = {
        'embedding_provider': row.embedding_provider if override else settings.embedding_provider,
        'embedding_base_url': row.embedding_base_url if override else settings.embedding_base_url,
        'embedding_model': row.embedding_model if override else settings.embedding_model,
        'embedding_dimension': row.embedding_dimension if override else settings.embedding_dimension,
        'embedding_batch_size': row.embedding_batch_size if override else settings.embedding_batch_size,
        'rerank_provider': row.rerank_provider if override else settings.rerank_provider,
        'rerank_base_url': row.rerank_base_url if override else settings.rerank_base_url,
        'rerank_model': row.rerank_model if override else settings.rerank_model,
        'rerank_max_documents': row.rerank_max_documents if override else settings.rerank_max_documents,
        'rerank_batch_size': row.rerank_batch_size if override else settings.rerank_batch_size,
        'rerank_threads': row.rerank_threads if override else settings.rerank_threads,
        'semantic_weight': row.semantic_weight,
        'lexical_weight': row.lexical_weight,
        'search_top_k': row.search_top_k,
        'search_final_k': row.search_final_k,
    }
    # The env/vault key was issued for the env URL: it follows only that
    # target, never an admin-chosen one.
    env_embedding_key = settings.embedding_api_key if _same_target(values['embedding_base_url'], settings.embedding_base_url) else ''
    env_rerank_key = settings.rerank_api_key if _same_target(values['rerank_base_url'], settings.rerank_base_url) else ''
    values['embedding_key'], values['embedding_key_source'] = _key(row.embedding_api_key_encrypted, env_embedding_key)
    values['rerank_key'], values['rerank_key_source'] = _key(row.rerank_api_key_encrypted, env_rerank_key)
    return values


def _admin(row: RetrievalProviderConfig) -> RetrievalProviderAdminResponse:
    values = _effective(row)
    return RetrievalProviderAdminResponse(
        embedding_provider=values['embedding_provider'], embedding_base_url=values['embedding_base_url'], embedding_model=values['embedding_model'], embedding_dimension=values['embedding_dimension'], embedding_batch_size=values['embedding_batch_size'], embedding_has_api_key=bool(values['embedding_key']), embedding_key_source=values['embedding_key_source'],
        rerank_provider=values['rerank_provider'], rerank_base_url=values['rerank_base_url'], rerank_model=values['rerank_model'], rerank_max_documents=values['rerank_max_documents'], rerank_batch_size=values['rerank_batch_size'], rerank_threads=values['rerank_threads'], rerank_has_api_key=bool(values['rerank_key']), rerank_key_source=values['rerank_key_source'], semantic_weight=values['semantic_weight'], lexical_weight=values['lexical_weight'], search_top_k=values['search_top_k'], search_final_k=values['search_final_k'], updated_at=row.updated_at,
    )


REINDEX_RUNNING_DETAIL = 'Eine Neuberechnung der Vektoren läuft bereits. Fehlende Dokumente lassen sich danach erneut anstoßen.'


def _trigger_knowledge_reindex(error_detail: str, *, only_stale: bool = False) -> dict:
    """POST Knowledge's internal reindex endpoint -- shared by the config
    save (`update_retrieval_provider`) and the explicit 'Neuberechnung
    starten' action (reindex_vectors below). Raises HTTPException(409) when
    Knowledge already runs one (its lock, app/services/reindex_runs.py),
    HTTPException(503, error_detail) when it is unreachable or unconfigured;
    returns its JSON body (e.g. {'task_id': ...}) on success."""
    if not settings.portal_knowledge_base_url:
        raise HTTPException(status_code=503, detail=error_detail)
    try:
        result = httpx.post(
            f'{settings.portal_knowledge_base_url.rstrip("/")}/api/v1/internal/reindex',
            headers=knowledge_admin_headers(), json={'only_stale': only_stale}, timeout=5, trust_env=False,
        )
        if result.status_code == 409:
            raise HTTPException(status_code=409, detail=REINDEX_RUNNING_DETAIL)
        result.raise_for_status()
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(status_code=503, detail=error_detail) from exc
    try:
        return result.json()
    except ValueError:
        return {}


@router_admin.get('', response_model=RetrievalProviderAdminResponse)
def get_retrieval_provider(request: Request, db: Session = Depends(get_db)) -> RetrievalProviderAdminResponse:
    enforce_rate_limit(request)
    return _admin(_row(db))


@router_admin.put('', response_model=RetrievalProviderAdminResponse)
def update_retrieval_provider(payload: RetrievalProviderUpdateRequest, request: Request, admin: User = Depends(require_admin), db: Session = Depends(get_db)) -> RetrievalProviderAdminResponse:
    enforce_rate_limit(request)
    row = _row(db)
    urls = {field: normalize_base_url(getattr(payload, field)) if getattr(payload, field).strip() else '' for field in ('embedding_base_url', 'rerank_base_url')}
    # Compared against the values in effect (env until the first save), not
    # the raw row: a stored key moves to a new endpoint only when re-entered.
    url_changed = {field: not _same_target(_effective_url(row, field), url) for field, url in urls.items()}
    current = _effective_embedding(row)
    if current['embedding_dimension'] != payload.embedding_dimension:
        raise HTTPException(
            status_code=409,
            detail='Eine Änderung der Embedding-Dimension benötigt eine separate Datenbankmigration und ist derzeit nicht über die UI möglich.',
        )
    embedding_changed = url_changed['embedding_base_url'] or any(current[field] != getattr(payload, field) for field in _EMBEDDING_FIELDS if field != 'embedding_base_url')
    if embedding_changed and not payload.confirm_reindex:
        raise HTTPException(status_code=409, detail='Embedding-Änderungen benötigen eine bestätigte Voll-Reindizierung.')
    for field in (*_EMBEDDING_FIELDS, 'rerank_provider', 'rerank_base_url', 'rerank_model', 'rerank_max_documents', 'rerank_batch_size', 'rerank_threads', 'semantic_weight', 'lexical_weight'):
        setattr(row, field, urls[field] if field in urls else getattr(payload, field))
    # Older clients (stale admin bundle) don't send the hit counts at all; keep
    # the stored pair then. Treated as one unit so final_k <= top_k, validated
    # on the payload, can't be broken by mixing payload and stored values.
    if {'search_top_k', 'search_final_k'} & payload.model_fields_set:
        row.search_top_k = payload.search_top_k
        row.search_final_k = payload.search_final_k
    row.managed = True
    row.updated_by_id = admin.id
    if payload.embedding_api_key and payload.embedding_api_key.strip():
        row.embedding_api_key_encrypted = encrypt_retrieval_provider_api_key(payload.embedding_api_key.strip())
    elif payload.clear_embedding_api_key or url_changed['embedding_base_url']:
        row.embedding_api_key_encrypted = None
    if payload.rerank_api_key and payload.rerank_api_key.strip():
        row.rerank_api_key_encrypted = encrypt_retrieval_provider_api_key(payload.rerank_api_key.strip())
    elif payload.clear_rerank_api_key or url_changed['rerank_base_url']:
        row.rerank_api_key_encrypted = None
    db.commit()
    db.refresh(row)
    response = _admin(row)
    if embedding_changed:
        # The config is already committed (Knowledge's run reads it back from
        # here), so a failed start must not look like a failed save: a retry
        # would see no change and start nothing. The admin UI starts the run
        # from the guided flow instead, which counts what is still on the old model.
        try:
            _trigger_knowledge_reindex('Gespeichert, aber die Neuberechnung der Vektoren konnte nicht gestartet werden. Der Wissensdienst ist nicht erreichbar oder nicht konfiguriert.')
            response.reindex_started = True
        except HTTPException as exc:
            response.reindex_error = exc.detail
    return response


@router_maintenance.post('/reindex', response_model=ReindexStartResponse)
def reindex_vectors(request: Request, payload: ReindexStartRequest | None = None) -> ReindexStartResponse:
    """'Neuberechnung starten' / 'Fehlgeschlagene erneut versuchen' in the
    guided embedding change (retrieval-provider-tab.tsx). Same Knowledge
    call `update_retrieval_provider` makes on an embedding change, just
    triggerable on demand; 409 while a run is in progress."""
    enforce_rate_limit(request)
    data = _trigger_knowledge_reindex(
        'Neuberechnung der Vektoren konnte nicht gestartet werden. Der Wissensdienst ist nicht erreichbar oder nicht konfiguriert.',
        only_stale=payload.only_stale if payload else False,
    )
    return ReindexStartResponse(started=True, task_id=data.get('task_id'))


@router_maintenance.get('/reindex-status', response_model=ReindexStatusResponse)
def reindex_vectors_status(request: Request, db: Session = Depends(get_db)) -> ReindexStatusResponse:
    """Proxies Knowledge's GET /api/v1/internal/reindex/status so the guided
    embedding change in the admin UI can poll re-embedding progress without
    a direct network path from the browser to Knowledge. Passes the
    embedding configuration in effect, so Knowledge counts against it
    without asking this service back."""
    enforce_rate_limit(request)
    embedding = _effective_embedding(_row(db))
    if not settings.portal_knowledge_base_url:
        raise HTTPException(status_code=404, detail='Der Status der Neuberechnung konnte nicht abgerufen werden. Der Wissensdienst ist nicht konfiguriert.')
    try:
        result = httpx.get(
            f'{settings.portal_knowledge_base_url.rstrip("/")}/api/v1/internal/reindex/status',
            headers=knowledge_admin_headers(),
            params={
                'provider': embedding['embedding_provider'], 'base_url': embedding['embedding_base_url'],
                'model': embedding['embedding_model'],
            },
            # Counting every chunk of a large corpus mid-re-embed takes a while.
            timeout=15, trust_env=False,
        )
        result.raise_for_status()
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(status_code=503, detail='Der Status der Neuberechnung konnte nicht abgerufen werden.') from exc
    return ReindexStatusResponse(**result.json())


@router_internal.get(
    '', response_model=RetrievalProviderInternalResponse,
    dependencies=[Depends(require_service_caller('knowledge', 'retrieval'))],
)
def internal_retrieval_provider(response: Response, db: Session = Depends(get_db)) -> RetrievalProviderInternalResponse:
    response.headers['Cache-Control'] = 'no-store'
    row = _row(db)
    effective = _effective(row)
    if effective['embedding_key_source'] == 'unreadable' or (
        effective['rerank_key_source'] == 'unreadable' and effective['rerank_provider'] != 'none'
    ):
        raise HTTPException(status_code=503, detail='stored credential unavailable')
    embedding_key = effective['embedding_key']
    rerank_key = effective['rerank_key']
    return RetrievalProviderInternalResponse(
        embedding_provider=effective['embedding_provider'], embedding_base_url=effective['embedding_base_url'], embedding_model=effective['embedding_model'], embedding_dimension=effective['embedding_dimension'], embedding_batch_size=effective['embedding_batch_size'], embedding_api_key=embedding_key,
        rerank_provider=effective['rerank_provider'], rerank_base_url=effective['rerank_base_url'], rerank_model=effective['rerank_model'], rerank_max_documents=effective['rerank_max_documents'], rerank_batch_size=effective['rerank_batch_size'], rerank_threads=effective['rerank_threads'],
        rerank_api_key=rerank_key, semantic_weight=row.semantic_weight, lexical_weight=row.lexical_weight,
        search_top_k=row.search_top_k, search_final_k=row.search_final_k, updated_at=row.updated_at,
    )
