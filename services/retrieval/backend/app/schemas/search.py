"""Request/response shapes for POST /api/v1/search (app/api/search.py),
served by the hybrid-search pipeline in app/services/search.py (vector +
fulltext + RRF fusion + optional rerank, see README).
"""

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, Field, model_validator

# Caps on caller-supplied sizes. Upstream callers already send far less
# (Weave-API queries <= 2,000 chars, scope lists of one entry per space);
# these bound what a single token holder can push into the embedding call,
# websearch_to_tsquery() and the IN/ARRAY filter expressions.
MAX_QUERY_CHARS = 32_000
MAX_LIST_ITEMS = 1_000

# From the widest audience to the narrowest; 'public' = may be told to customers.
Classification = Literal['public', 'internal', 'confidential']


class SearchFilters(BaseModel):
    """Metadata filters applied BEFORE vector/fulltext search ever runs --
    ADR-0002's "Metadaten-Filter beim Datenzugriff" (`WHERE team_id IN
    (...)`-style access control lives here, not as a post-hoc result
    filter). Every field is optional; an unset field applies no constraint
    on that column. `team`/`department`/`collection`/`document_ids` match
    `documents` columns (joined), `tags` matches `chunks.meta`, `source` that
    or the document's original file name, `language`/`document_type` match
    `chunks.meta` or else the document's frontmatter -- see
    app/services/search.py's apply_filters() and contracts/chunk-store.md.
    """

    team: str | None = None
    department: str | None = None
    source: str | None = None
    language: str | None = None
    document_type: str | None = None
    tags: list[str] | None = Field(default=None, max_length=MAX_LIST_ITEMS)
    # A pure refinement WITHIN whatever SearchRequest.allowed_collections
    # already authorizes -- see that field's own docstring and
    # app/services/search.py's apply_filters(). It can never widen the
    # caller's access: asking for a `collection` outside `allowed_collections`
    # yields an empty result, never an error and never a bypass (Collections
    # contract point 5).
    collection: str | None = None
    # ADR-0009 §10: restrict the search to these `documents.id` values -- a
    # refinement WITHIN `allowed_collections` exactly like `collection`
    # above (AND-ed, never widening): an id outside the caller's scope, or
    # one that is not a UUID at all, simply matches nothing. Weave-Runtime
    # sets it to the documents the knowledge memory ranked for a question
    # (the "focus"), and a subagent's `search_knowledge(document_id=...)`.
    document_ids: list[str] | None = Field(default=None, max_length=MAX_LIST_ITEMS)
    # Only documents whose effective classification (SearchResult.classification)
    # is at most this one.
    max_classification: Classification | None = None
    # Only documents valid at some time on this day (UTC). One without a
    # validity period always is.
    valid_at: date | None = None


class SearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=MAX_QUERY_CHARS)
    filters: SearchFilters | None = None
    # Teams the calling end user is a member of, propagated down from
    # Weave-API's gateway (ADR-0002: "Sichtbarkeits-Marker setzen, z.B.
    # X-User-Teams Header"). app/services/search.py's apply_filters()
    # enforces `documents.team IN allowed_teams` (joined, not
    # `chunks.meta['team']`) from THIS field, never from
    # `filters.team` alone -- a caller must not be able to see a document
    # outside its authorized teams merely by omitting the team filter.
    # `None` means the pipeline enforces no team restriction at all (e.g. a
    # service-level caller trusted with full visibility); an empty list
    # means "no teams authorized", i.e. zero results. When
    # `allowed_collections` below is a concrete list, this gates ONLY
    # legacy documents without a collection: documents inside a space are
    # decided by the grant-derived `allowed_collections` alone (ADR 0008).
    allowed_teams: list[str] | None = Field(default=None, max_length=MAX_LIST_ITEMS)
    # The Collections-contract analogue of allowed_teams above -- a HARD
    # boundary app/services/search.py's apply_filters() enforces in SQL
    # before any ranking runs, exactly like allowed_teams, and just as
    # unconditionally (independent of whether `filters.collection` is also
    # set). `None` means no collection restriction at all -- reserved for
    # service-internal callers trusted with full visibility, same as
    # allowed_teams=None, NEVER something Weave-Runtime should forward
    # unexamined from an end user. An empty list means "no collection
    # authorized" (zero results, `IN ()`), same semantics as
    # allowed_teams=[].
    #
    # A document with NO collection at all (`Document.collection_slug IS
    # NULL` -- pre-Collections legacy content, see that column's own
    # docstring in app/models/models.py) is a special case: it is visible
    # ONLY when `allowed_collections` is `None` (no restriction in force at
    # all) OR the caller explicitly includes the NO_COLLECTION_SENTINEL
    # value ("__none__", app/services/search.py) in this list. Listing real
    # collection slugs alone does NOT implicitly grant access to unscoped
    # legacy documents -- that would silently leak every pre-Collections
    # document to any caller who can read at least one real collection.
    allowed_collections: list[str] | None = Field(default=None, max_length=MAX_LIST_ITEMS)
    # Per-request overrides of settings.search_top_k / settings.search_final_k
    # (see app/core/config.py) -- unset means "use the configured default".
    # Bounded below: 0 or negative limits would turn into silently wrong
    # Python slices on the SQLite fallback and invalid LIMITs on Postgres.
    top_k: int | None = Field(default=None, ge=1, le=200)
    final_k: int | None = Field(default=None, ge=1, le=200)
    # A bot's own `retrieval.rerank` switch: `False` skips the reranker for
    # this request and keeps the RRF order (same as `RERANK_PROVIDER=none`).
    # It can only turn a configured reranker off, never on.
    rerank: bool = True
    # Drops every hit whose `score_basis` score is below this, before the
    # `final_k` trim. A hit WITHOUT that score (reranker off, not configured
    # or failed) is dropped too. RRF scores are rank-based and tiny (at most
    # 2 / (rrf_k + 1), about 0.033 by default), so a threshold for
    # one basis means nothing for the other.
    min_score: float | None = Field(default=None, ge=0.0, le=1.0)
    score_basis: Literal['rerank', 'rrf'] = 'rerank'
    # 'semantic' runs the vector leg only, 'lexical' the fulltext leg only (no
    # embedding call). When the vector leg fails, 'semantic' is answered from
    # fulltext, see search(). A single leg gives RRF scores of at most
    # 2 / (rrf_k + 1), half for each leg in 'hybrid' with even weights.
    mode: Literal['hybrid', 'semantic', 'lexical'] = 'hybrid'
    # Language of `query`: the fulltext leg then also finds other forms of its
    # words and ignores stop words. It says nothing about the documents, which
    # `filters.language` restricts. Unset: only the words as they are.
    language: Literal['de', 'en'] | None = None
    # Share of the vector leg in this search's fusion, the fulltext leg gets
    # the rest. Unset: settings.semantic_weight/lexical_weight.
    semantic_weight: float | None = Field(default=None, ge=0.0, le=1.0)
    # At most one hit per document, the best one. Applied before the `final_k`
    # trim; fewer than `final_k` hits can remain when `top_k` is small.
    dedupe: Literal['document', 'none'] = 'none'
    # Shortens `SearchResult.text` after ranking, at word boundaries. `snippet`
    # takes the part that matches the query best instead of the beginning
    # (SNIPPET_CHARS long without `max_chars_per_hit`).
    max_chars_per_hit: int | None = Field(default=None, ge=50, le=10_000)
    snippet: bool = False
    # Time this search may take, counted from its arrival (POST /search only).
    # What is not there by then is left out and named in `SearchTrace.timed_out`:
    # hits of one leg only, RRF order instead of the reranker's, or no hits.
    timeout_ms: int | None = Field(default=None, ge=1, le=10_000)
    # The same search within a few seconds may be answered from memory, as long
    # as no document, right or setting behind it changed (POST /search only, see
    # app/services/response_cache.py). `SearchTrace.cached` says when it was.
    cache: bool = False

    @model_validator(mode='after')
    def _semantic_weight_needs_both_legs(self) -> 'SearchRequest':
        if self.semantic_weight is not None and self.mode != 'hybrid':
            raise ValueError("semantic_weight needs mode 'hybrid'")
        return self


class SearchScores(BaseModel):
    """Per-signal scores behind one SearchResult's final ranking -- present
    only for the signals that actually ran (e.g. `rerank` is `None` while
    `settings.rerank_provider == 'none'`)."""

    vector: float | None = None
    fulltext: float | None = None
    rrf: float | None = None
    rerank: float | None = None


class SearchResult(BaseModel):
    chunk_id: int
    document_id: str
    # `Document.source_job_id` -- Weave-Ingest's stable job id for this exact
    # document version (app/models/models.py). Unlike `document_id` (this
    # read-model's surrogate UUID) it is what downstream services key
    # feedback, review tasks and golden-set judgments on (see
    # app/services/evalharness.py). Optional only for schema symmetry with
    # older clients; search() always fills it.
    source_job_id: str | None = None
    # `Document.lineage_id`: the same for every version of the document.
    lineage_id: str | None = None
    # '<source_job_id>:<hash of the full chunk text>': the same passage keeps it
    # across re-indexing (unlike `chunk_id`), changed text gets another one.
    # Identical chunks of one document share it.
    citation_id: str | None = None
    text: str
    # True when `max_chars_per_hit`/`snippet` shortened `text`.
    text_truncated: bool = False
    heading_path: list[str] = []
    page_start: int | None = None
    page_end: int | None = None
    document_version: int
    source: str | None = None
    original_filename: str | None = None
    # Provenance from the chunk's denormalized frontmatter (Weave-Ingest):
    # 'upload' | 'confluence' | 'website' | 'api' | 'mail', the exact wiki
    # page link, the uploader and the upload time. None for documents
    # released before.
    source_kind: str | None = None
    source_url: str | None = None
    # `source_url` plus a text fragment (`#:~:text=`) for the start of the
    # chunk. None without a web address or without usable words.
    section_url: str | None = None
    uploaded_by: str | None = None
    uploaded_at: str | None = None
    # Website and API imports: fetch time of the page or record and, for
    # legal sources, the stated 'Rechtsstand' (both from the chunk's
    # frontmatter).
    fetched_at: str | None = None
    legal_status: str | None = None
    team: str | None = None
    department: str | None = None
    # `Document.collection_slug`, echoed back verbatim (`None` for a
    # pre-Collections legacy document with no collection at all -- see that
    # column's own docstring in app/models/models.py). This is the basis for
    # a downstream caller to check a reported source against its OWN
    # authorized scope after the fact -- without it, a caller receiving a
    # SearchResult has no way to confirm the collection it came from was
    # actually one the caller was allowed to see, only that
    # SearchRequest.allowed_collections was enforced somewhere upstream.
    collection: str | None = None
    scores: SearchScores
    embedding_model: str | None = None
    # 1-based position in the final (reranked, final_k-trimmed) result list.
    rank: int = 0
    chunk_index: int | None = None
    # Of the whole chunk, also when `text` is shortened.
    char_count: int | None = None
    # Descriptive metadata: `title`/`document_type` from the document's
    # frontmatter, `language` from the chunk meta (else frontmatter), `tags`
    # from `documents.tags` (else the chunk meta), `quality_grade` from
    # `documents.quality_grade`; `space`/`confluence_path` only for
    # Confluence imports (chunk meta). All optional -- older documents lack them.
    title: str | None = None
    language: str | None = None
    document_type: str | None = None
    tags: list[str] = []
    quality_grade: str | None = None
    space: str | None = None
    confluence_path: list[str] = []
    # The document's own classification or else its space's; 'internal' when
    # that is missing or unknown, or a 'public' out of date. When it could not be
    # read, the strictest value it can have (contracts/chunk-store.md).
    classification: Classification = 'internal'
    # 'review_due' once `review_due_at` has passed. None when the review dates
    # could not be read.
    review_state: Literal['approved', 'review_due'] | None = None
    last_reviewed_at: datetime | None = None
    review_due_at: datetime | None = None
    # Both inclusive, None = no limit on that side.
    valid_from: datetime | None = None
    valid_until: datetime | None = None
    # Both as written in the document's frontmatter, free text: an editorial
    # status, and a short released answer a voice bot may use as it is.
    document_status: str | None = None
    answer_hint: str | None = None


class SearchTrace(BaseModel):
    """Diagnostics for one search call -- how many candidates each leg of
    the pipeline produced and where the time went, independent of the
    results themselves (README's "Monitoring von Query-Performance").

    `reranked` is the number of candidates actually handed to (and, on
    success, scored by) the reranker -- i.e. `len(kept)` right after RRF
    fusion's own top_k trim, NOT the final number of results returned (that
    is `final_k`-trimmed afterwards, see app/services/search.py's search()).
    `rerank_error` is True exactly when the configured reranker
    (settings.rerank_provider) raised app.services.reranker.RerankError for
    this request -- search() always falls back to the untouched RRF order
    in that case (a reranker outage must never fail the whole search
    request, see that module's own docstring), so a caller can tell "no
    reranker configured" (`rerank_error=False`, every `scores.rerank is
    None`) apart from "a reranker IS configured but just failed this one
    call" (`rerank_error=True`, same all-None scores) purely from the trace.
    `embedding_error` is True exactly when embedding the query raised
    app.services.embeddings.EmbeddingProviderError: the vector leg did not
    run (`vector_candidates=0`, `vector_backend=None`) and the results come
    from the fulltext leg alone.
    """

    vector_candidates: int = 0
    fulltext_candidates: int = 0
    fused: int = 0
    reranked: int = 0
    rerank_error: bool = False
    embedding_error: bool = False
    # Stages left out because `SearchRequest.timeout_ms` was reached; not errors.
    timed_out: list[Literal['embedding', 'vector', 'fulltext', 'rerank']] = []
    # True when the classification, review and validity of a returned hit could
    # not be read: it carries the strictest classification it can have.
    metadata_unavailable: bool = False
    timings_ms: dict[str, float] = {}
    # The effective parameters this search ran with (request override or
    # settings default) and how many results it returned. `rerank_provider`/
    # `rerank_model` are None when no reranker ran (provider 'none' or
    # `request.rerank=False`); `rerank_requested` echoes `request.rerank`.
    top_k: int | None = None
    final_k: int | None = None
    returned: int = 0
    rrf_k: int | None = None
    mode: str | None = None
    semantic_weight: float | None = None
    lexical_weight: float | None = None
    rerank_requested: bool = True
    rerank_provider: str | None = None
    rerank_model: str | None = None
    embedding_model: str | None = None
    # Which vector index answered the vector leg (app/services/search.py's
    # vector_search_traced()): 'pgvector' (default, incl. the SQLite dev
    # fallback), 's3vectors', 'pgvector-fallback' (S3 Vectors failed and
    # settings.s3vectors_fallback_pgvector re-ran the pgvector leg), or
    # 's3vectors-error' (S3 Vectors failed, fallback off: empty vector leg).
    # None for traces not produced by search() and when the vector leg did
    # not run or was late (embedding_error, timed_out, mode 'lexical').
    vector_backend: str | None = None
    # Candidates `SearchRequest.min_score` dropped; None without a min_score.
    filtered_below_min_score: int | None = None
    # Further hits of an already listed document that `SearchRequest.dedupe`
    # dropped; None without it.
    deduplicated: int | None = None
    # How current the searched spaces are (POST /search only): when a document of
    # theirs was last indexed, and a value that changes with every document
    # indexed, replaced or withdrawn there. None when it could not be read.
    indexed_at: datetime | None = None
    index_version: str | None = None
    # True when the answer came from memory (`SearchRequest.cache`): no stage ran,
    # so `timings_ms` are 0; the counts are those of the search it came from.
    cached: bool = False


class SearchResponse(BaseModel):
    query: str
    results: list[SearchResult] = []
    trace: SearchTrace


class PassageRequest(BaseModel):
    """Body of POST /api/v1/passage (app/api/search.py): "show me this exact
    chunk of this document, plus its neighbours" -- the "Textstelle öffnen"
    view behind a citation. `allowed_teams`/`allowed_collections` carry the
    exact same meaning (and the exact same `None` = unrestricted /
    `[]` = nothing / NO_COLLECTION_SENTINEL rules) as on SearchRequest and are
    enforced by the very same apply_filters() (app/services/passage.py), so
    a passage is visible exactly when a search could have returned it.

    `document_id` is a plain string, not a UUID type, on purpose: a
    malformed id must yield the same 404 as an unknown or invisible one
    (no existence leak, no 422 distinguishing "bad id" from "not yours").
    """

    document_id: str
    chunk_id: int
    # Neighbouring chunks (by chunk_index, same document) on EACH side of
    # the target -- 0 returns the target chunk alone.
    context: int = Field(default=1, ge=0, le=3)
    allowed_teams: list[str] | None = Field(default=None, max_length=MAX_LIST_ITEMS)
    allowed_collections: list[str] | None = Field(default=None, max_length=MAX_LIST_ITEMS)


class PassageChunk(BaseModel):
    chunk_id: int
    chunk_index: int
    heading_path: list[str] = []
    page_start: int | None = None
    page_end: int | None = None
    text: str
    # True for exactly one chunk per response: the one `target_chunk_id` names.
    is_target: bool = False


class PassageResponse(BaseModel):
    """Response of POST /api/v1/passage. Document-level fields mirror the
    same-named SearchResult fields (and are derived the same way, see
    app/services/search.py's _to_search_result()); `source_kind`/
    `source_url` come from the TARGET chunk's denormalized meta. `chunks`
    is ordered by `chunk_index` ascending."""

    document_id: str
    source_job_id: str
    title: str | None = None
    original_filename: str | None = None
    document_version: int
    source_kind: str | None = None
    source_url: str | None = None
    collection: str | None = None
    target_chunk_id: int
    chunks: list[PassageChunk] = []
