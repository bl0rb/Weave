import enum
import uuid
from datetime import datetime, timezone

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    TypeDecorator,
    Uuid,
    UniqueConstraint,
    false,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.config import settings
from app.core.db import Base


class VectorType(TypeDecorator):
    """A chunk's embedding, stored dialect-appropriately.

    On PostgreSQL this delegates to pgvector.sqlalchemy.Vector(dimension) --
    a real `vector(N)` column usable with pgvector's similarity operators
    and an HNSW ANN index (`ix_chunks_embedding_hnsw`, `vector_cosine_ops`,
    see alembic/versions/0001_init.py). SQLite (local dev,
    the pytest suite) has no pgvector extension at all, so the same column
    falls back to plain JSON there: a list of floats round-trips correctly
    for tests, but with no vector index or similarity search -- fine for a
    skeleton that doesn't query by similarity yet, wrong for production
    (which must run on the postgres path to mean anything).

    `dimension` must match settings.embedding_dimension and the migration's
    `vector(N)` column width; changing it is a schema change (new migration)
    plus a reindex of every existing chunk, not a config-only flip -- see
    Settings.embedding_dimension's docstring comment.
    """

    impl = JSON
    cache_ok = True

    def __init__(self, dimension: int, *args, **kwargs) -> None:
        self.dimension = dimension
        super().__init__(*args, **kwargs)

    def load_dialect_impl(self, dialect):
        if dialect.name == 'postgresql':
            return dialect.type_descriptor(Vector(self.dimension))
        return dialect.type_descriptor(JSON())


# Who content may be told to, as Weave-Ingest defines it; 'public' means
# customers and has nothing to do with `Collection.visibility`. Anything
# unknown is stored as 'internal'.
CLASSIFICATIONS = ('public', 'internal', 'confidential')


class DocumentStatus(str, enum.Enum):
    PENDING = 'pending'
    INDEXED = 'indexed'
    BLOCKED = 'blocked'
    SUPERSEDED = 'superseded'
    FAILED = 'failed'


class Collection(Base):
    """Local, read-only MIRROR of Weave-Ingest's collection registry (the
    canonical "Collections" contract -- Weave-Ingest owns `read_teams`, the
    actual access-control list, and is the only writer of it anywhere in the
    system). This table exists purely so a `document.processed` webhook
    (app/api/events.py) and Weave-Retrieval's read-only pass over this same
    database (see contracts/chunk-store.md) can resolve a collection slug to
    its display name/description/`read_teams` without either service ever
    calling Weave-Ingest synchronously on the hot path.

    Kept in sync by app/services/collection_sync.py, pulled either from the
    periodic `weave.knowledge.collection_sync_tick` Celery chain (see
    app/workers/collection_sync_tasks.py) or a one-off lazy reload the
    webhook triggers on an unknown slug (app/api/events.py) -- never written
    from anywhere else, and never the other way around (Weave-Knowledge
    never pushes a change back to Weave-Ingest).

    `slug` is the primary key (not a surrogate id): per the Collections
    contract it IS the identifying value everywhere -- Document.collection_
    slug, Chunk.meta['collection'], SearchFilters.collection all key off the
    same string, so a second synthetic id here would just be a column
    nothing else ever needs.

    No FK from Document.collection_slug to this table on purpose -- see
    that column's own docstring in this module: a mirror is allowed to lag
    the documents that reference it, and an FK would turn that normal,
    expected lag into a hard write failure.
    """

    __tablename__ = 'collections'

    slug: Mapped[str] = mapped_column(String(255), primary_key=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 'public' | 'restricted' -- the contract's authoritative public/
    # restricted flag (replaces the old implicit "empty read_teams means
    # public" convention). Plain string, not Weave-Ingest's own Python enum
    # type -- this table is a disposable mirror re-synced from Ingest, no
    # need to duplicate that type here. Still never evaluated by this
    # service, only mirrored (see class docstring).
    visibility: Mapped[str] = mapped_column(String(20), default='restricted', nullable=False)
    # Weave-Ingest team ids (opaque strings -- never team names)
    # allowed to READ this collection when `visibility` is 'restricted' --
    # one of the two additive ACLs (alongside `read_users`)
    # Weave-Retrieval evaluates only in that case, never interpreted here
    # (this service only mirrors the value, it never itself gates on it).
    read_teams: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    # Weave-Ingest user ids allowed to READ this collection when
    # `visibility` is 'restricted' -- the person-level counterpart to
    # `read_teams`, same "additive ACL, only meaningful when restricted"
    # semantics, never interpreted here.
    read_users: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    # Per-space switch for knowledge cards (KnowledgeCard), mirrored from the
    # registry; a registry entry without it means OFF (fail closed).
    memory_cards_enabled: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False
    )
    # "Nur im Chat", mirrored from the registry; a registry entry without it
    # means OFF. Never interpreted here -- Weave-Retrieval leaves such
    # spaces out of every collections lookup but the chat's own.
    chat_only: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    # One of CLASSIFICATIONS, mirrored from the registry. Holds for every
    # document of the space without its own Document.classification.
    classification: Mapped[str] = mapped_column(
        String(16), default='internal', server_default='internal', nullable=False
    )
    # Set to "now" on every upsert by sync_collections(), regardless of
    # whether any other field actually changed -- lets an operator (or a
    # future staleness check) tell a collection that is still being synced
    # apart from one Weave-Ingest has quietly stopped reporting.
    synced_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )


class Document(Base):
    """One released document snapshot, tracked through this service's own
    index lifecycle. Legacy rows from the pre-release workflow remain
    readable, but are never fetched or indexed by a new task.

    `source_job_id`/`previous_job_id` mirror Weave-Ingest's `job_id`/
    `previous_job_id` (see contracts/events/document.processed.schema.json)
    -- both are UUID strings there, e.g. Weave-Ingest's own `Job.id`
    (String(36)), never integers, so these columns are String(36) too rather
    than Integer despite being called "Job-ID" -- an Integer column could
    not hold a real Weave-Ingest job id at all. No FK to another service's
    table either way (ADR-0004: no cross-service DB joins), just a plain
    value copied out of the event.
    """

    __tablename__ = 'documents'
    # Allow-list in the stored form: the Enum persists member names
    # ('INDEXED'), see migration 0011_document_status_check.
    __table_args__ = (
        CheckConstraint(
            'status IN ({})'.format(', '.join(f"'{member.name}'" for member in DocumentStatus)),
            name='ck_documents_status',
        ),
        # At most one live (INDEXED) version per (knowledge space,
        # lineage) -- the database backstop of app/workers/tasks.py's
        # lineage rule. Migration 0012_document_lineage.
        Index(
            'uq_documents_live_lineage', 'lineage_id', text("coalesce(collection_slug, '')"), unique=True,
            postgresql_where=text("status = 'INDEXED'"), sqlite_where=text("status = 'INDEXED'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    source_job_id: Mapped[str] = mapped_column(String(36), nullable=False, unique=True)
    content_sha256: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    document_version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    # Weave-Ingest job id this document supersedes (re-processing with a
    # different OCR profile, say) -- not this table's own PK, see class
    # docstring. NULL for an initial upload, same semantics as the event's
    # own `previous_job_id`.
    previous_job_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    # Weave-Ingest's lineage identity (`lineage_id` of document.released
    # contract v2): the first version's job id, the same for every version of
    # the document. Job ids here are stored in canonical lower-case form.
    lineage_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    original_filename: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # The event's markdown_url is retained for audit/display. Released
    # indexing builds its download target locally from release_id instead of
    # trusting this value. Nullable only because not
    # every Document row in this codebase is created through that webhook
    # (the ORM-level tests in tests/test_models.py, tests/test_embeddings.py,
    # tests/test_reindex_cli.py, ... build bare rows for unrelated columns);
    # app/api/events.py always sets it for a real ingested document.
    markdown_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    # 'paddleocr' | 'mail-eml' | 'pypdf-fallback' | 'spreadsheet-fallback' |
    # 'openai_vision' -- plain String (not a native/CHECK enum), same
    # discipline Weave-Ingest uses for values it doesn't own the contract
    # for in other durable delivery models.
    engine: Mapped[str] = mapped_column(String(64), nullable=False)
    # 'A' | 'B' | 'C', or NULL if the event carried no quality-gate result
    # (see contracts/events/document.processed.md's quality.grade) --
    # consumers are told to treat NULL like 'warn', same as the event does.
    quality_grade: Mapped[str | None] = mapped_column(String(8), nullable=True)
    quality_recommendation: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # The event's full parsed frontmatter object, verbatim -- see
    # contracts/frontmatter.schema.json. team/department/tags below are
    # denormalized out of this for indexed filtering; frontmatter itself
    # stays the source of truth for anything else a later stage needs.
    frontmatter: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    # Fetched from the immutable release snapshot and populated by the index
    # run -- NULL until then, which is
    # exactly what `status == 'pending'` means.
    markdown_body: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The Weave-Ingest team id stamped on the document, not a name.
    team: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    department: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    tags: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    # Denormalized out of `frontmatter.collection` (see app/api/events.py),
    # same "own column for indexed filtering, frontmatter stays the source
    # of truth" discipline as team/department above. Deliberately NO
    # ForeignKey to Collection.slug: the `collections` table is a
    # periodically-synced MIRROR of Weave-Ingest's own registry (see
    # app/services/collection_sync.py), not data this service owns, so it
    # can legitimately lag behind a document that already carries a
    # brand-new collection slug (the event arrives before the next sync
    # tick, or a one-off sync attempt failed -- see app/api/events.py's
    # lazy-reload-on-unknown-slug handling). An FK would make indexing that
    # document fail (or block on a synchronous registry fetch) purely
    # because the mirror hasn't caught up yet, which is exactly the
    # coupling this column must not introduce. `NULL` means "no collection"
    # (an unscoped/legacy document), never "unknown collection" -- see
    # contracts/chunk-store.md's Collections section for the full access
    # rule Weave-Retrieval applies to a NULL collection_slug.
    collection_slug: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    # Live values of Weave-Ingest, set by document.released and changed by
    # document.metadata without a new index run. Never taken from or written
    # into `frontmatter`, which every index run replaces.
    # One of CLASSIFICATIONS; NULL = the value of the knowledge space.
    classification: Mapped[str | None] = mapped_column(String(16), nullable=True)
    last_reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    review_due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Weave-Ingest's tags of the lineage, the same list as `tags` once set.
    # NULL = no live value yet: `tags` then comes from the snapshot
    # frontmatter, as before Weave-Ingest sent tags. An index run keeps a
    # live value in `tags` and `chunks.meta['tags']`.
    live_tags: Mapped[list | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    # Derived from `frontmatter` (app/services/validity.py), both inclusive;
    # NULL = no limit on that side.
    valid_from: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    valid_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    processed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    indexed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    chunk_count: Mapped[int] = mapped_column(Integer, default=0, server_default='0', nullable=False)
    # Model id chunks were embedded with on the most recent successful index
    # run (see Chunk.embedding_model for the per-chunk value) -- lets a
    # later provider/model change be detected without joining to chunks.
    embedding_model: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Consecutive transient app.services.ingest_client.fetch_released_markdown
    # failures for the current index-attempt chain -- reset to 0 on a
    # successful fetch, incremented by app/workers/tasks.py's
    # index_document on each transient failure, and checked against that
    # module's _MAX_ATTEMPTS before giving up and marking status='failed'.
    # Persisted on the row (mirrors Weave-Ingest's WebhookDelivery.attempts)
    # rather than threaded through as a Celery task argument, so a
    # redelivered task (acks_late) picks up exactly where the row says it
    # left off instead of restarting the backoff schedule from zero.
    index_attempts: Mapped[int] = mapped_column(Integer, default=0, server_default='0', nullable=False)
    # Same idea as index_attempts, but for a transient
    # app.services.embeddings.EmbeddingProviderError from the embed step
    # specifically (see incident 2026-09-22: the embeddings service can be
    # OOMKilled/restarting under a burst). Kept as its OWN counter rather
    # than reusing index_attempts -- the two steps have different backoff
    # schedules/attempt budgets (app/workers/tasks.py's _BACKOFF_SECONDS vs.
    # the embedding-specific one) and index_attempts is reset to 0 right
    # after a successful fetch, before the embed step even runs, so sharing
    # one counter would either lose the fetch-retry budget or reset the
    # embed-retry budget on every fetch.
    embedding_attempts: Mapped[int] = mapped_column(Integer, default=0, server_default='0', nullable=False)
    status: Mapped[DocumentStatus] = mapped_column(
        Enum(DocumentStatus, name='document_status', native_enum=False, validate_strings=True),
        default=DocumentStatus.PENDING,
        server_default=DocumentStatus.PENDING.name,
        nullable=False,
        index=True,
    )
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc)
    )

    chunks: Mapped[list['Chunk']] = relationship(back_populates='document', cascade='all, delete-orphan')


class Chunk(Base):
    """One structure-aware slice of a Document's markdown_body, plus its
    embedding once the index run has produced one.

    Unlike every table above, `id` is a plain autoincrement integer -- there
    is no cross-service reference to a chunk id (chunks are only ever looked
    up via their owning document), so a UUID buys nothing here and an
    integer keeps ORDER BY id a cheap, natural proxy for chunk_index order.
    """

    __tablename__ = 'chunks'
    __table_args__ = (
        UniqueConstraint('document_id', 'chunk_index', name='uq_chunks_document_id_chunk_index'),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    document_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey('documents.id', ondelete='CASCADE'), nullable=False, index=True
    )
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    # ATX heading breadcrumb this chunk falls under, e.g.
    # ['Setup', 'Installation', 'Docker'] -- empty list if the source has no
    # heading structure above this chunk.
    heading_path: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    page_start: Mapped[int | None] = mapped_column(Integer, nullable=True)
    page_end: Mapped[int | None] = mapped_column(Integer, nullable=True)
    char_count: Mapped[int] = mapped_column(Integer, nullable=False)
    # Denormalized filter metadata copied down from the owning Document
    # (team/department/tags/engine/...) so Weave-Retrieval can filter chunks
    # directly without joining back to documents on every search query.
    meta: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    embedding: Mapped[list[float] | None] = mapped_column(
        VectorType(settings.embedding_dimension), nullable=True
    )
    embedding_model: Mapped[str | None] = mapped_column(String(255), nullable=True)

    document: Mapped[Document] = relationship(back_populates='chunks')


class IngestEvent(Base):
    """Idempotency ledger for inbound document.released webhooks.

    Weave-Ingest delivers with at-least-once semantics. Released events use
    `release:<release_id>` as their event_key. A webhook handler records this
    before indexing; a hit means "already processed" rather than re-indexing.
    """

    __tablename__ = 'ingest_events'

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_key: Mapped[str] = mapped_column(String(160), nullable=False, unique=True)
    # Stored rather than assumed so event types can share this ledger table;
    # document.processed deliberately never creates a ledger row.
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False
    )
    # sha256 of the raw request body -- lets a replay with a byte-identical
    # payload be told apart from a same-key delivery whose payload actually
    # changed (which would indicate a Weave-Ingest bug, not a normal retry).
    payload_sha256: Mapped[str] = mapped_column(String(64), nullable=False)


class KnowledgeMemory(Base):
    """Condensed knowledge (ADR-0009): one `document` row per indexed
    document inside a collection (title, type, summary, key points) and one
    `collection` row per collection (overview, main topics, the documents it
    was built from). Built by app/workers/memory_tasks.py, read-only by
    Weave-Retrieval -- part of the shared read model (contracts/chunk-store.md).

    Holds no permission of its own: Retrieval reads document rows only through
    a JOIN on `documents` with the same filter as the chunk search, and
    collection rows only for an `allowed_collections` slug. The collection row
    doubles as the per-collection rebuild state (`dirty_since`,
    `building_since`) so the debounce survives restarts without Redis.
    """

    __tablename__ = 'knowledge_memory'
    __table_args__ = (
        Index(
            'uq_knowledge_memory_collection', 'collection_slug', unique=True,
            postgresql_where=text("kind = 'collection'"), sqlite_where=text("kind = 'collection'"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    collection_slug: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    document_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey('documents.id', ondelete='CASCADE'), nullable=True, unique=True
    )
    title: Mapped[str | None] = mapped_column(String(500), nullable=True)
    document_type: Mapped[str | None] = mapped_column(String(100), nullable=True)
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    key_points: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    topics: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    source_document_ids: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    source_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    generator: Mapped[str | None] = mapped_column(String(16), nullable=True)
    model: Mapped[str | None] = mapped_column(String(255), nullable=True)
    built_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    dirty_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    building_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Run metrics, collection rows only (shown in Weave-Ingest's admin UI):
    # last build, its duration and error, cumulative model calls/failures.
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    llm_calls: Mapped[int] = mapped_column(Integer, default=0, server_default='0', nullable=False)
    llm_failures: Mapped[int] = mapped_column(Integer, default=0, server_default='0', nullable=False)
    # Document rows only: the snapshot sha the document's KnowledgeCards were
    # last built for; NULL = not built (or invalidated).
    cards_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)


class KnowledgeCard(Base):
    """An FAQ/fact card (question, answer, keywords) derived by the LLM
    from an indexed document, built by app/services/memory.py only for spaces
    whose `Collection.memory_cards_enabled` is on. Read-only for
    Weave-Retrieval through a JOIN on `documents` (`document_id`, the primary
    source) with the chunk search's filter; `source_document_ids` lists every
    document the same card was derived from (dedup by `card_sha256`)."""

    __tablename__ = 'knowledge_cards'
    __table_args__ = (
        UniqueConstraint('collection_slug', 'card_sha256', name='uq_knowledge_cards_collection_card'),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    collection_slug: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    document_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey('documents.id', ondelete='CASCADE'), nullable=False, index=True
    )
    source_document_ids: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    source_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    card_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    question: Mapped[str] = mapped_column(Text, nullable=False)
    answer: Mapped[str] = mapped_column(Text, nullable=False)
    keywords: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    embedding: Mapped[list[float] | None] = mapped_column(
        VectorType(settings.embedding_dimension), nullable=True
    )
    embedding_model: Mapped[str | None] = mapped_column(String(255), nullable=True)
    generator: Mapped[str | None] = mapped_column(String(32), nullable=True)
    model: Mapped[str | None] = mapped_column(String(255), nullable=True)
    built_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class RegistrySyncState(Base):
    """One row, id=1: the start time (database clock) of the registry sync
    whose result the `collections` mirror currently holds. A sync applies
    its result only when it started later than that (compare-and-set in
    app/services/collection_sync.py), so an older, slower sync can never
    overwrite a newer one -- a revoked grant stays revoked.
    Internal to Weave-Knowledge; not part of the shared read model."""

    __tablename__ = 'registry_sync_state'

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ReindexState(Base):
    """The bulk re-embedding run (app/cli.py reindex, started through
    POST /api/v1/internal/reindex): one row, id=1. Doubles as the lock --
    app/services/reindex_runs.py claims it with a conditional UPDATE, so a
    config save and a button click never re-embed in parallel -- and as the
    run state the admin UI polls. Internal to Weave-Knowledge; not part of
    the shared read model."""

    __tablename__ = 'reindex_state'

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    # True = only documents still on another embedding model ("retry the failed ones").
    only_stale: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    model: Mapped[str | None] = mapped_column(String(255), nullable=True)
    requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    total: Mapped[int] = mapped_column(Integer, default=0, server_default=text('0'), nullable=False)
    processed: Mapped[int] = mapped_column(Integer, default=0, server_default=text('0'), nullable=False)
    failed: Mapped[int] = mapped_column(Integer, default=0, server_default=text('0'), nullable=False)
    # Ids of the documents the run failed; an only-stale run retries them
    # even when they still carry the configured model name.
    failed_ids: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # What aborted the run (e.g. an unusable provider), shown in the admin UI.
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Provider, endpoint and model of the last full run that went through
    # every document (app/services/reindex_runs.py fingerprint).
    full_fingerprint: Mapped[str | None] = mapped_column(String(1024), nullable=True)
