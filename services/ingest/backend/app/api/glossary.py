"""Customer glossary in the source catalog (Wissensbereiche › Quellenkatalog).

The installation is the customer: one installation-wide list of internal
abbreviations. Every portal user (require_knowledge_access, applied where
the routers are registered) may look up approved entries and propose new
ones; a proposal stays visible to its author with its status. Admins, the
people responsible for the source catalog, approve, reject, edit and delete.

A knowledge space's owner selects approved entries for the space and may
give each one a meaning of its own (`override_meaning`), which takes
precedence for that space. Everyone who can see the space sees its
effective glossary. Weave-Runtime reads the effective entries for a turn's
collection scope per turn from the internal route (ADR 0007 pattern), so a
change applies on the next chat turn without a sync.
"""

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy import delete, func, or_, select
from sqlalchemy.orm import Session, selectinload

from app.api.deps import get_current_user, require_admin, require_service_caller
from app.database.session import get_db
from app.models.models import (
    Collection,
    CollectionGlossarySelection,
    CollectionRole,
    GlossaryEntry,
    GlossaryEntryStatus,
    User,
    UserRole,
)
from app.schemas.glossary import (
    MAX_INTERNAL_COLLECTIONS,
    CollectionGlossaryItem,
    CollectionGlossaryResponse,
    CollectionGlossaryUpdateRequest,
    GlossaryEntryCreateRequest,
    GlossaryEntryResponse,
    GlossaryEntryUpdateRequest,
    GlossaryInternalItem,
    GlossaryInternalResponse,
    GlossaryListResponse,
    GlossaryStatus,
)
from app.services.collection_access import collection_role, is_api_token_request, role_at_least
from app.services.security import enforce_rate_limit

router = APIRouter(prefix='/api/v1/glossary', tags=['glossary'])
# Kept apart from routes.py's collection router so the glossary stays one module.
router_collections = APIRouter(prefix='/api/v1/collections', tags=['glossary'])
router_internal = APIRouter(prefix='/api/v1/internal/glossary', tags=['glossary-internal'])

APPROVED = GlossaryEntryStatus.APPROVED.value


def _can_review(user: User) -> bool:
    return user.role == UserRole.ADMIN


def _normalized(text: str) -> str:
    return ' '.join(text.split()).casefold()


def _to_response(entry: GlossaryEntry, user: User) -> GlossaryEntryResponse:
    reviewer = _can_review(user)
    return GlossaryEntryResponse(
        id=entry.id,
        term=entry.term,
        meaning=entry.meaning,
        note=entry.note,
        status=entry.status,
        own=entry.proposed_by_id is not None and entry.proposed_by_id == user.id,
        proposed_by_name=entry.proposed_by.username if reviewer and entry.proposed_by is not None else '',
        reviewed_at=entry.reviewed_at,
        created_at=entry.created_at,
        updated_at=entry.updated_at,
    )


def _get_entry(db: Session, entry_id: str) -> GlossaryEntry:
    entry = db.get(GlossaryEntry, entry_id)
    if entry is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Glossary entry not found')
    return entry


def _reject_duplicate(db: Session, term: str, meaning: str, *, exclude_id: str | None = None) -> None:
    """Same term (case-insensitive) with the same meaning among proposed
    and approved entries is a duplicate; a different meaning is allowed."""
    query = select(GlossaryEntry).where(
        func.lower(GlossaryEntry.term) == term.lower(),
        GlossaryEntry.status != GlossaryEntryStatus.REJECTED.value,
    )
    if exclude_id is not None:
        query = query.where(GlossaryEntry.id != exclude_id)
    wanted = _normalized(meaning)
    if any(_normalized(other.meaning) == wanted for other in db.scalars(query)):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail='An entry with this term and meaning already exists'
        )


def _stripped(value: str, field: str) -> str:
    value = value.strip()
    if not value:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=f'{field} cannot be empty')
    return value


@router.get('', response_model=GlossaryListResponse)
def list_glossary(
    q: str | None = None,
    entry_status: GlossaryStatus | None = Query(default=None, alias='status'),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> GlossaryListResponse:
    """Approved entries for everyone, plus the caller's own proposals;
    reviewers see every entry (the review queue is `status=proposed`)."""
    query = select(GlossaryEntry).order_by(func.lower(GlossaryEntry.term), GlossaryEntry.created_at)
    if _can_review(user):
        # _to_response shows reviewers each proposer's name.
        query = query.options(selectinload(GlossaryEntry.proposed_by))
    else:
        query = query.where(or_(GlossaryEntry.status == APPROVED, GlossaryEntry.proposed_by_id == user.id))
    if entry_status:
        query = query.where(GlossaryEntry.status == entry_status)
    if q and q.strip():
        needle = f'%{q.strip().lower()}%'
        query = query.where(or_(
            func.lower(GlossaryEntry.term).like(needle),
            func.lower(GlossaryEntry.meaning).like(needle),
            func.lower(GlossaryEntry.note).like(needle),
        ))
    entries = db.scalars(query).all()
    return GlossaryListResponse(items=[_to_response(entry, user) for entry in entries], can_review=_can_review(user))


@router.post('', response_model=GlossaryEntryResponse, status_code=status.HTTP_201_CREATED)
def propose_glossary_entry(
    payload: GlossaryEntryCreateRequest,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> GlossaryEntryResponse:
    enforce_rate_limit(request)
    # Proposals come from people: a personal API token (an integration) and
    # a technical identity acting through one may not add entries.
    if is_api_token_request(user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail='Glossary entries can only be proposed from a browser session'
        )
    if payload.approve and not _can_review(user):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail='Admin privileges required')
    term = _stripped(payload.term, 'term')
    meaning = _stripped(payload.meaning, 'meaning')
    _reject_duplicate(db, term, meaning)
    now = datetime.now(timezone.utc)
    entry = GlossaryEntry(
        term=term,
        meaning=meaning,
        note=payload.note.strip(),
        status=APPROVED if payload.approve else GlossaryEntryStatus.PROPOSED.value,
        proposed_by_id=user.id,
        reviewed_by_id=user.id if payload.approve else None,
        reviewed_at=now if payload.approve else None,
    )
    db.add(entry)
    db.commit()
    return _to_response(entry, user)


@router.patch('/{entry_id}', response_model=GlossaryEntryResponse)
def update_glossary_entry(
    entry_id: str,
    payload: GlossaryEntryUpdateRequest,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
) -> GlossaryEntryResponse:
    """Edits the catalog wording. Every space without an override of its
    own follows the new meaning from its next chat turn."""
    enforce_rate_limit(request)
    entry = _get_entry(db, entry_id)
    changes = payload.model_dump(exclude_unset=True)
    for key in ('term', 'meaning', 'note'):
        if key in changes and changes[key] is None:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=f'{key} cannot be null')
    if 'term' in changes:
        changes['term'] = _stripped(changes['term'], 'term')
    if 'meaning' in changes:
        changes['meaning'] = _stripped(changes['meaning'], 'meaning')
    if 'note' in changes:
        changes['note'] = changes['note'].strip()
    if entry.status != GlossaryEntryStatus.REJECTED.value and ('term' in changes or 'meaning' in changes):
        _reject_duplicate(db, changes.get('term', entry.term), changes.get('meaning', entry.meaning), exclude_id=entry.id)
    for key, value in changes.items():
        setattr(entry, key, value)
    db.commit()
    return _to_response(entry, user)


def _review(entry: GlossaryEntry, user: User, new_status: GlossaryEntryStatus) -> None:
    entry.status = new_status.value
    entry.reviewed_by_id = user.id
    entry.reviewed_at = datetime.now(timezone.utc)


@router.post('/{entry_id}/approve', response_model=GlossaryEntryResponse)
def approve_glossary_entry(
    entry_id: str, request: Request, db: Session = Depends(get_db), user: User = Depends(require_admin),
) -> GlossaryEntryResponse:
    enforce_rate_limit(request)
    entry = _get_entry(db, entry_id)
    if entry.status != APPROVED:
        _reject_duplicate(db, entry.term, entry.meaning, exclude_id=entry.id)
    _review(entry, user, GlossaryEntryStatus.APPROVED)
    db.commit()
    return _to_response(entry, user)


@router.post('/{entry_id}/reject', response_model=GlossaryEntryResponse)
def reject_glossary_entry(
    entry_id: str, request: Request, db: Session = Depends(get_db), user: User = Depends(require_admin),
) -> GlossaryEntryResponse:
    """A rejected entry leaves every space that had selected it, so a later
    re-approval does not silently bring it back into those spaces."""
    enforce_rate_limit(request)
    entry = _get_entry(db, entry_id)
    _review(entry, user, GlossaryEntryStatus.REJECTED)
    db.execute(delete(CollectionGlossarySelection).where(CollectionGlossarySelection.entry_id == entry.id))
    db.commit()
    return _to_response(entry, user)


@router.delete('/{entry_id}')
def delete_glossary_entry(
    entry_id: str, request: Request, db: Session = Depends(get_db), _user: User = Depends(require_admin),
) -> dict[str, str]:
    enforce_rate_limit(request)
    entry = _get_entry(db, entry_id)
    # Explicit as well as ON DELETE CASCADE: SQLite enforces foreign keys
    # only when the connection enables them.
    db.execute(delete(CollectionGlossarySelection).where(CollectionGlossarySelection.entry_id == entry.id))
    db.delete(entry)
    db.commit()
    return {'status': 'deleted'}


# --- one knowledge space's selection ----------------------------------------------


def _visible_collection(db: Session, collection_id: str, user: User) -> tuple[Collection, CollectionRole]:
    collection = db.get(Collection, collection_id)
    role = collection_role(db, collection, user) if collection is not None else None
    if collection is None or role is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Collection not found')
    return collection, role


def _collection_glossary(db: Session, collection: Collection, can_edit: bool) -> CollectionGlossaryResponse:
    rows = db.execute(
        select(CollectionGlossarySelection, GlossaryEntry)
        .join(GlossaryEntry, GlossaryEntry.id == CollectionGlossarySelection.entry_id)
        .where(CollectionGlossarySelection.collection_id == collection.id, GlossaryEntry.status == APPROVED)
        .order_by(func.lower(GlossaryEntry.term), GlossaryEntry.created_at)
    ).all()
    return CollectionGlossaryResponse(
        items=[
            CollectionGlossaryItem(
                entry_id=entry.id,
                term=entry.term,
                meaning=entry.meaning,
                note=entry.note,
                override_meaning=selection.override_meaning,
                effective_meaning=selection.override_meaning or entry.meaning,
            )
            for selection, entry in rows
        ],
        can_edit=can_edit,
    )


@router_collections.get('/{collection_id}/glossary', response_model=CollectionGlossaryResponse)
def get_collection_glossary(
    collection_id: str, db: Session = Depends(get_db), user: User = Depends(get_current_user),
) -> CollectionGlossaryResponse:
    collection, role = _visible_collection(db, collection_id, user)
    return _collection_glossary(db, collection, role_at_least(role, CollectionRole.OWNER))


@router_collections.put('/{collection_id}/glossary', response_model=CollectionGlossaryResponse)
def update_collection_glossary(
    collection_id: str,
    payload: CollectionGlossaryUpdateRequest,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> CollectionGlossaryResponse:
    """Replaces the space's selection. Only approved entries; an empty or
    whitespace-only override means the catalog meaning applies."""
    enforce_rate_limit(request)
    collection, role = _visible_collection(db, collection_id, user)
    if not role_at_least(role, CollectionRole.OWNER):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail='Only a collection owner or an admin can do this')
    wanted: dict[str, str | None] = {}
    for item in payload.items:
        if item.entry_id in wanted:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail='entry_id must be unique')
        override = (item.override_meaning or '').strip()
        wanted[item.entry_id] = override or None
    if wanted:
        approved = set(db.scalars(
            select(GlossaryEntry.id).where(GlossaryEntry.id.in_(wanted), GlossaryEntry.status == APPROVED)
        ))
        if approved != set(wanted):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail='Only approved glossary entries can be selected'
            )
    db.execute(select(Collection.id).where(Collection.id == collection.id).with_for_update())
    current = {
        selection.entry_id: selection
        for selection in db.scalars(
            select(CollectionGlossarySelection).where(CollectionGlossarySelection.collection_id == collection.id)
        )
    }
    for entry_id, selection in current.items():
        if entry_id not in wanted:
            db.delete(selection)
    for entry_id, override in wanted.items():
        selection = current.get(entry_id)
        if selection is None:
            db.add(CollectionGlossarySelection(
                collection_id=collection.id, entry_id=entry_id, override_meaning=override, updated_by_id=user.id,
            ))
        elif selection.override_meaning != override:
            selection.override_meaning = override
            selection.updated_by_id = user.id
    db.commit()
    return _collection_glossary(db, collection, True)


# --- Weave-Runtime ------------------------------------------------------------------


@router_internal.get(
    '', response_model=GlossaryInternalResponse, dependencies=[Depends(require_service_caller('runtime'))]
)
def internal_glossary(
    response: Response,
    collections: list[str] = Query(default=[]),
    db: Session = Depends(get_db),
) -> GlossaryInternalResponse:
    """The effective glossary of the given spaces (slugs), for the bot's
    prompt. Runtime sends only the turn's already authorized scope, so no
    per-user check happens here; unknown slugs are ignored."""
    response.headers['Cache-Control'] = 'no-store'
    if len(collections) > MAX_INTERNAL_COLLECTIONS:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail='Too many collections')
    slugs = {slug for slug in collections if slug}
    if not slugs:
        return GlossaryInternalResponse(items=[])
    rows = db.execute(
        select(Collection.slug, Collection.name, GlossaryEntry.term, GlossaryEntry.meaning,
               CollectionGlossarySelection.override_meaning)
        .join(CollectionGlossarySelection, CollectionGlossarySelection.collection_id == Collection.id)
        .join(GlossaryEntry, GlossaryEntry.id == CollectionGlossarySelection.entry_id)
        .where(Collection.slug.in_(slugs), GlossaryEntry.status == APPROVED)
        .order_by(Collection.slug, func.lower(GlossaryEntry.term), GlossaryEntry.created_at)
    ).all()
    return GlossaryInternalResponse(items=[
        GlossaryInternalItem(
            collection=slug, collection_name=name, term=term, meaning=override or meaning, overridden=bool(override),
        )
        for slug, name, term, meaning, override in rows
    ])
