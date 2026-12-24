from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from app.schemas.jobs import MAX_MARKDOWN_CHARS, Classification, CollectionTeamRef


ReleaseStatus = Literal['pending', 'sent', 'failed']


class PortalReleaseSummary(BaseModel):
    id: str
    created_at: datetime
    status: ReleaseStatus
    error_message: str | None = None
    # Username of the acting user at release time (DocumentRelease.owner_id);
    # None when unknown (no release, or the owning user was later deleted).
    released_by: str | None = None


# 'website' / 'api': imports from those connection kinds (the 'confluence'
# document filter still means "any import").
SourceKind = Literal['upload', 'confluence', 'website', 'api', 'mail', 'unknown']


class PortalDocumentSource(BaseModel):
    kind: SourceKind
    label: str
    path: str | None = None
    url: str | None = None
    # Who brought the document in and when: the uploader, for Confluence the
    # person who ran the import. An edited version keeps the original values.
    uploaded_by: str | None = None
    uploaded_at: datetime | None = None
    # The last change made in the portal editor, if any.
    edited_by: str | None = None
    edited_at: datetime | None = None


class PortalDocumentItem(BaseModel):
    id: str
    original_filename: str
    status: str
    collection_id: str
    collection_name: str
    created_at: datetime
    quality_grade: str | None = None
    quality_recommendation: str | None = None
    can_release: bool
    release: PortalReleaseSummary | None = None
    source: PortalDocumentSource
    # 'skipped' when a reviewer decided not to release this document,
    # 'parked' when it was set aside to decide later (see app/api/portal.py's
    # _review_decision()); None otherwise.
    review_decision: str | None = None
    # Why processing stopped (Job.error_message), only for a FAILED document;
    # the same text the job detail page (/jobs/{id}) shows, shortened.
    error_message: str | None = None


class PortalDocumentListResponse(BaseModel):
    items: list[PortalDocumentItem]
    total: int


class SidebarSummaryResponse(BaseModel):
    """GET /api/v1/portal/sidebar-summary: the sidebar's badges and the
    activity flag in one response; each value equals what its own endpoint
    reports for the same caller (see app/api/sidebar_summary.py)."""
    review_documents: int
    review_tasks_open: int
    changes_unread: int
    active_work: int


class PortalImportScopeItem(BaseModel):
    """One distinct Confluence import scope among a collection's visible
    documents -- re-runs/refreshes of the same import share scope_type and
    scope_value (see ImportRun), and are counted together here."""

    value: str  # '<scope_type>:<scope_value>', the list endpoint's import_scope filter value
    scope_type: str
    scope_value: str
    label: str  # root_page_title, or scope_value when no title was recorded
    count: int
    latest_run_id: str  # newest ImportRun of this scope among the visible documents (/imports/{id})
    edit_run_id: str | None = None  # the caller's own newest run of this scope, if editable (/imports/new?from={id})
    can_edit: bool  # edit_run_id is set


class PortalImportScopesResponse(BaseModel):
    items: list[PortalImportScopeItem]
    # Visible documents with no import run (uploads, mail) -- the filter's 'none' bucket.
    other_count: int


class PortalQualitySignals(BaseModel):
    ocr_confidence: float | None = None
    confidence_sample_size: int = 0
    structure_quality: float = 0.0
    noise_penalty: float = 0.0
    text_quality: float = 0.0
    field_validation: dict = Field(default_factory=dict)
    native_text: bool = False


class PortalQualityThresholds(BaseModel):
    A: float
    B: float


class PortalQualityFinding(BaseModel):
    line: int
    column: int
    kind: str
    text: str


class PortalQualityDetail(BaseModel):
    grade: str | None = None
    score: float | None = None
    recommendation: str | None = None
    thresholds: PortalQualityThresholds
    signals: PortalQualitySignals
    issues: list = Field(default_factory=list)
    findings: list[PortalQualityFinding] = Field(default_factory=list)


# Machine keys explaining an absent quality grade, mapped to German text by
# the frontend -- see app/api/portal.py's _quality_detail().
QualityMissingReason = Literal['not_finished', 'failed', 'legacy', 'import_without_gate', 'unknown']


class PortalDocumentReview(BaseModel):
    """'Prüfung & Aktualität' of one document version
    (app/services/document_freshness.py). `last_reviewed_by` is a username;
    `overdue` = review_due_at has passed."""

    review_due_at: datetime | None = None
    last_reviewed_at: datetime | None = None
    last_reviewed_by: str | None = None
    overdue: bool = False


class PortalDocumentClassification(BaseModel):
    """Who the document may be told to: its own exception (null = none) or
    the space's value. `can_edit`: the caller may set the exception."""

    classification: Classification | None = None
    space_classification: Classification
    can_edit: bool = False


class PortalDocumentTags(BaseModel):
    """The tags of the document's lineage (job_tags), sorted. `can_edit`:
    the caller may change them (PUT /documents/{id}/tags)."""

    tags: list[str] = Field(default_factory=list)
    can_edit: bool = False


class PortalCollectionTag(BaseModel):
    name: str
    count: int


class PortalCollectionTagsResponse(BaseModel):
    """GET /collections/{id}/tags: suggestions, most used first."""

    items: list[PortalCollectionTag]


class PortalDocumentDetail(PortalDocumentItem):
    markdown: str
    markdown_sha256: str
    profile_id: str | None = None
    can_reprocess: bool = False
    # 'Profile vergleichen': offered exactly where reprocessing is.
    can_benchmark: bool = False
    quality: PortalQualityDetail | None = None
    quality_missing_reason: QualityMissingReason | None = None
    # The portal editor may change this document and release the change.
    can_edit: bool = False
    # Review dates; null when the version has neither a due date nor a
    # recorded review (e.g. not released yet).
    review: PortalDocumentReview | None = None
    classification: PortalDocumentClassification
    tags: PortalDocumentTags


class PortalReleaseRequest(BaseModel):
    markdown_sha256: str = Field(pattern=r'^[0-9a-fA-F]{64}$')
    accept_quality_warning: bool = False


class PortalEditRequest(BaseModel):
    markdown: str = Field(min_length=1, max_length=MAX_MARKDOWN_CHARS)
    # Hash of the preview the edit started from (optimistic concurrency).
    markdown_sha256: str = Field(pattern=r'^[0-9a-fA-F]{64}$')
    accept_quality_warning: bool = False


class PortalEditResponse(BaseModel):
    # The released document: a new version when the edited one had already been released.
    document_id: str
    document_version: int
    release: PortalReleaseSummary


class PortalReindexCollectionResponse(BaseModel):
    requeued: int


class PortalReprocessRequest(BaseModel):
    profile_id: str = Field(min_length=1)
    markdown_sha256: str = Field(pattern=r'^[0-9a-fA-F]{64}$')


class PortalReprocessResponse(BaseModel):
    job_id: str
    status: Literal['queued']
    profile_id: str


class PortalBulkActionRequest(BaseModel):
    job_ids: list[str] = Field(min_length=1, max_length=100)
    # `retry`: process failed documents again with their previous profile.
    action: Literal['release', 'skip', 'park', 'unskip', 'delete', 'retry']
    accept_quality_warnings: bool = False
    # `delete` only: also delete released documents, withdrawing them from
    # Knowledge first (ADR 0008). Without it they are reported as errors.
    withdraw_released: bool = False


class PortalBulkErrorItem(BaseModel):
    job_id: str
    reason: str


class PortalBulkActionResponse(BaseModel):
    """Result of a bulk portal action. Rejected items (already released,
    quality-C without acceptance, no permission, not found, ...) are all
    reported via `errors`, never counted separately -- there is no partial
    'skipped but not an error' outcome for a bulk action."""

    done: int
    errors: list[PortalBulkErrorItem] = Field(default_factory=list)


class PortalAnalysisRequest(BaseModel):
    locale: Literal['de', 'en'] = 'de'
    refresh: bool = False


class PortalAnalysisRecommendation(BaseModel):
    severity: Literal['info', 'warning', 'critical']
    action: Literal['release', 'edit', 'reprocess', 'skip', 'check']
    title: str
    detail: str


class PortalAnalysisResponse(BaseModel):
    markdown_sha256: str
    generated_at: datetime
    cached: bool
    summary: str
    recommendations: list[PortalAnalysisRecommendation] = Field(default_factory=list)


class PortalConfigResponse(BaseModel):
    publication_configured: bool
    # A usable central chat provider exists for the on-demand analysis.
    analysis_configured: bool = False
    team_name: str | None
    # Names of every team the caller belongs to (primary team included,
    # deduplicated) -- lets the knowledge-space form offer a real
    # multi-select instead of only the single primary team. Never the
    # system-wide team directory: a non-admin only ever sees their own
    # memberships here.
    team_names: list[str] = Field(default_factory=list)
    # The same teams with their ids, for the grants and the responsible
    # team of a new knowledge space (ADR 0008).
    teams: list[CollectionTeamRef] = Field(default_factory=list)


class PortalSpaceStats(BaseModel):
    collection_id: str
    name: str
    slug: str
    total: int
    # Release delivered to the knowledge service; its indexing state lives there.
    in_chat: int
    review: int
    failed: int


class PortalWeekCount(BaseModel):
    # Monday of the (UTC) week.
    week_start: datetime
    count: int


class PortalStatsResponse(BaseModel):
    spaces: list[PortalSpaceStats]
    review_waiting: int
    review_wait_median_hours: float | None = None
    review_oldest_since: datetime | None = None
    # Oldest week first, the current week last; weeks without releases count 0.
    releases_per_week: list[PortalWeekCount]
