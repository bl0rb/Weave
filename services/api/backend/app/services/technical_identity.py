"""Resolves a technical identity's `wti_...` token (an integration without a
person behind it) to what an admin granted it, by introspection against
Weave-Ingest, which owns and stores these identities
(contracts/technical-identities.md).

Same technique and the same trade-off as Weave-Tools' app/services/scope.py:
a short positive cache keeps a busy integration from turning every call into
two, so a revoked or edited identity keeps its old rights for at most
`technical_identity_cache_seconds`. Unlike there, the caller can tell "your
token is not valid" (TechnicalIdentityRejected) from "nobody could check it"
(TechnicalIdentityUnavailable), like every other identity lookup of this
gateway does.
"""

import contextlib
import hashlib
import logging
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass

import httpx

from app.core.config import settings

logger = logging.getLogger(__name__)

TOKEN_PREFIX = 'wti_'
INTROSPECTION_PATH = '/api/v1/internal/technical-identities/introspect'
# Weave-Retrieval's "documents without a knowledge space". Never grantable:
# a technical identity has no team that would gate them.
_NO_COLLECTION_SENTINEL = '__none__'


class TechnicalIdentityRejected(Exception):
    """The token does not authenticate anybody here: malformed, unknown,
    revoked, disabled, expired, or it needs a client certificate this gateway
    has no way to receive. Deliberately not told apart."""


class TechnicalIdentityUnavailable(Exception):
    """Weave-Ingest could not answer, so the token is neither valid nor
    invalid. Never cached."""


@dataclass(frozen=True)
class TechnicalGrant:
    """Everything a technical identity may do. Shared between requests through
    the cache, hence immutable (tuples, not lists)."""

    identity_id: str
    name: str
    scopes: tuple[str, ...]
    allowed_collections: tuple[str, ...]
    allowed_bots: tuple[str, ...]


# Real tokens are `wti_` + secrets.token_urlsafe(32); anything else is refused
# without an outbound call.
_TOKEN_RE = re.compile(TOKEN_PREFIX + r'[A-Za-z0-9_-]{32,256}')

# Both caches are keyed by sha256(token), never by the token itself, and are
# kept apart so that a flood of made-up tokens cannot evict valid identities.
# Values: (expires_at_monotonic, grant) and expires_at_monotonic.
_CACHE_MAX_ENTRIES = 10_000
_REJECTED_CACHE_SECONDS = 30.0
_grant_cache: dict[str, tuple[float, TechnicalGrant]] = {}
_rejected_cache: dict[str, float] = {}
# Tokens this process has seen working, kept beyond the grant's short TTL:
# only they are introspected without charging the client's budget for unknown
# tokens, so a flood of made-up ones cannot lock a running integration out.
_proven_tokens: dict[str, None] = {}
# Requests run in worker threads; every access to either cache holds this lock.
_cache_lock = threading.Lock()

_MAX_CONCURRENT_INTROSPECTIONS = 16
# Short: a waiting call holds a worker thread that other requests need.
_INTROSPECTION_SLOT_WAIT_SECONDS = 0.5
_introspection_slots = threading.BoundedSemaphore(_MAX_CONCURRENT_INTROSPECTIONS)


def clear_caches() -> None:
    with _cache_lock:
        _grant_cache.clear()
        _rejected_cache.clear()
        _proven_tokens.clear()


def _make_room(cache: dict, expires_at_of) -> None:
    """Caller holds the lock. Expired entries go first, then the oldest
    (dicts keep insertion order)."""
    if len(cache) < _CACHE_MAX_ENTRIES:
        return
    now = time.monotonic()
    for key in [key for key, entry in cache.items() if expires_at_of(entry) <= now]:
        del cache[key]
    while len(cache) >= _CACHE_MAX_ENTRIES:
        del cache[next(iter(cache))]


def _remember_rejected(cache_key: str) -> None:
    with _cache_lock:
        _grant_cache.pop(cache_key, None)
        _proven_tokens.pop(cache_key, None)
        _make_room(_rejected_cache, lambda entry: entry)
        _rejected_cache[cache_key] = time.monotonic() + _REJECTED_CACHE_SECONDS


def _remember_grant(cache_key: str, grant: TechnicalGrant, asked_at: float) -> None:
    with _cache_lock:
        if cache_key not in _proven_tokens and len(_proven_tokens) >= _CACHE_MAX_ENTRIES:
            del _proven_tokens[next(iter(_proven_tokens))]
        _proven_tokens[cache_key] = None
    # Counted from when Weave-Ingest was asked, not from its answer: a slow
    # answer must not stretch the time a revocation takes to act.
    expires_at = asked_at + settings.technical_identity_cache_seconds
    if expires_at <= time.monotonic():
        return
    with _cache_lock:
        _make_room(_grant_cache, lambda entry: entry[0])
        _grant_cache[cache_key] = (expires_at, grant)


def _cached_grant(cache_key: str) -> TechnicalGrant | None:
    """The cached grant, None when Weave-Ingest has to be asked; raises for a
    recently rejected token."""
    now = time.monotonic()
    with _cache_lock:
        rejected_until = _rejected_cache.get(cache_key)
        if rejected_until is not None:
            if rejected_until > now:
                raise TechnicalIdentityRejected
            del _rejected_cache[cache_key]
        cached = _grant_cache.get(cache_key)
        if cached is None:
            return None
        if cached[0] <= now:
            del _grant_cache[cache_key]
            return None
        return cached[1]


@contextlib.contextmanager
def _introspection_slot() -> Iterator[None]:
    if not _introspection_slots.acquire(timeout=_INTROSPECTION_SLOT_WAIT_SECONDS):
        logger.warning('no free slot for a technical identity introspection')
        raise TechnicalIdentityUnavailable
    try:
        yield
    finally:
        _introspection_slots.release()


def _client() -> httpx.Client:
    """Factored out so tests can monkeypatch it (same seam as
    app/services/ingest_identity.py's own `_client()`)."""
    timeout = httpx.Timeout(
        connect=settings.http_connect_timeout_seconds,
        read=settings.http_read_timeout_seconds,
        write=settings.http_read_timeout_seconds,
        pool=settings.http_read_timeout_seconds,
    )
    headers = {'Authorization': f'Bearer {settings.ingest_service_token}'}
    return httpx.Client(base_url=settings.ingest_api_url.rstrip('/'), headers=headers, timeout=timeout)


def _introspect(token: str) -> dict:
    try:
        with _introspection_slot(), _client() as client:
            response = client.post(INTROSPECTION_PATH, json={'token': token})
    except httpx.HTTPError as exc:
        logger.warning('technical identity introspection failed: %r', exc)
        raise TechnicalIdentityUnavailable from None
    if response.status_code != 200:
        # Includes 401/503 for a wrong or missing INGEST_SERVICE_TOKEN: our own
        # misconfiguration, not a bad token of the caller.
        logger.warning('technical identity introspection returned HTTP %s', response.status_code)
        raise TechnicalIdentityUnavailable
    try:
        data = response.json()
    except ValueError:
        data = None
    if not isinstance(data, dict) or not isinstance(data.get('active'), bool):
        logger.warning('technical identity introspection returned a malformed answer')
        raise TechnicalIdentityUnavailable
    return data


def _string_list(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError('expected a list of strings')
    return tuple(dict.fromkeys(value))


def _parse_grant(data: dict) -> TechnicalGrant:
    """ValueError for anything that is present but malformed. A missing
    `scopes`/`allowed_bots` is an older Weave-Ingest, where every technical
    identity could search and nothing else."""
    identity_id, name = data.get('identity_id'), data.get('name')
    if not isinstance(identity_id, str) or (name is not None and not isinstance(name, str)):
        raise ValueError('invalid identity')
    # It becomes a primary key here; UUID() raises ValueError itself.
    identity_id = str(uuid.UUID(identity_id))
    return TechnicalGrant(
        identity_id=identity_id,
        name=name or identity_id,
        scopes=_string_list(data.get('scopes', ['search'])),
        allowed_collections=tuple(
            slug for slug in _string_list(data.get('allowed_collections')) if slug != _NO_COLLECTION_SENTINEL
        ),
        allowed_bots=_string_list(data.get('allowed_bots', [])),
    )


def resolve_technical_identity(token: str, charge_unknown: Callable[[], None]) -> TechnicalGrant:
    """The grant behind a raw `wti_...` token.

    `charge_unknown` runs before Weave-Ingest is asked about a token not yet
    proven here, and may raise to stop that. Nobody is authenticated at that
    point, so without it anyone could turn made-up tokens into outbound calls
    and occupied worker threads at will."""
    if not _TOKEN_RE.fullmatch(token):
        raise TechnicalIdentityRejected
    cache_key = hashlib.sha256(token.encode('utf-8')).hexdigest()
    cached = _cached_grant(cache_key)
    if cached is not None:
        return cached
    if not settings.ingest_api_url or not settings.ingest_service_token:
        logger.error('INGEST_API_URL/INGEST_SERVICE_TOKEN are not configured; cannot check a technical identity')
        raise TechnicalIdentityUnavailable

    with _cache_lock:
        proven = cache_key in _proven_tokens
    if not proven:
        charge_unknown()
    asked_at = time.monotonic()
    data = _introspect(token)
    if not data['active']:
        _remember_rejected(cache_key)
        raise TechnicalIdentityRejected
    try:
        grant = _parse_grant(data)
    except ValueError as exc:
        logger.warning('technical identity introspection returned an unusable identity: %s', exc)
        raise TechnicalIdentityRejected from None
    if (data.get('auth_mode') or 'bearer') != 'bearer':
        # Weave-Ingest already answers inactive to a token without the
        # certificate it needs; checked again so a mismatch never widens access.
        logger.warning('technical identity %s needs a client certificate, refused here', grant.identity_id)
        _remember_rejected(cache_key)
        raise TechnicalIdentityRejected
    _remember_grant(cache_key, grant, asked_at)
    return grant
