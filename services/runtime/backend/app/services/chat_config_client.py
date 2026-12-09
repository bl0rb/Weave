"""Read the effective chat-provider configuration from Weave-Ingest.

The lookup intentionally happens per turn. It keeps Runtime pods stateless,
requires no invalidation bus, and makes an admin change visible to every
replica on its next request.
"""

from dataclasses import dataclass

import httpx

from app.core.config import settings


class ChatConfigUnavailable(Exception):
    """The configured central control plane could not provide a safe snapshot."""


@dataclass(frozen=True)
class ChatProviderSnapshot:
    enabled: bool
    base_url: str = ''
    model: str = ''
    api_key: str = ''
    timeout_seconds: float = 60.0
    temperature: float | None = None
    # Whether the centrally managed model actually supports tool/function
    # calls -- an admin-declared fact (Weave-Ingest's chat-provider config),
    # not something this client can probe. Defaults to False (the safe,
    # pre-existing behaviour) whenever the control plane doesn't send it,
    # which also covers talking to an older Ingest version that predates
    # this field. See app/services/chat.py's `agent_mode_supported`, which
    # is the sole reader.
    supports_tools: bool = False
    # ADR-0009: the knowledge-memory mode an admin saved in Weave-Ingest;
    # None while unsaved (or from an older Ingest) -- settings then decide.
    knowledge_memory_mode: str | None = None


DEFAULT_ENDPOINT = 'default'


def fetch_chat_provider(endpoint: str = DEFAULT_ENDPOINT) -> ChatProviderSnapshot | None:
    """Snapshot of one central LLM endpoint ('default' unless a bot or user
    picked another). A named endpoint that is unknown or disabled fails
    closed instead of silently answering with a different model."""
    base_url = settings.chat_config_base_url.rstrip('/')
    token = settings.chat_config_service_token
    if not base_url and not token:
        return None
    if not base_url or not token:
        raise ChatConfigUnavailable('Zentrale Chat-Konfiguration ist unvollständig.')

    try:
        response = httpx.get(
            f'{base_url}/api/v1/internal/chat-provider',
            headers={'Authorization': f'Bearer {token}'},
            timeout=settings.chat_config_timeout_seconds,
            **({'params': {'endpoint': endpoint}} if endpoint != DEFAULT_ENDPOINT else {}),
        )
    except httpx.HTTPError as exc:
        raise ChatConfigUnavailable('Zentrale Chat-Konfiguration ist vorübergehend nicht erreichbar.') from exc
    if response.status_code != 200:
        raise ChatConfigUnavailable('Zentrale Chat-Konfiguration ist vorübergehend nicht verfügbar.')
    try:
        body = response.json()
        if not isinstance(body.get('enabled'), bool):
            raise TypeError
        snapshot = ChatProviderSnapshot(
            enabled=body['enabled'],
            base_url=str(body.get('base_url') or ''),
            model=str(body.get('model') or ''),
            api_key=str(body.get('api_key') or ''),
            timeout_seconds=float(body.get('timeout_seconds', 60.0)),
            temperature=float(body['temperature']) if body.get('temperature') is not None else None,
            supports_tools=bool(body.get('supports_tools', False)),
            knowledge_memory_mode=body['knowledge_memory_mode'] if isinstance(body.get('knowledge_memory_mode'), str) else None,
        )
    except (ValueError, TypeError, KeyError) as exc:
        raise ChatConfigUnavailable('Zentrale Chat-Konfiguration hat ungültige Daten geliefert.') from exc
    if snapshot.enabled and (not snapshot.base_url or not snapshot.model):
        raise ChatConfigUnavailable('Zentrale Chat-Konfiguration ist unvollständig.')
    if endpoint != DEFAULT_ENDPOINT and not snapshot.enabled:
        raise ChatConfigUnavailable(f'LLM-Endpunkt {endpoint!r} ist nicht verfügbar.')
    return snapshot


def fetch_chat_endpoints() -> list[dict] | None:
    """Enabled central LLM endpoints (id/name/model, never credentials)
    for the bot roster's endpoint picker. ``None`` in standalone mode."""
    base_url = settings.chat_config_base_url.rstrip('/')
    token = settings.chat_config_service_token
    if not base_url or not token:
        return None
    try:
        response = httpx.get(
            f'{base_url}/api/v1/internal/chat-provider/endpoints',
            headers={'Authorization': f'Bearer {token}'},
            timeout=settings.chat_config_timeout_seconds,
        )
    except httpx.HTTPError as exc:
        raise ChatConfigUnavailable('LLM-Endpunkte sind vorübergehend nicht erreichbar.') from exc
    if response.status_code != 200:
        raise ChatConfigUnavailable('LLM-Endpunkte sind vorübergehend nicht verfügbar.')
    try:
        items = response.json()['items']
        if not isinstance(items, list) or not all(isinstance(item, dict) and item.get('id') for item in items):
            raise TypeError
        return items
    except (ValueError, TypeError, KeyError) as exc:
        raise ChatConfigUnavailable('LLM-Endpunkte haben ungültige Daten geliefert.') from exc


def fetch_managed_bots() -> list[dict] | None:
    """Fetch managed bots and suppression entries from the control plane.

    ``None`` means standalone mode (both central settings absent).  An empty
    list is a valid configured response and leaves the bundled YAML bots as
    the roster; centrally managed ids override an identically named YAML bot.
    Deleted/disabled ids become minimal ``enabled=False`` entries so callers
    can suppress bundled YAML without storing state in Runtime replicas.
    """
    base_url = settings.chat_config_base_url.rstrip('/')
    token = settings.chat_config_service_token
    if not base_url and not token:
        return None
    if not base_url or not token:
        raise ChatConfigUnavailable('Zentrale Bot-Konfiguration ist unvollständig.')
    try:
        response = httpx.get(
            f'{base_url}/api/v1/internal/bots',
            headers={'Authorization': f'Bearer {token}'},
            timeout=settings.chat_config_timeout_seconds,
        )
    except httpx.HTTPError as exc:
        raise ChatConfigUnavailable('Zentrale Bot-Konfiguration ist vorübergehend nicht erreichbar.') from exc
    if response.status_code != 200:
        raise ChatConfigUnavailable('Zentrale Bot-Konfiguration ist vorübergehend nicht verfügbar.')
    try:
        body = response.json()
        items = body['items']
        if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
            raise TypeError
        disabled_ids = body.get('disabled_ids', [])
        if not isinstance(disabled_ids, list) or not all(isinstance(bot_id, str) and bot_id for bot_id in disabled_ids):
            raise TypeError
        return [*items, *({'id': bot_id, 'enabled': False} for bot_id in disabled_ids)]
    except (ValueError, TypeError, KeyError) as exc:
        raise ChatConfigUnavailable('Zentrale Bot-Konfiguration hat ungültige Daten geliefert.') from exc


def fetch_glossary(collections: list[str]) -> list[dict] | None:
    """The effective glossary entries of the given spaces (slugs) from the
    source catalog: one item per space and term with `collection`,
    `collection_name`, `term`, `meaning` (the space's own meaning when it set
    one) and `overridden`. ``None`` in standalone mode; ``[]`` without a
    request when no space is in scope. Callers pass only the turn's already
    authorized scope -- Ingest does no per-user check on this route."""
    base_url = settings.chat_config_base_url.rstrip('/')
    token = settings.chat_config_service_token
    if not base_url and not token:
        return None
    if not base_url or not token:
        raise ChatConfigUnavailable('Zentrale Glossar-Konfiguration ist unvollständig.')
    if not collections:
        return []
    try:
        response = httpx.get(
            f'{base_url}/api/v1/internal/glossary',
            headers={'Authorization': f'Bearer {token}'},
            params={'collections': collections},
            timeout=settings.chat_config_timeout_seconds,
        )
    except httpx.HTTPError as exc:
        raise ChatConfigUnavailable('Glossar ist vorübergehend nicht erreichbar.') from exc
    if response.status_code != 200:
        raise ChatConfigUnavailable('Glossar ist vorübergehend nicht verfügbar.')
    try:
        items = response.json()['items']
        if not isinstance(items, list) or not all(
            isinstance(item, dict) and all(isinstance(item.get(key), str) and item[key] for key in ('collection', 'term', 'meaning'))
            for item in items
        ):
            raise TypeError
        return items
    except (ValueError, TypeError, KeyError) as exc:
        raise ChatConfigUnavailable('Glossar hat ungültige Daten geliefert.') from exc
