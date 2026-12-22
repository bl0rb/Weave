from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator, model_validator

# Bounds on the lists a caller can send; they end up in SQL predicates.
_MAX_FILTER_ITEMS = 100

# From the widest audience to the narrowest. 'public' means the content may be
# told to customers; it says nothing about who may read the space.
Classification = Literal['public', 'internal', 'confidential']

# Fields of every answer, so also listed as required in the OpenAPI schema.
_ANSWER = ConfigDict(json_schema_serialization_defaults_required=True)


def _sendable(text: str) -> str:
    # JSON can carry both, the database and an HTTP request cannot.
    if '\x00' in text or any('\ud800' <= character <= '\udfff' for character in text):
        raise ValueError('must not contain NUL or unpaired surrogate characters')
    return text


SearchText = Annotated[str, AfterValidator(_sendable)]


class SearchFilters(BaseModel):
    """Narrows the search inside the caller's rights, never beyond them: the
    fields of Weave-Retrieval's own filters a caller may set. An unknown field
    is a 422, since ignoring it would answer with more than was asked for."""

    model_config = ConfigDict(extra='forbid')

    # At least one of them on the document. Empty: no tag filter.
    tags: list[SearchText] | None = Field(default=None, max_length=_MAX_FILTER_ITEMS)
    document_type: SearchText | None = Field(default=None, max_length=255)
    language: SearchText | None = Field(default=None, max_length=255)
    # The document's original file name or address.
    source: SearchText | None = Field(default=None, max_length=2000)
    # `source.document_id` of earlier hits. Empty: no document, so no hits.
    document_ids: list[SearchText] | None = Field(default=None, max_length=_MAX_FILTER_ITEMS)
    # Only hits whose `source.classification` is at most this: 'public' for
    # whatever is told to a customer.
    max_classification: Classification | None = None
    # Only documents valid on this day (UTC). Left out: today, so expired and
    # future documents are no hits. null: no such check. A document without a
    # validity period is always valid.
    valid_at: date | None = None


class SearchRequest(BaseModel):
    query: SearchText = Field(min_length=1, max_length=2000)
    collection: str | None = None
    # Several spaces instead of one. Empty: none, so no hits.
    collections: list[str] | None = Field(default=None, max_length=_MAX_FILTER_ITEMS)
    filters: SearchFilters | None = None
    top_k: int | None = Field(default=None, ge=1, le=50)
    # How many hits survive reranking; must not exceed top_k (candidate
    # count) when both are given. Unset -> Weave-Retrieval's own default,
    # capped at the effective top_k.
    final_k: int | None = Field(default=None, ge=1, le=50)
    # False saves the reranker's time and keeps the fused (RRF) order.
    rerank: bool = True
    # Only hits whose `score_basis` score reaches this. A hit that has no such
    # score (e.g. the reranker failed) does not pass either; `trace.degraded`
    # names the reason. RRF scores are tiny, about 0.033 at most.
    min_score: float | None = Field(default=None, ge=0.0, le=1.0)
    score_basis: Literal['rerank', 'rrf'] = 'rerank'
    # 'semantic' searches by meaning only, 'lexical' by words only (identifiers,
    # names; needs every word of the query). If the query embedding fails,
    # 'semantic' answers from the fulltext search; `trace.degraded` says so.
    mode: Literal['hybrid', 'semantic', 'lexical'] = 'hybrid'
    # Share of the semantic side in a hybrid search, the fulltext side gets the
    # rest. Unset: Weave-Retrieval's configured weights.
    semantic_weight: float | None = Field(default=None, ge=0.0, le=1.0)
    language: Literal['de', 'en'] | None = Field(default=None, description=(
        'Language of the question, not of the documents (that is `filters.language`). The fulltext search then also '
        'finds other forms of its words and ignores stop words. Unset: only the words as they are.'
    ))
    query_rewrite: bool = Field(default=False, description=(
        'Have the question turned into a search text first, for colloquial or speech-to-text input. This sends the '
        'question, with any personal data in it, to the central LLM, and only happens if every searched knowledge '
        'space may use that LLM. It takes time, also out of `timeout_ms`. If it is not allowed, fails or there is '
        'too little time for it, the question is searched as it is; `trace.query_rewritten` says which.'
    ))
    # 'document': at most one hit per document, the best one.
    dedupe: Literal['document', 'none'] = 'none'
    # Shorten a hit's `text`, cut between words: to its beginning, or with
    # `snippet` to the part that matches the query best (300 characters
    # without `max_chars_per_hit`).
    max_chars_per_hit: int | None = Field(default=None, ge=50, le=10_000)
    snippet: bool = False
    timeout_ms: int | None = Field(default=None, ge=100, le=10_000, description=(
        'The search answers after this time at the latest, counted from the arrival of the request, with what was found '
        'until then; `trace.degraded` names what is missing. `min_score` still holds: without a rerank score there is '
        "no hit, unless `score_basis` is 'rrf'. Checking the credential comes first and cannot be cut short: it "
        'normally takes milliseconds, but longer when Weave-Ingest is slow to confirm it.'
    ))

    @model_validator(mode='before')
    @classmethod
    def _limits_inside_filters(cls, data: object) -> object:
        # Other unknown fields are ignored, as ever. Ignoring one of these would
        # silently answer with hits the caller meant to exclude.
        for name in ('max_classification', 'valid_at'):
            if isinstance(data, dict) and name in data:
                raise ValueError(f'{name} belongs in filters')
        return data

    @model_validator(mode='after')
    def _combinations(self) -> 'SearchRequest':
        if self.collection is not None and self.collections is not None:
            raise ValueError('use either collection or collections')
        if self.min_score is not None and self.score_basis == 'rerank' and not self.rerank:
            raise ValueError("min_score needs rerank, or score_basis 'rrf'")
        if self.semantic_weight is not None and self.mode != 'hybrid':
            raise ValueError("semantic_weight needs mode 'hybrid'")
        return self

    @model_validator(mode='after')
    def _final_k_within_top_k(self) -> 'SearchRequest':
        if self.top_k is not None and self.final_k is not None and self.final_k > self.top_k:
            raise ValueError('final_k must be <= top_k')
        return self


# The fields and filters an admin can preset for a technical identity
# (contracts/technical-identities.md), next to the limit
# `filters.max_classification`. Weave-Ingest checks them on write (its
# SearchDefaults).
IDENTITY_DEFAULT_FIELDS = (
    'top_k', 'final_k', 'rerank', 'min_score', 'mode', 'semantic_weight', 'dedupe', 'max_chars_per_hit', 'snippet',
    'timeout_ms',
)
IDENTITY_DEFAULT_FILTERS = ('tags', 'document_type', 'language', 'source')


class SearchSource(BaseModel):
    model_config = _ANSWER

    document: str
    document_id: str
    chunk_id: int
    # The same passage keeps it when the document is indexed again (unlike
    # `chunk_id`); changed text gets another one.
    citation_id: str | None = None
    lineage_id: str | None = None
    page: str | None = None
    collection: str | None = None
    source_url: str | None = None
    # `source_url` pointing at the passage itself (`#:~:text=...`).
    section_url: str | None = None
    heading_path: list[str] = []
    document_version: int | None = None
    page_start: int | None = None
    page_end: int | None = None
    chunk_index: int | None = None
    title: str | None = None
    language: str | None = None
    document_type: str | None = None
    tags: list[str] = []
    source_kind: str | None = None
    uploaded_at: str | None = None
    fetched_at: str | None = None
    legal_status: str | None = None
    quality_grade: str | None = None
    # Confluence imports only.
    space: str | None = None
    confluence_path: list[str] = []
    # How the hit may be used: 'public' may be told to customers, 'internal' may
    # only be read by staff, 'confidential' is restricted further. The document's
    # own value or else its space's; 'internal' when neither is known.
    classification: Classification = 'internal'
    # 'review_due': its review date has passed. None when that is not known.
    review_state: Literal['approved', 'review_due'] | None = None
    last_reviewed_at: datetime | None = None
    review_due_at: datetime | None = None
    # Both inclusive, None = no limit on that side.
    valid_from: datetime | None = None
    valid_until: datetime | None = None
    # Free text from the document's frontmatter: its editorial status and a
    # short released answer that may be used as it is.
    document_status: str | None = None
    answer_hint: str | None = None

    @field_validator('source_url', 'section_url', mode='before')
    @classmethod
    def _web_link_only(cls, value: object) -> str | None:
        # Clients may render this as a link: nothing but http(s), same rule
        # as Weave-Runtime's chat Source.source_url.
        return value if isinstance(value, str) and value.startswith(('https://', 'http://')) else None


class SearchScores(BaseModel):
    """Per-stage scores as reported by Weave-Retrieval; `None` where that
    stage did not score the hit (e.g. no fulltext match, rerank skipped)."""

    model_config = _ANSWER

    vector: float | None = None
    fulltext: float | None = None
    rrf: float | None = None
    rerank: float | None = None


class SearchHit(BaseModel):
    model_config = _ANSWER

    rank: int
    text: str
    # True when `max_chars_per_hit` or `snippet` shortened `text`.
    text_truncated: bool = False
    scores: SearchScores = SearchScores()
    source: SearchSource


class SearchTrace(BaseModel):
    """Subset of Weave-Retrieval's search trace (counts, effective k values,
    timings) -- no query embedding, no chunk text. `embedding_error` is True
    when the query embedding failed and the results come from the fulltext
    leg alone (False from an older Weave-Retrieval). `request_id`,
    `query_rewritten`, `timings_ms.rewrite` and `timings_ms.total` (from arrival
    to answer, authentication included) are this gateway's own. Without a
    Weave-Retrieval search (no readable space, nothing in time) only these and
    `degraded` say anything."""

    model_config = _ANSWER

    request_id: str | None = None
    top_k: int | None = None
    final_k: int | None = None
    vector_candidates: int = 0
    fulltext_candidates: int = 0
    fused: int = 0
    reranked: int = 0
    returned: int = 0
    rerank_error: bool = False
    embedding_error: bool = False
    # What this search had to do without, None when nothing. If several apply,
    # the first of: nothing was found in time (no hits), no embedding (fulltext
    # hits only), no or no timely answer from the semantic side (fulltext hits
    # only), fulltext late (semantic hits only), the reranker failed, no time for
    # the reranker (fused order), `min_score` needs a reranker and none is
    # configured, the classification of a hit could not be read (it then has
    # the strictest value possible, and no review or validity dates). The timely
    # cases need `timeout_ms`.
    degraded: Literal[
        'timeout', 'embedding_error', 'fulltext_only', 'semantic_only', 'rerank_error', 'rerank_skipped_timeout',
        'rerank_unavailable', 'metadata_unavailable',
    ] | None = None
    # Whether a text from `query_rewrite` was searched instead of the question;
    # None without it. `timings_ms.rewrite` is how long that took.
    query_rewritten: bool | None = None
    # Candidates `min_score` dropped; None without a `min_score`.
    filtered_below_min_score: int | None = None
    # Further hits of an already listed document that `dedupe` dropped; None
    # without it.
    deduplicated: int | None = None
    # How current the searched spaces are: when a document of theirs was last
    # indexed, and a value that changes with every document indexed, replaced or
    # withdrawn there. None when not known.
    indexed_at: datetime | None = None
    index_version: str | None = None
    # True when the same search was answered a few seconds ago and nothing it
    # depends on has changed since: that answer, with `timings_ms` of 0 but for
    # this gateway's own.
    cached: bool = False
    timings_ms: dict[str, float] = {}


class SearchResponse(BaseModel):
    model_config = _ANSWER

    # Version of this API, so that an integration can tell which fields to expect.
    api_version: Literal[2] = 2
    query: str
    results: list[SearchHit]
    trace: SearchTrace | None = None
