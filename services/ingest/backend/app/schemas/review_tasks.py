"""Schemas of the quality-signal intake and the 'Prüfaufgaben' portal
surface (app/api/review_tasks.py, app/services/quality_tasks.py)."""

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from app.services.quality_tasks import MAX_SIGNALS_PER_BATCH, SIGNAL_KEY_MAX_LENGTH

ReviewTaskKindValue = Literal['knowledge_gap', 'answer_feedback', 'review_due', 'contradiction']
ReviewTaskStatusValue = Literal['open', 'in_progress', 'done', 'dismissed']


class QualitySignalIn(BaseModel):
    """One outbox row of Weave-API. `payload` is validated per signal in
    quality_tasks.py (a malformed one is skipped, not the whole batch)."""

    signal_key: str = Field(min_length=1, max_length=SIGNAL_KEY_MAX_LENGTH, pattern=r'^[A-Za-z0-9:_.\-]+$')
    payload: dict[str, Any]


class QualitySignalBatch(BaseModel):
    signals: list[QualitySignalIn] = Field(max_length=MAX_SIGNALS_PER_BATCH)


class QualitySignalBatchResponse(BaseModel):
    accepted: int


class ContradictionConflictIn(BaseModel):
    """One differing value pair Weave-Knowledge matched to the same subject:
    `value` in the report's source chunk, `other_value` in the other chunk,
    `label` the shared subject word/phrase (or null). Contract: <= 100 chars
    each; longer texts are accepted up to the bound below and trimmed."""

    label: str | None = Field(default=None, max_length=1000)
    value: str = Field(max_length=1000)
    other_value: str = Field(max_length=1000)


class ContradictionReportIn(BaseModel):
    """One possible contradiction found by Weave-Knowledge after indexing
    (app/services/quality_tasks.ingest_contradiction): two chunks of
    different documents of the same space that are very similar but state
    different facts. Texts are trimmed server-side."""

    collection_slug: str = Field(min_length=1, max_length=255)
    source_job_id: str = Field(min_length=1, max_length=36)
    other_source_job_id: str = Field(min_length=1, max_length=36)
    similarity: float | None = None
    heading_path: list[str] | None = Field(default=None, max_length=50)
    other_heading_path: list[str] | None = Field(default=None, max_length=50)
    excerpt: str | None = Field(default=None, max_length=20000)
    other_excerpt: str | None = Field(default=None, max_length=20000)
    facts: list[str] = Field(default_factory=list, max_length=200)
    other_facts: list[str] = Field(default_factory=list, max_length=200)
    # Contract: at most 10; up to 50 are accepted and the first 10 kept, so a
    # slightly larger list never fails the sender's whole batch.
    conflicts: list[ContradictionConflictIn] | None = Field(default=None, max_length=50)


class ContradictionBatch(BaseModel):
    reports: list[ContradictionReportIn] = Field(max_length=MAX_SIGNALS_PER_BATCH)


class ReviewTaskCollectionRef(BaseModel):
    id: str
    name: str
    slug: str


class ReviewTaskDocumentRef(BaseModel):
    job_id: str
    title: str
    document_version: int


class ReviewTaskUserRef(BaseModel):
    id: str
    username: str


class ReviewTaskOut(BaseModel):
    id: str
    kind: str
    status: str
    title: str
    collection: ReviewTaskCollectionRef
    document: ReviewTaskDocumentRef | None = None
    related_document: ReviewTaskDocumentRef | None = None
    occurrence_count: int
    first_seen_at: datetime
    last_seen_at: datetime
    assignee: ReviewTaskUserRef | None = None
    resolved_at: datetime | None = None
    resolution_note: str | None = None
    details: dict[str, Any] = {}


class ReviewTaskKindCounts(BaseModel):
    """Tasks per kind for the list's status + collection filter (ignoring
    kind/origin), for the tab counts."""

    knowledge_gap: int = 0
    answer_feedback: int = 0
    review_due: int = 0
    contradiction: int = 0


class ReviewTaskListResponse(BaseModel):
    items: list[ReviewTaskOut]
    total: int
    page: int
    page_size: int
    kind_counts: ReviewTaskKindCounts = Field(default_factory=ReviewTaskKindCounts)


class ReviewTaskAiCheckRequest(BaseModel):
    """Optional body of POST /review-tasks/{id}/ai-check: answer language."""

    locale: Literal['de', 'en'] = 'de'


class ReviewTaskCountResponse(BaseModel):
    """`open` counts the active tasks (open + in_progress), for the badge."""

    open: int
    by_kind: dict[str, int]


class ReviewTaskUpdate(BaseModel):
    """Only the fields sent are changed; `assignee_id: null` unassigns."""

    status: ReviewTaskStatusValue | None = None
    assignee_id: str | None = None
    resolution_note: str | None = Field(default=None, max_length=2000)

    @field_validator('resolution_note')
    @classmethod
    def _strip_note(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return value.strip() or None


class QualityFeedbackCounts(BaseModel):
    helpful: int = 0
    wrong: int = 0
    outdated: int = 0


class QualityTaskCounts(BaseModel):
    open: int = 0
    in_progress: int = 0


class QualityDocumentStats(BaseModel):
    job_id: str
    title: str
    helpful: int = 0
    wrong: int = 0
    outdated: int = 0


class QualitySummaryResponse(BaseModel):
    """Last 90 days over the caller's visible spaces (tasks: current state)."""

    feedback: QualityFeedbackCounts
    unanswered: int
    tasks: QualityTaskCounts
    documents: list[QualityDocumentStats]


class QualityFeedbackItem(BaseModel):
    """One chat feedback of the last 90 days (anonymous: no chat-user
    identity). `documents` = the cited documents of the caller's visible
    spaces; `task_id` = the active (else latest) Prüfaufgabe it feeds, null
    for `helpful`."""

    id: str
    rating: Literal['helpful', 'wrong', 'outdated']
    question: str | None = None
    answer_excerpt: str | None = None
    comment: str | None = None
    created_at: datetime
    collection: ReviewTaskCollectionRef
    documents: list[ReviewTaskDocumentRef]
    task_id: str | None = None


class QualityFeedbackListResponse(BaseModel):
    items: list[QualityFeedbackItem]
    total: int
    page: int
    page_size: int
