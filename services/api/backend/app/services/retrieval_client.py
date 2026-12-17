"""Thin HTTP client for Weave-Retrieval's Collections read-authority surface
(GET /api/v1/collections, that service's app/api/collections.py) -- the one
call GET /v1/collections (app/api/collections.py, this service) makes to
answer "which collections may THIS caller read".

Same reasoning as app/services/runtime_client.py's own docstring: Weave-API
is a trusted, service-token-authenticated internal caller here (ADR-0002's
service-to-service auth) -- `RETRIEVAL_BASE_URL` is a fixed deployment
constant, not user input -- so this is a plain httpx client with a bearer
token and a timeout, not SSRF-hardened fetch code.

Unlike runtime_client.py there is only ONE call here and ONE failure shape
worth distinguishing to a caller: reachable-and-answered-2xx, or everything
else. There is no request-shaped 4xx this call could ever legitimately
receive to pass through distinctly (`team` is always this caller's OWN
team, resolved server-side from their own User row -- never attacker-
influenced input a 4xx could be blamed on), so a single `RetrievalClientError`
(unlike runtime_client's `RuntimeUnavailable`/`RuntimeRejected` split) is
enough; app/api/collections.py maps every instance of it to 502.
"""

import logging
import time
from collections.abc import Sequence
from contextlib import AbstractContextManager

import httpx

from app.core.config import settings
from app.services.http_client import shared_client

logger = logging.getLogger(__name__)


class RetrievalClientError(Exception):
    """Weave-Retrieval is unreachable, timed out, answered with a non-2xx
    status, or returned a body that isn't valid JSON. Covers a misconfigured
    `RETRIEVAL_API_TOKEN` on this side too: Weave-Retrieval's own
    `require_service_token` (that service's app/core/auth.py) turns a
    missing/mismatched/unconfigured service token into its own 401/503,
    which lands here exactly like any other non-2xx response -- see this
    module's own docstring and settings.retrieval_api_token's comment in
    app/core/config.py."""


class RetrievalRequestRejected(RetrievalClientError):
    """Weave-Retrieval rejected the search parameters themselves (HTTP 400),
    e.g. an explicit `final_k` larger than an explicit `top_k` (a `final_k`
    without `top_k` is not rejected: Weave-Retrieval raises its default
    `top_k` to it). A caller error, not a gateway failure."""


class RetrievalTimeout(RetrievalClientError):
    """No answer within the `timeout_seconds` a call was given. Not an outage:
    the caller of POST /v1/search set the limit (`timeout_ms`)."""


# Of the time left for a search, what Weave-Retrieval is not given: the way
# there and back. And how much longer than the time left to wait for it: an
# answer that comes slightly late is worth more than none.
_TRANSPORT_RESERVE_SECONDS = 0.02
_READ_RESERVE_SECONDS = 0.05


def request_within(client: httpx.Client, method: str, path: str, seconds: float, **options) -> httpx.Response:
    """The complete response within `seconds`, else an httpx.TimeoutException.
    httpx limits each read only, not all of them together, so the clock is
    checked after every piece of the body (same as Weave-Retrieval's
    app/services/outbound.py)."""
    deadline = time.monotonic() + seconds
    timeout = httpx.Timeout(seconds, connect=min(settings.http_connect_timeout_seconds, seconds))
    with client.stream(method, path, timeout=timeout, **options) as response:
        body = bytearray()
        for piece in response.iter_raw():
            body.extend(piece)
            if time.monotonic() > deadline:
                raise httpx.ReadTimeout('response not complete in time', request=response.request)
        # Raw bytes and the original headers: decoded like any other response.
        return httpx.Response(
            response.status_code, headers=response.headers, content=bytes(body), request=response.request
        )


def _unreachable(exc: httpx.RequestError, *, description: str) -> RetrievalClientError:
    """The RetrievalClientError for a transport-level failure, same as
    runtime_client._unreachable: the raw httpx error (internal host name,
    port, errno) is logged here and NOT put into the message, because
    app/api/collections.py, app/api/search.py and app/api/portal_artifacts.py
    pass `str(exc)` straight through as the caller-visible 502 `detail`."""
    logger.warning('Weave-Retrieval request failed (%s): %r', description, exc)
    return RetrievalClientError('Weave-Retrieval unreachable')


def _client() -> AbstractContextManager[httpx.Client]:
    """Shared: one search makes up to three calls. Factored out so tests can
    monkeypatch it."""
    return shared_client(settings.retrieval_base_url, settings.retrieval_api_token)


def list_collections(
    *, team: str | list[str] | None, user: str | None = None, explicit: bool = False, include_chat_only: bool = False,
    timeout_seconds: float | None = None,
) -> list:
    """GET /api/v1/collections?team=<team>&user=<user> -- the collections
    `team` (and, when given, the individually-shared-with `user`) may read,
    verbatim from Weave-Retrieval (that service's own `CollectionOut`:
    `slug`/`name`/`description`/`public`). `team=None` (a user with no team
    assigned yet) is a legitimate call, not an error -- omitting the query
    param entirely reproduces Weave-Retrieval's own `readable_collections
    (team=None)` semantics on that side ("no team context" -> public
    collections only), the same way a caller there is expected to behave
    (see that service's app/api/collections.py). `user` is the caller's own
    Weave-Ingest user id (app/services/ingest_identity.py's
    `ingest_subject`) and is omitted the same way when unknown -- there is
    no per-person grant to resolve without it, so the call falls back to
    team/public collections only.

    `explicit=True` asks for only the collections a grant actually names
    the caller in (public ones without such a grant left out) -- see
    `has_explicit_collection_access` below.

    "Nur im Chat" spaces come back only with `include_chat_only=True`, which
    only the chat's own surfaces pass (its space list, cited passages and
    images, the access gate) -- never POST /v1/search.

    With `timeout_seconds`, no answer by then raises `RetrievalTimeout`."""
    params = {'teams': team} if isinstance(team, list) else ({'team': team} if team is not None else None)
    if user is not None:
        params = dict(params) if params is not None else {}
        params['user'] = user
    if explicit:
        params = dict(params) if params is not None else {}
        params['explicit'] = 'true'
    if include_chat_only:
        params = dict(params) if params is not None else {}
        params['include_chat_only'] = 'true'

    try:
        with _client() as client:
            if timeout_seconds is None:
                response = client.get('/api/v1/collections', params=params)
            else:
                response = request_within(client, 'GET', '/api/v1/collections', timeout_seconds, params=params)
    except httpx.RequestError as exc:
        if timeout_seconds is not None and isinstance(exc, httpx.TimeoutException):
            raise RetrievalTimeout('Weave-Retrieval did not answer in time') from exc
        raise _unreachable(exc, description='GET /api/v1/collections') from exc

    if response.status_code >= 400:
        raise RetrievalClientError(
            f'Weave-Retrieval returned HTTP {response.status_code} for GET /api/v1/collections'
        )

    try:
        return response.json()
    except ValueError as exc:
        raise RetrievalClientError('Weave-Retrieval returned a non-JSON response for GET /api/v1/collections') from exc


def lookup_collections(slugs: Sequence[str]) -> list:
    """POST /api/v1/collections/lookup -- the metadata of exactly these
    spaces, whoever may read them (same entries as `list_collections`). For a
    technical identity, whose grant IS the list of slugs: it has no team or
    person Weave-Retrieval could resolve. "Nur im Chat" spaces never come
    back. No slugs means no spaces, without a call."""
    if not slugs:
        return []
    try:
        with _client() as client:
            response = client.post('/api/v1/collections/lookup', json={'slugs': list(slugs)})
    except httpx.RequestError as exc:
        raise _unreachable(exc, description='POST /api/v1/collections/lookup') from exc

    if response.status_code >= 400:
        raise RetrievalClientError(
            f'Weave-Retrieval returned HTTP {response.status_code} for POST /api/v1/collections/lookup'
        )
    try:
        collections = response.json()
    except ValueError:
        collections = None
    if not isinstance(collections, list):
        raise RetrievalClientError('Weave-Retrieval returned an invalid response for POST /api/v1/collections/lookup')
    # Whatever came back, never more than was asked for.
    return [entry for entry in collections if isinstance(entry, dict) and entry.get('slug') in slugs]


def has_explicit_collection_access(*, team: str | list[str] | None, user: str | None) -> bool:
    """Whether at least one knowledge space grants the caller access
    explicitly -- a person grant on `user` or a team grant on one of `team`.
    Public spaces alone do not count. Raises `RetrievalClientError` like
    `list_collections` when Weave-Retrieval cannot answer."""
    return bool(list_collections(team=team, user=user, explicit=True, include_chat_only=True))


def indexed_documents(slugs: list[str], *, lineage_ids: list[str] | None = None) -> tuple[list[dict], bool]:
    """POST /api/v1/documents/indexed -- the documents a search in these spaces
    can find (`document_id`, `lineage_id`, `collection`, `title`, `indexed_at`),
    or only those of `lineage_ids`, and whether that is all of them. The caller
    has checked that their titles may be shown."""
    path = '/api/v1/documents/indexed'
    try:
        with _client() as client:
            response = client.post(path, json={'slugs': slugs, 'lineage_ids': lineage_ids})
    except httpx.RequestError as exc:
        raise _unreachable(exc, description=f'POST {path}') from exc
    if response.status_code >= 400:
        raise RetrievalClientError(f'Weave-Retrieval returned HTTP {response.status_code} for POST {path}')
    try:
        body = response.json()
        documents = [
            entry for entry in body['documents']
            if entry['collection'] in slugs and isinstance(entry['lineage_id'], str) and isinstance(entry['document_id'], str)
        ]
        return documents, body['complete'] is True
    except (ValueError, KeyError, TypeError):
        raise RetrievalClientError(f'Weave-Retrieval returned an invalid response for POST {path}') from None


# Weave-Retrieval waits 2 s for the providers.
_HEALTH_TIMEOUT_SECONDS = 3.0


def providers_health() -> dict | None:
    """GET /api/v1/health/providers -- whether the embedding provider and the
    reranker answer, `{embeddings, reranker}`. None from an older
    Weave-Retrieval, which cannot tell; `RetrievalClientError` when no search is
    possible there."""
    path = '/api/v1/health/providers'
    try:
        with _client() as client:
            response = request_within(client, 'GET', path, _HEALTH_TIMEOUT_SECONDS)
    except httpx.RequestError as exc:
        raise _unreachable(exc, description=f'GET {path}') from exc
    if response.status_code == 404:
        return None
    if response.status_code >= 400:
        raise RetrievalClientError(f'Weave-Retrieval returned HTTP {response.status_code} for GET {path}')
    try:
        body = response.json()
    except ValueError:
        body = None
    return body if isinstance(body, dict) else None


def release_collection(release_id: str) -> str | None:
    """GET /api/v1/releases/{release_id}/collection -- the space the
    document released as `release_id` belongs to, per the same index the
    chat's sources come from. `None` for an unknown (or superseded) release
    and for a document without a space; callers deny access on `None`."""
    try:
        with _client() as client:
            response = client.get(f'/api/v1/releases/{release_id}/collection')
    except httpx.RequestError as exc:
        raise _unreachable(exc, description='GET /api/v1/releases/{id}/collection') from exc

    if response.status_code == 404:
        return None
    if response.status_code >= 400:
        raise RetrievalClientError(
            f'Weave-Retrieval returned HTTP {response.status_code} for GET /api/v1/releases/{{id}}/collection'
        )
    try:
        collection = response.json().get('collection')
    except (ValueError, AttributeError) as exc:
        raise RetrievalClientError('Weave-Retrieval returned an invalid release lookup response') from exc
    return collection if isinstance(collection, str) else None


def search(
    *,
    query: str,
    allowed_collections: list[str],
    allowed_teams: list[str] | None,
    top_k: int | None,
    final_k: int | None = None,
    filters: dict | None = None,
    rerank: bool = True,
    min_score: float | None = None,
    score_basis: str = 'rerank',
    mode: str = 'hybrid',
    semantic_weight: float | None = None,
    language: str | None = None,
    dedupe: str = 'none',
    max_chars_per_hit: int | None = None,
    snippet: bool = False,
    timeout_seconds: float | None = None,
) -> dict:
    """POST /api/v1/search -- hybrid search restricted to exactly
    `allowed_collections` (never `None` from here: that is Weave-Retrieval's
    "no restriction" sentinel for trusted service callers) and, for legacy
    documents without a collection, `allowed_teams` (None for a technical
    identity: no team filter, its collections never include the sentinel for
    those documents). `filters` only narrows within that. Returns that service's
    response body verbatim (`results` list plus optional `trace` dict).

    `timeout_seconds` is the time left for this call: Weave-Retrieval answers
    with what it has by then. If it does not answer at all (overloaded, or too
    old to know the field), RetrievalTimeout is raised shortly after."""
    body: dict[str, object] = {
        'query': query,
        'allowed_collections': allowed_collections,
        'allowed_teams': allowed_teams,
        # The rights are part of what it is found by: another caller gets it only
        # with the same ones, and it ends with any change to the documents.
        'cache': True,
    }
    if top_k is not None:
        body['top_k'] = top_k
    if final_k is not None:
        body['final_k'] = final_k
    if filters:
        body['filters'] = filters
    if not rerank:
        body['rerank'] = False
    if min_score is not None:
        body['min_score'] = min_score
        body['score_basis'] = score_basis
    if mode != 'hybrid':
        body['mode'] = mode
    if semantic_weight is not None:
        body['semantic_weight'] = semantic_weight
    if language is not None:
        body['language'] = language
    if dedupe != 'none':
        body['dedupe'] = dedupe
    if max_chars_per_hit is not None:
        body['max_chars_per_hit'] = max_chars_per_hit
    if snippet:
        body['snippet'] = True
    if timeout_seconds is not None:
        body['timeout_ms'] = max(1, int((timeout_seconds - _TRANSPORT_RESERVE_SECONDS) * 1000))

    try:
        with _client() as client:
            if timeout_seconds is None:
                response = client.post('/api/v1/search', json=body)
            else:
                response = request_within(
                    client, 'POST', '/api/v1/search', timeout_seconds + _READ_RESERVE_SECONDS, json=body
                )
    except httpx.RequestError as exc:
        if timeout_seconds is not None and isinstance(exc, httpx.TimeoutException):
            raise RetrievalTimeout('Weave-Retrieval did not answer in time') from exc
        raise _unreachable(exc, description='POST /api/v1/search') from exc

    if response.status_code == 400:
        try:
            detail = response.json().get('detail')
        except (ValueError, AttributeError):
            detail = None
        raise RetrievalRequestRejected(detail if isinstance(detail, str) else 'Search parameters rejected')
    if response.status_code >= 400:
        raise RetrievalClientError(f'Weave-Retrieval returned HTTP {response.status_code} for POST /api/v1/search')

    try:
        payload = response.json()
    except ValueError as exc:
        raise RetrievalClientError('Weave-Retrieval returned a non-JSON response for POST /api/v1/search') from exc
    if not isinstance(payload, dict):
        raise RetrievalClientError('Weave-Retrieval returned a non-JSON response for POST /api/v1/search')
    return payload


def passage(
    *,
    document_id: str,
    chunk_id: int,
    context: int,
    allowed_collections: list[str],
    allowed_teams: list[str],
) -> dict | None:
    """POST /api/v1/passage -- the chunk `chunk_id` of `document_id` plus up
    to `context` neighbouring chunks on each side, under exactly the same
    visibility rules as `search` above (`allowed_collections` never `None`
    from here, `allowed_teams` for legacy documents without a collection).
    Returns that service's `PassageResponse` body verbatim, or `None` when
    Weave-Retrieval answers 404 -- not found, not visible to this caller,
    chunk not in that document, or superseded, deliberately indistinguishable
    (app/api/sources.py maps it to its own 404)."""
    body = {
        'document_id': document_id,
        'chunk_id': chunk_id,
        'context': context,
        'allowed_collections': allowed_collections,
        'allowed_teams': allowed_teams,
    }
    try:
        with _client() as client:
            response = client.post('/api/v1/passage', json=body)
    except httpx.RequestError as exc:
        raise _unreachable(exc, description='POST /api/v1/passage') from exc

    if response.status_code == 404:
        return None
    if response.status_code >= 400:
        raise RetrievalClientError(f'Weave-Retrieval returned HTTP {response.status_code} for POST /api/v1/passage')

    try:
        payload = response.json()
    except ValueError as exc:
        raise RetrievalClientError('Weave-Retrieval returned a non-JSON response for POST /api/v1/passage') from exc
    if not isinstance(payload, dict):
        raise RetrievalClientError('Weave-Retrieval returned a non-JSON response for POST /api/v1/passage')
    return payload
