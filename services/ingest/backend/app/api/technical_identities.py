"""Technical identities ("Technische Identitaeten, MCP und
REST"): admin CRUD for standalone-integration credentials, and the internal
introspection endpoint Weave-Tools and Weave-API call to resolve one of
these tokens (see Weave-Tools' app/services/scope.py). The verification
itself lives in app/services/technical_identity.py, shared with this
service's own document APIs. Follows the same
three-router split as app/api/chat_provider.py / app/api/managed_bots.py:
`router_admin` (require_admin + origin_guard, at the router level) and
`router_internal` (this module's own static service-token gate, mirroring
chat_provider.py's `_require_runtime_token`).

Every mutation (create/update/rotate/revoke) writes one row to
technical_identity_audit; a DENIED introspection attempt is audited too --
a successful one is not (that would be one row per tool call; see
TechnicalIdentity.last_used_at for "was this identity used recently").
"""

from __future__ import annotations

import hmac
import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import aware_utc, origin_guard, require_admin, require_service_caller, require_session_admin
from app.api.managed_bots import _runtime_configs
from app.core.config import settings
from app.database.session import get_db
from app.models.models import (
    BotTombstone,
    ClientCertificate,
    Collection,
    ManagedBot,
    TechnicalIdentity,
    TechnicalIdentityAudit,
    User,
)
from app.schemas.client_certificates import ClientCertificateSummary
from app.schemas.technical_identities import (
    TechnicalIdentityAuditListResponse,
    TechnicalIdentityCreateRequest,
    TechnicalIdentityCreateResponse,
    TechnicalIdentityIntrospectionRequest,
    TechnicalIdentityIntrospectionResponse,
    TechnicalIdentityListResponse,
    TechnicalIdentityResponse,
    TechnicalIdentityUpdateRequest,
)
from app.services.security import enforce_rate_limit, hash_session_token
from app.services.technical_identity import (
    TOKEN_PREFIX,
    denial_reasons,
    find_by_token,
    readable_collections,
    touch_last_used,
)

logger = logging.getLogger(__name__)

router_admin = APIRouter(
    prefix='/api/v1/auth/admin/technical-identities',
    tags=['technical-identities-admin'],
    # Browser session of an admin only: a personal API token must not issue
    # technical identities.
    dependencies=[Depends(require_session_admin), Depends(origin_guard)],
)
router_internal = APIRouter(prefix='/api/v1/internal/technical-identities', tags=['technical-identities-internal'])

_TOKEN_PREFIX_LEN = 9
_DENIED_EVENT = 'introspected_denied'
_AUDIT_LIMIT_DEFAULT = 200
_AUDIT_LIMIT_MAX = 500


def _generate_token() -> str:
    return f'{TOKEN_PREFIX}{secrets.token_urlsafe(32)}'


def _audit(db: Session, *, identity_id: str | None, event: str, actor: str | None, details: dict | None = None) -> None:
    db.add(TechnicalIdentityAudit(identity_id=identity_id, event=event, actor=actor, details=details or {}))


def _audit_denied(db: Session, identity_id: str, reasons: dict[str, bool]) -> None:
    db.execute(select(TechnicalIdentity.id).where(TechnicalIdentity.id == identity_id).with_for_update())
    now = datetime.now(timezone.utc)
    rows = db.scalars(
        select(TechnicalIdentityAudit)
        .where(
            TechnicalIdentityAudit.identity_id == identity_id,
            TechnicalIdentityAudit.event == _DENIED_EVENT,
            TechnicalIdentityAudit.created_at >= now.replace(minute=0, second=0, microsecond=0),
        )
        .order_by(TechnicalIdentityAudit.created_at.desc())
    )
    row = next((
        row for row in rows
        if {name: value for name, value in row.details.items() if name not in ('count', 'last_seen_at')} == reasons
    ), None)
    if row is None:
        row = TechnicalIdentityAudit(identity_id=identity_id, event=_DENIED_EVENT, details={'count': 0}, created_at=now)
        db.add(row)
    row.details = {**reasons, 'count': row.details.get('count', 1) + 1, 'last_seen_at': now.isoformat()}
    db.commit()


def _response(identity: TechnicalIdentity) -> TechnicalIdentityResponse:
    return TechnicalIdentityResponse(
        id=identity.id,
        name=identity.name,
        description=identity.description,
        allowed_collections=list(identity.allowed_collections or []),
        allowed_bots=list(identity.allowed_bots or []),
        scopes=list(identity.scopes or []),
        enabled=identity.enabled,
        token_prefix=identity.token_prefix,
        created_at=identity.created_at,
        updated_at=identity.updated_at,
        last_used_at=identity.last_used_at,
        expires_at=identity.expires_at,
        revoked_at=identity.revoked_at,
        created_by=identity.created_by,
        auth_mode=identity.auth_mode,
        client_certificate_id=identity.client_certificate_id,
        client_certificate=ClientCertificateSummary(
            id=identity.client_certificate.id,
            name=identity.client_certificate.name,
            fingerprint_sha256=identity.client_certificate.fingerprint_sha256,
            not_after=identity.client_certificate.not_after,
        ) if identity.client_certificate is not None else None,
        search_defaults=dict(identity.search_defaults or {}),
        rate_limit_per_minute=identity.rate_limit_per_minute,
        log_search_questions=identity.log_search_questions,
    )


def _expires_at_from_days(days: int | None) -> datetime | None:
    return datetime.now(timezone.utc) + timedelta(days=days) if days is not None else None


def _validate_collections(collections: list[str], db: Session) -> None:
    """Same known-collection check as managed_bots.py's `_validate_references`:
    an unknown slug here would silently start granting access the moment a
    collection with that exact slug is later created, with no renewed admin
    review of this specific grant."""
    known = set(db.scalars(select(Collection.slug).where(Collection.slug.in_(collections))).all())
    unknown = sorted(set(collections) - known)
    if unknown:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f'Unbekannte Wissensbereiche: {", ".join(unknown)}',
        )


def _validate_bots(bot_ids: list[str], db: Session) -> None:
    """Same reason as `_validate_collections`, for bots: managed ones plus
    Runtime's own YAML roster, without deleted (tombstoned) ids. While the
    roster is unavailable an id that is not a managed bot cannot be checked,
    and nothing is ever granted unchecked."""
    if not bot_ids:
        return
    tombstoned = set(db.scalars(select(BotTombstone.id).where(BotTombstone.id.in_(bot_ids))).all())
    known = set(db.scalars(select(ManagedBot.id).where(ManagedBot.id.in_(bot_ids))).all()) - tombstoned
    missing = set(bot_ids) - known
    if missing - tombstoned:
        roster = _runtime_configs()
        if roster is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail='Die Bot-Liste von Weave-Runtime ist nicht erreichbar; neue Bots können gerade nicht zugewiesen werden.',
            )
        missing -= {str(config.get('id')) for config in roster} - tombstoned
    if missing:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f'Unbekannte Bots: {", ".join(sorted(missing))}',
        )


def _certificate_for_mode(
    db: Session, *, identity_id: str | None, auth_mode: str, certificate_id: str | None,
) -> ClientCertificate | None:
    """The certificate an mTLS mode selects, validated; None for 'bearer'.

    At most one live (not revoked) 'mtls' connection per certificate: a
    certificate-only call is mapped to its connection by fingerprint alone,
    so that lookup must be unambiguous. 'bearer_mtls' connections may share
    a certificate, the token tells them apart."""
    if auth_mode == 'bearer':
        return None
    if not certificate_id:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail='Für mTLS muss ein Client-Zertifikat ausgewählt sein.',
        )
    certificate = db.get(ClientCertificate, certificate_id)
    if certificate is None:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail='Unbekanntes Client-Zertifikat.')
    if aware_utc(certificate.not_after) <= datetime.now(timezone.utc):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail='Das Client-Zertifikat ist abgelaufen.'
        )
    if auth_mode == 'mtls':
        other = db.scalar(
            select(TechnicalIdentity.id).where(
                TechnicalIdentity.client_certificate_id == certificate.id,
                TechnicalIdentity.auth_mode == 'mtls',
                TechnicalIdentity.revoked_at.is_(None),
                TechnicalIdentity.id != (identity_id or ''),
            ).limit(1)
        )
        if other is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail='Dieses Zertifikat nutzt bereits eine andere Anbindung mit reinem mTLS.',
            )
    return certificate


def _get_or_404(db: Session, identity_id: str) -> TechnicalIdentity:
    identity = db.get(TechnicalIdentity, identity_id)
    if identity is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Technical identity not found')
    return identity


@router_admin.get('', response_model=TechnicalIdentityListResponse)
def list_technical_identities(request: Request, db: Session = Depends(get_db)) -> TechnicalIdentityListResponse:
    enforce_rate_limit(request)
    items = db.scalars(select(TechnicalIdentity).order_by(TechnicalIdentity.created_at.desc())).all()
    return TechnicalIdentityListResponse(items=[_response(item) for item in items])


@router_admin.post('', response_model=TechnicalIdentityCreateResponse, status_code=status.HTTP_201_CREATED)
def create_technical_identity(
    payload: TechnicalIdentityCreateRequest,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
) -> TechnicalIdentityCreateResponse:
    enforce_rate_limit(request)
    _validate_collections(payload.allowed_collections, db)
    _validate_bots(payload.allowed_bots, db)
    certificate = _certificate_for_mode(
        db, identity_id=None, auth_mode=payload.auth_mode, certificate_id=payload.client_certificate_id,
    )
    raw_token = _generate_token()
    identity = TechnicalIdentity(
        name=payload.name.strip(),
        description=(payload.description or '').strip() or None,
        allowed_collections=list(dict.fromkeys(payload.allowed_collections)),
        allowed_bots=list(dict.fromkeys(payload.allowed_bots)),
        scopes=list(dict.fromkeys(payload.scopes)),
        token_hash=hash_session_token(raw_token),
        token_prefix=raw_token[:_TOKEN_PREFIX_LEN],
        expires_at=_expires_at_from_days(payload.expires_in_days),
        auth_mode=payload.auth_mode,
        client_certificate=certificate,
        search_defaults=payload.search_defaults.stored() if payload.search_defaults else {},
        rate_limit_per_minute=payload.rate_limit_per_minute,
        log_search_questions=payload.log_search_questions,
        created_by=user.id,
    )
    db.add(identity)
    db.flush()
    _audit(db, identity_id=identity.id, event='created', actor=user.username, details={
        'name': identity.name, 'auth_mode': identity.auth_mode, 'client_certificate_id': identity.client_certificate_id,
        'scopes': identity.scopes, 'allowed_bots': identity.allowed_bots,
        'search_defaults': identity.search_defaults, 'rate_limit_per_minute': identity.rate_limit_per_minute,
        'log_search_questions': identity.log_search_questions,
    })
    db.commit()
    return TechnicalIdentityCreateResponse(**_response(identity).model_dump(), token=raw_token)


@router_admin.put('/{identity_id}', response_model=TechnicalIdentityResponse)
def update_technical_identity(
    identity_id: str,
    payload: TechnicalIdentityUpdateRequest,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
) -> TechnicalIdentityResponse:
    enforce_rate_limit(request)
    identity = _get_or_404(db, identity_id)

    changed: dict = {}
    if payload.name is not None and payload.name.strip() != identity.name:
        identity.name = payload.name.strip()
        changed['name'] = identity.name
    if payload.description is not None and payload.description.strip() != (identity.description or ''):
        identity.description = payload.description.strip() or None
        changed['description'] = True
    if payload.allowed_collections is not None:
        _validate_collections(payload.allowed_collections, db)
        new_collections = list(dict.fromkeys(payload.allowed_collections))
        if new_collections != list(identity.allowed_collections or []):
            identity.allowed_collections = new_collections
            changed['allowed_collections'] = new_collections
    if payload.allowed_bots is not None:
        # Only newly granted bots are checked: an unrelated edit (or a
        # narrowing) must work while Runtime's roster is unavailable.
        current_bots = list(identity.allowed_bots or [])
        new_bots = list(dict.fromkeys(payload.allowed_bots))
        _validate_bots([bot_id for bot_id in new_bots if bot_id not in current_bots], db)
        if new_bots != current_bots:
            identity.allowed_bots = new_bots
            changed['allowed_bots'] = new_bots
    if payload.scopes is not None:
        new_scopes = list(dict.fromkeys(payload.scopes))
        if new_scopes != list(identity.scopes or []):
            identity.scopes = new_scopes
            changed['scopes'] = new_scopes
    if payload.enabled is not None and payload.enabled != identity.enabled:
        identity.enabled = payload.enabled
        changed['enabled'] = identity.enabled
    if payload.clear_expiry:
        identity.expires_at = None
        changed['expires_at'] = None
    elif payload.expires_in_days is not None:
        identity.expires_at = _expires_at_from_days(payload.expires_in_days)
        changed['expires_at'] = 'set'
    if payload.auth_mode is not None or payload.client_certificate_id is not None:
        auth_mode = payload.auth_mode or identity.auth_mode
        certificate = _certificate_for_mode(
            db, identity_id=identity.id, auth_mode=auth_mode,
            certificate_id=payload.client_certificate_id or identity.client_certificate_id,
        )
        new_certificate_id = certificate.id if certificate is not None else None
        if auth_mode != identity.auth_mode:
            identity.auth_mode = auth_mode
            changed['auth_mode'] = auth_mode
        if new_certificate_id != identity.client_certificate_id:
            identity.client_certificate = certificate
            changed['client_certificate_id'] = new_certificate_id
    if 'search_defaults' in payload.model_fields_set:
        new_defaults = payload.search_defaults.stored() if payload.search_defaults else {}
        if new_defaults != (identity.search_defaults or {}):
            identity.search_defaults = new_defaults
            changed['search_defaults'] = new_defaults
    if 'rate_limit_per_minute' in payload.model_fields_set:
        if payload.rate_limit_per_minute != identity.rate_limit_per_minute:
            identity.rate_limit_per_minute = payload.rate_limit_per_minute
            changed['rate_limit_per_minute'] = payload.rate_limit_per_minute
    if payload.log_search_questions is not None and payload.log_search_questions != identity.log_search_questions:
        identity.log_search_questions = payload.log_search_questions
        changed['log_search_questions'] = payload.log_search_questions

    if changed:
        _audit(db, identity_id=identity.id, event='updated', actor=user.username, details=changed)
        db.commit()
    return _response(identity)


@router_admin.post('/{identity_id}/rotate', response_model=TechnicalIdentityCreateResponse)
def rotate_technical_identity(
    identity_id: str, request: Request, db: Session = Depends(get_db), user: User = Depends(require_admin),
) -> TechnicalIdentityCreateResponse:
    """Mint a new raw token for an existing identity, in place: same id and
    grants, new token_hash/token_prefix, last_used_at reset (the old token
    is gone, so its usage history no longer describes what's live)."""
    enforce_rate_limit(request)
    identity = _get_or_404(db, identity_id)

    raw_token = _generate_token()
    identity.token_hash = hash_session_token(raw_token)
    identity.token_prefix = raw_token[:_TOKEN_PREFIX_LEN]
    identity.last_used_at = None
    _audit(db, identity_id=identity.id, event='rotated', actor=user.username)
    db.commit()
    return TechnicalIdentityCreateResponse(**_response(identity).model_dump(), token=raw_token)


@router_admin.post('/{identity_id}/revoke', status_code=status.HTTP_204_NO_CONTENT)
def revoke_technical_identity(
    identity_id: str, request: Request, db: Session = Depends(get_db), user: User = Depends(require_admin),
) -> Response:
    """Sets revoked_at (irreversible -- see the model's own docstring).
    Idempotent: revoking an already-revoked identity is a no-op, not an
    error, since the caller's desired end state ("this identity must not
    work") is already true."""
    enforce_rate_limit(request)
    identity = _get_or_404(db, identity_id)
    if identity.revoked_at is None:
        identity.revoked_at = datetime.now(timezone.utc)
        _audit(db, identity_id=identity.id, event='revoked', actor=user.username)
        db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router_admin.get('/{identity_id}/audit', response_model=TechnicalIdentityAuditListResponse)
def list_technical_identity_audit(
    identity_id: str,
    request: Request,
    events: Literal['all', 'administration', 'denied'] = Query('all'),
    limit: int = Query(_AUDIT_LIMIT_DEFAULT, ge=1, le=_AUDIT_LIMIT_MAX),
    db: Session = Depends(get_db),
) -> TechnicalIdentityAuditListResponse:
    enforce_rate_limit(request)
    _get_or_404(db, identity_id)
    query = select(TechnicalIdentityAudit).where(TechnicalIdentityAudit.identity_id == identity_id)
    if events == 'administration':
        query = query.where(TechnicalIdentityAudit.event != _DENIED_EVENT)
    elif events == 'denied':
        query = query.where(TechnicalIdentityAudit.event == _DENIED_EVENT)
    rows = db.scalars(query.order_by(TechnicalIdentityAudit.created_at.desc()).limit(limit)).all()
    return TechnicalIdentityAuditListResponse(items=[
        {'id': r.id, 'event': r.event, 'actor': r.actor, 'details': r.details, 'created_at': r.created_at}
        for r in rows
    ])


# --- internal: the introspection call of Weave-Tools and Weave-API -----------

def _require_tools_introspection_token(request: Request) -> None:
    """Weave-Tools only (app/api/mcp_oauth.py): a static, shared Bearer
    secret gating who may call this endpoint at all
    -- deliberately NOT the technical identity's own token (unlike the
    Weave-API-authority pattern this endpoint otherwise mirrors), because
    the caller here is always Weave-Tools itself, resolving SOMEONE ELSE's
    token on their behalf, never presenting its own."""
    expected = settings.tools_introspection_token
    if not expected:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail='service misconfigured')
    authorization = request.headers.get('authorization', '')
    scheme, _, token = authorization.partition(' ')
    if scheme.lower() != 'bearer' or not token or not hmac.compare_digest(token.encode(), expected.encode()):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='invalid service token')


@router_internal.post(
    '/introspect',
    response_model=TechnicalIdentityIntrospectionResponse,
    # TOOLS_INTROSPECTION_TOKEN or API_INGEST_TOKEN: each caller keeps its one
    # token for Weave-Ingest.
    dependencies=[Depends(require_service_caller('tools', 'api'))],
)
def introspect_technical_identity(
    payload: TechnicalIdentityIntrospectionRequest, db: Session = Depends(get_db),
) -> TechnicalIdentityIntrospectionResponse:
    """Non-enumerating, mirrors Weave-API's own POST /internal/tokens/
    introspect: unknown/disabled/revoked/expired token all collapse into
    the exact same `{"active": false}`, HTTP 200 -- see the response
    schema's own docstring. A denied lookup (found but inactive) is
    audited; an unknown token is not (there is no identity_id to attach
    the audit row to, and auditing "someone probed a token that never
    existed" would need its own, un-keyed audit shape this table doesn't
    have).

    mTLS (auth_mode, migration 0075). `client_cert_fingerprint` comes from
    Weave-Tools, which computed it from the certificate its edge proxy
    verified. With a token, the token identifies the connection and its
    mode decides (technical_identity.denial_reasons). Without a token, the
    fingerprint identifies the one live 'mtls' connection selecting that
    certificate. Every denial is the same `{"active": false}`."""
    fingerprint = payload.client_cert_fingerprint
    if payload.token is not None:
        identity = find_by_token(db, payload.token)
    else:
        candidates = db.scalars(
            select(TechnicalIdentity)
            .join(ClientCertificate, TechnicalIdentity.client_certificate_id == ClientCertificate.id)
            .where(
                ClientCertificate.fingerprint_sha256 == fingerprint,
                TechnicalIdentity.auth_mode == 'mtls',
                TechnicalIdentity.revoked_at.is_(None),
            )
            .limit(2)
        ).unique().all()
        if len(candidates) > 1:
            # The admin API keeps this unique; reaching it means the data was
            # changed around it. Never guess which connection was meant.
            logger.warning('client certificate %s selected by several mTLS connections; denying', fingerprint)
            return TechnicalIdentityIntrospectionResponse(active=False)
        identity = candidates[0] if candidates else None
    if identity is None:
        return TechnicalIdentityIntrospectionResponse(active=False)

    details = denial_reasons(identity, token_presented=payload.token is not None, fingerprint=fingerprint)
    if details is not None:
        _audit_denied(db, identity.id, details)
        return TechnicalIdentityIntrospectionResponse(active=False)

    touch_last_used(db, identity)
    return TechnicalIdentityIntrospectionResponse(
        active=True,
        identity_id=identity.id,
        name=identity.name,
        allowed_collections=readable_collections(db, identity),
        allowed_bots=list(identity.allowed_bots or []),
        scopes=list(identity.scopes or []),
        expires_at=identity.expires_at,
        auth_mode=identity.auth_mode,
        search_defaults=dict(identity.search_defaults or {}),
        rate_limit_per_minute=identity.rate_limit_per_minute,
        log_search_questions=identity.log_search_questions,
    )
