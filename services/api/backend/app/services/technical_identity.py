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

Parallel requests with the same token share one introspection: when the cached
grant of a busy integration expires, only one of its calls asks. Not with a
cache time of 0, where every request asks for itself.
"""

import contextlib
import hashlib
import logging
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import CancelledError, Future
from dataclasses import dataclass
from typing import get_args

import httpx
from pydantic import ValidationError

from app.core.config import settings
from app.schemas.search import (
    IDENTITY_DEFAULT_FIELDS,
    IDENTITY_DEFAULT_FILTERS,
    Classification,
    SearchFilters,
    SearchRequest,
)
from app.services.http_client import shared_client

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
    # (field, value) of SearchRequest, used where a request does not send the
    # field itself.
    search_defaults: tuple[tuple[str, object], ...] = ()
    # Not a default but a limit: a request can only ask for less.
    max_classification: Classification | None = None
    # None: the limit every caller has.
    rate_limit_per_minute: int | None = None
    # Whether this identity's questions may be stored.
    log_search_questions: bool = False
    # (field, value) of SearchFilters, defaults like `search_defaults`.
    filter_defaults: tuple[tuple[str, str | tuple[str, ...]], ...] = ()

    def preset_filters(self) -> dict[str, str | list[str]]:
        """`filter_defaults` in the form of SearchFilters."""
        return {name: list(value) if isinstance(value, tuple) else value for name, value in self.filter_defaults}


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
# Weave-Ingest normally answers within milliseconds, and the caller has waited for
# nothing else yet: `timeout_ms` of a search cannot cut this short.
_INTROSPECTION_TIMEOUT_SECONDS = 2.0
_introspection_slots = threading.BoundedSemaphore(_MAX_CONCURRENT_INTROSPECTIONS)
# The introspection running for a token, by the caches' key (and lock).
_running: dict[str, Future[TechnicalGrant]] = {}
# How long a request waits for another one's introspection before it asks
# itself. Short for the same reason as above; Weave-Ingest normally answers
# well within it.
_SHARED_ANSWER_WAIT_SECONDS = 0.5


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


def _client() -> contextlib.AbstractContextManager[httpx.Client]:
    """Factored out so tests can monkeypatch it (same seam as
    app/services/ingest_identity.py's own `_client()`)."""
    return shared_client(
        settings.ingest_api_url.rstrip('/'), settings.ingest_service_token,
        connect_timeout=min(settings.http_connect_timeout_seconds, _INTROSPECTION_TIMEOUT_SECONDS),
        read_timeout=min(settings.http_read_timeout_seconds, _INTROSPECTION_TIMEOUT_SECONDS),
    )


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


def _usable_defaults(stored: object, identity_id: str) -> tuple[tuple[str, object], ...]:
    """The defaults SearchRequest accepts, each on its own. They are only a
    convenience, so one it does not accept is left out instead of locking the
    identity out; a field this gateway does not know yet is ignored."""
    if not isinstance(stored, dict):
        return ()
    usable = []
    for name in IDENTITY_DEFAULT_FIELDS:
        if stored.get(name) is None:
            continue
        try:
            request = SearchRequest.model_validate({'query': 'x', name: stored[name]}, strict=True)
        except ValidationError:
            logger.warning('technical identity %s: unusable search default %s ignored', identity_id, name)
        else:
            usable.append((name, getattr(request, name)))
    return tuple(usable)


def _usable_filter_defaults(stored: object, identity_id: str) -> tuple[tuple[str, str | tuple[str, ...]], ...]:
    """The same for the filters in `search_defaults.filters`; an empty one is
    not set. `max_classification` is read by `_highest_classification`."""
    filters = stored.get('filters') if isinstance(stored, dict) else None
    if not isinstance(filters, dict):
        return ()
    usable = []
    for name in IDENTITY_DEFAULT_FILTERS:
        if not filters.get(name):
            continue
        try:
            value = getattr(SearchFilters.model_validate({name: filters[name]}, strict=True), name)
        except ValidationError:
            logger.warning('technical identity %s: unusable search default filters.%s ignored', identity_id, name)
        else:
            usable.append((name, tuple(value) if isinstance(value, list) else value))
    return tuple(usable)


def _highest_classification(stored: object, identity_id: str) -> Classification | None:
    """`search_defaults.filters.max_classification`. It limits what a search may
    hand out, so a value that cannot be read counts as the strictest one, never
    as no limit."""
    if stored is None:
        return None
    if isinstance(stored, dict):
        filters = stored.get('filters')
        if filters is None:
            return None
        if isinstance(filters, dict):
            highest = filters.get('max_classification')
            if highest is None or highest in get_args(Classification):
                return highest
    logger.warning('technical identity %s: unreadable max_classification, public hits only', identity_id)
    return 'public'


def _own_rate_limit(value: object, identity_id: str) -> int | None:
    if value is None or (type(value) is int and value >= 1):
        return value
    logger.warning('technical identity %s: unusable rate limit ignored', identity_id)
    return None


def _parse_grant(data: dict) -> TechnicalGrant:
    """ValueError for malformed rights. A missing `scopes`/`allowed_bots` is an
    older Weave-Ingest, where every technical identity could search and nothing
    else. The search settings are no rights: missing ones are an older
    Weave-Ingest too, and an unusable one never rejects the token."""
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
        search_defaults=_usable_defaults(data.get('search_defaults'), identity_id),
        max_classification=_highest_classification(data.get('search_defaults'), identity_id),
        rate_limit_per_minute=_own_rate_limit(data.get('rate_limit_per_minute'), identity_id),
        log_search_questions=data.get('log_search_questions') is True,
        filter_defaults=_usable_filter_defaults(data.get('search_defaults'), identity_id),
    )


def _ask_ingest(token: str, cache_key: str, charge_unknown: Callable[[], None]) -> TechnicalGrant:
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


def _ask_ingest_once(token: str, cache_key: str, charge_unknown: Callable[[], None]) -> TechnicalGrant:
    """`_ask_ingest`, or the outcome (failure included) of the same question
    another request is already asking. That one was charged for it."""
    with _cache_lock:
        running = _running.get(cache_key)
        if running is None:
            own = _running[cache_key] = Future()
    if running is not None:
        try:
            return running.result(timeout=_SHARED_ANSWER_WAIT_SECONDS)
        except (TimeoutError, CancelledError):
            pass
        try:
            return _ask_ingest(token, cache_key, charge_unknown)
        except TechnicalIdentityUnavailable:
            # Too many ask at once; one of them may have the answer by now.
            grant = _cached_grant(cache_key)
            if grant is None:
                raise
            return grant
    try:
        # Cached by now if the previous question ended just before this one.
        grant = _cached_grant(cache_key) or _ask_ingest(token, cache_key, charge_unknown)
    except (TechnicalIdentityRejected, TechnicalIdentityUnavailable) as exc:
        own.set_exception(exc)
        raise
    except BaseException:
        # Says nothing about the token: this client's budget is used up, and
        # another client may wait for the same token.
        own.cancel()
        raise
    else:
        own.set_result(grant)
        return grant
    finally:
        with _cache_lock:
            del _running[cache_key]


def resolve_technical_identity(token: str, charge_unknown: Callable[[], None]) -> TechnicalGrant:
    """The grant behind a raw `wti_...` token.

    `charge_unknown` runs before Weave-Ingest is asked about a token not yet
    proven here, and may raise to stop that. Nobody is authenticated at that
    point, so without it anyone could turn made-up tokens into outbound calls
    and occupied worker threads at will. A request that only waits for another
    one's answer costs nothing: the first calls of a busy integration arrive
    together, and would use up a budget that all replicas share."""
    if not _TOKEN_RE.fullmatch(token):
        raise TechnicalIdentityRejected
    cache_key = hashlib.sha256(token.encode('utf-8')).hexdigest()
    cached = _cached_grant(cache_key)
    if cached is not None:
        return cached
    if not settings.ingest_api_url or not settings.ingest_service_token:
        logger.error('INGEST_API_URL/INGEST_SERVICE_TOKEN are not configured; cannot check a technical identity')
        raise TechnicalIdentityUnavailable

    if settings.technical_identity_cache_seconds <= 0:
        # A revocation acts at once then: an answer to a question asked before
        # this request must not be shared either.
        return _ask_ingest(token, cache_key, charge_unknown)
    return _ask_ingest_once(token, cache_key, charge_unknown)
