"""Admin CRUD, owner maintenance (ADR 0008) and Runtime-only projection
for n8n-backed bots."""

import httpx
import logging
import yaml
from datetime import datetime, timezone
from typing import Literal

from pydantic import ValidationError

from fastapi import APIRouter, Body, Depends, File, Form, HTTPException, Query, Request, Response, UploadFile, status
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import BOT_ADMIN_ROLES, get_current_user, origin_guard, require_bot_admin, require_service_caller
from app.api.http_utils import _content_disposition
from app.core.config import settings
from app.database.session import get_db
from app.models.models import (
    BotGrant, BotRole, BotTombstone, ChatProviderConfig, Collection, ManagedBot, Team, TechnicalIdentity, User,
    UserRole,
)
from app.schemas.bot_document import BotDocument
from app.schemas.managed_bots import (
    BotGrantInput,
    BotGrantResponse,
    BotImportReport,
    BotImportWarningItem,
    ManagedBotAdminResponse,
    ManagedBotCreate,
    ManagedBotInternalListResponse,
    ManagedBotInternalResponse,
    ManagedBotListResponse,
    ManagedBotOwnerListResponse,
    ManagedBotOwnerResponse,
    ManagedBotOwnerUpdate,
    ManagedBotUpdate,
)
from app.services.bot_document import (
    MAX_DOCUMENT_BYTES,
    BotDocumentError,
    document_to_payload,
    dump_document,
    parse_document,
    row_to_document,
    runtime_dict_to_document,
)
from app.services.collection_access import collection_role
from app.services.security import (
    decrypt_managed_bot_auth_token,
    encrypt_managed_bot_auth_token,
    enforce_rate_limit,
)

logger = logging.getLogger(__name__)


router_admin = APIRouter(
    prefix='/api/v1/auth/admin/bots',
    tags=['managed-bots-admin'],
    dependencies=[Depends(require_bot_admin), Depends(origin_guard)],
)
router_internal = APIRouter(prefix='/api/v1/internal/bots', tags=['managed-bots-internal'])
router_owner = APIRouter(prefix='/api/v1/bots', tags=['managed-bots-owner'], dependencies=[Depends(origin_guard)])


def _grant_responses(row: ManagedBot) -> list[BotGrantResponse]:
    """Owners first, then users; persons before teams."""
    items = []
    for grant in row.grants:
        if grant.user is not None:
            items.append(BotGrantResponse(
                user_id=grant.user_id, role=grant.role, name=grant.user.username,
                team=grant.user.team.name if grant.user.team else None, is_active=grant.user.is_active,
            ))
        elif grant.team is not None:
            items.append(BotGrantResponse(team_id=grant.team_id, role=grant.role, name=grant.team.name))
    return sorted(items, key=lambda item: (item.role != BotRole.OWNER, item.team_id is not None, item.name.lower()))


def _admin_response(row: ManagedBot) -> ManagedBotAdminResponse:
    return ManagedBotAdminResponse(
        id=row.id,
        kind=row.kind,
        name=row.name,
        description=row.description,
        enabled=row.enabled,
        webhook_url=row.webhook_url,
        system_prompt=row.system_prompt,
        temperature=row.temperature,
        retrieval_enabled=row.retrieval_enabled,
        retrieval_filters=dict(row.retrieval_filters or {}),
        top_k=row.top_k,
        final_k=row.final_k,
        rerank=row.rerank,
        include_uncollected=row.include_uncollected,
        streaming=row.streaming,
        has_auth_token=bool(row.auth_token_encrypted),
        timeout_seconds=row.timeout_seconds,
        public=row.public,
        grants=_grant_responses(row),
        collections=list(row.collections or []),
        require_sources=row.require_sources,
        no_context_reply=row.no_context_reply,
        agent=dict(row.agent_config) if row.agent_config else None,
        config_extras=dict(row.config_extras) if row.config_extras else None,
        show_sources=row.show_sources,
        memory=row.memory,
        router_mode=row.router_mode,
        disclaimer=row.disclaimer,
        intake=dict(row.intake_config) if row.intake_config else None,
        blocked_topics=list(row.blocked_topics or []),
        blocked_topic_reply=row.blocked_topic_reply,
        collection_notices=list(row.collection_notices or []),
        min_score=row.min_score,
        clarify_below=row.clarify_below,
        weak_context_below=row.weak_context_below,
        query_rewrite=row.query_rewrite,
        uncertainty_hint=row.uncertainty_hint,
        llm_endpoint=row.llm_endpoint,
        llm_endpoints=list(row.llm_endpoints or []),
        created_at=row.created_at,
        updated_at=row.updated_at,
        source='managed',
        editable=True,
    )


def _runtime_bots(db: Session | None = None) -> list[ManagedBotAdminResponse]:
    return _runtime_roster(db) or []


def _runtime_configs() -> list[dict] | None:
    """The raw BotConfig dicts of Runtime's validated roster, or ``None``
    when it is unknown (no token configured or Runtime unreachable) --
    unlike an empty roster, that says nothing about which managed bots
    Runtime rejected. The export route reads these directly; the admin
    list goes through `_runtime_roster`'s projection."""
    if not settings.ingest_runtime_token:
        return None
    base_url = settings.runtime_bots_base_url.rstrip('/')
    # INGEST_RUNTIME_TOKEN opens /internal/bot-configs and no other Runtime
    # route -- the complete validated roster in one request.
    headers = {'Authorization': f'Bearer {settings.ingest_runtime_token}'}
    try:
        response = httpx.get(f'{base_url}/internal/bot-configs', headers=headers, timeout=5, trust_env=False)
        response.raise_for_status()
        items = response.json()
        if not isinstance(items, list):
            return None
    except (httpx.HTTPError, ValueError, TypeError, ValidationError):
        # Managed n8n bots remain administrable when Runtime is temporarily
        # unavailable; the next refresh exposes local YAML bots again. Logged,
        # because callers such as the space-deletion guard then check only
        # Ingest's own bots.
        logger.warning('Runtime bot roster unavailable; only managed bots are known', exc_info=True)
        return None
    return [item for item in items if isinstance(item, dict)]


def _runtime_config(bot_id: str) -> dict | None:
    return next((config for config in _runtime_configs() or [] if str(config.get('id')) == bot_id), None)


def _runtime_roster(db: Session | None = None) -> list[ManagedBotAdminResponse] | None:
    items = _runtime_configs()
    if items is None:
        return None
    # YAML bots name teams by id. Known ones become ordinary
    # user grants; unknown ids are still shown (without a team_id, never
    # matched by name) so the list doesn't claim the bot is closed, and are
    # dropped once an admin saves an override.
    teams_by_id = {team.id: team for team in db.scalars(select(Team)).all()} if db is not None else {}
    result = []
    for item in items:
        try:
            config = item
            bot_id = str(config['id'])
            name = str(config['name'])
        except (KeyError, TypeError, ValueError):
            continue
        retrieval = config.get('retrieval') or {}
        model = config.get('model') or {}
        n8n = config.get('n8n') or {}
        guard = config.get('guard') or {}
        permissions = config.get('permissions') or {}
        provider = model.get('provider') if isinstance(model, dict) else None
        kind = config.get('kind') or ('n8n' if provider == 'n8n' else 'llm')
        result.append(ManagedBotAdminResponse(
            id=bot_id, kind=kind, name=name, description=config.get('description'), enabled=True,
            webhook_url=n8n.get('webhook_url'), system_prompt=config.get('system_prompt'), temperature=model.get('temperature'),
            retrieval_enabled=bool(retrieval.get('enabled')), retrieval_filters=retrieval.get('filters') or {},
            top_k=retrieval.get('top_k'), final_k=retrieval.get('final_k'), rerank=bool(retrieval.get('rerank', True)),
            include_uncollected=bool(retrieval.get('include_uncollected', True)), streaming=bool(n8n.get('streaming', False)),
            has_auth_token=bool(n8n.get('auth_token')), timeout_seconds=n8n.get('timeout_seconds', 120),
            public=not (permissions.get('teams') or permissions.get('users')) if permissions.get('public') is None
            else bool(permissions.get('public')),
            grants=[
                BotGrantResponse(
                    team_id=team_id if team_id in teams_by_id else None, role=BotRole.USER,
                    name=teams_by_id[team_id].name if team_id in teams_by_id else str(team_id),
                )
                for team_id in permissions.get('teams') or []
            ],
            collections=list(retrieval.get('collections') or []),
            require_sources=bool(guard.get('require_sources', True)), no_context_reply=guard.get('no_context_reply', ''),
            min_score=guard.get('min_score'), clarify_below=guard.get('clarify_below'),
            weak_context_below=guard.get('weak_context_below'), query_rewrite=retrieval.get('query_rewrite'),
            uncertainty_hint=bool(guard.get('uncertainty_hint', True)),
            agent=config.get('agent'),
            show_sources=bool(config.get('show_sources', True)), disclaimer=config.get('disclaimer'),
            intake=config.get('intake'), blocked_topics=list(guard.get('blocked_topics') or []),
            blocked_topic_reply=guard.get('blocked_topic_reply'),
            collection_notices=list(config.get('collection_notices') or []),
            llm_endpoint=model.get('endpoint'), llm_endpoints=list(model.get('endpoints') or []),
            created_at=datetime.now(timezone.utc), updated_at=datetime.now(timezone.utc), source='runtime', editable=True,
        ))
    return result


def _validated_grants(db: Session, grants: list[BotGrantInput]) -> list[BotGrantInput]:
    """422 on unknown users/teams and on one subject named twice with
    different roles; exact duplicates collapse."""
    by_subject: dict[tuple[str | None, str | None], BotGrantInput] = {}
    for grant in grants:
        key = (grant.user_id, grant.team_id)
        previous = by_subject.get(key)
        if previous is not None and previous.role != grant.role:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f'Widersprüchliche Rollen für {grant.user_id or grant.team_id}',
            )
        by_subject[key] = grant
    user_ids = [user_id for user_id, _ in by_subject if user_id]
    team_ids = [team_id for _, team_id in by_subject if team_id]
    known = set(db.scalars(select(User.id).where(User.id.in_(user_ids))).all()) if user_ids else set()
    known |= set(db.scalars(select(Team.id).where(Team.id.in_(team_ids))).all()) if team_ids else set()
    unknown = sorted(set(user_ids + team_ids) - known)
    if unknown:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f'Unbekannte Personen oder Teams: {", ".join(unknown)}',
        )
    return list(by_subject.values())


def _validate_collections(db: Session, slugs: list[str]) -> None:
    known_collections = set(db.scalars(select(Collection.slug).where(Collection.slug.in_(slugs))).all())
    unknown_collections = sorted(set(slugs) - known_collections)
    if unknown_collections:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f'Unbekannte Wissensbereiche: {", ".join(unknown_collections)}',
        )


def _validate_llm_endpoints(db: Session, payload: ManagedBotCreate | ManagedBotUpdate) -> None:
    agent_on = payload.agent is not None and payload.agent.enabled
    subagent_endpoints = {sub.endpoint for sub in payload.agent.subagents if sub.endpoint} if agent_on else set()
    wanted = ({payload.llm_endpoint, *payload.llm_endpoints} | subagent_endpoints) - {None, '*'}
    if not wanted:
        return
    rows = {
        row.id: row
        for row in db.scalars(select(ChatProviderConfig).where(ChatProviderConfig.id.in_(wanted))).all()
    }
    unknown = sorted(wanted - set(rows) - {'default'})
    if unknown:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f'Unbekannte LLM-Endpoints: {", ".join(unknown)}',
        )
    # Runtime refuses a subagent endpoint without tool calls per turn; say so at save time.
    without_tools = sorted(
        endpoint for endpoint in subagent_endpoints if not getattr(rows.get(endpoint), 'supports_tools', False)
    )
    if without_tools:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f'LLM-Endpoints ohne Tool-Aufrufe können nicht für Subagenten genutzt werden: {", ".join(without_tools)}',
        )


def _scope_slugs(payload: ManagedBotCreate | ManagedBotUpdate) -> list[str]:
    """The bot's own spaces plus every subagent's: all must exist, or a
    later space created under a dangling slug would be searched at once."""
    subagents = payload.agent.subagents if payload.agent else []
    return list(dict.fromkeys([*payload.collections, *(slug for sub in subagents for slug in sub.collections)]))


def _row_scope_slugs(row: ManagedBot) -> set[str]:
    subagents = (row.agent_config or {}).get('subagents') or []
    return {*(row.collections or []), *(slug for sub in subagents for slug in sub.get('collections') or [])}


def _require_readable_scope(db: Session, user: User, slugs: list[str], previous: set[str]) -> None:
    """A bot admin -- unlike an admin -- may only attach spaces they can read
    themselves; spaces already on the bot may stay (same rule as owners)."""
    if user.role == UserRole.ADMIN:
        return
    added = [slug for slug in slugs if slug not in previous]
    collections = {c.slug: c for c in db.scalars(select(Collection).where(Collection.slug.in_(added))).all()} if added else {}
    unreadable = sorted(slug for slug in added if collection_role(db, collections[slug], user) is None)
    if unreadable:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f'Keine Leserechte für: {", ".join(unreadable)}',
        )


def _replace_grants(row: ManagedBot, grants: list[BotGrantInput]) -> None:
    """Replace the access list in place; a subject that stays keeps its row
    and only changes its role (see routes._replace_grants for why)."""
    wanted = {(grant.user_id, grant.team_id): grant.role for grant in grants}
    for existing in list(row.grants):
        key = (existing.user_id, existing.team_id)
        if key in wanted:
            existing.role = wanted.pop(key)
        else:
            row.grants.remove(existing)
    for (user_id, team_id), role in wanted.items():
        row.grants.append(BotGrant(user_id=user_id, team_id=team_id, role=role))


def _apply(row: ManagedBot, payload: ManagedBotCreate | ManagedBotUpdate, admin: User, grants: list[BotGrantInput]) -> None:
    next_url = payload.webhook_url
    url_changed = bool(row.webhook_url and row.webhook_url != next_url)
    row.name = payload.name
    row.kind = payload.kind
    row.description = payload.description
    row.enabled = payload.enabled
    row.webhook_url = next_url
    row.system_prompt = payload.system_prompt
    row.temperature = payload.temperature
    row.retrieval_enabled = payload.retrieval_enabled
    row.retrieval_filters = dict(payload.retrieval_filters)
    row.top_k = payload.top_k
    row.final_k = payload.final_k
    row.rerank = payload.rerank
    row.include_uncollected = payload.include_uncollected
    row.streaming = payload.streaming
    row.timeout_seconds = payload.timeout_seconds
    row.public = payload.public
    _replace_grants(row, grants)
    row.collections = list(payload.collections)
    row.require_sources = payload.require_sources
    row.no_context_reply = payload.no_context_reply
    row.min_score = payload.min_score
    row.clarify_below = payload.clarify_below
    row.weak_context_below = payload.weak_context_below
    row.query_rewrite = payload.query_rewrite
    row.uncertainty_hint = payload.uncertainty_hint
    row.agent_config = payload.agent.model_dump() if payload.agent else None
    extras = payload.config_extras.model_dump(exclude_none=True) if payload.config_extras else {}
    row.config_extras = extras or None
    row.show_sources = payload.show_sources
    row.disclaimer = payload.disclaimer
    row.memory = payload.memory
    row.router_mode = payload.router_mode
    row.intake_config = payload.intake.model_dump() if payload.intake else None
    row.blocked_topics = [topic.model_dump() for topic in payload.blocked_topics] or None
    row.blocked_topic_reply = payload.blocked_topic_reply
    row.collection_notices = [notice.model_dump() for notice in payload.collection_notices] or None
    row.llm_endpoint = payload.llm_endpoint
    row.llm_endpoints = list(payload.llm_endpoints)
    row.updated_by_id = admin.id
    if payload.auth_token:
        row.auth_token_encrypted = encrypt_managed_bot_auth_token(payload.auth_token.strip())
    elif payload.clear_auth_token or url_changed:
        row.auth_token_encrypted = None


@router_admin.get('', response_model=ManagedBotListResponse)
def list_managed_bots(request: Request, db: Session = Depends(get_db)) -> ManagedBotListResponse:
    enforce_rate_limit(request)
    rows = db.scalars(select(ManagedBot).order_by(ManagedBot.name, ManagedBot.id)).all()
    managed = [_admin_response(row) for row in rows]
    managed_ids = {item.id for item in managed}
    tombstoned_ids = set(db.scalars(select(BotTombstone.id)).all())
    roster = _runtime_roster(db)
    if roster is not None:
        # Runtime skips a managed bot it cannot validate (typically an n8n
        # webhook_url outside N8N_ALLOWED_BASE_URLS) without telling anyone;
        # an active bot missing from its roster never shows up in the chat.
        roster_ids = {item.id for item in roster}
        for item in managed:
            item.runtime_rejected = item.enabled and item.id not in roster_ids
    runtime = [item for item in roster or [] if item.id not in managed_ids and item.id not in tombstoned_ids]
    return ManagedBotListResponse(items=sorted(managed + runtime, key=lambda item: (item.name, item.id)))


def _create(db: Session, admin: User, payload: ManagedBotCreate) -> ManagedBotAdminResponse:
    if db.get(ManagedBot, payload.id) is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='Diese Bot-ID wird bereits verwendet.')
    grants = _validated_grants(db, payload.grants)
    _validate_collections(db, _scope_slugs(payload))
    _require_readable_scope(db, admin, _scope_slugs(payload), set())
    _validate_llm_endpoints(db, payload)
    # Re-creating a previously deleted Runtime/YAML bot restores it.
    tombstone = db.get(BotTombstone, payload.id)
    if tombstone is not None:
        db.delete(tombstone)
    row = ManagedBot(id=payload.id, name=payload.name, webhook_url=payload.webhook_url)
    _apply(row, payload, admin, grants)
    db.add(row)
    db.commit()
    db.refresh(row)
    return _admin_response(row)


def _update(db: Session, admin: User, bot_id: str, payload: ManagedBotUpdate) -> ManagedBotAdminResponse:
    row = db.get(ManagedBot, bot_id)
    previous_scope = _row_scope_slugs(row) if row is not None else set()
    if row is None:
        if bot_id not in {item.id for item in _runtime_bots()}:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Bot nicht gefunden.')
        # Updating a read-only Runtime/YAML bot creates a managed override and
        # must undo a prior delete suppression for that same ID.
        tombstone = db.get(BotTombstone, bot_id)
        if tombstone is not None:
            db.delete(tombstone)
        row = ManagedBot(id=bot_id, name=payload.name, webhook_url=payload.webhook_url)
        db.add(row)
    else:
        tombstone = db.get(BotTombstone, bot_id)
        if tombstone is not None:
            db.delete(tombstone)
    grants = _validated_grants(db, payload.grants)
    _validate_collections(db, _scope_slugs(payload))
    _require_readable_scope(db, admin, _scope_slugs(payload), previous_scope)
    _validate_llm_endpoints(db, payload)
    _apply(row, payload, admin, grants)
    db.commit()
    db.refresh(row)
    return _admin_response(row)


@router_admin.post('', response_model=ManagedBotAdminResponse, status_code=status.HTTP_201_CREATED)
def create_managed_bot(
    payload: ManagedBotCreate,
    request: Request,
    admin: User = Depends(require_bot_admin),
    db: Session = Depends(get_db),
) -> ManagedBotAdminResponse:
    enforce_rate_limit(request)
    return _create(db, admin, payload)


def _parse_import_document(raw: bytes, filename: str) -> BotDocument:
    """parse_document behind a refusal of YAML anchors and aliases
    safe_load expands every alias, so a 256 KiB file with one
    anchored subagent referenced ~28,000 times becomes >10^9 elements to
    validate. A bot document never needs them, and the bare event stream
    shows them without constructing anything."""
    if len(raw) <= MAX_DOCUMENT_BYTES:
        try:
            for event in yaml.parse(raw, Loader=yaml.SafeLoader):
                if isinstance(event, yaml.AliasEvent) or getattr(event, 'anchor', None) is not None:
                    raise BotDocumentError([f'{filename}: YAML-Anker und -Aliase (& und *) werden nicht unterstützt.'])
        except yaml.YAMLError:
            pass  # not parseable: parse_document below reports the syntax error itself
    return parse_document(raw, filename)


@router_admin.post('/import', response_model=BotImportReport)
async def import_managed_bot(
    request: Request,
    response: Response,
    file: UploadFile = File(...),
    dry_run_field: str | None = Form(None, alias='dry_run'),
    on_conflict: Literal['fail', 'overwrite'] = Form('fail'),
    bot_id: str | None = Form(None),
    admin: User = Depends(require_bot_admin),
    db: Session = Depends(get_db),
) -> BotImportReport:
    """Import a bot document (contracts/bot-document.md). The dry run
    always answers 200 with the report; an applied import answers 409 when
    an existing bot blocks it and 422 when the document itself does."""
    enforce_rate_limit(request)
    # Read as a string on purpose: since fastapi 0.147 a missing `bool` form
    # field parses as False whatever its default (even Form(...)), which would
    # apply the import. Only an explicit false value leaves the dry run.
    dry_run = (dry_run_field or '').strip().lower() not in {'false', '0', 'off', 'f', 'n', 'no'}
    filename = file.filename or 'bot.yaml'
    raw = await file.read(MAX_DOCUMENT_BYTES + 1)
    try:
        # CPU-bound (YAML + validation): off the event loop.
        doc = await run_in_threadpool(_parse_import_document, raw, filename)
    except BotDocumentError as exc:
        if not dry_run:
            response.status_code = status.HTTP_422_UNPROCESSABLE_CONTENT
        return BotImportReport(action='blocked', errors=exc.errors)
    target_id = (bot_id or '').strip().lower() or doc.id
    try:
        target_id = ManagedBotCreate.validate_id(target_id)
    except ValueError as exc:
        if not dry_run:
            response.status_code = status.HTTP_422_UNPROCESSABLE_CONTENT
        return BotImportReport(schema_version=doc.schema_version, bot_id=target_id, name=doc.name,
                               action='blocked', errors=[f'bot_id: {exc}'])
    row = db.get(ManagedBot, target_id)
    conflict: Literal['managed', 'runtime', 'tombstoned'] | None = None
    if row is not None:
        conflict = 'managed'
    elif db.get(BotTombstone, target_id) is not None:
        conflict = 'tombstoned'
    elif target_id in {item.id for item in _runtime_bots()}:
        conflict = 'runtime'
    action: Literal['create', 'overwrite', 'blocked'] = 'create' if conflict is None else 'overwrite'
    errors: list[str] = []
    if conflict is not None and on_conflict != 'overwrite':
        action = 'blocked'
        errors.append({
            'managed': f'Ein verwalteter Bot mit der ID {target_id!r} existiert bereits.',
            'runtime': f'Ein Konfigurationsbot mit der ID {target_id!r} existiert bereits in Weave-Runtime.',
            'tombstoned': f'Ein Bot mit der ID {target_id!r} wurde gelöscht; Überschreiben stellt ihn wieder her.',
        }[conflict] + ' Wähle „Bestehenden Bot überschreiben“ oder eine andere ID.')
    warnings: list[BotImportWarningItem] = []
    payload = None
    try:
        payload, raw_warnings = document_to_payload(
            doc, bot_id=target_id, existing_row=row, as_update=conflict in ('managed', 'runtime'),
        )
        warnings = [BotImportWarningItem(code=item.code, detail=item.detail) for item in raw_warnings]
    except BotDocumentError as exc:
        errors.extend(exc.errors)
    if payload is not None:
        previous_scope = _row_scope_slugs(row) if row is not None else set()
        for check in (
            lambda: _validate_collections(db, _scope_slugs(payload)),
            lambda: _require_readable_scope(db, admin, _scope_slugs(payload), previous_scope),
            lambda: _validate_llm_endpoints(db, payload),
        ):
            try:
                check()
            except HTTPException as exc:
                errors.append(str(exc.detail))
    if errors:
        action = 'blocked'
    report = BotImportReport(
        schema_version=doc.schema_version, bot_id=target_id, name=doc.name,
        kind='n8n' if doc.model.provider == 'n8n' else 'llm',
        conflict=conflict, action=action, warnings=warnings, errors=errors,
    )
    if dry_run:
        return report
    if action == 'blocked':
        response.status_code = (
            status.HTTP_409_CONFLICT if conflict is not None and on_conflict != 'overwrite'
            else status.HTTP_422_UNPROCESSABLE_CONTENT
        )
        return report
    assert payload is not None
    if isinstance(payload, ManagedBotUpdate):
        report.bot = _update(db, admin, target_id, payload)
    else:
        report.bot = _create(db, admin, payload)
    report.applied = True
    return report


@router_admin.get('/{bot_id}/export')
def export_managed_bot(
    bot_id: str,
    request: Request,
    fmt: Literal['yaml', 'json'] = Query('yaml', alias='format'),
    db: Session = Depends(get_db),
) -> Response:
    """The bot as a portable bot document (contracts/bot-document.md):
    a managed row, else Runtime's YAML bot. Never contains the secret or
    the grants."""
    enforce_rate_limit(request)
    row = db.get(ManagedBot, bot_id)
    if row is not None:
        doc = row_to_document(row)
    else:
        config = _runtime_config(bot_id)
        if config is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Bot nicht gefunden.')
        try:
            doc = runtime_dict_to_document(config)
        except ValidationError as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail='Die Bot-Konfiguration aus Weave-Runtime entspricht nicht dem Bot-Dokument-Schema.',
            ) from exc
    return Response(
        content=dump_document(doc, fmt),
        media_type='application/yaml' if fmt == 'yaml' else 'application/json',
        headers={
            'Content-Disposition': _content_disposition('attachment', f'{bot_id}.bot.{fmt}'),
            'Cache-Control': 'no-store',
        },
    )


@router_admin.put('/{bot_id}', response_model=ManagedBotAdminResponse)
def update_managed_bot(
    bot_id: str,
    payload: ManagedBotUpdate,
    request: Request,
    admin: User = Depends(require_bot_admin),
    db: Session = Depends(get_db),
) -> ManagedBotAdminResponse:
    enforce_rate_limit(request)
    return _update(db, admin, bot_id, payload)


@router_admin.delete('/{bot_id}')
def delete_managed_bot(
    bot_id: str,
    request: Request,
    admin: User = Depends(require_bot_admin),
    db: Session = Depends(get_db),
) -> dict[str, str]:
    enforce_rate_limit(request)
    row = db.get(ManagedBot, bot_id)
    if row is None:
        # Runtime's bundled YAML bots are visible in this admin surface but
        # cannot be removed from disk.  Record their deletion so Runtime can
        # suppress them across roster refreshes.
        if bot_id not in {item.id for item in _runtime_bots()}:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Bot nicht gefunden.')
    # Same rule as delete_collection: a bot created later under this id
    # must not inherit the chat access of an active technical identity.
    granted_bots = db.scalars(
        select(TechnicalIdentity.allowed_bots).where(TechnicalIdentity.revoked_at.is_(None))
    ).all()
    if any(bot_id in (bots or []) for bots in granted_bots):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail='Der Bot ist noch einer technischen Identität zugeordnet. Bitte entferne zuerst diese Zuordnung.',
        )
    if row is not None:
        db.delete(row)
    tombstone = db.get(BotTombstone, bot_id)
    if tombstone is None:
        db.add(BotTombstone(id=bot_id, deleted_by_id=admin.id))
    else:
        tombstone.deleted_by_id = admin.id
    db.commit()
    return {'status': 'deleted'}


@router_internal.get(
    '', response_model=ManagedBotInternalListResponse, dependencies=[Depends(require_service_caller('runtime'))]
)
def internal_managed_bots(response: Response, db: Session = Depends(get_db)) -> ManagedBotInternalListResponse:
    response.headers['Cache-Control'] = 'no-store'
    rows = db.scalars(select(ManagedBot).where(ManagedBot.enabled.is_(True)).order_by(ManagedBot.id)).all()
    disabled_ids = set(db.scalars(select(BotTombstone.id)).all())
    disabled_ids.update(db.scalars(select(ManagedBot.id).where(ManagedBot.enabled.is_(False))).all())
    items: list[ManagedBotInternalResponse] = []
    for row in rows:
        try:
            auth_token = decrypt_managed_bot_auth_token(row.auth_token_encrypted) if row.auth_token_encrypted else ''
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=f'credential unavailable for bot {row.id}',
            ) from exc
        items.append(ManagedBotInternalResponse(
            id=row.id,
            kind=row.kind,
            name=row.name,
            description=row.description,
            webhook_url=row.webhook_url,
            system_prompt=row.system_prompt,
            temperature=row.temperature,
            retrieval_enabled=row.retrieval_enabled,
            retrieval_filters=dict(row.retrieval_filters or {}),
            top_k=row.top_k,
            final_k=row.final_k,
            rerank=row.rerank,
            include_uncollected=row.include_uncollected,
            streaming=row.streaming,
            auth_token=auth_token,
            timeout_seconds=row.timeout_seconds,
            # Team ids, never names.
            teams=sorted(grant.team_id for grant in row.grants if grant.team_id is not None),
            users=sorted(grant.user_id for grant in row.grants if grant.user_id is not None),
            public=row.public,
            collections=list(row.collections or []),
            require_sources=row.require_sources,
            no_context_reply=row.no_context_reply,
            agent=dict(row.agent_config) if row.agent_config else None,
            min_score=row.min_score,
            clarify_below=row.clarify_below,
            weak_context_below=row.weak_context_below,
            query_rewrite=row.query_rewrite,
            uncertainty_hint=row.uncertainty_hint,
            show_sources=row.show_sources,
            memory=row.memory,
            router_mode=row.router_mode,
            disclaimer=row.disclaimer,
            intake=dict(row.intake_config) if row.intake_config and row.kind == 'llm' else None,
            blocked_topics=list(row.blocked_topics or []),
            blocked_topic_reply=row.blocked_topic_reply,
            collection_notices=list(row.collection_notices or []),
            llm_endpoint=row.llm_endpoint,
            llm_endpoints=list(row.llm_endpoints or []),
            **{key: value for key, value in (row.config_extras or {}).items() if value is not None},
        ))
    return ManagedBotInternalListResponse(items=items, disabled_ids=sorted(disabled_ids))


# --- Owner maintenance (ADR 0008) --------------------------------------------

def _owner_response(row: ManagedBot) -> ManagedBotOwnerResponse:
    return ManagedBotOwnerResponse(
        id=row.id,
        kind=row.kind,
        name=row.name,
        description=row.description,
        enabled=row.enabled,
        system_prompt=row.system_prompt,
        retrieval_enabled=row.retrieval_enabled,
        collections=list(row.collections or []),
        require_sources=row.require_sources,
        no_context_reply=row.no_context_reply,
        min_score=row.min_score,
        clarify_below=row.clarify_below,
        weak_context_below=row.weak_context_below,
        query_rewrite=row.query_rewrite,
        uncertainty_hint=row.uncertainty_hint,
        public=row.public,
        grants=_grant_responses(row),
        updated_at=row.updated_at,
    )


def _owned_bot(db: Session, bot_id: str, user: User) -> ManagedBot:
    """404 unless ``user`` owns the bot (or is an admin) -- never reveals
    that a bot the caller doesn't own exists."""
    row = db.get(ManagedBot, bot_id)
    if row is None or (
        user.role not in BOT_ADMIN_ROLES
        and not any(grant.user_id == user.id and grant.role == BotRole.OWNER for grant in row.grants)
    ):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Bot nicht gefunden.')
    return row


@router_owner.get('', response_model=ManagedBotOwnerListResponse)
def list_owned_bots(
    request: Request, db: Session = Depends(get_db), user: User = Depends(get_current_user)
) -> ManagedBotOwnerListResponse:
    """The managed bots the caller owns. Admins use the admin surface for
    every bot; here they too only see their own."""
    enforce_rate_limit(request)
    rows = db.scalars(
        select(ManagedBot)
        .join(BotGrant, BotGrant.bot_id == ManagedBot.id)
        .where(BotGrant.user_id == user.id, BotGrant.role == BotRole.OWNER)
        .order_by(ManagedBot.name, ManagedBot.id)
    ).all()
    return ManagedBotOwnerListResponse(items=[_owner_response(row) for row in rows])


@router_owner.patch('/{bot_id}', response_model=ManagedBotOwnerResponse)
def update_owned_bot(
    bot_id: str,
    payload: ManagedBotOwnerUpdate,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> ManagedBotOwnerResponse:
    """Owners maintain the content and the users of their bot; the
    connection and the owners themselves stay with the administrators."""
    enforce_rate_limit(request)
    row = _owned_bot(db, bot_id, user)
    if payload.description is not None:
        row.description = payload.description.strip() or None
    if payload.system_prompt is not None:
        prompt = payload.system_prompt.strip()
        if row.kind == 'llm' and not prompt:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail='LLM-Bots brauchen einen Systemprompt.')
        row.system_prompt = prompt or None
    if payload.collections is not None:
        _validate_collections(db, payload.collections)
        # An empty list means "every space the asker can read": emptying a
        # restricted bot widens it past what the owner may assign, so only
        # an administrator may lift the restriction.
        if not payload.collections and row.collections and user.role != UserRole.ADMIN:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail='Nur Admins können die Einschränkung auf Wissensbereiche aufheben.',
            )
        # An owner may only attach spaces they can read themselves; spaces
        # an administrator attached before may stay.
        added = [slug for slug in payload.collections if slug not in (row.collections or [])]
        collections = {c.slug: c for c in db.scalars(select(Collection).where(Collection.slug.in_(added))).all()} if added else {}
        unreadable = sorted(slug for slug in added if collection_role(db, collections[slug], user) is None)
        if unreadable:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f'Keine Leserechte für: {", ".join(unreadable)}',
            )
        row.collections = list(payload.collections)
    if payload.require_sources is not None:
        row.require_sources = payload.require_sources
    if payload.no_context_reply is not None:
        reply = payload.no_context_reply.strip()
        if not reply:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail='no_context_reply cannot be empty')
        row.no_context_reply = reply
    for field in ('min_score', 'clarify_below', 'weak_context_below', 'query_rewrite'):
        if field in payload.model_fields_set:
            setattr(row, field, getattr(payload, field))
    if payload.uncertainty_hint is not None:
        row.uncertainty_hint = payload.uncertainty_hint
    if payload.public is not None:
        row.public = payload.public
    if payload.grants is not None:
        owners = [
            BotGrantInput(user_id=grant.user_id, role=BotRole.OWNER)
            for grant in row.grants if grant.role == BotRole.OWNER
        ]
        owner_ids = {grant.user_id for grant in owners}
        users = [grant for grant in _validated_grants(db, payload.grants) if grant.user_id not in owner_ids]
        _replace_grants(row, owners + users)
    row.updated_by_id = user.id
    db.commit()
    db.refresh(row)
    return _owner_response(row)


# --- Owner: the full bot settings (same editor as the administrators) --------

# The technical connection of an n8n bot and its widening switch for
# documents without a space stay with the administrators: an owner's save
# keeps whatever the bot has.
_ADMIN_ONLY_FIELDS = ('kind', 'webhook_url', 'streaming', 'timeout_seconds', 'include_uncollected')


def _owner_config_response(row: ManagedBot) -> ManagedBotAdminResponse:
    # Never the n8n webhook address: it is the connection, not the content.
    return _admin_response(row).model_copy(update={'webhook_url': None})


@router_owner.get('/llm-endpoints')
def list_owner_llm_endpoints(
    request: Request, db: Session = Depends(get_db), user: User = Depends(get_current_user)
) -> dict:
    """The LLM endpoints an owner can pick for their bot -- names and models
    only, never addresses or keys. Only for bot owners and admins."""
    enforce_rate_limit(request)
    owns_bot = db.scalars(
        select(BotGrant.bot_id).where(BotGrant.user_id == user.id, BotGrant.role == BotRole.OWNER)
    ).first()
    if owns_bot is None and user.role not in BOT_ADMIN_ROLES:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Nicht gefunden.')
    rows = db.scalars(select(ChatProviderConfig)).all()
    rows = sorted(rows, key=lambda row: (row.id != 'default', (row.name or row.id).lower()))
    return {'items': [
        {'id': row.id, 'name': row.name, 'model': row.model, 'enabled': row.enabled, 'supports_tools': row.supports_tools}
        for row in rows
    ]}


@router_owner.get('/{bot_id}/config', response_model=ManagedBotAdminResponse)
def get_owned_bot_config(
    bot_id: str, request: Request, db: Session = Depends(get_db), user: User = Depends(get_current_user)
) -> ManagedBotAdminResponse:
    """Every setting of a bot the caller owns, as the admin editor shows it."""
    enforce_rate_limit(request)
    return _owner_config_response(_owned_bot(db, bot_id, user))


@router_owner.put('/{bot_id}/config', response_model=ManagedBotAdminResponse)
def update_owned_bot_config(
    bot_id: str,
    request: Request,
    body: dict = Body(...),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> ManagedBotAdminResponse:
    """An owner saves every setting an administrator can, with the same
    checks (spaces the owner can read, valid endpoints, valid agent
    block). Kept from the bot: the n8n connection and its token, the
    uncollected-documents switch and the owners themselves. The body is
    the admin editor's ManagedBotUpdate; the kept fields are filled in from
    the bot BEFORE validation, since the owner never sees the connection."""
    enforce_rate_limit(request)
    row = _owned_bot(db, bot_id, user)
    try:
        payload = ManagedBotUpdate.model_validate({
            **body,
            **{field: getattr(row, field) for field in _ADMIN_ONLY_FIELDS},
            'auth_token': None,
            'clear_auth_token': False,
        })
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=exc.errors(include_url=False, include_context=False),
        ) from exc
    if not payload.collections and row.collections and user.role != UserRole.ADMIN:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='Nur Admins können die Einschränkung auf Wissensbereiche aufheben.',
        )
    owners = [
        BotGrantInput(user_id=grant.user_id, role=BotRole.OWNER)
        for grant in row.grants if grant.role == BotRole.OWNER and grant.user_id
    ]
    owner_ids = {grant.user_id for grant in owners}
    users = [
        grant for grant in _validated_grants(db, [grant for grant in payload.grants if grant.role == BotRole.USER])
        if grant.user_id not in owner_ids
    ]
    _validate_collections(db, _scope_slugs(payload))
    _require_readable_scope(db, user, _scope_slugs(payload), _row_scope_slugs(row))
    _validate_llm_endpoints(db, payload)
    _apply(row, payload, user, owners + users)
    db.commit()
    db.refresh(row)
    return _owner_config_response(row)
