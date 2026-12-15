"""Which LLM may see a knowledge space's content (ADR 0011).

The one place that decides it: the space's own access when its owner set one
up, else the global provider once an admin approved it, else none. Every LLM
call on a space's content -- here, in Weave-Runtime and in Weave-Knowledge --
asks this module (the others through app/api/llm_access.py's internal route).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from urllib.parse import urlsplit

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.models import ChatProviderConfig, CollectionLlmAccess
from app.services import security
from app.services.chat_provider import normalize_base_url

logger = logging.getLogger(__name__)

APPROVED = 'approved'
DEFAULT_ENDPOINT_ID = 'default'


@dataclass(frozen=True)
class LlmTarget:
    """One usable endpoint, detached from the database session."""

    name: str
    base_url: str
    model: str
    api_key: str
    timeout_seconds: float
    temperature: float | None


def is_private_allowlisted(base_url: str) -> bool:
    parts = urlsplit(base_url)
    port = parts.port or (443 if parts.scheme == 'https' else 80)
    allowed = {entry.strip().lower() for entry in settings.chat_llm_private_host_allowlist}
    return f'{(parts.hostname or "").lower()}:{port}' in allowed


def normalize_own_base_url(raw: str) -> str:
    """An owner's address: https, unless an admin allowlisted the host. That
    it is public is checked on every connection, not here: DNS can change."""
    base_url = normalize_base_url(raw)
    if not base_url.startswith('https://') and not is_private_allowlisted(base_url):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail='Ein eigener LLM-Zugang braucht eine https-Adresse',
        )
    return base_url


def has_own(row: CollectionLlmAccess | None) -> bool:
    return row is not None and row.enabled and bool(row.base_url and row.model)


def effective_mode(row: CollectionLlmAccess | None) -> str:
    if has_own(row):
        return 'own'
    return 'global' if row is not None and row.global_status == APPROVED else 'none'


def own_target(row: CollectionLlmAccess) -> LlmTarget | None:
    """None when the stored key cannot be read -- never a reason to use the
    global LLM instead."""
    try:
        api_key = security.decrypt_chat_provider_api_key(row.api_key_encrypted) if row.api_key_encrypted else ''
    except ValueError:
        logger.warning('LLM key of knowledge space %s cannot be decrypted', row.collection_id)
        return None
    return LlmTarget(
        name=row.model, base_url=row.base_url, model=row.model, api_key=api_key,
        timeout_seconds=float(row.timeout_seconds or 60.0), temperature=row.temperature,
    )


def global_target(db: Session) -> LlmTarget | None:
    row = db.get(ChatProviderConfig, DEFAULT_ENDPOINT_ID)
    if row is None or not row.enabled or not row.base_url or not row.model:
        return None
    return LlmTarget(
        name=row.name or DEFAULT_ENDPOINT_ID, base_url=row.base_url, model=row.model,
        api_key=security.decrypt_chat_provider_api_key(row.api_key_encrypted) if row.api_key_encrypted else '',
        timeout_seconds=float(row.timeout_seconds or 60.0), temperature=row.temperature,
    )


def target_for(db: Session, collection_id: str | None) -> LlmTarget | None:
    """The endpoint for content of this space; None: no LLM may see it. A
    document without a knowledge space has no owner and uses the global one."""
    if not collection_id:
        return global_target(db)
    row = db.get(CollectionLlmAccess, collection_id)
    mode = effective_mode(row)
    if mode == 'own':
        return own_target(row)
    return global_target(db) if mode == 'global' else None
