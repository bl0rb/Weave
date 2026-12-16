"""Verification and grants of technical identities (`wti_` tokens).

One set of rules for both consumers: the introspection endpoint other
services call (app/api/technical_identities.py) and this service's own
document APIs (app/api/deps.py's get_current_user). Kept free of app.api
imports, because app/api/technical_identities.py itself imports deps.py.

On the document APIs such a caller is a TRANSIENT `User` (transient_user):
never added to a session and without a row in `users`, since a real row
could be given a password, a role or knowledge-space grants. Two
consequences: its id must never be written into a foreign key to `users`,
and everything it may do comes from the TechnicalGrant attached to it.
"""

from __future__ import annotations

import hmac
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.models import Collection, TechnicalIdentity, User, UserRole
from app.services.security import hash_session_token

# Raw token shape: 'wti_' + 32 bytes of urlsafe randomness. Consumers tell a
# technical-identity token apart from every other credential purely by this
# prefix (contracts/technical-identities.md), never by a client-declared
# type field.
TOKEN_PREFIX = 'wti_'

# last_used_at is touched at most this often -- identical bound and reasoning
# to API_TOKEN_TOUCH_THRESHOLD in app/api/deps.py.
_LAST_USED_TOUCH_THRESHOLD = timedelta(seconds=60)

# Set on the request's transient User. Never a mapped column.
_GRANT_ATTRIBUTE = '_weave_technical_grant'


@dataclass(frozen=True)
class TechnicalGrant:
    identity_id: str
    name: str
    scopes: frozenset[str]
    # Slugs, without "Nur im Chat" spaces.
    collections: frozenset[str]


def _aware_utc(value: datetime) -> datetime:
    """SQLite returns naive datetimes; every stored value is UTC."""
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def find_by_token(db: Session, raw_token: str) -> TechnicalIdentity | None:
    return db.scalar(select(TechnicalIdentity).where(TechnicalIdentity.token_hash == hash_session_token(raw_token)))


def denial_reasons(
    identity: TechnicalIdentity, *, token_presented: bool, fingerprint: str | None = None
) -> dict[str, bool] | None:
    """None while `identity` may act with the presented credentials, else
    what was checked and which of it failed -- for the audit trail or log,
    never for the caller.

    'bearer' ignores any fingerprint, 'bearer_mtls' also requires the
    fingerprint of its selected certificate, 'mtls' rejects the token (it
    must not stand in for the certificate). In every mode with a certificate,
    the certificate must be inside its validity window."""
    now = datetime.now(timezone.utc)
    reasons = {
        'revoked': identity.revoked_at is not None,
        'disabled': not identity.enabled,
        'expired': identity.expires_at is not None and _aware_utc(identity.expires_at) <= now,
    }
    if identity.auth_mode != 'bearer':
        certificate = identity.client_certificate
        reasons['auth_mode_mismatch'] = identity.auth_mode == 'mtls' and token_presented
        reasons['certificate_mismatch'] = (
            certificate is None or fingerprint is None or not hmac.compare_digest(certificate.fingerprint_sha256, fingerprint)
        )
        reasons['certificate_expired'] = certificate is not None and not (
            _aware_utc(certificate.not_before) <= now < _aware_utc(certificate.not_after)
        )
    return reasons if any(reasons.values()) else None


def touch_last_used(db: Session, identity: TechnicalIdentity) -> None:
    now = datetime.now(timezone.utc)
    if identity.last_used_at is None or now - _aware_utc(identity.last_used_at) > _LAST_USED_TOUCH_THRESHOLD:
        identity.last_used_at = now
        db.commit()


def readable_collections(db: Session, identity: TechnicalIdentity) -> list[str]:
    """The granted slugs in their stored order, without "Nur im Chat" spaces:
    a technical identity is always an external caller, so such a space is
    never part of its scope -- even when an admin assigned it, or flagged the
    space only after the assignment."""
    granted = list(identity.allowed_collections or [])
    if not granted:
        return []
    chat_only = set(db.scalars(
        select(Collection.slug).where(Collection.slug.in_(granted), Collection.chat_only.is_(True))
    ).all())
    return [slug for slug in granted if slug not in chat_only]


def transient_user(db: Session, identity: TechnicalIdentity) -> User:
    """The caller object of the document APIs, see the module docstring."""
    user = User(id=identity.id, username=identity.name, role=UserRole.USER, is_active=True)
    setattr(user, _GRANT_ATTRIBUTE, TechnicalGrant(
        identity_id=identity.id,
        name=identity.name,
        scopes=frozenset(identity.scopes or []),
        collections=frozenset(readable_collections(db, identity)),
    ))
    return user


def technical_grant(user: User) -> TechnicalGrant | None:
    """The grant of a technical identity; None for every human user."""
    return getattr(user, _GRANT_ATTRIBUTE, None)


def identity_names(db: Session, identity_ids: Iterable[str | None]) -> dict[str, str]:
    """identity id -> name, for showing who uploaded a document whose
    Job.technical_identity_id is set (its owner_id is NULL then)."""
    ids = {identity_id for identity_id in identity_ids if identity_id}
    if not ids:
        return {}
    rows = db.execute(select(TechnicalIdentity.id, TechnicalIdentity.name).where(TechnicalIdentity.id.in_(ids))).all()
    return {identity_id: name for identity_id, name in rows}
