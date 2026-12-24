"""Pydantic shapes of inbound `document.processed`, `document.released` and
`document.metadata` webhook bodies (see the event contracts). Used by app/api/events.py to
validate signature-verified payloads before handling them.

Deliberately tolerant: `extra='ignore'` on every model here, since the
contract's own versioning section promises new optional top-level or
`signals` fields can be added without breaking consumers ("sie ignorieren
unbekannte Felder"). `frontmatter`/`quality.signals` are kept as plain
dicts rather than fully modeled -- this service stores frontmatter
verbatim (see app/models/models.py's Document.frontmatter docstring) and
only ever reads a handful of well-known keys out of it, so a strict nested
schema here would just be a second, driftable copy of
contracts/frontmatter.schema.json.
"""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator

from app.models.models import CLASSIFICATIONS

# job_id is always a Weave-Ingest Job UUID string (see
# contracts/events/document.processed.md's `job_id` field); content_sha256
# is always a lowercase-hex SHA256 digest. Both are pattern-validated here
# (not just `str`) because app/api/events.py builds its idempotency
# `event_key` as f'{job_id}:{content_sha256}' -- an unvalidated job_id
# containing its own ':' would let two DIFFERENT (job_id, content_sha256)
# pairs collide on the same event_key string (job_id='X:Y', sha='Z' ==
# job_id='X', sha='Y:Z'), silently merging two distinct documents'
# idempotency ledger entries. Requiring job_id to be UUID-shaped and
# content_sha256 to be exactly 64 hex chars makes every operand of that
# collision structurally invalid, so both variants are rejected by pydantic
# before an event_key is ever built.
_UUID_PATTERN = r'^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$'
_SHA256_HEX_PATTERN = r'^[a-f0-9]{64}$'


class DocumentQuality(BaseModel):
    model_config = ConfigDict(extra='ignore')

    # None for both is a real, defensive wire value (see the contract's
    # `quality.grade`/`quality.recommendation` sections) -- consumers are
    # told to treat a null recommendation like 'warn'; app/api/events.py
    # applies that fallback itself rather than baking it into this schema,
    # so the stored `Document.quality_recommendation` stays the raw wire
    # value (including a genuine None) for anyone auditing it later.
    grade: Literal['A', 'B', 'C'] | None = None
    recommendation: Literal['allow', 'warn', 'block'] | None = None
    signals: dict = Field(default_factory=dict)


class _DocumentEventBase(BaseModel):
    model_config = ConfigDict(extra='ignore')

    event: str
    job_id: str = Field(pattern=_UUID_PATTERN)
    document_version: int
    previous_job_id: str | None = None
    content_sha256: str = Field(pattern=_SHA256_HEX_PATTERN)
    original_filename: str
    markdown_url: str
    frontmatter: dict = Field(default_factory=dict)
    quality: DocumentQuality
    engine: str
    processed_at: str


class DocumentProcessedEvent(_DocumentEventBase):
    event: Literal['document.processed']


# Bounds of the live `tags` value (contracts/events/document.metadata.md):
# Weave-Ingest stores tag names with at most 64 characters.
TAG_MAX_CHARS = 64
TAGS_MAX_ITEMS = 200


class _LiveMetadata(BaseModel):
    """Values Weave-Ingest reads at send time, the same in both events that
    carry them (contracts/events/document.metadata.md). None = no value."""

    classification: str | None = None
    last_reviewed_at: AwareDatetime | None = None
    review_due_at: AwareDatetime | None = None
    # Optional in both events: an older Weave-Ingest sends no `tags`, which
    # must leave the stored tags alone. Use `live_tags()`, not this field.
    tags: list[str] | None = None

    @field_validator('tags')
    @classmethod
    def _clean_tags(cls, value: list[str] | None) -> list[str] | None:
        # Tolerant like classification: clipped, blank and repeated names
        # dropped, never a reason to refuse the event.
        if value is None:
            return None
        cleaned = (name.strip()[:TAG_MAX_CHARS].strip() for name in value)
        return list(dict.fromkeys(name for name in cleaned if name))[:TAGS_MAX_ITEMS]

    def live_tags(self) -> list[str] | None:
        """The live tags, or None if the event carries none: then the stored
        tags (or, for a release, the snapshot's) stay. An empty list is a
        value and removes all tags."""
        if 'tags' not in self.model_fields_set:
            return None
        return self.tags

    @field_validator('classification', mode='before')
    @classmethod
    def _known_classification(cls, value: object) -> object:
        # Never None: that would mean the value of the knowledge space, which
        # may be 'public'.
        return value if value is None or value in CLASSIFICATIONS else 'internal'


class DocumentMetadataEvent(_LiveMetadata):
    model_config = ConfigDict(extra='ignore')

    event: Literal['document.metadata']
    job_id: UUID
    # Required here: None deletes the stored value, so a missing field must
    # not read as None.
    classification: str | None
    last_reviewed_at: AwareDatetime | None
    review_due_at: AwareDatetime | None


class DocumentReleasedEvent(_DocumentEventBase, _LiveMetadata):
    """Signed, immutable release notification.

    The release identifiers are deliberately separate from the processed
    event's content hash.  The release snapshot is what Knowledge may
    publish, and its hash is checked again after the authenticated download.
    """

    event: Literal['document.released']
    # Contract v2: the document's lineage identity, required.
    lineage_id: str = Field(pattern=_UUID_PATTERN)
    previous_job_id: str | None = Field(default=None, pattern=_UUID_PATTERN)
    release_id: UUID
    markdown_sha256: str = Field(pattern=_SHA256_HEX_PATTERN)
    quality_override: bool = Field(default=False, strict=True)
    # "Neu indizieren" (incident 2026-09-22): Ingest sets this on a release
    # it re-queues via POST .../reindex, so app/api/events.py can force a
    # full re-index even though release_id/markdown_sha256 already match an
    # INDEXED document -- see app/workers/tasks.py's _run_pipeline.
    reindex: bool = Field(default=False, strict=True)

    @field_validator('job_id', 'previous_job_id', 'lineage_id')
    @classmethod
    def _canonical_job_id(cls, value: str | None) -> str | None:
        # One spelling per id: ledger keys, locks and lineage lookups compare
        # strings.
        return str(UUID(value)) if value is not None else None
