"""GET /v1/search/statistics and PUT /v1/search/{request_id}/feedback
(app/api/search_statistics.py)."""

from datetime import date, datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator


# Also listed as required in the OpenAPI schema.
_ANSWER = ConfigDict(json_schema_serialization_defaults_required=True)


class HitRating(BaseModel):
    model_config = ConfigDict(extra='forbid')

    # The hit's `rank` in the answer.
    rank: int = Field(ge=1, le=1000)
    rating: Literal['useful', 'not_useful']


class SearchFeedbackRequest(BaseModel):
    # No free text: it could name a person.
    model_config = ConfigDict(extra='forbid')

    hits: list[HitRating] = Field(min_length=1, max_length=50)

    @field_validator('hits')
    @classmethod
    def _each_hit_once(cls, hits: list[HitRating]) -> list[HitRating]:
        if len({hit.rank for hit in hits}) < len(hits):
            raise ValueError('each rank only once')
        return hits


class SearchFigures(BaseModel):
    model_config = _ANSWER

    searches: int = 0
    # Searches that failed (5xx), and those Weave-Retrieval refused for their parameters (422).
    errors: int = 0
    rejected: int = 0
    # Share of `errors` in `searches`, 0 to 1; None without a search.
    error_rate: float | None = None
    # Answered, but `trace.degraded` named something missing.
    degraded: int = 0
    # Complete answers without a hit in any of the spaces searched, and their
    # share of all complete answers. A degraded one proves nothing either way.
    without_hits: int = 0
    without_hits_rate: float | None = None
    # Of the answered searches.
    median_ms: int | None = None
    p95_ms: int | None = None
    # Ratings from PUT /v1/search/{request_id}/feedback.
    useful: int = 0
    not_useful: int = 0


class SpaceFigures(SearchFigures):
    # None: searches that covered no space, because the caller may read none of
    # those asked for, or because the search failed before that was known.
    collection: str | None


class IdentityFigures(SearchFigures):
    identity_id: UUID
    name: str | None


class QuestionCount(BaseModel):
    question: str
    searches: int


class FoundDocument(BaseModel):
    model_config = _ANSWER

    collection: str
    # The document across all its versions.
    lineage_id: str
    # Of the version searched now. None when it is no longer indexed in this
    # space, or when Weave-Retrieval could not say.
    document_id: str | None = None
    title: str | None = None
    searches: int


class UnfoundDocument(BaseModel):
    model_config = _ANSWER

    lineage_id: str
    document_id: str
    title: str | None = None
    indexed_at: datetime | None = None


class UnfoundDocuments(BaseModel):
    # None: the space has too many documents to count.
    count: int | None
    # The first 100, the longest indexed first.
    documents: list[UnfoundDocument]


class ScoreDistribution(BaseModel):
    day: date
    # 'rerank', or 'rrf' for hits that were not reranked.
    score_basis: Literal['rerank', 'rrf']
    # `counts[i]` hits scored from i * bucket_size up to the next one; the last
    # also counts everything above.
    bucket_size: float
    counts: list[int]


class SearchStatistics(BaseModel):
    # The days reported, both included (UTC).
    first_day: date
    last_day: date
    # A search over several of the spaces reported counts once here and once per space.
    total: SearchFigures
    spaces: list[SpaceFigures]
    identities: list[IdentityFigures]
    # All people together. None while fewer than 5 different people searched a
    # space within 30 days, and in a report about fewer than 30 days, which could
    # show a single person: their searches are then in none of these figures.
    people: SearchFigures | None
    # Masked; only of technical identities that allow it. The 50 most frequent.
    questions_without_hits: list[QuestionCount]
    # The 50 most frequent.
    found_documents: list[FoundDocument]
    # Only for a report about one `collection`: documents in none of the
    # searches reported. None otherwise, or when Weave-Retrieval could not say.
    unfound_documents: UnfoundDocuments | None
    # Of the hits returned to technical identities; what `min_score` filtered out
    # is not known here.
    scores: list[ScoreDistribution]
