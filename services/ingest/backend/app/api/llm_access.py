"""LLM access per knowledge space (ADR 0011): the owner's own endpoint, the
request for the global one, the admins' decision, and the projection
Weave-Runtime and Weave-Knowledge act on."""

import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from app.api.chat_provider import managed_memory_mode
from app.api.deps import get_current_user, origin_guard, require_admin, require_service_caller, require_session_admin
from app.api.routes import _require_collection_owner_control, _require_visible_collection
from app.database.session import get_db
from app.models.models import Collection, CollectionLlmAccess, User
from app.schemas.chat_provider import ChatProviderTestResponse
from app.schemas.llm_access import (
    MAX_SPACES,
    AdminSpaceLlmAccess,
    AdminSpaceLlmAccessList,
    GlobalAccessDecision,
    GlobalAccessRequest,
    InternalLlmAccess,
    InternalLlmAccessList,
    OwnLlmAccess,
    OwnLlmAccessUpdate,
    SpaceLlmAccess,
)
from app.services import llm_access
from app.services.chat_provider import test_connection
from app.services.security import encrypt_chat_provider_api_key, enforce_rate_limit

logger = logging.getLogger(__name__)

router = APIRouter(prefix='/api/v1/collections', tags=['llm-access'], dependencies=[Depends(origin_guard)])
router_admin = APIRouter(
    prefix='/api/v1/auth/admin/llm-access', tags=['llm-access-admin'],
    # A personal API token must not approve access to the global LLM.
    dependencies=[Depends(require_session_admin), Depends(origin_guard)],
)
router_internal = APIRouter(prefix='/api/v1/internal/llm-access', tags=['llm-access-internal'])


def _fields(collection_id: str, row: CollectionLlmAccess | None) -> dict:
    row = row or CollectionLlmAccess(
        collection_id=collection_id, enabled=False, base_url='', model='', timeout_seconds=60.0, global_status='none',
    )
    return {
        'collection_id': collection_id,
        'effective': llm_access.effective_mode(row),
        'own': OwnLlmAccess(
            configured=bool(row.base_url), enabled=row.enabled, base_url=row.base_url, model=row.model,
            has_api_key=bool(row.api_key_encrypted), timeout_seconds=row.timeout_seconds, temperature=row.temperature,
            problem=llm_access.own_problem(row) if row.base_url else None,
        ),
        'global_status': row.global_status,
        'requested_by': row.requested_by.username if row.requested_by else None,
        'requested_at': row.requested_at,
        'request_note': row.request_note,
        'decided_by': row.decided_by.username if row.decided_by else None,
        'decided_at': row.decided_at,
        'decision_note': row.decision_note,
    }


def _owned(db: Session, collection_id: str, user: User, *, lock: bool = False) -> Collection:
    """With `lock`, owners and admins change the access of a space one after
    the other. The lock is on the space because its access row may not exist
    yet; read that row only afterwards."""
    collection = db.get(Collection, collection_id, with_for_update=lock or None)
    if collection is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Collection not found')
    _require_visible_collection(db, collection, user)
    _require_collection_owner_control(db, collection, user)
    return collection


def _rows(db: Session, collection_ids: list[str], *, retry: bool = True) -> dict[str, CollectionLlmAccess]:
    """The access rows of these spaces, created where missing. The spaces
    must be locked."""
    rows = {
        row.collection_id: row
        for row in db.scalars(select(CollectionLlmAccess).where(CollectionLlmAccess.collection_id.in_(collection_ids)))
    }
    created = {key: CollectionLlmAccess(collection_id=key) for key in collection_ids if key not in rows}
    if created:
        try:
            with db.begin_nested():
                db.add_all(created.values())
        except IntegrityError:
            # SQLite has no row locks: another request may have inserted one meanwhile.
            if not retry:
                raise
            return _rows(db, collection_ids, retry=False)
    return rows | created


def _note(raw: str | None) -> str | None:
    return (raw or '').strip() or None


@router.get('/{collection_id}/llm-access', response_model=SpaceLlmAccess)
def get_space_llm_access(
    collection_id: str, db: Session = Depends(get_db), user: User = Depends(get_current_user),
) -> SpaceLlmAccess:
    collection = _owned(db, collection_id, user)
    return SpaceLlmAccess(**_fields(collection.id, db.get(CollectionLlmAccess, collection.id)))


@router.put('/{collection_id}/llm-access', response_model=SpaceLlmAccess)
def set_own_llm_access(
    collection_id: str, payload: OwnLlmAccessUpdate, request: Request,
    db: Session = Depends(get_db), user: User = Depends(get_current_user),
) -> SpaceLlmAccess:
    enforce_rate_limit(request)
    collection = _owned(db, collection_id, user, lock=True)
    base_url = llm_access.normalize_own_base_url(payload.base_url)
    row = _rows(db, [collection.id])[collection.id]
    # The key belongs to the address it was entered for: never send it elsewhere.
    address_changed = bool(row.base_url) and row.base_url != base_url
    row.enabled = payload.enabled
    row.base_url = base_url
    row.model = payload.model.strip()
    row.timeout_seconds = payload.timeout_seconds
    row.temperature = payload.temperature
    if payload.api_key is not None and payload.api_key.strip():
        row.api_key_encrypted = encrypt_chat_provider_api_key(payload.api_key.strip())
    elif payload.clear_api_key or address_changed:
        row.api_key_encrypted = None
    db.commit()
    logger.info('own LLM access of knowledge space %s set by %s', collection.slug, user.id)
    return SpaceLlmAccess(**_fields(collection.id, row))


@router.delete('/{collection_id}/llm-access', response_model=SpaceLlmAccess)
def remove_own_llm_access(
    collection_id: str, request: Request, db: Session = Depends(get_db), user: User = Depends(get_current_user),
) -> SpaceLlmAccess:
    """Removes the own endpoint with its key; an approval stays as it is."""
    enforce_rate_limit(request)
    collection = _owned(db, collection_id, user, lock=True)
    row = db.get(CollectionLlmAccess, collection.id)
    if row is not None:
        row.enabled, row.base_url, row.model, row.api_key_encrypted = False, '', '', None
        row.timeout_seconds, row.temperature = 60.0, None
        db.commit()
        logger.info('own LLM access of knowledge space %s removed by %s', collection.slug, user.id)
    return SpaceLlmAccess(**_fields(collection.id, row))


@router.post('/{collection_id}/llm-access/test', response_model=ChatProviderTestResponse)
def test_own_llm_access(
    collection_id: str, request: Request, db: Session = Depends(get_db), user: User = Depends(get_current_user),
) -> ChatProviderTestResponse:
    enforce_rate_limit(request)
    collection = _owned(db, collection_id, user)
    row = db.get(CollectionLlmAccess, collection.id)
    if row is None or not row.base_url or not row.model:
        return ChatProviderTestResponse(ok=False, detail='Endpoint und Modell zuerst speichern')
    problem = llm_access.own_problem(row)
    if problem is not None:
        return ChatProviderTestResponse(ok=False, detail=problem)
    target = llm_access.own_target(row)
    # The call can take as long as its timeout: hold no connection across it.
    db.rollback()
    return ChatProviderTestResponse(**test_connection(
        base_url=target.base_url, model=target.model, api_key=target.api_key,
        timeout_seconds=min(target.timeout_seconds, 60.0), max_redirects=target.max_redirects,
    ))


@router.post('/{collection_id}/llm-access/global-request', response_model=SpaceLlmAccess)
def request_global_llm_access(
    collection_id: str, payload: GlobalAccessRequest, request: Request,
    db: Session = Depends(get_db), user: User = Depends(get_current_user),
) -> SpaceLlmAccess:
    enforce_rate_limit(request)
    collection = _owned(db, collection_id, user, lock=True)
    row = _rows(db, [collection.id])[collection.id]
    if row.global_status == llm_access.APPROVED:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='Der globale LLM-Zugang ist bereits genehmigt')
    row.global_status = 'requested'
    row.requested_by_id, row.requested_at, row.request_note = user.id, datetime.now(timezone.utc), _note(payload.note)
    row.decided_by_id = row.decided_at = row.decision_note = None
    db.commit()
    db.refresh(row)
    return SpaceLlmAccess(**_fields(collection.id, row))


@router.delete('/{collection_id}/llm-access/global-request', response_model=SpaceLlmAccess)
def withdraw_global_llm_request(
    collection_id: str, request: Request, db: Session = Depends(get_db), user: User = Depends(get_current_user),
) -> SpaceLlmAccess:
    enforce_rate_limit(request)
    collection = _owned(db, collection_id, user, lock=True)
    row = db.get(CollectionLlmAccess, collection.id)
    if row is not None and row.global_status == 'requested':
        row.global_status = 'none'
        row.requested_by_id = row.requested_at = row.request_note = None
        db.commit()
        db.refresh(row)
    return SpaceLlmAccess(**_fields(collection.id, row))


# --- admin ------------------------------------------------------------------


def _admin_items(db: Session, collection_ids: list[str] | None = None) -> list[AdminSpaceLlmAccess]:
    query = (
        select(Collection, CollectionLlmAccess)
        .outerjoin(CollectionLlmAccess, CollectionLlmAccess.collection_id == Collection.id)
        .options(joinedload(CollectionLlmAccess.requested_by), joinedload(CollectionLlmAccess.decided_by))
        .order_by(Collection.name, Collection.slug)
    )
    if collection_ids is not None:
        query = query.where(Collection.id.in_(collection_ids))
    return [
        AdminSpaceLlmAccess(slug=collection.slug, name=collection.name, **_fields(collection.id, row))
        for collection, row in db.execute(query).all()
    ]


@router_admin.get('', response_model=AdminSpaceLlmAccessList)
def list_space_llm_access(request: Request, db: Session = Depends(get_db)) -> AdminSpaceLlmAccessList:
    enforce_rate_limit(request)
    return AdminSpaceLlmAccessList(items=_admin_items(db))


@router_admin.post('/decision', response_model=AdminSpaceLlmAccessList)
def decide_global_llm_access(
    payload: GlobalAccessDecision, request: Request, admin: User = Depends(require_admin), db: Session = Depends(get_db),
) -> AdminSpaceLlmAccessList:
    """Approve the global LLM for these spaces, or deny an open request /
    revoke an approval. Effective from the next question on."""
    enforce_rate_limit(request)
    ids = list(dict.fromkeys(payload.collection_ids))
    # In one order for every request, so two decisions cannot block each other.
    known = db.scalars(
        select(Collection.id).where(Collection.id.in_(ids)).order_by(Collection.id).with_for_update()
    ).all()
    if len(known) != len(ids):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Collection not found')
    now = datetime.now(timezone.utc)
    for row in _rows(db, ids).values():
        if payload.approved:
            row.global_status = llm_access.APPROVED
        else:
            row.global_status = 'revoked' if row.global_status in (llm_access.APPROVED, 'revoked') else 'denied'
        row.decided_by_id, row.decided_at, row.decision_note = admin.id, now, _note(payload.note)
    db.commit()
    logger.info('global LLM access %s for %d knowledge space(s) by %s', 'approved' if payload.approved else 'withdrawn', len(ids), admin.id)
    return AdminSpaceLlmAccessList(items=_admin_items(db, ids))


# --- internal ---------------------------------------------------------------


@router_internal.get(
    '', response_model=InternalLlmAccessList, dependencies=[Depends(require_service_caller('runtime', 'knowledge'))],
)
def internal_llm_access(
    response: Response, collections: list[str] = Query(default=[], max_length=MAX_SPACES), db: Session = Depends(get_db),
) -> InternalLlmAccessList:
    """One item per asked slug, in order; an unknown space has no access."""
    response.headers['Cache-Control'] = 'no-store'
    slugs = list(dict.fromkeys(collections))
    rows = {
        slug: row
        for slug, row in db.execute(
            select(Collection.slug, CollectionLlmAccess)
            .join(CollectionLlmAccess, CollectionLlmAccess.collection_id == Collection.id)
            .where(Collection.slug.in_(slugs))
        ).all()
    } if slugs else {}
    items = []
    for slug in slugs:
        row = rows.get(slug)
        mode = llm_access.effective_mode(row)
        target = llm_access.own_target(row) if mode == 'own' else None
        items.append(InternalLlmAccess(collection=slug, mode=mode) if target is None else InternalLlmAccess(
            collection=slug, mode=mode, base_url=target.base_url, model=target.model, api_key=target.api_key,
            timeout_seconds=target.timeout_seconds, temperature=target.temperature,
            allow_private=llm_access.is_private_allowlisted(target.base_url),
        ))
    return InternalLlmAccessList(items=items, knowledge_memory_mode=managed_memory_mode(db))
