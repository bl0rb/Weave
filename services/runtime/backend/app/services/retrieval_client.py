"""HTTP client for Weave-Retrieval's `POST /api/v1/search` and
`GET /api/v1/collections` (see README's "Koordination von Weave-Retrieval
... Aufrufen").

The request/response contract mirrored here comes straight from the real
code in that service: `app/schemas/search.py` (`SearchRequest`/
`SearchResult`/`SearchScores`) and `app/api/search.py` (the route itself) --
NOT a copy-pasted duplicate of those pydantic models, since this client only
ever needs to (a) send a request shaped like `SearchRequest` and (b) read
back the caller-relevant subset of `SearchResult`'s fields as `RetrievedChunk`
below (the fields a chat pipeline actually needs to cite a source and hand
context to an LLM -- `team`/`department`/`embedding_model` are internal to
Weave-Retrieval's own access-control/model-compat bookkeeping and have no
use here). `list_collections()` below is the same kind of mirror, but of
that service's `app/schemas/collections.py` (`CollectionOut`) and
`app/api/collections.py` (the Collections read-authority route, itself
documented as "callers ... are expected to call this endpoint to resolve a
team's readable collection slugs, then forward that same list as
`SearchRequest.allowed_collections`" -- exactly what
app/services/chat.py's `resolve_collection_scope` does with this client's
two functions together).

Unlike Weave-Retrieval's own outbound calls (app/services/embeddings.py,
app/services/reranker.py in that service) or this module's sibling
app/services/llm.py, `search()` below never retries. Weave-Retrieval is on
the hot path of an interactive chat turn, and a caller that has already
budgeted `settings.retrieval_timeout_seconds` for it wants a fast, clear
signal ("retrieval is unavailable, answer without sources" -- README's
Response Guard) rather than this client silently spending 1+2+4 more
seconds retrying before that decision can even be made. Whether/how to
degrade on failure is deliberately left to the caller (the future chat
pipeline), exactly like app/services/reranker.py's RerankError leaves the
fallback decision to ITS caller rather than deciding for it here.

Two exceptions, split the same way Weave-API's own
app/services/runtime_client.py splits a single RuntimeClientError by
`status_code` (except here the split is baked into the exception TYPE
itself, since callers are expected to handle the two cases very
differently -- see README's "Response Guard"):

- RetrievalUnavailable: the upstream SERVICE is the problem -- unreachable,
  timed out, or returned a 5xx -- and retrying later (not now, and not by
  this client) might succeed.
- RetrievalError: the REQUEST is the problem -- a 4xx, e.g. an invalid
  `top_k`/`final_k` combination or a filter Weave-Retrieval's own
  SearchRequest validation rejects -- retrying the identical request would
  only get the same 4xx back.
"""

import json
from dataclasses import dataclass, field

import httpx

from app.core import telemetry
from app.core.config import settings


class RetrievalError(Exception):
    """Weave-Retrieval rejected the request with a 4xx -- see this module's
    docstring. `status_code` is the upstream HTTP status; `detail` is that
    response's own `detail` field when one was present (FastAPI's default
    error-body shape), else a short excerpt of the raw body."""

    def __init__(self, message: str, *, status_code: int, detail: str | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.detail = detail


class RetrievalUnavailable(Exception):
    """Weave-Retrieval could not be reached at all (connection failure,
    timeout) or responded with a 5xx, or answered 200 with a body that
    doesn't parse as a SearchResponse -- see this module's docstring.
    `status_code` is the upstream HTTP status when one was actually
    received (None for a network-level failure/malformed body, where there
    is no status -- or no trustworthy status -- to report)."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class RetrievedChunkScores:
    """Mirrors Weave-Retrieval's own SearchScores (app/schemas/search.py in
    that service) field-for-field -- see this module's docstring for why
    the per-signal breakdown is kept here rather than collapsed to the
    single final `score` app/schemas/chat.py's `Source` exposes: that
    collapse is a later stage's decision (which signal -- rerank if
    present, else rrf -- becomes "the" score on a chat response), not
    something this client should pre-decide for every caller.
    """

    vector: float | None = None
    fulltext: float | None = None
    rrf: float | None = None
    rerank: float | None = None


@dataclass(frozen=True)
class RetrievedChunk:
    """One retrieved chunk -- the caller-relevant subset of Weave-Retrieval's
    own SearchResult, see this module's docstring.

    `collection` mirrors that service's own `SearchResult.collection`
    verbatim (`None` for a pre-Collections legacy document with no
    collection at all -- see that field's own docstring in Weave-
    Retrieval's app/schemas/search.py) -- unlike `team`/`department`/
    `embedding_model`, which this module's own docstring says have no use
    here, this one IS forwarded on: app/services/chat.py's `_to_source`
    copies it straight onto `Source.collection` so a caller can see which
    collection backed a retrieved chunk, the same provenance an n8n-provider
    bot's own reported sources carry (see that field's own docstring).
    Defaults to `None` (rather than being a required positional field like
    every other field here) purely so every existing direct `RetrievedChunk(
    ...)` construction across this codebase's own tests keeps working
    unchanged -- `_parse_chunk` below always passes it explicitly regardless.
    """

    chunk_id: int
    document_id: str
    text: str
    source: str | None
    original_filename: str | None
    page_start: int | None
    page_end: int | None
    document_version: int
    heading_path: list[str]
    scores: RetrievedChunkScores
    collection: str | None = None
    # Provenance, echoed from Weave-Retrieval's SearchResult (see there).
    source_kind: str | None = None
    source_url: str | None = None
    uploaded_by: str | None = None
    uploaded_at: str | None = None
    fetched_at: str | None = None
    legal_status: str | None = None
    # Ranking/document metadata echoed from Weave-Retrieval's SearchResult
    # (all optional there too -- an older Retrieval simply omits them).
    rank: int | None = None
    chunk_index: int | None = None
    title: str | None = None
    language: str | None = None
    document_type: str | None = None
    tags: list[str] = field(default_factory=list)
    quality_grade: str | None = None
    # Weave-Ingest job id behind the document (Weave-Retrieval's
    # `SearchResult.source_job_id`, i.e. `Document.source_job_id`) -- the
    # stable document identity golden sets and quality signals refer to.
    source_job_id: str | None = None
    lineage_id: str | None = None
    citation_id: str | None = None
    classification: str | None = None


class SearchHits(list):
    """`search()`'s return value: a plain list of RetrievedChunk (so every
    caller -- and every test monkeypatching `search` with a plain list --
    keeps working) that additionally carries Weave-Retrieval's own
    `SearchResponse.trace` dict as `.trace` (`None` when absent or
    malformed). Callers read it via `getattr(chunks, 'trace', None)`."""

    trace: dict | None = None


@dataclass(frozen=True)
class Collection:
    """One entry from Weave-Retrieval's `GET /api/v1/collections` -- mirrors
    that service's own `CollectionOut` (app/schemas/collections.py) field
    for field, see this module's docstring. `public` is that service's own
    derived "readable by everyone" flag (`not read_teams`, never the raw
    team-id list itself -- see `CollectionOut`'s own docstring for why);
    this client has no use for `public` beyond passing it through, since
    `resolve_collection_scope` (app/services/chat.py) only ever needs
    `slug`.
    """

    slug: str
    name: str
    description: str | None
    public: bool


def _error_detail(response: httpx.Response) -> str | None:
    try:
        body = response.json()
    except ValueError:
        return response.text[:500] or None

    if isinstance(body, dict) and 'detail' in body:
        detail = body['detail']
        # FastAPI's own 422 validation-error body puts a LIST of
        # loc/msg/type dicts under `detail`, not a string -- stringify
        # whatever shape it actually is rather than assuming str.
        return detail if isinstance(detail, str) else json.dumps(detail)

    return response.text[:500] or None


def _optional_str(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _parse_chunk(item: dict) -> RetrievedChunk:
    scores_raw = item.get('scores') or {}
    return RetrievedChunk(
        chunk_id=item['chunk_id'],
        document_id=item['document_id'],
        text=item['text'],
        source=item.get('source'),
        original_filename=item.get('original_filename'),
        page_start=item.get('page_start'),
        page_end=item.get('page_end'),
        document_version=item['document_version'],
        heading_path=item.get('heading_path') or [],
        collection=item.get('collection'),
        source_kind=item.get('source_kind'),
        source_url=item.get('source_url'),
        uploaded_by=item.get('uploaded_by'),
        uploaded_at=item.get('uploaded_at'),
        fetched_at=item.get('fetched_at'),
        legal_status=item.get('legal_status'),
        rank=item.get('rank'),
        chunk_index=item.get('chunk_index'),
        title=item.get('title'),
        language=item.get('language'),
        document_type=item.get('document_type'),
        tags=list(item.get('tags') or []),
        quality_grade=item.get('quality_grade'),
        source_job_id=item.get('source_job_id') if isinstance(item.get('source_job_id'), str) else None,
        lineage_id=_optional_str(item.get('lineage_id')),
        citation_id=_optional_str(item.get('citation_id')),
        classification=_optional_str(item.get('classification')),
        scores=RetrievedChunkScores(
            vector=scores_raw.get('vector'),
            fulltext=scores_raw.get('fulltext'),
            rrf=scores_raw.get('rrf'),
            rerank=scores_raw.get('rerank'),
        ),
    )


def _parse_collection(item: dict) -> Collection:
    return Collection(
        slug=item['slug'],
        name=item['name'],
        description=item.get('description'),
        public=item['public'],
    )


def search(
    query: str,
    filters: dict | None = None,
    allowed_teams: list[str] | None = None,
    allowed_collections: list[str] | None = None,
    top_k: int | None = None,
    final_k: int | None = None,
    rerank: bool = True,
) -> SearchHits:
    """POST `{settings.retrieval_base_url}/api/v1/search` with
    `Authorization: Bearer {settings.retrieval_api_token}` and a body
    shaped exactly like Weave-Retrieval's own SearchRequest -- `filters`
    passed straight through as a dict (a bot's `RetrievalConfig.filters`,
    app/schemas/bot.py, already has the same field set as that service's
    own SearchFilters) and `allowed_teams` propagated from the caller's own
    access-control decision (README's "Response Guard" note on team scoping
    -- this client makes none itself).

    `allowed_collections` is the Collections-contract analogue of
    `allowed_teams`, propagated from `app/services/chat.py`'s
    `resolve_collection_scope` -- same "this client makes no access-control
    decision itself" split. `None` here means the SAME thing it means on
    Weave-Retrieval's own `SearchRequest.allowed_collections`
    (app/schemas/search.py in that service): no Collections restriction in
    force at all, reserved for a service-internal caller trusted with full
    visibility. A caller acting on behalf of one end user's chat turn is
    expected to always pass a concrete (possibly empty) list instead -- see
    `resolve_collection_scope`'s own docstring for why this client does not
    enforce that itself.

    `top_k`/`final_k` left `None` means "use Weave-Retrieval's own
    configured default for that value" -- same meaning as on that service's
    SearchRequest, not "send no candidates".

    `rerank=False` (a bot's `retrieval.rerank` switch) asks Weave-Retrieval
    to skip its reranker for this search; it is only sent when off, so a
    default request body stays unchanged.

    Never retries -- see this module's docstring for why. Raises
    RetrievalUnavailable for a network-level failure/timeout/5xx/malformed
    200 body, RetrievalError for a 4xx.
    """
    base_url = settings.retrieval_base_url.rstrip('/')
    url = f'{base_url}/api/v1/search'
    headers = {'Authorization': f'Bearer {settings.retrieval_api_token}', 'Content-Type': 'application/json'}
    payload = {
        'query': query,
        'filters': filters,
        'allowed_teams': allowed_teams,
        'allowed_collections': allowed_collections,
        'top_k': top_k,
        'final_k': final_k,
    }
    if not rerank:
        payload['rerank'] = False

    try:
        response = telemetry.internal_call(
            telemetry.RETRIEVAL_SEARCH_SPAN, 'POST', url, headers,
            lambda headers: httpx.post(url, headers=headers, json=payload, timeout=settings.retrieval_timeout_seconds),
        )
    except httpx.HTTPError as exc:
        raise RetrievalUnavailable(f'Weave-Retrieval unreachable at {url!r}: {exc}') from exc

    if response.status_code >= 500:
        raise RetrievalUnavailable(
            f'Weave-Retrieval returned HTTP {response.status_code} for POST {url}',
            status_code=response.status_code,
        )

    if response.status_code >= 400:
        detail = _error_detail(response)
        raise RetrievalError(
            f'Weave-Retrieval returned HTTP {response.status_code} for POST {url}: {detail}',
            status_code=response.status_code,
            detail=detail,
        )

    try:
        data = response.json()
    except ValueError as exc:
        raise RetrievalUnavailable(f'Weave-Retrieval returned a non-JSON response for POST {url}') from exc

    return _parse_search_hits(data, url)


def _parse_search_hits(data, url: str) -> SearchHits:
    """A Weave-Retrieval `SearchResponse` body (from `search()`, or embedded
    in a `memory()` response) as SearchHits. Raises RetrievalUnavailable
    for a malformed body."""
    results = data.get('results') if isinstance(data, dict) else None
    if not isinstance(results, list):
        raise RetrievalUnavailable(f"Weave-Retrieval response is missing a 'results' list for POST {url}")

    try:
        hits = SearchHits(_parse_chunk(item) for item in results)
    except (KeyError, TypeError) as exc:
        raise RetrievalUnavailable(f'Weave-Retrieval returned a malformed result for POST {url}: {exc}') from exc
    trace = data.get('trace')
    hits.trace = trace if isinstance(trace, dict) else None
    return hits


def list_collections(
    team: str | list[str] | None = None, *, user: str | None = None, include_chat_only: bool = False
) -> list[Collection]:
    """GET `{settings.retrieval_base_url}/api/v1/collections` with
    `Authorization: Bearer {settings.retrieval_api_token}` and, when `team`
    is given, `?team=<team>` -- Weave-Retrieval's own Collections
    read-authority endpoint (app/api/collections.py in that service; see
    this module's docstring). Returns every collection `team` may read at
    all, per that service's own `readable_collections()`.

    `team=None` is forwarded as "no `team` query param at all", not
    `?team=`, matching that route's own documented distinction: no team
    context means only PUBLIC collections come back, same as this client's
    caller (`app/services/chat.py`'s `resolve_collection_scope`) passing
    `ChatUser.team` straight through for an anonymous/system-initiated chat
    (`user.team is None`).

    `user`, when given, is forwarded as `?user=<user>` alongside `team`/
    `teams` -- the caller's Weave-Ingest user id (`ChatUser.subject`), which
    Weave-Retrieval folds into the same readability decision for a
    per-person Collections grant (`read_users`). `user=None` (the default)
    is forwarded as "no `user` query param at all", matching `team=None`
    above -- only the public + team parts of readability apply.

    `include_chat_only=True` (sent as `?include_chat_only=true`, omitted
    otherwise) also returns "Nur im Chat" spaces -- only for a turn from the
    Weave chat itself (`ChatUser.chat_channel`).

    Never retries -- same reasoning as `search()` above: this is on the hot
    path of an interactive chat turn just as much as the search call it
    precedes. Raises RetrievalUnavailable for a network-level
    failure/timeout/5xx/malformed 200 body, RetrievalError for a 4xx --
    identical error classification to `search()`, so a caller (chat.py) does
    not need to distinguish which of this client's two functions failed.
    """
    base_url = settings.retrieval_base_url.rstrip('/')
    url = f'{base_url}/api/v1/collections'
    headers = {'Authorization': f'Bearer {settings.retrieval_api_token}'}
    params = {'teams': team} if isinstance(team, list) else ({'team': team} if team is not None else None)
    if user is not None:
        params = {**params, 'user': user} if params is not None else {'user': user}
    if include_chat_only:
        params = {**params, 'include_chat_only': 'true'} if params is not None else {'include_chat_only': 'true'}

    try:
        response = telemetry.internal_call(
            telemetry.RETRIEVAL_COLLECTIONS_SPAN, 'GET', url, headers,
            lambda headers: httpx.get(url, headers=headers, params=params, timeout=settings.retrieval_timeout_seconds),
        )
    except httpx.HTTPError as exc:
        raise RetrievalUnavailable(f'Weave-Retrieval unreachable at {url!r}: {exc}') from exc

    return _parse_collections(response, f'GET {url}')


def lookup_collections(slugs: list[str]) -> list[Collection]:
    """POST `{settings.retrieval_base_url}/api/v1/collections/lookup`: the
    named spaces that exist, for a technical identity -- its grant IS a list
    of slugs, no team or person grant names it, so `list_collections()` could
    only ever answer with public spaces. No slugs, no call. Weave-Retrieval
    leaves out "Nur im Chat" spaces and stale registry rows; a row nobody
    asked for is dropped here. Same errors as `list_collections()`."""
    if not slugs:
        return []
    url = f'{settings.retrieval_base_url.rstrip("/")}/api/v1/collections/lookup'
    headers = {'Authorization': f'Bearer {settings.retrieval_api_token}', 'Content-Type': 'application/json'}
    try:
        response = telemetry.internal_call(
            telemetry.RETRIEVAL_COLLECTIONS_LOOKUP_SPAN, 'POST', url, headers,
            lambda headers: httpx.post(
                url, headers=headers, json={'slugs': slugs}, timeout=settings.retrieval_timeout_seconds,
            ),
        )
    except httpx.HTTPError as exc:
        raise RetrievalUnavailable(f'Weave-Retrieval unreachable at {url!r}: {exc}') from exc
    asked = set(slugs)
    return [collection for collection in _parse_collections(response, f'POST {url}') if collection.slug in asked]


def _parse_collections(response: httpx.Response, request: str) -> list[Collection]:
    """`response` to `request` ("GET <url>", for messages) as Collections,
    with the error classification of `list_collections()`."""
    if response.status_code >= 500:
        raise RetrievalUnavailable(
            f'Weave-Retrieval returned HTTP {response.status_code} for {request}',
            status_code=response.status_code,
        )

    if response.status_code >= 400:
        detail = _error_detail(response)
        raise RetrievalError(
            f'Weave-Retrieval returned HTTP {response.status_code} for {request}: {detail}',
            status_code=response.status_code,
            detail=detail,
        )

    try:
        data = response.json()
    except ValueError as exc:
        raise RetrievalUnavailable(f'Weave-Retrieval returned a non-JSON response for {request}') from exc

    if not isinstance(data, list):
        raise RetrievalUnavailable(f'Weave-Retrieval response is not a list for {request}')

    try:
        return [_parse_collection(item) for item in data]
    except (KeyError, TypeError) as exc:
        raise RetrievalUnavailable(f'Weave-Retrieval returned a malformed collection for {request}: {exc}') from exc


def memory(
    query: str,
    *,
    allowed_collections: list[str],
    allowed_teams: list[str] | None = None,
    collection: str | None = None,
    limit: int = 8,
    chunks: dict | None = None,
    cards: int = 0,
) -> dict:
    """POST `{settings.retrieval_base_url}/api/v1/memory` (ADR-0009): the
    knowledge memory -- collection overviews and document summaries -- for
    an overview question, scoped by exactly the same permission inputs as
    `search()`. `allowed_collections` is required (Weave-Retrieval refuses
    an unrestricted call). Returns `{'collections': [...], 'documents':
    [...]}` as plain dicts. Same error mapping as `search()`.

    `chunks` (keys `top_k`/`final_k`/`rerank`, as `search()` takes them)
    asks for the chunk search in the same call (`include_chunks`): the
    memory focuses it on the documents it names and falls back to the
    plain search itself. `cards > 0` asks for up to that many knowledge
    cards (`include_cards`). Both are only sent when set, so a default
    request body stays unchanged. The result additionally carries
    `'search'` (SearchHits, None when the response has none -- not asked,
    or an older Retrieval that ignores `include_chunks`), `'focus_documents'`
    (None = no focus applied) and `'cards'` (plain dicts)."""
    url = f'{settings.retrieval_base_url.rstrip("/")}/api/v1/memory'
    headers = {'Authorization': f'Bearer {settings.retrieval_api_token}', 'Content-Type': 'application/json'}
    payload = {
        'query': query, 'allowed_collections': allowed_collections, 'allowed_teams': allowed_teams,
        'collection': collection, 'limit': limit,
    }
    if chunks is not None:
        payload.update(include_chunks=True, top_k=chunks.get('top_k'), final_k=chunks.get('final_k'))
        if chunks.get('rerank') is False:
            payload['rerank'] = False
    if cards > 0:
        payload.update(include_cards=True, card_limit=cards)
    timeout = settings.retrieval_timeout_seconds
    if chunks is not None:
        timeout = settings.retrieval_memory_timeout_seconds or 2 * settings.retrieval_timeout_seconds
    try:
        response = telemetry.internal_call(
            telemetry.RETRIEVAL_MEMORY_SPAN, 'POST', url, headers,
            lambda headers: httpx.post(url, headers=headers, json=payload, timeout=timeout),
        )
    except httpx.HTTPError as exc:
        raise RetrievalUnavailable(f'Weave-Retrieval unreachable at {url!r}: {exc}') from exc
    if response.status_code >= 500:
        raise RetrievalUnavailable(
            f'Weave-Retrieval returned HTTP {response.status_code} for POST {url}', status_code=response.status_code,
        )
    if response.status_code >= 400:
        detail = _error_detail(response)
        raise RetrievalError(
            f'Weave-Retrieval returned HTTP {response.status_code} for POST {url}: {detail}',
            status_code=response.status_code, detail=detail,
        )
    try:
        data = response.json()
    except ValueError as exc:
        raise RetrievalUnavailable(f'Weave-Retrieval returned a non-JSON response for POST {url}') from exc
    if (
        not isinstance(data, dict)
        or not isinstance(data.get('collections'), list)
        or not isinstance(data.get('documents'), list)
        or not all(isinstance(item, dict) for item in [*data['collections'], *data['documents']])
    ):
        raise RetrievalUnavailable(f'Weave-Retrieval returned a malformed memory response for POST {url}')
    search_data = data.get('search')
    focus = data.get('focus_documents')
    cards_data = data.get('cards')
    return {
        'collections': data['collections'], 'documents': data['documents'],
        'search': _parse_search_hits(search_data, url) if search_data is not None else None,
        'focus_documents': [str(item) for item in focus] if isinstance(focus, list) else None,
        'cards': [item for item in cards_data if isinstance(item, dict)] if isinstance(cards_data, list) else [],
    }
