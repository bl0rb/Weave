"""Hybrid-search pipeline: metadata filtering, parallel vector + fulltext
retrieval (settings.search_parallel_legs, see search()), Reciprocal Rank
Fusion, optional reranking, and result assembly.

Reranking (settings.rerank_provider, see app/services/reranker.py) is the
pipeline's last step: the RRF-fused top `top_k` candidates ("kept" below)
are handed to whatever get_reranker() resolves to, and the fused order is
replaced by the reranker's own order (unless it's a NoopReranker, which
hands candidates back unchanged with score=None -- exactly what
settings.rerank_provider == 'none', the default, gets). Only THEN is the
result trimmed down to `final_k` -- a reranker can narrow a candidate set,
it can never be asked to produce MORE final results than it was given
candidates for, which is also why app/api/search.py rejects a request where
`final_k > top_k` outright before search() ever runs.

A reranker-provider failure (RerankError, see app/services/reranker.py's own
docstring for why that module itself never decides this) is never fatal to
the request: search() catches it, falls back to the untouched RRF order
(every `scores.rerank` stays `None`, same as NoopReranker), and records
`trace.rerank_error = True` so a caller/operator can tell a reranker outage
apart from "no reranker configured" -- see SearchTrace's own docstring.

Every function here that runs against the database talks in terms of
`app.models.models.Chunk`/`Document` -- the shared read-model documented in
contracts/chunk-store.md. See that module's own docstring
for why this service never writes to either table.

Postgres vs. SQLite dialect branching, throughout this module, is decided
from `settings.database_url` (the same test Weave-Retrieval's own
app/core/db.py already uses for engine kwargs) rather than by inspecting a
live connection -- this process only ever talks to one database for its
entire lifetime, so the setting alone is a reliable, session-independent
signal, and it lets apply_filters() build a WHERE clause without needing a
bound Session/Connection in hand.
"""

from __future__ import annotations

import logging
import math
import re
import threading
import time
import uuid
import httpx
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from pydantic import ValidationError
from sqlalchemy import Float, Select, Text, and_, bindparam, cast, func, literal_column, or_, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import array as pg_array
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.core.config import settings


# The environment's own SEARCH_TOP_K / SEARCH_FINAL_K, kept so an admin
# clearing the central default (Weave-Ingest sends null) falls back to them.
_ENV_SEARCH_DEFAULTS = {'search_top_k': settings.search_top_k, 'search_final_k': settings.search_final_k}


# Settings fields Weave-Ingest's central retrieval-provider config may set
# here, grouped so a provider's URL, model and key only ever change together
# (never a new URL with the old key). Its payload also carries keys this
# service has no use for (rerank_max_documents/rerank_batch_size/
# rerank_threads, the reranker service's own tuning); those are ignored
# instead of aborting the refresh.
_CONTROL_PLANE_GROUPS = (
    ('embedding_provider', 'embedding_base_url', 'embedding_model', 'embedding_dimension', 'embedding_batch_size',
     'embedding_api_key'),
    ('rerank_provider', 'rerank_base_url', 'rerank_model', 'rerank_api_key'),
    ('semantic_weight',),
    ('lexical_weight',),
)


def _apply_control_plane_group(names: tuple[str, ...], values: dict) -> None:
    """Validate one group's central values against their Settings fields and
    apply them together; an invalid value is logged (field name only -- it
    may be an API key) and the whole group keeps its current values, so one
    bad field never blocks the other groups."""
    candidate = settings.model_copy()
    present = [name for name in names if name in values]
    invalid = []
    for name in present:
        try:
            candidate.__pydantic_validator__.validate_assignment(candidate, name, values[name])
        except ValidationError:
            invalid.append(name)
    if invalid:
        logger.warning('control plane: invalid %s, keeping the current %s', ', '.join(invalid), ', '.join(present))
        return
    for name in present:
        setattr(settings, name, getattr(candidate, name))


# Every /search and /memory request calls refresh_control_plane(); the GET
# to Weave-Ingest runs at most once per interval per process. Admin changes
# therefore take effect within this many seconds.
_CONTROL_PLANE_REFRESH_SECONDS = 30.0
_refresh_lock = threading.Lock()
_last_refresh: float | None = None


def reset_control_plane_refresh() -> None:
    """Make the next refresh_control_plane() call fetch again (tests)."""
    global _last_refresh
    _last_refresh = None


def refresh_control_plane() -> None:
    """Apply Weave-Ingest's central retrieval-provider config, at most once
    per _CONTROL_PLANE_REFRESH_SECONDS (a failed fetch counts too, so an
    Ingest outage costs one timeout per interval). Only one thread fetches
    and writes `settings`; a concurrent request never waits for it and runs
    with the current settings."""
    global _last_refresh
    if not settings.chat_config_base_url or not settings.ingest_api_token:
        return
    if not _refresh_lock.acquire(blocking=False):
        return
    try:
        now = time.monotonic()
        if _last_refresh is not None and now - _last_refresh < _CONTROL_PLANE_REFRESH_SECONDS:
            return
        _last_refresh = now
        _fetch_and_apply_control_plane()
    finally:
        _refresh_lock.release()


def _fetch_and_apply_control_plane() -> None:
    try:
        response = httpx.get(
            f'{settings.chat_config_base_url.rstrip("/")}/api/v1/internal/retrieval-provider',
            headers={'Authorization': f'Bearer {settings.ingest_api_token}'}, timeout=2,
        )
        if response.status_code != 200:
            logger.warning('control plane: refresh got HTTP %s, keeping the current settings', response.status_code)
            return
        values = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning('control plane: refresh failed (%s), keeping the current settings', type(exc).__name__)
        return
    if not isinstance(values, dict):
        logger.warning('control plane: refresh payload is not an object, keeping the current settings')
        return
    for names in _CONTROL_PLANE_GROUPS:
        _apply_control_plane_group(names, values)
    # Central hit-count defaults (admin UI): an int overrides the env
    # value, null restores it; an older Weave-Ingest sends neither key.
    for name, env_default in _ENV_SEARCH_DEFAULTS.items():
        if name in values:
            value = values[name]
            setattr(settings, name, value if isinstance(value, int) and not isinstance(value, bool) and value >= 1 else env_default)
from app.models.models import Chunk, Document, DocumentStatus
from app.schemas.search import SearchFilters, SearchRequest, SearchResult, SearchScores, SearchTrace
from app.services.embeddings import EmbeddingProviderError, embed_query
from app.services.reranker import RerankCandidate, RerankError, get_reranker
from app.services import vector_index

logger = logging.getLogger(__name__)

# --- dialect helper -----------------------------------------------------------


def _is_sqlite() -> bool:
    """True when this process is configured against SQLite (local dev, the
    pytest suite) rather than Postgres (the only dialect a real deployment
    ever points DATABASE_URL at -- see app/core/config.py's database_url
    docstring). Read fresh from settings every call (never cached at import
    time) so tests that monkeypatch settings.database_url observe the
    dialect they asked for.
    """
    return settings.database_url.startswith('sqlite')


# --- request-level defaults ----------------------------------------------------


def resolve_top_k(request: SearchRequest) -> int:
    """`request.top_k` if the caller set one, else settings.search_top_k raised
    to an explicitly requested `final_k` -- a caller that only sends `final_k`
    never gets fewer candidates than results it asked for (and never a 400).
    Only an EXPLICIT `final_k > top_k` is rejected (app/api/search.py)."""
    if request.top_k is not None:
        return request.top_k
    return max(settings.search_top_k, request.final_k or 0)


def resolve_final_k(request: SearchRequest) -> int:
    """`request.final_k` if the caller set one, else settings.search_final_k
    clamped to the effective top_k -- a caller that only lowers `top_k` must
    not be rejected because the configured default final_k is larger. An
    EXPLICIT `final_k > top_k` is left as-is (app/api/search.py rejects it)."""
    if request.final_k is not None:
        return request.final_k
    return min(settings.search_final_k, resolve_top_k(request))


# --- metadata filtering ---------------------------------------------------------

# Chunk.meta keys that back SearchFilters.source/language/document_type --
# see this module's own filter-scoping notes below for why these three (plus
# 'tags') are matched against `chunks.meta`, never a `documents` column.
_META_SCALAR_FILTERS = ('source', 'language', 'document_type')

# Magic value a caller may include in SearchRequest.allowed_collections to
# mean "documents with NO collection at all (Document.collection_slug IS
# NULL -- pre-Collections legacy content) are ALSO allowed", on top of
# whichever real collection slugs are listed alongside it -- see
# apply_filters()'s own docstring below and the Collections contract's point
# 5. Never a real collection slug: Weave-Ingest's own Collections contract
# defines a slug as a lowercase identifier a human named a collection with,
# and this exact string is reserved system-wide for this sentinel meaning
# instead (mirrored in SearchRequest.allowed_collections's own docstring).
NO_COLLECTION_SENTINEL = '__none__'


def apply_filters(
    stmt: Select,
    filters: SearchFilters | None,
    allowed_teams: list[str] | None,
    allowed_collections: list[str] | None,
) -> Select:
    """Add every metadata WHERE-clause that is safe to express directly in
    SQL to `stmt`, BEFORE any ranking/limit is applied -- filtering after
    the fact would let an out-of-scope or non-indexed chunk occupy a
    candidate slot that should have gone to an in-scope match. `stmt` must
    already SELECT from a query that has `chunks` JOINed to `documents`
    (see vector_search()/fulltext_search() below); this function only adds
    `.where(...)` predicates, it never introduces the join itself.

    Filter scoping -- verified against app/models/models.py + the
    chunk-store contract, NOT assumed:
    - `documents.status`: always constrained to `indexed`. `blocked`,
      `superseded`, `pending`, and `failed` documents must never surface in
      a search result, independent of anything the caller asked for.
    - `allowed_teams` (from SearchRequest, NOT SearchFilters): the
      team boundary for rows no collection grant decides. With
      `allowed_collections=None` it applies to every row; with a concrete
      `allowed_collections` it applies ONLY to legacy rows without a
      collection (admitted via NO_COLLECTION_SENTINEL) -- rows inside a
      space are decided by `allowed_collections` alone (ADR 0008). Applied
      regardless of whether `filters.team` is also set -- a caller must
      never be able to see a document outside its authorized teams merely
      by omitting the team filter (see SearchRequest.allowed_teams's own
      docstring). An empty list is "no team authorized" and correctly
      yields zero rows via `IN ()`.
    - `allowed_collections` (from SearchRequest, NOT SearchFilters): the
      Collections-contract analogue of `allowed_teams` above, enforced the
      exact same way -- unconditionally whenever it is not `None`,
      independent of `filters.collection`, directly against the real,
      indexed `Document.collection_slug` column (so, unlike the
      `chunks.meta`-based filters below, this needs no separate SQLite
      fallback path at all -- both dialects get the identical SQL
      predicate, exactly like the `allowed_teams`/`Document.team` clause
      above). A plain `IN (...)` would, however, silently exclude every
      document with `collection_slug IS NULL` (SQL's three-valued logic:
      `NULL IN (...)` is never true) -- correct for a caller who was never
      granted anything beyond specific collections, but NOT what the
      Collections contract's own Altbestand rule (point 5) asks for: an
      unscoped legacy document must additionally stay visible when the
      caller explicitly lists NO_COLLECTION_SENTINEL ("__none__") alongside
      whatever real slugs it was granted, so that rule is applied here as an
      explicit `OR collection_slug IS NULL` rather than relying on however a
      given SQL engine happens to treat NULL inside `IN (...)`.
    - `filters.team` / `filters.department` / `filters.collection`: real,
      indexed columns on `documents` (`Document.team`, `Document.department`,
      `Document.collection_slug`) -- filtered there directly, not via
      `chunks.meta`. `filters.collection` is purely a refinement WITHIN
      `allowed_collections`: both clauses are AND'ed together like every
      other filter here, so asking for a `collection` outside
      `allowed_collections` intersects to zero rows rather than ever
      widening what the caller was actually granted.
    - `filters.source` / `filters.language` / `filters.document_type`: NOT
      `documents` columns at all (`documents` has `original_filename`, not
      `source` -- the raw source filename/URL only ever lives in
      `documents.frontmatter['source']`, denormalized onto every chunk as
      `chunks.meta['source']` by Weave-Knowledge's own
      app/services/enrichment.py; `language`/`document_type` aren't even
      formal frontmatter keys -- contracts/frontmatter.schema.json allows
      arbitrary additional properties, so these two are matched
      best-effort, only when actually present in `chunks.meta`). All three
      are therefore matched against `chunks.meta`, the field the Chunk
      model's own docstring says this service's filtering should read
      directly rather than re-deriving from `documents.frontmatter` on
      every query.
    - `filters.tags`: same reasoning as above -- `chunks.meta['tags']` (a
      list), matched as "at least one requested tag present" (a facet-style
      OR, the usual semantics for a multi-value tag filter).

    On Postgres, the `chunks.meta` clauses above compile to raw `->>`/`?|`
    JSON operator expressions (portable across the plain `json` column type
    this model currently uses and a future `jsonb` migration, since both
    support `->>`). On SQLite there is no reliable, version-independent SQL
    surface for the same operations, so this function deliberately leaves
    them OFF the SQL statement entirely on that dialect -- the SQLite
    fallback branches of vector_search()/fulltext_search() apply the exact
    same semantics as a Python-side post-filter (see meta_matches() below)
    over the rows this function's SQL-safe clauses already narrowed down,
    before any ranking or limiting happens.
    """
    stmt = stmt.where(Document.status == DocumentStatus.INDEXED)

    if allowed_collections is None:
        if allowed_teams is not None:
            stmt = stmt.where(Document.team.in_(allowed_teams))
    else:
        # ADR 0008: for a document inside a space, the grant-derived
        # `allowed_collections` is the ONLY read boundary. `Document.team`
        # is the uploader's primary team, stamped at release -- AND-ing it
        # in would re-introduce the abolished owner's-team rule and hide
        # documents from person grants, other teams' grants and public
        # spaces. The team gate stays only for legacy rows without a
        # collection, which have no grants to decide.
        real_slugs = [slug for slug in allowed_collections if slug != NO_COLLECTION_SENTINEL]
        in_scope = Document.collection_slug.in_(real_slugs)
        if NO_COLLECTION_SENTINEL in allowed_collections:
            legacy = Document.collection_slug.is_(None)
            if allowed_teams is not None:
                legacy = and_(legacy, Document.team.in_(allowed_teams))
            stmt = stmt.where(or_(in_scope, legacy))
        else:
            stmt = stmt.where(in_scope)

    if filters is None:
        return stmt

    if filters.team is not None:
        stmt = stmt.where(Document.team == filters.team)
    if filters.department is not None:
        stmt = stmt.where(Document.department == filters.department)
    if filters.collection is not None:
        stmt = stmt.where(Document.collection_slug == filters.collection)
    if filters.document_ids is not None:
        # Non-UUID values are dropped rather than raised on: an unknown or
        # malformed id is "no such document", i.e. zero rows, never an
        # error and never a fallback to "no document filter".
        stmt = stmt.where(Document.id.in_(_document_uuids(filters.document_ids)))

    if not _is_sqlite():
        for key in _META_SCALAR_FILTERS:
            value = getattr(filters, key)
            if value is not None:
                stmt = stmt.where(Chunk.meta.op('->>')(key) == value)
        if filters.tags:
            # jsonb's `?|` ("any of these array elements present") needs an
            # actual jsonb value on the left-hand side -- `meta` is a plain
            # `json` column (see Chunk.meta), so it is cast explicitly
            # rather than assumed. The operator must target the `tags`
            # array inside meta (`meta -> 'tags'`), not the meta object
            # itself -- applied to the object it would match top-level
            # keys instead of tag values. `?|` takes a `text[]` on the
            # right; pg_array(..., type_=Text) builds that as bound
            # parameters (never string-interpolated) rather than raw SQL.
            stmt = stmt.where(
                cast(Chunk.meta, JSONB).op('->')('tags').op('?|')(pg_array(filters.tags, type_=Text))
            )

    return stmt


def _document_uuids(values: list[str]) -> list[uuid.UUID]:
    parsed = []
    for value in values:
        try:
            parsed.append(uuid.UUID(str(value)))
        except ValueError:
            continue
    return parsed


def meta_matches(meta: dict, filters: SearchFilters | None) -> bool:
    """Python-side equivalent of apply_filters()'s `chunks.meta`-based
    clauses (source/language/document_type/tags) -- used ONLY by the SQLite
    fallback paths of vector_search()/fulltext_search(), since apply_filters()
    itself leaves those four filters off the SQL statement on that dialect
    (see its own docstring). `team`/`department`/`collection`/`allowed_teams`/
    `allowed_collections`/`status` are NOT re-checked here -- those are real
    columns apply_filters() already applied in SQL on every dialect,
    including SQLite.
    """
    if filters is None:
        return True
    for key in _META_SCALAR_FILTERS:
        value = getattr(filters, key)
        if value is not None and meta.get(key) != value:
            return False
    if filters.tags:
        chunk_tags = meta.get('tags') or []
        if not any(tag in chunk_tags for tag in filters.tags):
            return False
    return True


# --- vector search ---------------------------------------------------------------


def _cosine_similarity(a: list[float], b: list[float]) -> float:
    """Cosine similarity in plain Python -- the SQLite fallback's equivalent
    of Postgres's `1 - (embedding <=> :vec)`. Guards against a zero-norm
    vector (never produced by FakeEmbeddingProvider, but not something this
    function should assume) by returning 0.0 rather than dividing by zero.
    """
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


def _vector_search_sqlite(
    db: Session,
    query_vec: list[float],
    filters: SearchFilters | None,
    allowed_teams: list[str] | None,
    allowed_collections: list[str] | None,
    limit: int,
) -> list[tuple[Chunk, float]]:
    stmt = (
        select(Chunk, Document)
        .join(Document, Chunk.document_id == Document.id)
        .where(Chunk.embedding.is_not(None))
        .where(Chunk.embedding_model == settings.embedding_model)
    )
    stmt = apply_filters(stmt, filters, allowed_teams, allowed_collections)
    rows = db.execute(stmt).all()

    scored = [
        (chunk, _cosine_similarity(query_vec, chunk.embedding))
        for chunk, document in rows
        if meta_matches(chunk.meta, filters)
    ]
    scored.sort(key=lambda pair: (-pair[1], pair[0].id))
    return scored[:limit]


def vector_search(
    db: Session,
    query_vec: list[float],
    filters: SearchFilters | None,
    allowed_teams: list[str] | None,
    allowed_collections: list[str] | None,
    limit: int,
) -> list[tuple[Chunk, float]]:
    """The vector leg of hybrid search -- see vector_search_traced() for
    which backend answers it (pgvector/SQLite by default, the optional S3
    Vectors index with vector_backend='s3vectors'). Returns only the
    `(chunk, score)` pairs.
    """
    return vector_search_traced(db, query_vec, filters, allowed_teams, allowed_collections, limit)[0]


def vector_search_traced(
    db: Session,
    query_vec: list[float],
    filters: SearchFilters | None,
    allowed_teams: list[str] | None,
    allowed_collections: list[str] | None,
    limit: int,
) -> tuple[list[tuple[Chunk, float]], str]:
    """vector_search() plus the backend that actually answered it, for
    SearchTrace.vector_backend: 'pgvector' (default; also the SQLite dev/test
    fallback), 's3vectors', 'pgvector-fallback' (S3 Vectors failed and
    settings.s3vectors_fallback_pgvector re-ran the regular leg), or
    's3vectors-error' (S3 Vectors failed with the fallback off: the vector
    leg is empty for this request, fulltext still answers -- reported
    distinctly so monitoring can tell an outage from a legitimately empty
    result).
    """
    if not vector_index.enabled():
        return _vector_search_db(db, query_vec, filters, allowed_teams, allowed_collections, limit), 'pgvector'
    try:
        return _vector_search_s3(db, query_vec, filters, allowed_teams, allowed_collections, limit), 's3vectors'
    except vector_index.VectorIndexError as exc:
        if settings.s3vectors_fallback_pgvector:
            logger.warning('s3vectors query failed, falling back to pgvector: %s', exc)
            results = _vector_search_db(db, query_vec, filters, allowed_teams, allowed_collections, limit)
            return results, 'pgvector-fallback'
        logger.warning('s3vectors query failed, vector leg empty for this request: %s', exc)
        return [], 's3vectors-error'


def _vector_search_s3(
    db: Session,
    query_vec: list[float],
    filters: SearchFilters | None,
    allowed_teams: list[str] | None,
    allowed_collections: list[str] | None,
    limit: int,
) -> list[tuple[Chunk, float]]:
    """S3 Vectors leg: over-fetch `limit * s3vectors_overfetch` candidate
    ids (capped at s3vectors_max_top_k) under vector_index.build_filter()'s
    metadata pre-filter, then RE-CHECK every id against Postgres through the
    same statement shape as the pgvector path (documents JOIN, embedding
    present, embedding_model match, apply_filters() incl. status=indexed;
    meta_matches() on SQLite). S3 metadata is never trusted on its own: a
    stale vector of a superseded/withdrawn/re-scoped document is simply
    dropped here. S3's order is kept; score is cosine SIMILARITY
    (`1 - cosine distance`, the same scale `<=>` yields on the pgvector
    path). An empty effective scope never calls S3 at all.
    """
    if limit <= 0:
        return []
    s3_filter = vector_index.build_filter(allowed_teams, allowed_collections, filters, settings.embedding_model)
    if s3_filter is None:
        return []
    top_k = min(limit * settings.s3vectors_overfetch, settings.s3vectors_max_top_k)
    if top_k < limit * settings.s3vectors_overfetch:
        # The cap cuts the over-fetch: below `limit` S3 can never fill the
        # leg, and every id the recheck drops costs recall vs. pgvector.
        logger.debug(
            's3vectors: topK capped at %d (limit %d x overfetch %d); raise S3VECTORS_MAX_TOP_K if the index allows',
            top_k, limit, settings.s3vectors_overfetch,
        )
    hits = vector_index.query(query_vec, top_k, s3_filter)
    if not hits:
        return []

    candidate_ids = list(dict.fromkeys(chunk_id for chunk_id, _distance in hits))
    stmt = (
        select(Chunk, Document)
        .join(Document, Chunk.document_id == Document.id)
        .where(Chunk.embedding.is_not(None))
        .where(Chunk.embedding_model == settings.embedding_model)
        .where(Chunk.id.in_(candidate_ids))
    )
    stmt = apply_filters(stmt, filters, allowed_teams, allowed_collections)
    sqlite = _is_sqlite()
    verified = {
        chunk.id: chunk
        for chunk, _document in db.execute(stmt).all()
        if not sqlite or meta_matches(chunk.meta, filters)
    }

    results: list[tuple[Chunk, float]] = []
    seen: set[int] = set()
    for chunk_id, distance in hits:
        chunk = verified.get(chunk_id)
        if chunk is None or chunk_id in seen:
            continue
        seen.add(chunk_id)
        results.append((chunk, 1.0 - distance))
        if len(results) >= limit:
            break
    return results


def _vector_search_db(
    db: Session,
    query_vec: list[float],
    filters: SearchFilters | None,
    allowed_teams: list[str] | None,
    allowed_collections: list[str] | None,
    limit: int,
) -> list[tuple[Chunk, float]]:
    """The pgvector vector leg (the default backend): nearest chunks to
    `query_vec` by cosine similarity, restricted to chunks embedded with the SAME model
    settings.embedding_model names (`Chunk.embedding_model` is per-chunk,
    not just per-document, since a model change mid-reindex can leave the
    two briefly out of sync -- see the chunk-store contract's `embedding_model`
    field) and to chunks that actually HAVE an embedding at all.

    Returns `(chunk, score)` pairs, `limit` at most, ordered by score
    descending -- `score` is cosine SIMILARITY (1.0 == identical direction),
    not distance, on both dialects: Postgres's `<=>` operator returns cosine
    DISTANCE, so that leg negates it (`1 - distance`) to match the SQLite
    fallback's own direct cosine-similarity computation. This is what lets
    rrf_fuse() below treat both legs' scores uniformly.
    """
    if _is_sqlite():
        return _vector_search_sqlite(db, query_vec, filters, allowed_teams, allowed_collections, limit)

    # Postgres: `chunks.embedding <=> :vec`, using the HNSW index
    # (`ix_chunks_embedding_hnsw`, `vector_cosine_ops` -- see
    # Weave-Knowledge's alembic/versions/0001_init.py) rather than a
    # sequential scan. The query vector is bound as a `:query_vec` parameter
    # typed as `Chunk.embedding`'s own column type (VectorType) rather than
    # passed as a bare Python list -- that is what makes SQLAlchemy apply
    # VectorType's bind_processor (which on Postgres delegates to
    # pgvector.sqlalchemy.Vector's own encoding), the same encoding path
    # every actual INSERT into this column already goes through, instead of
    # leaving the driver to guess how to adapt a raw `list[float]`.
    query_vec_param = bindparam('query_vec', query_vec, type_=Chunk.embedding.type)
    # type_=Float is load-bearing: without it SQLAlchemy infers the
    # expression's type from the left operand (Vector) and runs the returned
    # DISTANCE -- an ordinary float -- through pgvector's own result
    # processor, which tries to parse it as a '[1,2,3]' vector literal and
    # dies with "'float' object is not subscriptable". The SQLite fallback
    # computes cosine in Python and never touches this path, which is why
    # the test suite stayed green while every real Postgres query failed.
    distance = Chunk.embedding.op('<=>', return_type=Float)(query_vec_param)
    stmt = (
        select(Chunk, distance.label('distance'))
        .join(Document, Chunk.document_id == Document.id)
        .where(Chunk.embedding.is_not(None))
        .where(Chunk.embedding_model == settings.embedding_model)
    )
    stmt = apply_filters(stmt, filters, allowed_teams, allowed_collections)
    # Chunk.id as secondary key keeps ties at the `limit` cutoff
    # deterministic across executions (the SQLite fallback tie-breaks
    # the same way).
    stmt = stmt.order_by(distance.asc(), Chunk.id.asc()).limit(limit)
    rows = db.execute(stmt).all()
    return [(chunk, 1.0 - float(dist)) for chunk, dist in rows]


# --- fulltext search ---------------------------------------------------------------

_WORD_RE = re.compile(r'\w+', re.UNICODE)


def _tokenize(text: str) -> list[str]:
    return _WORD_RE.findall(text.lower())


def _fulltext_score(query_tokens: list[str], chunk_tokens: set[str]) -> float:
    """Simple token-overlap scoring for the SQLite fallback: the fraction of
    (deduplicated) query tokens that also appear in the chunk's own token
    set. 0.0 (no overlap at all) is never returned as a "hit" by
    _fulltext_search_sqlite() below -- same as Postgres's `@@` match
    predicate, a fulltext leg with zero term overlap isn't a candidate at
    all, just an absent one.
    """
    if not query_tokens:
        return 0.0
    matches = sum(1 for token in query_tokens if token in chunk_tokens)
    return matches / len(query_tokens)


def _fulltext_search_sqlite(
    db: Session,
    query: str,
    filters: SearchFilters | None,
    allowed_teams: list[str] | None,
    allowed_collections: list[str] | None,
    limit: int,
) -> list[tuple[Chunk, float]]:
    query_tokens = _tokenize(query)
    stmt = select(Chunk, Document).join(Document, Chunk.document_id == Document.id)
    stmt = apply_filters(stmt, filters, allowed_teams, allowed_collections)
    rows = db.execute(stmt).all()

    scored = []
    for chunk, document in rows:
        if not meta_matches(chunk.meta, filters):
            continue
        score = _fulltext_score(query_tokens, set(_tokenize(chunk.text)))
        if score > 0.0:
            scored.append((chunk, score))
    scored.sort(key=lambda pair: (-pair[1], pair[0].id))
    return scored[:limit]


def fulltext_search(
    db: Session,
    query: str,
    filters: SearchFilters | None,
    allowed_teams: list[str] | None,
    allowed_collections: list[str] | None,
    limit: int,
) -> list[tuple[Chunk, float]]:
    """The fulltext leg of hybrid search. Returns `(chunk, score)` pairs,
    `limit` at most, ordered by score descending; a chunk with zero textual
    overlap with `query` is never included (there is no meaningful "0.0
    fulltext score" candidate, only an absent one, on either dialect).
    """
    if _is_sqlite():
        return _fulltext_search_sqlite(db, query, filters, allowed_teams, allowed_collections, limit)

    # Postgres: `websearch_to_tsquery('simple', :q)` against the GENERATED
    # `chunks.tsv` column (see Weave-Knowledge's alembic/versions/
    # 0001_init.py), ranked with `ts_rank`. `tsv` is deliberately NOT a
    # mapped ORM column (see app/models/models.py's Chunk docstring) -- it's
    # addressed here as a raw column reference instead. `websearch_to_tsquery`
    # (rather than plain `to_tsquery`) tolerates arbitrary user input
    # (quotes, `-`/`OR`, unbalanced operators) without raising a syntax
    # error, the same reason any public search box uses it over the stricter
    # `to_tsquery`.
    tsv_column = literal_column('chunks.tsv')
    ts_query = func.websearch_to_tsquery('simple', bindparam('fts_query', query))
    rank = func.ts_rank(tsv_column, ts_query)
    stmt = (
        select(Chunk, rank.label('rank'))
        .join(Document, Chunk.document_id == Document.id)
        .where(tsv_column.op('@@')(ts_query))
    )
    stmt = apply_filters(stmt, filters, allowed_teams, allowed_collections)
    # Chunk.id as secondary key keeps ties at the `limit` cutoff
    # deterministic across executions (the SQLite fallback tie-breaks
    # the same way).
    stmt = stmt.order_by(rank.desc(), Chunk.id.asc()).limit(limit)
    rows = db.execute(stmt).all()
    return [(chunk, float(rank_value)) for chunk, rank_value in rows]


# --- Reciprocal Rank Fusion ---------------------------------------------------------


@dataclass
class FusedResult:
    chunk: Chunk
    rrf_score: float
    vector_score: float | None
    fulltext_score: float | None


def rrf_fuse(
    vector_results: list[tuple[Chunk, float]],
    fulltext_results: list[tuple[Chunk, float]],
    k: int | None = None,
) -> list[FusedResult]:
    """Reciprocal Rank Fusion: each leg's rank (1-indexed, best match first)
    contributes `1 / (k + rank)` to a chunk's fused score, summed across
    whichever leg(s) that chunk actually appears in -- a chunk found by
    BOTH legs accumulates both contributions, which is precisely what makes
    RRF prefer a result both signals agree on over one only a single signal
    surfaced, without needing either leg's raw score to be on a comparable
    scale to the other's (cosine similarity and ts_rank/token-overlap are
    NOT comparable numbers -- RRF only ever looks at rank, never at score
    magnitude, which is the whole point of using it to fuse them).

    `k` defaults to settings.rrf_k, read at CALL time (not as a mutable
    default argument) so a test that monkeypatches settings.rrf_k is
    observed correctly. Sorted by fused score descending, tie-broken by
    `chunk.id` ascending for a fully deterministic, stable order regardless
    of dict/insertion ordering.
    """
    if k is None:
        k = settings.rrf_k

    contributions: dict[int, FusedResult] = {}

    for rank, (chunk, score) in enumerate(vector_results, start=1):
        entry = contributions.get(chunk.id)
        if entry is None:
            entry = FusedResult(chunk=chunk, rrf_score=0.0, vector_score=None, fulltext_score=None)
            contributions[chunk.id] = entry
        # The legacy 50/50 default must remain numerically identical to plain
        # RRF. Weights are UI percentages, so scale the normalized 0..1 value
        # by two before applying it to the legacy unit contribution.
        entry.rrf_score += (2.0 * settings.semantic_weight) / (k + rank)
        entry.vector_score = score

    for rank, (chunk, score) in enumerate(fulltext_results, start=1):
        entry = contributions.get(chunk.id)
        if entry is None:
            entry = FusedResult(chunk=chunk, rrf_score=0.0, vector_score=None, fulltext_score=None)
            contributions[chunk.id] = entry
        entry.rrf_score += (2.0 * settings.lexical_weight) / (k + rank)
        entry.fulltext_score = score

    fused = list(contributions.values())
    fused.sort(key=lambda entry: (-entry.rrf_score, entry.chunk.id))
    return fused


# --- top-level pipeline ---------------------------------------------------------


def _meta_str(meta: dict, key: str) -> str | None:
    value = meta.get(key)
    return value if isinstance(value, str) and value else None


def _str_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str) and item]


def _to_search_result(
    entry: FusedResult, document: Document, rerank_score: float | None, rank: int = 0
) -> SearchResult:
    chunk = entry.chunk
    meta = chunk.meta or {}
    frontmatter = document.frontmatter if isinstance(document.frontmatter, dict) else {}
    return SearchResult(
        chunk_id=chunk.id,
        document_id=str(document.id),
        source_job_id=document.source_job_id,
        text=chunk.text,
        heading_path=chunk.heading_path or [],
        page_start=chunk.page_start,
        page_end=chunk.page_end,
        document_version=document.document_version,
        # `source` has no `documents` column of its own (only
        # `original_filename` does -- see apply_filters()'s docstring for
        # where this was actually verified); the raw source filename/URL
        # lives in the per-chunk denormalized metadata instead. Type-checked
        # like every other meta field: editable frontmatter can carry a
        # non-string `source`, which must not fail the whole search.
        source=_meta_str(meta, 'source'),
        source_kind=_meta_str(chunk.meta, 'source_kind'),
        source_url=_meta_str(chunk.meta, 'source_url'),
        uploaded_by=_meta_str(chunk.meta, 'uploaded_by'),
        uploaded_at=_meta_str(chunk.meta, 'uploaded_at'),
        fetched_at=_meta_str(chunk.meta, 'fetched_at'),
        legal_status=_meta_str(chunk.meta, 'legal_status'),
        original_filename=document.original_filename,
        team=document.team,
        department=document.department,
        # `document` is already the JOINed row vector_search()/
        # fulltext_search() fetched alongside its Chunk -- no extra query
        # needed. `None` here means the exact same thing it means on
        # `Document.collection_slug` itself: a pre-Collections legacy
        # document, not "unknown collection" (see that column's docstring).
        collection=document.collection_slug,
        scores=SearchScores(
            vector=entry.vector_score,
            fulltext=entry.fulltext_score,
            rrf=entry.rrf_score,
            rerank=rerank_score,
        ),
        embedding_model=chunk.embedding_model,
        rank=rank,
        chunk_index=chunk.chunk_index,
        char_count=chunk.char_count,
        title=_meta_str(frontmatter, 'title'),
        language=_meta_str(meta, 'language') or _meta_str(frontmatter, 'language'),
        document_type=_meta_str(frontmatter, 'document_type'),
        tags=_str_list(document.tags) or _str_list(meta.get('tags')),
        quality_grade=document.quality_grade,
        space=_meta_str(meta, 'space'),
        confluence_path=_str_list(meta.get('confluence_path')),
    )


def _rerank(
    query: str, kept: list[FusedResult]
) -> tuple[list[tuple[FusedResult, float | None]], bool]:
    """Run `kept` (the RRF-fused top `top_k`, already trimmed by the caller)
    through get_reranker(), and pair each FusedResult back up with its
    rerank score. Returns `(ordered, rerank_error)`: `ordered` is `kept`
    itself, reordered the way the reranker's own output says (NoopReranker's
    output order equals its input order, i.e. the untouched RRF order --
    see that class's docstring), paired with a score that is `None` for
    every entry exactly when reranking didn't run at all (settings.rerank_
    provider == 'none') or just failed (see below).

    A RerankError from the provider (an outage, a malformed response, ...)
    is caught here, not left to propagate -- a search request must never
    fail outright just because the optional reranking step couldn't run
    (see app/services/reranker.py's own module docstring for why that
    decision belongs to this caller). On that path this returns `kept` in
    its original (untouched RRF) order, every score `None`, and
    `rerank_error=True` -- functionally identical to what a NoopReranker
    would have produced, plus the trace flag a caller/operator needs to
    tell "no reranker configured" apart from "reranker outage this call".
    """
    if not kept:
        return [], False

    candidates = [RerankCandidate(chunk_id=entry.chunk.id, text=entry.chunk.text) for entry in kept]
    by_chunk_id = {entry.chunk.id: entry for entry in kept}

    try:
        scored_candidates = get_reranker().rerank(query, candidates)
    except RerankError as exc:
        logger.warning('reranker failed, falling back to RRF order: %s', exc)
        return [(entry, None) for entry in kept], True

    return [(by_chunk_id[candidate.chunk_id], score) for candidate, score in scored_candidates], False


# --- parallel fulltext leg -----------------------------------------------------------

# Small and bounded on purpose: every parallel search holds a second pooled
# DB connection while its fulltext leg runs (settings.db_pool_size/
# db_max_overflow), so only that one leg goes off-thread and a busy pool
# makes search() fall back to the sequential path instead of queueing.
_PARALLEL_WORKERS = 4
_executor = ThreadPoolExecutor(max_workers=_PARALLEL_WORKERS, thread_name_prefix='search-fulltext')


def _fulltext_leg(db: Session, query: str, filters, allowed_teams, allowed_collections, limit: int):
    """fulltext_search() plus its own elapsed time, for timings_ms."""
    start = time.perf_counter()
    results = fulltext_search(db, query, filters, allowed_teams, allowed_collections, limit)
    return results, (time.perf_counter() - start) * 1000


def _fulltext_leg_own_session(bind: Engine, *args):
    """The fulltext leg on a second Session -- a Session is not thread-safe.
    It is bound to the request session's own engine (never SessionLocal: the
    test suite overrides get_db with another engine). The returned chunks are
    detached once it closes, which is safe: Chunk has no relationships or
    deferred columns, rrf_fuse() keys on chunk.id and search() loads the
    Documents on the request session."""
    with Session(bind=bind, autoflush=False, expire_on_commit=False) as session:
        return _fulltext_leg(session, *args)


def _pool_has_headroom(bind: Engine) -> bool:
    """Whether the engine's pool can hand the worker a second connection
    without waiting. The request thread keeps its own connection while it
    waits for the worker, so with an exhausted pool every request would wait
    for a worker that waits for a connection (until the pool timeout).
    Checked before submitting; racy by nature, hence also the bounded wait
    in search()."""
    pool = bind.pool
    try:
        limit = pool.size() + pool._max_overflow  # QueuePool
        return pool._max_overflow < 0 or pool.checkedout() < limit
    except (AttributeError, TypeError):
        return True  # pools without a size (StaticPool, NullPool) never queue


def search(
    db: Session, request: SearchRequest, *, refresh: bool = True, query_vec: list[float] | None = None,
) -> tuple[list[SearchResult], SearchTrace]:
    """Run the full hybrid-search pipeline for one request: embed the query,
    run the vector and fulltext legs (each capped at `top_k` candidates),
    fuse them with RRF, keep the fused top `top_k`, rerank that pool
    (settings.rerank_provider -- a NoopReranker for the 'none' default
    passes the RRF order straight through), and finally trim down to
    `final_k`. `final_k` also gates request validation (see
    app/api/search.py's `final_k > top_k` check) before this function ever
    runs, since a reranker can narrow a candidate set but never grow it.

    Returns `(results, trace)` rather than a full SearchResponse -- building
    the response envelope (echoing `request.query` back) is the API layer's
    job, not this service's. `refresh=False` skips refresh_control_plane()
    for a caller (app/api/search.py) that already refreshed before validating.
    `query_vec` is an already computed embedding of `request.query` (the
    one-call memory path embeds once for several searches); the embed step
    is then skipped.

    With settings.search_parallel_legs the fulltext leg (it does not need
    the embedding) runs on a second session in a worker while this thread
    embeds and runs the vector leg. Results and timings_ms keys are the same
    as sequentially; a worker error, a busy worker pool or a session not
    bound to an Engine runs fulltext on the request session instead. The
    second session only sees committed rows.
    """
    if refresh:
        refresh_control_plane()
    timings_ms: dict[str, float] = {}
    top_k = resolve_top_k(request)
    final_k = resolve_final_k(request)
    filters = request.filters
    allowed_teams = request.allowed_teams
    allowed_collections = request.allowed_collections

    fulltext_args = (request.query, filters, allowed_teams, allowed_collections, top_k)
    bind = db.get_bind()
    fulltext_future = None
    if settings.search_parallel_legs and isinstance(bind, Engine) and _pool_has_headroom(bind):
        fulltext_future = _executor.submit(_fulltext_leg_own_session, bind, *fulltext_args)

    start = time.perf_counter()
    embedding_error = False
    if query_vec is None:
        # A provider outage costs only the vector leg: the fulltext leg
        # still answers (trace.embedding_error), like a reranker failure.
        try:
            query_vec = embed_query(request.query)
        except EmbeddingProviderError as exc:
            logger.warning('query embedding failed, answering from the fulltext leg only: %s', exc)
            embedding_error = True
    timings_ms['embed'] = (time.perf_counter() - start) * 1000

    start = time.perf_counter()
    if embedding_error:
        vector_results, vector_backend = [], None
    else:
        vector_results, vector_backend = vector_search_traced(
            db, query_vec, filters, allowed_teams, allowed_collections, top_k
        )
    timings_ms['vector_search'] = (time.perf_counter() - start) * 1000

    fulltext = None
    # cancel() succeeds only for a job no worker has started yet (pool busy):
    # running it here is then never slower than waiting for a worker.
    # The wait is bounded: a worker stuck waiting for a pooled connection
    # must not hold the request up until the pool timeout.
    if fulltext_future is not None and not fulltext_future.cancel():
        try:
            fulltext = fulltext_future.result(timeout=settings.search_parallel_wait_seconds)
        except Exception:  # noqa: BLE001 - incl. TimeoutError; the request session can still answer
            logger.warning('parallel fulltext leg failed or timed out, running it on the request session',
                           exc_info=True)
    if fulltext is None:
        fulltext = _fulltext_leg(db, *fulltext_args)
    fulltext_results, timings_ms['fulltext_search'] = fulltext

    start = time.perf_counter()
    fused = rrf_fuse(vector_results, fulltext_results, settings.rrf_k)
    kept = fused[:top_k]
    timings_ms['fuse'] = (time.perf_counter() - start) * 1000

    start = time.perf_counter()
    if request.rerank:
        reranked, rerank_error = _rerank(request.query, kept)
    else:
        reranked, rerank_error = [(entry, None) for entry in kept], False
    timings_ms['rerank'] = (time.perf_counter() - start) * 1000

    final_pairs = reranked[:final_k]

    # The owning documents, in ONE query: the Postgres legs (and the
    # parallel fulltext session) only select Chunk, so per-result db.get()
    # would be one SELECT each. A document withdrawn since the leg query
    # (Weave-Knowledge deletes the row) is simply missing here -- its chunk
    # is skipped instead of failing the request.
    document_ids = {entry.chunk.document_id for entry, _ in final_pairs}
    documents = (
        {document.id: document for document in db.scalars(select(Document).where(Document.id.in_(document_ids)))}
        if document_ids else {}
    )
    results: list[SearchResult] = []
    for entry, rerank_score in final_pairs:
        document = documents.get(entry.chunk.document_id)
        if document is not None:
            results.append(_to_search_result(entry, document, rerank_score, len(results) + 1))

    provider = settings.rerank_provider.strip().lower()
    # _rerank() never calls the provider for an empty pool, so report no
    # reranker then; only the 'api' provider actually uses rerank_model.
    reranker_ran = request.rerank and provider != 'none' and bool(kept)

    trace = SearchTrace(
        vector_candidates=len(vector_results),
        fulltext_candidates=len(fulltext_results),
        fused=len(fused),
        reranked=len(kept),
        rerank_error=rerank_error,
        embedding_error=embedding_error,
        timings_ms=timings_ms,
        top_k=top_k,
        final_k=final_k,
        returned=len(results),
        rrf_k=settings.rrf_k,
        semantic_weight=settings.semantic_weight,
        lexical_weight=settings.lexical_weight,
        rerank_requested=request.rerank,
        rerank_provider=provider if reranker_ran else None,
        rerank_model=(settings.rerank_model or None) if reranker_ran and provider == 'api' else None,
        embedding_model=settings.embedding_model,
        vector_backend=vector_backend,
    )
    return results, trace
