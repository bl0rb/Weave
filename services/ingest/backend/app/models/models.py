import enum
import uuid
from collections.abc import Iterable
from datetime import datetime, timezone

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    JSON,
    DateTime,
    Enum,
    ForeignKey,
    Float,
    Index,
    Integer,
    LargeBinary,
    String,
    Table,
    Text,
    UniqueConstraint,
    event,
    func,
    inspect,
    or_,
    select,
)
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, object_session, relationship
from sqlalchemy.orm import Session as OrmSession


class Base(DeclarativeBase):
    pass


def _one_of(table: str, column: str, allowed) -> CheckConstraint:
    """DB-side allow-list for a stored enum/role column (migration 0067).
    `allowed` is what the column's Enum persists: member names unless the
    Enum uses values_callable."""
    values = ', '.join(f"'{value}'" for value in allowed)
    return CheckConstraint(f'{column} IN ({values})', name=f'ck_{table}_{column}')


# Who content may be told to, least strict first; 'public' means customers and
# has nothing to do with `Collection.visibility`.
CLASSIFICATIONS = ('public', 'internal', 'confidential')


def _offloaded_text(column: str, object_column: str) -> property:
    """Python property for a large text column (generated markdown) that
    lives either inline in `column` or -- with object_storage_backend='s3'
    -- in a StoredObject referenced by `object_column`. Reads load the
    object on first access and cache it on the instance; writes always go to
    the column, and _offload_text moves them to S3 on flush. A plain
    property on purpose: SQL must use the column and object id explicitly
    (e.g. Job.markdown_present()), never this attribute."""
    cache_key = f'_offloaded_{object_column}'

    def fget(self):
        object_id = getattr(self, object_column)
        if object_id is None:
            return getattr(self, column)
        cached = self.__dict__.get(cache_key)
        if cached is not None and cached[0] == object_id:
            return cached[1]
        from app.services import object_store

        db = object_session(self)
        if db is not None:
            text = object_store.read_text(db, object_id)
        else:
            from app.database.session import SessionLocal

            with SessionLocal() as own_db:
                text = object_store.read_text(own_db, object_id)
        cache_offloaded(self, object_column, object_id, text)
        return text

    def fset(self, value):
        setattr(self, column, value)
        setattr(self, object_column, None)
        self.__dict__.pop(cache_key, None)

    return property(fget, fset)


def cache_offloaded(obj, object_column: str, object_id: str, text: str) -> None:
    """Remember the loaded text of `object_id` on `obj` (see _offloaded_text)."""
    obj.__dict__[f'_offloaded_{object_column}'] = (object_id, text)


# Model -> ((column attribute, object id attribute, property name), ...),
# filled below the classes.
OFFLOADED_TEXT: dict[type, tuple[tuple[str, str, str], ...]] = {}


@event.listens_for(OrmSession, 'before_flush')
def _offload_text(session, flush_context, instances) -> None:
    """With the S3 backend, move markdown written in this flush from its
    column into an S3 object. Empty and unchanged values stay where they
    are; existing inline rows move with app/services/storage_migration.py."""
    from app.core.config import settings

    if settings.object_storage_backend != 's3':
        return
    from app.services import object_store

    for obj in [*session.new, *session.dirty]:
        for column, object_column, _name in OFFLOADED_TEXT.get(type(obj), ()):
            state = inspect(obj)
            value = state.dict.get(column)
            if not value or (not state.pending and not state.attrs[column].history.added):
                continue
            object_id = object_store.put_text_s3_in_flush(session, value)
            setattr(obj, column, None)
            setattr(obj, object_column, object_id)
            cache_offloaded(obj, object_column, object_id, value)


@event.listens_for(OrmSession, 'before_flush')
def _assign_job_lineage(session, flush_context, instances) -> None:
    """Every new Job gets its lineage identity: the predecessor's
    lineage for a new version (previous_job_id), its own id for a first
    version. Set once at insert and never derived again, so deleting an old
    version (previous_job_id -> NULL) does not change the identity of the
    later ones. An explicit lineage_id (backup restore) is kept.

    A new version also takes over its predecessor's classification, so a
    re-upload or sync never drops a document's exception."""
    pending = {obj.id: obj for obj in session.new if isinstance(obj, Job) and obj.id}
    for obj in list(session.new):
        if not isinstance(obj, Job) or obj.lineage_id:
            continue
        if not obj.id:
            obj.id = str(uuid.uuid4())
        obj.lineage_id = _lineage_of(session, pending, obj, set())
        if obj.classification is None:
            obj.classification = _inherited_classification(session, pending, obj)


def _lineage_of(session, pending: dict, job: 'Job', seen: set) -> str:
    if job.lineage_id:
        return job.lineage_id
    if not job.previous_job_id:
        return job.id
    if job.id in seen:
        raise ValueError('job version chain contains a cycle')
    seen.add(job.id)
    previous = pending.get(job.previous_job_id)
    if previous is not None:
        return _lineage_of(session, pending, previous, seen)
    with session.no_autoflush:
        lineage = session.execute(
            select(Job.lineage_id).where(Job.id == job.previous_job_id)
        ).scalar_one_or_none()
    if lineage is None:
        raise ValueError('predecessor job of a new version does not exist')
    return lineage


def _inherited_classification(session, pending: dict, job: 'Job') -> str | None:
    if not job.previous_job_id:
        return None
    previous = pending.get(job.previous_job_id)
    if previous is not None:
        return previous.classification or _inherited_classification(session, pending, previous)
    with session.no_autoflush:
        # The lock the foreign key takes on this row anyway, only before the
        # read: a concurrent change of the whole lineage (set_classification)
        # either is read here or waits and then finds the new version.
        return session.execute(
            select(Job.classification).where(Job.id == job.previous_job_id)
            .with_for_update(read=True, key_share=True)
        ).scalar_one_or_none()


job_tags = Table(
    'job_tags',
    Base.metadata,
    Column('job_id', String(36), ForeignKey('jobs.id', ondelete='CASCADE'), primary_key=True),
    Column('tag_id', String(36), ForeignKey('tags.id', ondelete='CASCADE'), primary_key=True),
)


user_teams = Table(
    'user_teams',
    Base.metadata,
    Column('user_id', String(36), ForeignKey('users.id', ondelete='CASCADE'), primary_key=True),
    Column('team_id', String(36), ForeignKey('teams.id', ondelete='CASCADE'), primary_key=True),
    Column('role', String(16), nullable=False, server_default='member'),
    # Set when the membership was synced from an OIDC groups claim
    # (AuthProvider.sync_groups); NULL = assigned by hand. Only synced
    # memberships are ever removed by a later login.
    Column('oidc_provider_id', String(36), ForeignKey('auth_providers.id', ondelete='SET NULL'), nullable=True),
    # Read fail-closed as well (collection_access.user_team_roles).
    _one_of('user_teams', 'role', ('member', 'reader')),
)


class StoredObject(Base):
    """Immutable binary object (an original upload, an imported image or
    attachment), stored in PostgreSQL as fixed-size chunks so no pod ever
    holds a whole file in memory and no pod needs a shared volume.

    Rows are referenced (jobs.upload_object_id, job_artifacts.object_id)
    and never updated; copies of a document share one object. Unreferenced
    objects are removed by the garbage collection in
    app/services/object_store.py. `backend` 's3' keeps the bytes in S3 under
    `storage_key` instead (settings.object_storage_backend); both kinds
    coexist, app/services/storage_migration.py moves them.
    """

    __tablename__ = 'stored_objects'

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    sha256: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    content_type: Mapped[str | None] = mapped_column(String(128), nullable=True)
    backend: Mapped[str] = mapped_column(String(8), default='db', server_default='db', nullable=False)
    storage_key: Mapped[str | None] = mapped_column(String(1024), nullable=True, index=True)
    chunk_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False
    )


class RuntimeSetting(Base):
    """Instance-wide settings an admin changes at runtime (e.g. the default
    OCR profile, app/services/paddle_service.py), shared by every API and
    worker process. Kept here rather than in Redis so the broker holds no
    configuration that a Redis restart could lose."""

    __tablename__ = 'runtime_settings'

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[dict] = mapped_column(JSON, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc), nullable=False,
    )


class StoredObjectChunk(Base):
    __tablename__ = 'stored_object_chunks'

    object_id: Mapped[str] = mapped_column(
        String(36), ForeignKey('stored_objects.id', ondelete='CASCADE'), primary_key=True
    )
    seq: Mapped[int] = mapped_column(Integer, primary_key=True)
    data: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)


class JobStatus(str, enum.Enum):
    PENDING = 'PENDING'
    RUNNING = 'RUNNING'
    FINISHED = 'FINISHED'
    FAILED = 'FAILED'


class Job(Base):
    __tablename__ = 'jobs'
    # One row per version of a document: the lineage has exactly one
    # head, its highest document_version.
    __table_args__ = (
        UniqueConstraint('lineage_id', 'document_version', name='uq_jobs_lineage_version'),
        _one_of('jobs', 'classification', CLASSIFICATIONS),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    original_filename: Mapped[str] = mapped_column(String(255), nullable=False)
    # Logical name of the original ({storage_folder}/{job_id}{suffix}); only
    # its suffix and folder are used, nothing is stored under this path.
    upload_path: Mapped[str] = mapped_column(String(1024), nullable=False)
    # The original's bytes (app/services/object_store.py).
    upload_object_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('stored_objects.id'), nullable=True, index=True
    )
    upload_mime_type: Mapped[str | None] = mapped_column(String(128), nullable=True)
    upload_size_bytes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Generated markdown: inline, or (S3 backend) a StoredObject. Read and
    # write it as Job.result_markdown (see _offloaded_text).
    _result_markdown: Mapped[str | None] = mapped_column('result_markdown', Text, nullable=True)
    result_markdown_object_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('stored_objects.id'), nullable=True, index=True
    )
    result_markdown = _offloaded_text('_result_markdown', 'result_markdown_object_id')

    @classmethod
    def markdown_present(cls):
        """SQL for `result_markdown is not None`, inline or offloaded."""
        return or_(cls._result_markdown.is_not(None), cls.result_markdown_object_id.is_not(None))

    @classmethod
    def markdown_nonempty(cls):
        """SQL for non-empty result_markdown (only non-empty text is offloaded)."""
        return or_(
            func.length(func.coalesce(cls._result_markdown, '')) > 0, cls.result_markdown_object_id.is_not(None)
        )

    status: Mapped[JobStatus] = mapped_column(Enum(JobStatus), default=JobStatus.PENDING, nullable=False)
    # Ownership of a RUNNING job (app/workers/tasks.py's process_job): each
    # claim stamps a fresh claim_token, the worker refreshes heartbeat_at
    # while it runs, and only the current token holder may write the result.
    # recovery_count counts consecutive reclaims after a lost worker and is
    # reset by every terminal result. drained_at is stamped by a warm
    # shutdown (rollout, scale-in) on the jobs its worker still runs: losing
    # such a job is no crash and does not count (0078); the next
    # claim clears it.
    claim_token: Mapped[str | None] = mapped_column(String(36), nullable=True)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    recovery_count: Mapped[int] = mapped_column(Integer, default=0, server_default='0', nullable=False)
    drained_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    # JSONB on PostgreSQL since 0002_job_processing_info.
    processing_info: Mapped[dict | None] = mapped_column(JSON().with_variant(JSONB(), 'postgresql'), nullable=True)
    password_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # NULL = legacy job predating auth (2026-08 migration); visible to admins
    # only until claimed via POST /auth/admin/jobs/claim-ownerless.
    owner_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True
    )
    # Set instead of owner_id on documents a technical identity uploaded
    # (migration 0081): it has no `users` row, so it must never be written
    # into a users FK. Such a job is not "ownerless".
    technical_identity_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey('technical_identities.id', ondelete='SET NULL', name='fk_jobs_technical_identity_id'),
        nullable=True,
        index=True,
    )
    # Set on jobs created by a Confluence import (one Job per imported page,
    # plus attachment-OCR children); the run outlives worker restarts, the
    # jobs outlive the run (SET NULL on run delete).
    import_run_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('import_runs.id', ondelete='SET NULL'), nullable=True, index=True
    )
    # Set on the variant jobs of a profile comparison (one Job per compared
    # profile) -- see app/api/portal_benchmark.py. These children bypass the
    # duplicate-409/version-chain logic entirely (document_version is always
    # 1, previous_job_id always None) and are excluded from every normal job
    # surface by construction -- GET /jobs, GET /search,
    # _find_predecessor_job, and the _apply_visible_filter-based
    # /stats, /folders/* and collection queries -- but
    # remain individually fetchable by id like any other job.
    benchmark_run_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('benchmark_runs.id', ondelete='SET NULL'), nullable=True, index=True
    )
    # Set on jobs created as attachment children of a mail ingest (one Job
    # per supported attachment on POST /api/v1/mail/messages) -- see
    # app/services/mail_ingest.py and MailMessage.jobs. Mirrors
    # import_run_id/benchmark_run_id: SET NULL so deleting the message
    # doesn't cascade-delete an already-useful OCR result. DELETE
    # /mail/messages explicitly NULLs this column itself before deleting the
    # message row -- SQLite here runs without PRAGMA foreign_keys, so the
    # ON DELETE SET NULL cascade alone is inert (see delete_import_run for
    # the same reasoning applied to import_run_id).
    mail_message_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('mail_messages.id', ondelete='SET NULL'), nullable=True, index=True
    )
    # sha256 hex of the raw upload bytes, computed once at upload time.
    # Drives duplicate-content detection and document versioning (see
    # create_job_from_upload in app/api/routes.py) -- NULL for jobs created
    # outside the two upload endpoints (e.g. Confluence-imported pages).
    content_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    # 1 for a document's first upload; incremented on every subsequent
    # re-upload of a same-named file that isn't byte-identical to the
    # latest visible version. server_default keeps old raw-SQL/test inserts
    # that don't set it explicitly NOT NULL-safe.
    document_version: Mapped[int] = mapped_column(Integer, default=1, server_default='1', nullable=False)
    # Chain pointer to the prior version's Job row (NULL for version 1 or
    # for jobs with no detected predecessor). SET NULL so deleting an old
    # version doesn't cascade-delete its successors.
    previous_job_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('jobs.id', ondelete='SET NULL'), nullable=True, index=True
    )
    # Lineage identity of the document (migration 0068): the id of the
    # chain's first version, assigned once at insert (_assign_job_lineage)
    # and immutable. Sent to Knowledge as `lineage_id`; (lineage_id,
    # document_version) is unique, so the chain head is the highest version.
    lineage_id: Mapped[str] = mapped_column(String(36), nullable=False)
    # Exception to the space's `Collection.classification`, stricter or
    # looser; NULL = the space's value. The same on every version of the
    # lineage (document_freshness.set_classification, _assign_job_lineage).
    classification: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # Periodic review ('Prüfung & Aktualität', migration 0063): when this
    # version is due for a content review and when/by whom it was last
    # reviewed. Set on release (frontmatter `review_due` or the space's
    # review_interval_days -- a new version counts as reviewed) and by the
    # portal's review endpoints; read by the document_review_tick, which
    # opens `review_due` tasks. See app/services/document_freshness.py.
    review_due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    last_reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_reviewed_by_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('users.id', ondelete='SET NULL'), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc)
    )

    tags: Mapped[list['Tag']] = relationship(secondary=job_tags, back_populates='jobs')
    markdown_versions: Mapped[list['JobMarkdownVersion']] = relationship(
        back_populates='job',
        cascade='all, delete-orphan',
        order_by='JobMarkdownVersion.version',
    )
    artifacts: Mapped[list['JobArtifact']] = relationship(
        back_populates='job',
        cascade='all, delete-orphan',
    )
    # foreign_keys: jobs has a second users FK (last_reviewed_by_id).
    owner: Mapped['User | None'] = relationship(back_populates='owned_jobs', foreign_keys=[owner_id])
    import_run: Mapped['ImportRun | None'] = relationship(back_populates='jobs')
    benchmark_run: Mapped['BenchmarkRun | None'] = relationship(back_populates='jobs')
    mail_message: Mapped['MailMessage | None'] = relationship(back_populates='jobs')
    # No cascade -- FK is ondelete='SET NULL' (webhook_deliveries.job_id),
    # because a delivery row is an audit/log entry of an outbound webhook
    # attempt and must outlive the job it was about.
    webhook_deliveries: Mapped[list['WebhookDelivery']] = relationship(back_populates='job')


class JobMarkdownVersion(Base):
    """Editor save history for a job's markdown.

    Replaces the old on-disk `.v{n}.md` files: with no shared volume between
    backend and worker pods, every edited version is persisted as a row here
    instead so it stays readable from any pod.
    """

    __tablename__ = 'job_markdown_versions'
    __table_args__ = (
        UniqueConstraint('job_id', 'version', name='uq_job_markdown_versions_job_id_version'),
        # Text inline or offloaded, never neither (see _offloaded_text).
        CheckConstraint(
            'content IS NOT NULL OR content_object_id IS NOT NULL', name='ck_job_markdown_versions_content_present'
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    job_id: Mapped[str] = mapped_column(String(36), ForeignKey('jobs.id', ondelete='CASCADE'), nullable=False, index=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    # Inline or (S3 backend) a StoredObject; use .content (see _offloaded_text).
    _content: Mapped[str | None] = mapped_column('content', Text, nullable=True)
    content_object_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('stored_objects.id'), nullable=True, index=True
    )
    content = _offloaded_text('_content', 'content_object_id')
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

    job: Mapped[Job] = relationship(back_populates='markdown_versions')


class Document(Base):
    __tablename__ = 'documents'

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    chunks: Mapped[list['Chunk']] = relationship(back_populates='document', cascade='all, delete-orphan')


class Chunk(Base):
    __tablename__ = 'chunks'

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    document_id: Mapped[str] = mapped_column(String(36), ForeignKey('documents.id', ondelete='CASCADE'), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    chunk_type: Mapped[str] = mapped_column(String(64), nullable=False)
    chunk_metadata: Mapped[dict] = mapped_column('metadata', JSON, default=dict)

    document: Mapped[Document] = relationship(back_populates='chunks')


# Width of tags.name. PostgreSQL rejects a longer value and aborts the whole
# transaction (the upload, the imported page), so every writer cuts a tag
# with clip_tag_name before it reaches Tag(name=...).
TAG_NAME_MAX_CHARS = 64


def clip_tag_name(name: str) -> str:
    return name.replace('\0', '').encode('utf-8', 'ignore').decode()[:TAG_NAME_MAX_CHARS].strip()


def normalize_tags(values: Iterable[str]) -> list[str]:
    """Tags typed in the portal (upload form, document tags, editor
    frontmatter): trimmed, lowercased, cut to the column width, empty ones
    dropped, duplicates dropped in the order they first appear. The import
    worker keeps the spelling of API record tags and does not use this."""
    tags: list[str] = []
    seen: set[str] = set()
    for value in values:
        cleaned = clip_tag_name(value.strip().lower())
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            tags.append(cleaned)
    return tags


class Tag(Base):
    __tablename__ = 'tags'

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    name: Mapped[str] = mapped_column(String(TAG_NAME_MAX_CHARS), nullable=False, unique=True, index=True)

    jobs: Mapped[list[Job]] = relationship(secondary=job_tags, back_populates='tags')


def inherited_tags(db: OrmSession, previous_job_id: str | None) -> list[Tag]:
    """The tags a new version takes over from its predecessor (tags hold for
    the whole lineage; a new version only adds its own). Every path that
    chains a version calls this explicitly."""
    if not previous_job_id:
        return []
    with db.no_autoflush:
        # The lock the foreign key takes on this row anyway, only before the
        # read: a concurrent change of the lineage's tags
        # (document_freshness.set_tags) either is read here or waits and then
        # finds the new version (see _inherited_classification).
        db.execute(
            select(Job.id).where(Job.id == previous_job_id).with_for_update(read=True, key_share=True)
        ).all()
        return list(db.scalars(
            select(Tag).join(job_tags, job_tags.c.tag_id == Tag.id)
            .where(job_tags.c.job_id == previous_job_id).order_by(Tag.name)
        ))


class UserRole(str, enum.Enum):
    ADMIN = 'admin'
    # Manages every managed bot (admin bot surface), nothing else.
    BOT_ADMIN = 'bot_admin'
    USER = 'user'


class Team(Base):
    __tablename__ = 'teams'
    __table_args__ = (UniqueConstraint('oidc_provider_id', 'oidc_group', name='uq_teams_oidc_provider_group'),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    name: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    # Group value from the IdP's groups claim this team is synced from (see
    # AuthProvider.sync_groups); the team keeps the link when renamed.
    oidc_provider_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('auth_providers.id', ondelete='SET NULL'), nullable=True
    )
    oidc_group: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

    users: Mapped[list['User']] = relationship(back_populates='team')


class AuthProvider(Base):
    """OIDC identity provider configuration (Keycloak, Entra ID, ...).

    `client_secret_encrypted` is Fernet-encrypted at rest with a key derived
    via HKDF-SHA256(SECRET_KEY, info="oidc-client-secret") — see
    app/services/security.py. Never expose it (or issuer/client_id) on
    unauthenticated routes; GET /auth/providers only returns slug+display_name.
    """

    __tablename__ = 'auth_providers'

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    slug: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    display_name: Mapped[str] = mapped_column(String(255), nullable=False)
    issuer_url: Mapped[str] = mapped_column(String(1024), nullable=False)
    client_id: Mapped[str] = mapped_column(String(255), nullable=False)
    client_secret_encrypted: Mapped[str] = mapped_column(Text, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    scopes: Mapped[str] = mapped_column(String(255), default='openid profile email', nullable=False)
    # When true, the claimed email address becomes the user's username (both
    # at provisioning and, retroactively, at login for existing users)
    # instead of the preferred_username claim -- for IdPs (e.g. Microsoft
    # Entra) whose preferred_username is a UPN rather than something
    # human-readable.
    use_email_as_username: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # When true, every login maps the values of the `groups_claim` claim to
    # teams (created on first sight) and keeps the user's synced team
    # memberships in line with it; memberships assigned by hand stay.
    sync_groups: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, server_default='0')
    groups_claim: Mapped[str] = mapped_column(String(255), default='groups', nullable=False, server_default='groups')
    # Optional group values (from `groups_claim`) that grant the admin /
    # bot-admin role at login; see app/api/auth.py:_sync_oidc_role.
    admin_group: Mapped[str | None] = mapped_column(String(255), nullable=True)
    bot_admin_group: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Shown on the login page to someone the access group kept out
    # (`access_denied_message`, see app/api/auth.py:_deny_oidc_access);
    # NULL = the frontend's default wording.
    access_denied_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Optional group value (from `groups_claim`) that gates login via this
    # provider: only members of it, of admin_group or of bot_admin_group may
    # sign in; see app/api/auth.py:oidc_callback.
    access_group: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc)
    )

    users: Mapped[list['User']] = relationship(back_populates='oidc_provider')


class VlConnection(Base):
    """Admin-managed OpenAI-compatible vision-API endpoint, selectable as
    profile 'vl:<id>' (uploads, restarts, imports and portal profile
    comparisons -- see paddle_service.resolve_profile_selection, BenchmarkRun)
    alongside the env-configured openai_vision profile.

    `api_key_encrypted` is Fernet-encrypted at rest with a key derived via
    HKDF-SHA256(SECRET_KEY, info="vl-connection-api-key") -- see
    app/services/security.py. Write-only at the API: no response schema
    carries it (only a `has_api_key` boolean), decrypted only inside the
    admin /test endpoint, process_job's vl_override build for every job with
    a vl_connection_id (app/workers/tasks.py) and the backup re-encryption
    (app/services/backup.py).
    Global resource (not owned by a user), so there is no owner FK.
    """

    __tablename__ = 'vl_connections'

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    base_url: Mapped[str] = mapped_column(String(1024), nullable=False)
    model: Mapped[str] = mapped_column(String(255), nullable=False)
    api_key_encrypted: Mapped[str] = mapped_column(Text, nullable=False)
    system_prompt: Mapped[str] = mapped_column(Text, default='', server_default='', nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default='1', nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
        onupdate=lambda: datetime.now(timezone.utc),
        nullable=False,
    )


class ChatProviderConfig(Base):
    """Singleton control-plane configuration for direct Weave chat bots.

    Runtime stays stateless: it reads this row through the authenticated
    internal endpoint before each direct (non-n8n) turn.  The API key is
    encrypted under its own HKDF purpose and is never returned by an admin
    response; only the service-authenticated Runtime endpoint can obtain the
    decrypted value.
    """

    __tablename__ = 'chat_provider_config'

    # 'default' is the central endpoint every bot uses unless it names
    # another row (Runtime's `ModelConfig.endpoint`); further rows are
    # additional named endpoints a bot can use or offer to its users.
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default='default')
    name: Mapped[str] = mapped_column(String(255), default='', server_default='', nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default='0', nullable=False)
    base_url: Mapped[str] = mapped_column(String(1024), default='', server_default='', nullable=False)
    model: Mapped[str] = mapped_column(String(255), default='', server_default='', nullable=False)
    api_key_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    timeout_seconds: Mapped[float] = mapped_column(Float, default=60.0, server_default='60', nullable=False)
    temperature: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Admin-declared fact: does the configured model actually support tool/
    # function calls? Runtime reads this via the internal projection to
    # decide whether a managed bot's agent mode may run -- see
    # services/runtime/backend/app/services/chat_config_client.py.
    supports_tools: Mapped[bool] = mapped_column(Boolean, default=False, server_default='0', nullable=False)
    updated_by_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('users.id', ondelete='SET NULL'), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
        onupdate=lambda: datetime.now(timezone.utc),
        nullable=False,
    )


class CollectionLlmAccess(Base):
    """Which LLM may see the content of one knowledge space (ADR 0011): the
    owner's own access, else the global one once an admin approved it. No row
    means neither. Read through app/services/llm_access.py only."""

    __tablename__ = 'collection_llm_access'

    collection_id: Mapped[str] = mapped_column(
        String(36), ForeignKey('collections.id', ondelete='CASCADE'), primary_key=True
    )
    # The owner's own OpenAI-compatible endpoint; unset while base_url is ''.
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default='0', nullable=False)
    base_url: Mapped[str] = mapped_column(String(1024), default='', server_default='', nullable=False)
    model: Mapped[str] = mapped_column(String(255), default='', server_default='', nullable=False)
    api_key_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    timeout_seconds: Mapped[float] = mapped_column(Float, default=60.0, server_default='60', nullable=False)
    temperature: Mapped[float | None] = mapped_column(Float, nullable=True)
    # none | requested | approved | denied | revoked
    global_status: Mapped[str] = mapped_column(String(16), default='none', server_default='none', nullable=False)
    requested_by_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('users.id', ondelete='SET NULL'), nullable=True
    )
    requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    request_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    decided_by_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('users.id', ondelete='SET NULL'), nullable=True
    )
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decision_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now(),
        onupdate=lambda: datetime.now(timezone.utc), nullable=False,
    )

    requested_by: Mapped['User | None'] = relationship(foreign_keys=[requested_by_id])
    decided_by: Mapped['User | None'] = relationship(foreign_keys=[decided_by_id])


class RetrievalProviderConfig(Base):
    """Singleton admin configuration projected to Knowledge and Retrieval."""

    __tablename__ = 'retrieval_provider_config'

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default='default')
    managed: Mapped[bool] = mapped_column(Boolean, default=False, server_default='0', nullable=False)
    embedding_provider: Mapped[str] = mapped_column(String(32), default='fake', server_default='fake', nullable=False)
    embedding_base_url: Mapped[str] = mapped_column(String(1024), default='', server_default='', nullable=False)
    embedding_model: Mapped[str] = mapped_column(String(255), default='fake-embed', server_default='fake-embed', nullable=False)
    embedding_dimension: Mapped[int] = mapped_column(Integer, default=1536, server_default='1536', nullable=False)
    embedding_batch_size: Mapped[int] = mapped_column(Integer, default=64, server_default='64', nullable=False)
    embedding_api_key_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    rerank_provider: Mapped[str] = mapped_column(String(32), default='none', server_default='none', nullable=False)
    rerank_base_url: Mapped[str] = mapped_column(String(1024), default='', server_default='', nullable=False)
    rerank_model: Mapped[str] = mapped_column(String(255), default='', server_default='', nullable=False)
    rerank_max_documents: Mapped[int] = mapped_column(Integer, default=50, server_default='50', nullable=False)
    rerank_batch_size: Mapped[int] = mapped_column(Integer, default=16, server_default='16', nullable=False)
    rerank_threads: Mapped[int] = mapped_column(Integer, default=4, server_default='4', nullable=False)
    rerank_api_key_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    semantic_weight: Mapped[float] = mapped_column(Float, default=0.5, server_default='0.5', nullable=False)
    lexical_weight: Mapped[float] = mapped_column(Float, default=0.5, server_default='0.5', nullable=False)
    # Central defaults for Weave-Retrieval's hit counts (candidates before
    # reranking / results returned) for every search that sets none of its
    # own -- e.g. Weave-API/Weave-Tools search. NULL = the service's own
    # SEARCH_TOP_K / SEARCH_FINAL_K. A bot always sends its own values.
    search_top_k: Mapped[int | None] = mapped_column(Integer, nullable=True)
    search_final_k: Mapped[int | None] = mapped_column(Integer, nullable=True)
    updated_by_id: Mapped[str | None] = mapped_column(String(36), ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now(), onupdate=lambda: datetime.now(timezone.utc), nullable=False)


class KnowledgeMemoryConfig(Base):
    """Singleton admin settings for the knowledge memory (ADR-0009),
    projected to Weave-Knowledge (GET /api/v1/internal/knowledge-memory) and,
    as `knowledge_memory_mode`, to Runtime with every chat-provider snapshot.
    The row exists only once an admin saved; until then each service keeps
    its own KNOWLEDGE_MEMORY_MODE environment value. `updated_by_id` is an
    audit trail only -- it goes NULL when that account is deleted."""

    __tablename__ = 'knowledge_memory_config'

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default='default')
    mode: Mapped[str] = mapped_column(String(16), default='off', server_default='off', nullable=False)
    llm_endpoint: Mapped[str] = mapped_column(String(64), default='default', server_default='default', nullable=False)
    debounce_seconds: Mapped[int] = mapped_column(Integer, default=120, server_default='120', nullable=False)
    max_documents_per_run: Mapped[int] = mapped_column(Integer, default=25, server_default='25', nullable=False)
    max_input_chars: Mapped[int] = mapped_column(Integer, default=12000, server_default='12000', nullable=False)
    updated_by_id: Mapped[str | None] = mapped_column(String(36), ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now(), onupdate=lambda: datetime.now(timezone.utc), nullable=False)


class BrandingConfig(Base):
    """Singleton (`id='default'`) colours of Administration › Betrieb ›
    Erscheinungsbild (app/api/branding.py), applied by the portal and -- via
    Weave-API -- the chat. NULL = the built-in colour. The row exists only
    once an admin saved; `updated_by_id` is an audit trail only."""

    __tablename__ = 'branding_config'

    id: Mapped[str] = mapped_column(String(16), primary_key=True, default='default')
    primary_color: Mapped[str | None] = mapped_column(String(7), nullable=True)
    accent_color: Mapped[str | None] = mapped_column(String(7), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now(), onupdate=lambda: datetime.now(timezone.utc), nullable=False)
    updated_by_id: Mapped[str | None] = mapped_column(String(36), ForeignKey('users.id', ondelete='SET NULL'), nullable=True)


class BrandingAsset(Base):
    """An uploaded logo or busy animation (`kind` 'logo' | 'busy'). The
    bytes live in the row -- at most 1 MiB, validated on upload
    (app/services/branding.py) -- rather than in the object store, so the
    object-store garbage collection never sees them; backups export the
    LargeBinary column like any other. `data` is deferred: listings read
    only the metadata."""

    __tablename__ = 'branding_assets'

    kind: Mapped[str] = mapped_column(String(16), primary_key=True)
    content_type: Mapped[str] = mapped_column(String(32), nullable=False)
    data: Mapped[bytes] = mapped_column(LargeBinary, nullable=False, deferred=True)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    filename: Mapped[str | None] = mapped_column(String(255), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now(), onupdate=lambda: datetime.now(timezone.utc), nullable=False)
    updated_by_id: Mapped[str | None] = mapped_column(String(36), ForeignKey('users.id', ondelete='SET NULL'), nullable=True)


class BotRole(str, enum.Enum):
    """A role on a managed bot (ADR 0008): owners maintain its content and
    sharing, users may chat with it."""

    OWNER = 'owner'
    USER = 'user'


class ManagedBot(Base):
    """Admin-managed n8n bot exposed to Weave-Runtime.

    Runtime remains stateless and reads enabled rows through the authenticated
    internal control-plane endpoint.  ``auth_token_encrypted`` is write-only
    on the admin API and decrypted only for that service-to-service response.
    Collection slugs intentionally match the identifiers used by Runtime's
    retrieval contract; who may use the bot comes from `grants` and
    `public` (ADR 0008) and is projected to Runtime as team names and
    Weave-Ingest user ids.
    """

    __tablename__ = 'managed_bots'

    id: Mapped[str] = mapped_column(String(255), primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), default='n8n', server_default='n8n', nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default='1', nullable=False)
    webhook_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    system_prompt: Mapped[str | None] = mapped_column(Text, nullable=True)
    temperature: Mapped[float | None] = mapped_column(Float, nullable=True)
    retrieval_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default='0', nullable=False)
    retrieval_filters: Mapped[dict] = mapped_column(JSON, default=dict, server_default=sql_text("'{}'"), nullable=False)
    # NULL = not sent to Weave-Retrieval, which uses its central default.
    top_k: Mapped[int | None] = mapped_column(Integer, nullable=True)
    final_k: Mapped[int | None] = mapped_column(Integer, nullable=True)
    rerank: Mapped[bool] = mapped_column(Boolean, default=True, server_default='1', nullable=False)
    # Legacy documents without a space (ADR 0008 addendum, F41): new bots
    # leave them out. server_default stays '1' -- existing rows keep their
    # stored value, and every insert goes through the ORM default.
    include_uncollected: Mapped[bool] = mapped_column(Boolean, default=False, server_default='1', nullable=False)
    streaming: Mapped[bool] = mapped_column(Boolean, default=False, server_default='0', nullable=False)
    auth_token_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    timeout_seconds: Mapped[int] = mapped_column(Integer, default=120, server_default='120', nullable=False)
    # Shared with every user. Without it only the grants (and admins) may
    # use the bot -- fail closed, unlike the old "empty team list = all".
    public: Mapped[bool] = mapped_column(Boolean, default=False, server_default='0', nullable=False)
    collections: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    require_sources: Mapped[bool] = mapped_column(Boolean, default=True, server_default='1', nullable=False)
    # Opaque agent-mode configuration (Weave-Runtime's `BotConfig.agent`,
    # app/schemas/bot.py in that service). Stored and projected verbatim, with NO
    # shape validation on this side at all (same posture as
    # `retrieval_filters` above) -- Runtime's own pydantic validation is
    # what actually rejects a malformed block, when that bot is next
    # loaded there; this column only exists so an admin-managed LLM bot can
    # persist one at all. `None` (the default) means "agent mode off",
    # matching Runtime's own `agent: AgentConfig | None = None` default.
    agent_config: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Guard tuning without a column of its own (Runtime's GuardConfig
    # clarify_max_options/clarify_question/clarify_ambiguous_margin/
    # clarify_ambiguous_question; app/schemas/managed_bots.py's
    # BotConfigExtras). Only keys an admin or an imported bot document set
    # are stored; None = every one at its Runtime default.
    config_extras: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # LLM endpoint (chat_provider_config.id) for an LLM bot; None = 'default'.
    # `llm_endpoints` are further endpoint ids the user may pick in the chat
    # ('*' = every enabled endpoint).
    llm_endpoint: Mapped[str | None] = mapped_column(String(36), nullable=True)
    llm_endpoints: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    no_context_reply: Mapped[str] = mapped_column(
        Text,
        default='Ich habe dazu keine belegten Informationen gefunden.',
        server_default='Ich habe dazu keine belegten Informationen gefunden.',
        nullable=False,
    )
    # Retrieval-guard tuning, projected 1:1 into Weave-Runtime's
    # BotConfig.guard / BotConfig.retrieval (see that service's
    # app/schemas/bot.py for the semantics). NULL = "use the runtime
    # default" for every optional one, never "off".
    min_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    clarify_below: Mapped[float | None] = mapped_column(Float, nullable=True)
    weak_context_below: Mapped[float | None] = mapped_column(Float, nullable=True)
    query_rewrite: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    uncertainty_hint: Mapped[bool] = mapped_column(Boolean, default=True, server_default='1', nullable=False)
    # Chat presentation (Weave-Runtime BotConfig.show_sources/disclaimer):
    # hide the sources panel, and an optional note next to the composer.
    show_sources: Mapped[bool] = mapped_column(Boolean, default=True, server_default='1', nullable=False)
    disclaimer: Mapped[str | None] = mapped_column(String(500), nullable=True)
    # Weave-Runtime RetrievalConfig.memory / BotConfig.router_mode: use the
    # knowledge memory (while on centrally) and how questions are routed;
    # router_mode None = the runtime-wide ROUTER_MODE.
    memory: Mapped[bool] = mapped_column(Boolean, default=True, server_default='1', nullable=False)
    router_mode: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # Weave-Runtime BotConfig.intake / guard.blocked_topics(_reply), stored
    # in the bot document's own shape; None = off / Runtime default reply.
    intake_config: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    blocked_topics: Mapped[list[dict] | None] = mapped_column(JSON, nullable=True)
    blocked_topic_reply: Mapped[str | None] = mapped_column(String(2000), nullable=True)
    # Weave-Runtime BotConfig.collection_notices: [{collection, text}].
    collection_notices: Mapped[list[dict] | None] = mapped_column(JSON, nullable=True)
    updated_by_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('users.id', ondelete='SET NULL'), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
        onupdate=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    grants: Mapped[list['BotGrant']] = relationship(
        back_populates='bot', cascade='all, delete-orphan', passive_deletes=True, lazy='selectin'
    )


class BotGrant(Base):
    """One entry of a bot's access list (ADR 0008): a person (local or SSO
    account) or a team, as owner or user. Teams can only be users."""

    __tablename__ = 'bot_grants'
    __table_args__ = (
        UniqueConstraint('bot_id', 'user_id', name='uq_bot_grants_user'),
        UniqueConstraint('bot_id', 'team_id', name='uq_bot_grants_team'),
        CheckConstraint('(user_id IS NULL) <> (team_id IS NULL)', name='ck_bot_grants_subject'),
        CheckConstraint("team_id IS NULL OR role <> 'owner'", name='ck_bot_grants_team_role'),
        _one_of('bot_grants', 'role', [member.value for member in BotRole]),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    bot_id: Mapped[str] = mapped_column(
        String(255), ForeignKey('managed_bots.id', ondelete='CASCADE'), nullable=False, index=True
    )
    user_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('users.id', ondelete='CASCADE'), nullable=True, index=True
    )
    team_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('teams.id', ondelete='CASCADE'), nullable=True, index=True
    )
    role: Mapped[BotRole] = mapped_column(
        Enum(
            BotRole, name='bot_role', native_enum=False, validate_strings=True,
            values_callable=lambda members: [member.value for member in members],
        ),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

    bot: Mapped[ManagedBot] = relationship(back_populates='grants')
    user: Mapped['User | None'] = relationship(lazy='joined')
    team: Mapped[Team | None] = relationship(lazy='joined')


class BotTombstone(Base):
    """Persisted suppression for a bot supplied by Runtime's YAML roster.

    Runtime bots are read-only projections from the Ingest admin UI.  A
    deletion therefore needs a durable marker, otherwise the bundled bot
    would come back on the next roster refresh after its managed row is
    removed.
    """

    __tablename__ = 'bot_tombstones'

    id: Mapped[str] = mapped_column(String(255), primary_key=True)
    deleted_by_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('users.id', ondelete='SET NULL'), nullable=True
    )
    deleted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
        nullable=False,
    )


class User(Base):
    __tablename__ = 'users'
    __table_args__ = (
        UniqueConstraint('oidc_provider_id', 'oidc_subject', name='uq_users_oidc_provider_subject'),
        UniqueConstraint('oidc_provider_id', 'oidc_object_id', name='uq_users_oidc_provider_object'),
        _one_of('users', 'role', [member.name for member in UserRole]),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    # Stored lowercased by the service layer; unique constraint is a plain
    # column constraint since usernames are already normalized on write.
    username: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    # Uniqueness is enforced via the case-insensitive functional index
    # ix_users_email_lower below, not a plain column constraint, so
    # Foo@example.com and foo@example.com can't coexist.
    email: Mapped[str] = mapped_column(String(320), nullable=False)
    # NULL => OIDC-only account (no local password login possible).
    password_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Per-account login throttling (see app/api/auth.py:login). Kept in the
    # database rather than in Redis so the brake still works -- and still
    # refuses -- while Redis is down, which is exactly when the general
    # rate limiter fails open.
    failed_login_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False, server_default='0')
    last_failed_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # native_enum=False: plain VARCHAR (no CREATE TYPE / DROP TYPE dance as
    # for jobstatus in 0001_init); the allow-list is ck_users_role above.
    role: Mapped[UserRole] = mapped_column(
        Enum(UserRole, name='user_role', native_enum=False, validate_strings=True, length=16),
        default=UserRole.USER,
        nullable=False,
    )
    team_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('teams.id', ondelete='SET NULL'), nullable=True, index=True
    )
    oidc_provider_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('auth_providers.id', ondelete='SET NULL'), nullable=True
    )
    oidc_subject: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Entra's stable object id, captured only from a verified ID token.
    # Its pairwise sub can differ for portal and native MCP clients.
    oidc_object_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    # True while `role` was granted by the provider's admin/bot-admin group;
    # only such a role is taken away again by a later login. Cleared when an
    # admin sets the role by hand.
    role_from_oidc: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, server_default='0')
    # Last successful login at this account's identity provider.
    # An OIDC account's credentials are honoured only within
    # deps.IDENTITY_REVALIDATION_WINDOW of it; NULL = not since the upgrade.
    oidc_validated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    oidc_assignment_pending: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, server_default='0')
    # UI language preference ('de' | 'en'); NULL = no explicit choice (client
    # falls back to browser/Accept-Language). Plain string + application-
    # level validation (UserResponse / PATCH /auth/me), not a DB enum -- see
    # 0033_user_locale's docstring.
    locale: Mapped[str | None] = mapped_column(String(2), nullable=True)
    # Personal "Enable Advanced Options": the portal lists every processing
    # profile the server offers instead of the curated regular ones. A UI
    # preference only -- it grants nothing (0072_user_advanced_options).
    advanced_options_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, server_default='0')
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc)
    )

    team: Mapped[Team | None] = relationship(back_populates='users')
    memberships: Mapped[list[Team]] = relationship(secondary=user_teams, lazy='selectin')

    @property
    def team_ids(self) -> list[str]:
        return list(dict.fromkeys(([self.team_id] if self.team_id else []) + [team.id for team in self.memberships]))

    oidc_provider: Mapped[AuthProvider | None] = relationship(back_populates='users')
    sessions: Mapped[list['Session']] = relationship(back_populates='user', cascade='all, delete-orphan')
    owned_jobs: Mapped[list[Job]] = relationship(back_populates='owner', foreign_keys='Job.owner_id')
    import_sources: Mapped[list['ImportSource']] = relationship(back_populates='owner', cascade='all, delete-orphan')
    import_runs: Mapped[list['ImportRun']] = relationship(back_populates='owner')
    benchmark_runs: Mapped[list['BenchmarkRun']] = relationship(
        back_populates='owner', foreign_keys='BenchmarkRun.owner_id'
    )
    api_tokens: Mapped[list['ApiToken']] = relationship(back_populates='user', cascade='all, delete-orphan')
    mail_messages: Mapped[list['MailMessage']] = relationship(back_populates='owner')
    webhook_connections: Mapped[list['WebhookConnection']] = relationship(back_populates='owner')
    webhook_deliveries: Mapped[list['WebhookDelivery']] = relationship(back_populates='owner')


# Case-insensitive uniqueness on email. Declared after the class body (not in
# __table_args__) because it needs the real InstrumentedAttribute/Column for
# func.lower(...); expression indexes are supported on both sqlite (3.9+)
# and postgres.
Index('ix_users_email_lower', func.lower(User.email), unique=True)


class Session(Base):
    """Opaque, DB-backed session token. Never store the raw token — only
    its sha256 hex digest, so a DB read alone can't be replayed as a cookie.
    """

    __tablename__ = 'sessions'

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    user_id: Mapped[str] = mapped_column(String(36), ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(512), nullable=True)
    # `auth_time` the identity provider confirmed for a re-authentication
    # started from THIS session: the step-up of
    # accounts without a local password before backup export/import.
    reauthenticated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    user: Mapped[User] = relationship(back_populates='sessions')


class ApiToken(Base):
    """Personal bearer token for programmatic (non-cookie) API access.

    Same never-store-the-raw-value discipline as Session: only
    sha256(token) is persisted in token_hash (see
    app/services/security.hash_session_token, reused here). token_prefix
    (first 8 chars of the raw 'pd_...' token, itself not secret) lets the
    owner recognize a token in the list UI without ever re-displaying the
    full value, which is only ever returned once, at creation time, by
    POST /api/v1/auth/tokens.
    """

    __tablename__ = 'api_tokens'

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id: Mapped[str] = mapped_column(String(36), ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    token_prefix: Mapped[str] = mapped_column(String(12), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now(), nullable=False
    )
    # Touched at most once/60s by deps.get_current_user's bearer path, to
    # bound write volume for tokens used on every request of a hot script.
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    user: Mapped[User] = relationship(back_populates='api_tokens')


class CollectionVisibility(str, enum.Enum):
    """The single authoritative public/restricted flag for a Collection --
    see `Collection.visibility`'s own docstring for why this replaced the
    old "empty `read_teams` means public" inference."""

    PUBLIC = 'public'
    RESTRICTED = 'restricted'


class CollectionRole(str, enum.Enum):
    """A role on a knowledge space (ADR 0008). Ordered: every role includes
    the rights of the ones below it (owner > member > reader)."""

    OWNER = 'owner'
    MEMBER = 'member'
    READER = 'reader'


class Collection(Base):
    """Persistent replacement for the in-memory `_COLLECTIONS` dict in
    app/api/routes.py (survives restart + works across multiple replicas).

    `slug` is THE identification mark for cross-service references, per the
    Collections contract shared with Weave-Knowledge and Weave-Retrieval: it is
    what `_build_rag_frontmatter` writes into every processed document's
    `collection` frontmatter field, and what Weave-Knowledge's `collections`
    registry table (synced from GET /collections/registry below) and
    Weave-Retrieval's per-team read authorization key on -- never `id`,
    which stays this table's plain internal primary key.

    Rights come only from `grants` (ADR 0008): persons and teams with the
    role owner, member or reader, plus admins. `visibility` is the single
    authoritative public/restricted flag, everywhere in the system --
    `PUBLIC` makes every user a reader regardless of grants; `RESTRICTED`
    means only the grants (and admins) may read. The registry contract's
    `read_teams`/`read_users` are computed from the grants (every role
    includes reading, see app/services/collection_access.py); neither they
    nor `visibility` appear in the frontmatter, so a rights change never
    requires re-indexing documents already tagged with this slug.
    """

    __tablename__ = 'collections'
    __table_args__ = (
        _one_of('collections', 'visibility', [member.value for member in CollectionVisibility]),
        _one_of('collections', 'classification', CLASSIFICATIONS),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    slug: Mapped[str] = mapped_column(String(255), nullable=False, unique=True, index=True)
    # No longer the dead field it once was (never set) -- now the display
    # label alongside `slug`'s stable identity; POST /collections defaults
    # it from the slug when the caller doesn't supply one.
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    # The space's purpose ("Zweck", ADR 0008): required for new spaces,
    # optional for spaces created before 0035.
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    visibility: Mapped[CollectionVisibility] = mapped_column(
        # Stored by VALUE ('public'/'restricted'), unlike this module's other
        # enums: 0032's backfill writes these strings and the registry
        # contract carries them verbatim to Knowledge/Retrieval.
        Enum(
            CollectionVisibility, name='collection_visibility', native_enum=False, validate_strings=True,
            values_callable=lambda members: [member.value for member in members],
        ),
        # Fail closed: every code path that makes a collection public must
        # say so explicitly (create_collection derives it, backup restore
        # derives it for pre-0032 archives).
        default=CollectionVisibility.RESTRICTED,
        nullable=False,
    )
    # Who created the space. Set once, never changed -- unlike the owner
    # grants, it survives a hand-over (ADR 0008).
    created_by_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True
    )
    # The team responsible for the content: information for finding and
    # maintaining the space, never a right on its own (ADR 0008).
    responsible_team_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('teams.id', ondelete='SET NULL'), nullable=True, index=True
    )
    email: Mapped[str] = mapped_column(String(320), default='', nullable=False)
    department: Mapped[str] = mapped_column(String(255), default='', nullable=False)
    folder: Mapped[str] = mapped_column(String(1024), default='', nullable=False)
    subfolder: Mapped[str] = mapped_column(String(1024), default='', nullable=False)
    password_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Periodic content review in days (1..3650); NULL = no periodic review.
    # A release sets the version's Job.review_due_at to now + interval unless
    # its frontmatter names `review_due` (app/services/document_freshness.py).
    review_interval_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Per-space switch for Knowledge's question/answer cards ("Wissenskarten",
    # ADR 0009); default off. Carried to Knowledge via the registry sync.
    memory_cards_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default='0', nullable=False)
    # "Nur im Chat": answered only in the Weave chat (and by agents the chat
    # delegates to), never via the search API, OpenAI API, MCP or tool REST
    # -- enforced by Weave-Retrieval's collections lookup and the technical
    # identity introspection. Carried to Knowledge via the registry sync.
    chat_only: Mapped[bool] = mapped_column(Boolean, default=False, server_default='0', nullable=False)
    # Who the space's content may be told to; a document may differ
    # (Job.classification). Reported with every search hit and used by its
    # max_classification filter, never a read permission. Carried to
    # Knowledge via the registry sync.
    classification: Mapped[str] = mapped_column(
        String(16), default='internal', server_default='internal', nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc)
    )

    created_by: Mapped[User | None] = relationship(foreign_keys=[created_by_id])
    responsible_team: Mapped[Team | None] = relationship(foreign_keys=[responsible_team_id])
    grants: Mapped[list['CollectionGrant']] = relationship(
        back_populates='collection', cascade='all, delete-orphan', passive_deletes=True, lazy='selectin'
    )


class CollectionGrant(Base):
    """One entry of a knowledge space's access list (ADR 0008): a person
    (local or SSO account) or a team, with a role. Teams can be members or
    readers, never owners; for a team grant each person gets the lower of
    the grant's role and their own team role (`user_teams.role`)."""

    __tablename__ = 'collection_grants'
    __table_args__ = (
        UniqueConstraint('collection_id', 'user_id', name='uq_collection_grants_user'),
        UniqueConstraint('collection_id', 'team_id', name='uq_collection_grants_team'),
        CheckConstraint('(user_id IS NULL) <> (team_id IS NULL)', name='ck_collection_grants_subject'),
        CheckConstraint("team_id IS NULL OR role <> 'owner'", name='ck_collection_grants_team_role'),
        _one_of('collection_grants', 'role', [member.value for member in CollectionRole]),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    collection_id: Mapped[str] = mapped_column(
        String(36), ForeignKey('collections.id', ondelete='CASCADE'), nullable=False, index=True
    )
    user_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('users.id', ondelete='CASCADE'), nullable=True, index=True
    )
    team_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('teams.id', ondelete='CASCADE'), nullable=True, index=True
    )
    role: Mapped[CollectionRole] = mapped_column(
        # Stored by value, like `Collection.visibility`: 0035's backfill
        # writes these strings directly.
        Enum(
            CollectionRole, name='collection_role', native_enum=False, validate_strings=True,
            values_callable=lambda members: [member.value for member in members],
        ),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

    collection: Mapped[Collection] = relationship(back_populates='grants')
    user: Mapped[User | None] = relationship(lazy='joined')
    team: Mapped[Team | None] = relationship(lazy='joined')


# Roles an invitation link may hand out. Never `owner`: owner rights are only
# ever given by hand, by an owner (app/api/collection_invites.py).
INVITE_ROLES = (CollectionRole.MEMBER, CollectionRole.READER)


def _collection_role_column(name: str) -> Enum:
    return Enum(
        CollectionRole, name=name, native_enum=False, validate_strings=True,
        values_callable=lambda members: [member.value for member in members],
    )


class CollectionInvite(Base):
    """A reusable invitation link to a knowledge space ("Einladungslink",
    migration 0076). Whoever holds the link may ask to join with `role`;
    access needs an owner's explicit approval of that request
    (`CollectionJoinRequest`). Only sha256(token) is stored, like a session
    or API token: the link is shown once, at creation. Deleting the row
    revokes the link."""

    __tablename__ = 'collection_invites'
    __table_args__ = (_one_of('collection_invites', 'role', [role.value for role in INVITE_ROLES]),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    collection_id: Mapped[str] = mapped_column(
        String(36), ForeignKey('collections.id', ondelete='CASCADE'), nullable=False, index=True
    )
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    role: Mapped[CollectionRole] = mapped_column(_collection_role_column('collection_invite_role'), nullable=False)
    created_by_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False
    )
    # NULL = valid until revoked.
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    collection: Mapped[Collection] = relationship()
    created_by: Mapped[User | None] = relationship(foreign_keys=[created_by_id])


class JoinRequestStatus(str, enum.Enum):
    PENDING = 'pending'
    APPROVED = 'approved'
    REJECTED = 'rejected'


class CollectionJoinRequest(Base):
    """A person's request to join a knowledge space through an invitation
    link (migration 0076). Grants nothing while `pending`: only an owner's
    approval adds the `CollectionGrant`. One row per person and space; a
    new request through a valid link reopens it."""

    __tablename__ = 'collection_join_requests'
    __table_args__ = (
        UniqueConstraint('collection_id', 'user_id', name='uq_collection_join_requests_user'),
        _one_of('collection_join_requests', 'role', [role.value for role in INVITE_ROLES]),
        _one_of('collection_join_requests', 'status', [member.value for member in JoinRequestStatus]),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    collection_id: Mapped[str] = mapped_column(
        String(36), ForeignKey('collections.id', ondelete='CASCADE'), nullable=False, index=True
    )
    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True
    )
    # The link it came through; NULL once that link is revoked.
    invite_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('collection_invites.id', ondelete='SET NULL'), nullable=True, index=True
    )
    role: Mapped[CollectionRole] = mapped_column(_collection_role_column('collection_join_request_role'), nullable=False)
    status: Mapped[JoinRequestStatus] = mapped_column(
        Enum(
            JoinRequestStatus, name='collection_join_request_status', native_enum=False, validate_strings=True,
            values_callable=lambda members: [member.value for member in members],
        ),
        default=JoinRequestStatus.PENDING,
        nullable=False,
    )
    # The account was created through the link itself -- a hint for the
    # owner deciding, since such an account is not vouched for by anyone.
    registered_via_invite: Mapped[bool] = mapped_column(Boolean, default=False, server_default='0', nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False
    )
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decided_by_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('users.id', ondelete='SET NULL'), nullable=True
    )

    collection: Mapped[Collection] = relationship()
    user: Mapped[User] = relationship(foreign_keys=[user_id])


class CollectionSlugTombstone(Base):
    """Slug of a deleted knowledge space, never handed out again.

    Knowledge, Retrieval, bots and technical identities all refer to a space
    by its slug, and withdrawing its documents from Knowledge is
    asynchronous. A later space with the same slug would otherwise inherit
    whatever still points at the old one (ADR 0008).
    """

    __tablename__ = 'collection_slug_tombstones'

    slug: Mapped[str] = mapped_column(String(255), primary_key=True)
    deleted_by_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('users.id', ondelete='SET NULL'), nullable=True
    )
    deleted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
        nullable=False,
    )


class ImportAuthType(str, enum.Enum):
    CLOUD_BASIC = 'cloud_basic'  # Confluence Cloud: Basic base64(email:api_token)
    PAT_BEARER = 'pat_bearer'    # Server/DC >= 7.9 personal access token
    # Website / intranet connections (ImportSource.kind == 'website'). Form
    # logins, SSO/OAuth and Kerberos/NTLM are deliberately NOT supported;
    # the UI marks them as such.
    NONE = 'none'                # public page, no credential
    HTTP_BASIC = 'http_basic'    # Basic base64(username:password)
    BEARER = 'bearer'            # Authorization: Bearer <token>
    # API connections (ImportSource.kind == 'api', app/services/api_source.py)
    # additionally accept these; the non-secret details (header name, login
    # request, token URL) live in ImportSource.api_config.
    API_KEY = 'api_key'              # key in a custom header or query parameter
    TOKEN_LOGIN = 'token_login'      # username/password -> session token (e.g. sabio)
    OAUTH2_CLIENT = 'oauth2_client'  # OAuth 2.0 client-credentials grant


# Auth types valid per ImportSource.kind.
IMPORT_AUTH_TYPES_BY_KIND: dict[str, frozenset[ImportAuthType]] = {
    'confluence': frozenset({ImportAuthType.CLOUD_BASIC, ImportAuthType.PAT_BEARER}),
    'website': frozenset({ImportAuthType.NONE, ImportAuthType.HTTP_BASIC, ImportAuthType.BEARER}),
    'api': frozenset({
        ImportAuthType.NONE, ImportAuthType.HTTP_BASIC, ImportAuthType.BEARER,
        ImportAuthType.API_KEY, ImportAuthType.TOKEN_LOGIN, ImportAuthType.OAUTH2_CLIENT,
    }),
}


class ImportRunStatus(str, enum.Enum):
    PENDING = 'pending'
    RUNNING = 'running'
    FINISHED = 'finished'
    FAILED = 'failed'
    CANCELLED = 'cancelled'


class ImportSource(Base):
    """A saved Confluence connection: base URL + write-only credential.

    `credential_encrypted` is Fernet-encrypted at rest with a key derived via
    HKDF-SHA256(SECRET_KEY, info="import-source-credential") -- see
    app/services/security.py. The credential is write-only at the API: no
    response schema carries it (only a `has_credential` boolean), and it is
    decrypted only inside the /test endpoint and the import worker task.
    Sources are strictly owner-private (a credential is a personal Confluence
    identity), hence CASCADE on owner delete -- unlike jobs' SET NULL, a
    credential must not survive its owner.
    """

    __tablename__ = 'import_sources'
    __table_args__ = (_one_of('import_sources', 'auth_type', [member.name for member in ImportAuthType]),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    owner_id: Mapped[str] = mapped_column(
        String(36), ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    # 'confluence' (the original importer), 'website' (generic website /
    # intranet crawl through app/services/website.py) or 'api' (REST/JSON
    # records through app/services/api_source.py). Selects the auth types
    # (IMPORT_AUTH_TYPES_BY_KIND), the test probe and the worker client.
    kind: Mapped[str] = mapped_column(String(16), default='confluence', server_default='confluence', nullable=False)
    # Website and API sources only: exempts the connection's host from
    # safe_fetch's private-address block (intranet targets). Admin-only to
    # set -- an explicit release per connection, never a global switch.
    allow_private_target: Mapped[bool] = mapped_column(Boolean, default=False, server_default='0', nullable=False)
    # Normalized, no trailing slash, e.g. https://acme.atlassian.net
    base_url: Mapped[str] = mapped_column(String(1024), nullable=False)
    # 'cloud' | 'datacenter', resolved by POST /import/sources/{id}/test;
    # selects the v2 (Cloud) vs v1 (Server/DC) REST client.
    server_kind: Mapped[str] = mapped_column(String(16), default='', nullable=False)
    # '/wiki/api/v2' (Cloud) or '/rest/api' (Server/DC), resolved on /test.
    api_base_path: Mapped[str] = mapped_column(String(64), default='', nullable=False)
    # VARCHAR(32) since migration 0065 ('oauth2_client' did not fit the
    # original 11 characters).
    auth_type: Mapped[ImportAuthType] = mapped_column(
        Enum(ImportAuthType, name='import_auth_type', native_enum=False, validate_strings=True, length=32),
        nullable=False,
    )
    # Email for cloud_basic; username for http_basic / token_login, the
    # client id for oauth2_client; empty otherwise.
    auth_username: Mapped[str] = mapped_column(String(320), default='', nullable=False)
    credential_encrypted: Mapped[str] = mapped_column(Text, nullable=False)
    # API sources only (ApiConnectionConfig in app/schemas/import_.py):
    # non-secret auth details (api-key header name, login request, OAuth
    # token URL), an optional connection-test request and the preset id.
    # Never a secret -- that lives in credential_encrypted alone.
    api_config: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Set by a successful /test only.
    last_validated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Set by EVERY /test attempt (success or failure) -- DB-backed cooldown
    # anchor that holds even when the Redis rate limiter fails open.
    last_test_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # --- Confluence refresh (periodic re-crawl to pick up upstream edits;
    # the tick/dispatch logic itself lives elsewhere -- this source is only
    # the on/off switch + cadence + last-attempt bookkeeping). Server-clamped
    # to >= settings.confluence_refresh_min_interval_seconds by
    # PATCH /import/sources/{id}, same clamp-never-raise discipline as
    # max_pages/max_depth on run creation.
    refresh_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default='0', nullable=False)
    refresh_interval_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_refresh_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_refresh_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc)
    )

    owner: Mapped[User] = relationship(back_populates='import_sources')
    runs: Mapped[list['ImportRun']] = relationship(back_populates='source')
    # CASCADE at the DB level (source_id FK below) + ORM cascade so a
    # deleted source's page-state rows disappear with it on sqlite too (no
    # PRAGMA foreign_keys there -- same reasoning as Job.markdown_versions).
    page_states: Mapped[list['ImportPageState']] = relationship(back_populates='source', cascade='all, delete-orphan')
    syncs: Mapped[list['ImportSync']] = relationship(back_populates='source', cascade='all, delete-orphan')


class ImportSync(Base):
    """One configured Confluence import: scope + target knowledge space +
    options + schedule. Runs are executions of it (ImportRun.sync_id); the
    periodic refresh (app/workers/refresh_tasks.py) starts a run per due,
    enabled sync. A source can have any number of syncs.

    The refresh_* columns on ImportSource predate this table (one sync per
    source); migration 0050 moved them here and they are no longer read.

    Scope and collection are fixed for the life of a sync: page states and
    version chains are keyed by (source, collection, page), so a different
    scope or space is a different sync. Hence the unique key below.
    """

    __tablename__ = 'import_syncs'
    __table_args__ = (
        UniqueConstraint(
            'source_id', 'scope_type', 'scope_value', 'collection_id', name='uq_import_syncs_source_scope_collection'
        ),
        Index(
            'uq_import_syncs_unassigned_scope', 'source_id', 'scope_type', 'scope_value', unique=True,
            sqlite_where=sql_text('collection_id IS NULL'), postgresql_where=sql_text('collection_id IS NULL'),
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    source_id: Mapped[str] = mapped_column(
        String(36), ForeignKey('import_sources.id', ondelete='CASCADE'), nullable=False, index=True
    )
    owner_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True
    )
    scope_type: Mapped[str] = mapped_column(String(16), nullable=False)  # 'space' | 'page' | 'url' (website) | 'api'
    # Space key, page id, start URL, or for API sources
    # '<METHOD> <list path> #<request hash>' (import_routes._api_scope_value).
    scope_value: Mapped[str] = mapped_column(String(512), nullable=False)
    # Display only; refreshed from each finished run's root page.
    root_page_title: Mapped[str] = mapped_column(String(512), default='', server_default='', nullable=False)
    # NULL only for legacy imports without a knowledge space.
    collection_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('collections.id', ondelete='CASCADE'), nullable=True, index=True
    )
    # Run options copied into every run (max_pages, max_depth,
    # include_attachments, ocr_attachments, ocr_profile_id, path_tags, tags,
    # email, webhook_connection_id); collection_* are added per run.
    options: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default='0', nullable=False)
    # Server-clamped to >= settings.confluence_refresh_min_interval_seconds.
    interval_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc)
    )

    source: Mapped[ImportSource] = relationship(back_populates='syncs')
    runs: Mapped[list['ImportRun']] = relationship(back_populates='sync')


class ImportRun(Base):
    """One crawl execution against an ImportSource.

    Runs are processed by the chunked `import_confluence` Celery task:
    `chunk_seq` is an optimistic lease incremented by each chunk execution's
    claim UPDATE (with a stale-lease reclaim for lost workers), and `state`
    persists the crawl frontier/visited map so a run survives worker restarts
    and resumes idempotently. A 'running' run whose `updated_at` is older
    than IMPORT_STALE_RUN_SECONDS is considered stale (worker lost).
    """

    __tablename__ = 'import_runs'
    __table_args__ = (_one_of('import_runs', 'status', [member.name for member in ImportRunStatus]),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    source_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('import_sources.id', ondelete='SET NULL'), nullable=True, index=True
    )
    # The configured import this run executes (NULL: legacy run or sync deleted).
    sync_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('import_syncs.id', ondelete='SET NULL'), nullable=True, index=True
    )
    # NULL = legacy/admin-only, mirrors jobs.owner_id semantics.
    owner_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True
    )
    # Copied from ImportSource.kind: 'confluence' | 'website' | 'api'.
    kind: Mapped[str] = mapped_column(String(16), default='confluence', nullable=False)
    status: Mapped[ImportRunStatus] = mapped_column(
        Enum(ImportRunStatus, name='import_run_status', native_enum=False, validate_strings=True),
        default=ImportRunStatus.PENDING,
        nullable=False,
    )
    scope_type: Mapped[str] = mapped_column(String(16), nullable=False)  # 'space' | 'page'
    scope_value: Mapped[str] = mapped_column(String(512), nullable=False)  # space key or page id
    root_page_title: Mapped[str] = mapped_column(String(512), default='', nullable=False)
    # Snapshot of the request options (max_pages, max_depth,
    # include_attachments, ocr_attachments, ocr_profile_id, folder,
    # subfolder, tags, email) -- NOT credentials; the worker re-reads the
    # source at each chunk start.
    options: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    cancel_requested: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # Optimistic lease for the chunked task (see app/workers/import_tasks.py).
    chunk_seq: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    pages_discovered: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    pages_imported: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    pages_failed: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    attachments_saved: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # job_artifacts payload bytes for this run.
    artifact_bytes: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    # Page export_view HTML stored as the page jobs' upload objects for this run.
    content_bytes: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    current_page_title: Mapped[str] = mapped_column(String(512), default='', nullable=False)
    # {'frontier': [[page_id, depth], ...], 'visited': {page_id: job_id|None},
    #  'errors': [{'page_id': ..., 'title': ..., 'error': ...}]}
    state: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc)
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    source: Mapped[ImportSource | None] = relationship(back_populates='runs')
    sync: Mapped[ImportSync | None] = relationship(back_populates='runs')
    owner: Mapped[User | None] = relationship(back_populates='import_runs')
    jobs: Mapped[list[Job]] = relationship(back_populates='import_run')


class ImportPageState(Base):
    """Last-known state of one Confluence page under a source, kept for the
    periodic refresh crawl (see ImportSource.refresh_enabled) to detect
    upstream edits without re-fetching every page's body on every tick: a
    page whose remote `version` still matches `page_version` here is
    unchanged and can be skipped.

    One row per (source_id, collection_id, page_id) -- upserted by the
    refresh logic. The same page imported into two knowledge spaces is two
    documents with their own version chains (ADR 0008), so the state is
    kept per space; `collection_id` NULL is an import without a space.
    `job_id` points at the Job row the page was last imported into (SET
    NULL, not CASCADE: losing the state row must not take an already-useful
    Job down with it).
    """

    __tablename__ = 'import_page_states'
    __table_args__ = (
        UniqueConstraint(
            'source_id', 'collection_id', 'page_id', name='uq_import_page_states_source_collection_page'
        ),
        # NULLs never collide in a unique constraint; imports without a space
        # still keep one row per page.
        Index(
            'uq_import_page_states_unassigned_page', 'source_id', 'page_id', unique=True,
            sqlite_where=sql_text('collection_id IS NULL'), postgresql_where=sql_text('collection_id IS NULL'),
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    source_id: Mapped[str] = mapped_column(
        String(36), ForeignKey('import_sources.id', ondelete='CASCADE'), nullable=False, index=True
    )
    collection_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('collections.id', ondelete='CASCADE'), nullable=True
    )
    # Confluence page id, or the normalized page URL of a website source
    # (capped at website.MAX_PAGE_URL_CHARS, well inside this column).
    page_id: Mapped[str] = mapped_column(String(2048), nullable=False)
    page_version: Mapped[int] = mapped_column(Integer, nullable=False)
    job_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('jobs.id', ondelete='SET NULL'), nullable=True
    )
    title: Mapped[str] = mapped_column(String(512), default='', server_default='', nullable=False)
    url: Mapped[str] = mapped_column(String(2048), default='', server_default='', nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc)
    )

    source: Mapped[ImportSource] = relationship(back_populates='page_states')


class SourceCatalogEntry(Base):
    """A curated, reusable entry of the shared source catalog
    (Wissensbereiche › Quellenkatalog): a website start URL with a
    recommended scope, e.g. one law on gesetze-im-internet.de, a municipal
    bylaw collection or a vendor's documentation. It is a template only --
    importing it creates an ordinary website connection + ImportSync into a
    knowledge space the user controls, with the scope the user confirms;
    listing an entry grants no read rights on any imported content, and an
    entry never imports a whole domain by itself (scope stays bounded by
    crawl_scope/max_pages). Managed by admins only."""

    __tablename__ = 'source_catalog_entries'

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str] = mapped_column(Text, default='', server_default='', nullable=False)
    # 'internal' (Internes Wissen) | 'legal' (Recht & Verwaltung) | 'reference' (Fachinformationen)
    category: Mapped[str] = mapped_column(String(32), nullable=False)
    # Who publishes the content, display only (e.g. 'Bundesministerium der Justiz').
    publisher: Mapped[str] = mapped_column(String(255), default='', server_default='', nullable=False)
    # Source kind of the entry; 'website' is the only kind so far.
    kind: Mapped[str] = mapped_column(String(16), default='website', server_default='website', nullable=False)
    start_url: Mapped[str] = mapped_column(String(512), nullable=False)
    # 'page' | 'prefix' | 'host' -- the recommended crawl scope (see website.py).
    crawl_scope: Mapped[str] = mapped_column(String(16), default='prefix', server_default='prefix', nullable=False)
    include_linked_documents: Mapped[bool] = mapped_column(Boolean, default=False, server_default='0', nullable=False)
    max_pages: Mapped[int | None] = mapped_column(Integer, nullable=True)
    interval_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Legal source: extract the 'Rechtsstand' line into frontmatter when found.
    legal_source: Mapped[bool] = mapped_column(Boolean, default=False, server_default='0', nullable=False)
    created_by: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('users.id', ondelete='SET NULL'), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc)
    )


class BenchmarkRun(Base):
    """One profile comparison ('Profile vergleichen') of a document: the
    document's stored upload processed by three profiles, each variant as its
    own Job row linked via Job.benchmark_run_id (app/api/portal_benchmark.py).
    The user adopts one variant into the document; the other two are deleted.

    Rows of the removed upload-based benchmark have no source_job_id; they
    stay so their child jobs remain excluded from job lists, search and stats.

    Variant jobs bypass the version chain entirely (document_version=1, no
    previous_job_id/lineage_id, no collection_id/webhook_connection_id in
    their settings) and are excluded from GET /jobs, search and the portal --
    see app/api/routes.py's _apply_job_filters and _reject_benchmark_child_job
    and app/api/portal.py's _load_visible_job.
    """

    __tablename__ = 'benchmark_runs'

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    # NULL = owning user was later deleted (SET NULL), mirrors
    # ImportRun.owner_id/Job.owner_id semantics.
    owner_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True
    )
    original_filename: Mapped[str] = mapped_column(String(255), nullable=False)
    content_sha256: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
        onupdate=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    # The compared document. Deliberately no FK: jobs.benchmark_run_id
    # already points here, and a reverse FK would form a jobs <->
    # benchmark_runs cycle the backup ordering cannot resolve. Deleting the
    # document deletes its runs explicitly (app/services/benchmark_runs.py).
    source_job_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    # Canonical snapshot hash of the document when the run started.
    source_markdown_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # The adopted variant (kept; the other variants are deleted on adoption).
    adopted_job_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    adopted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    adopted_by_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('users.id', ondelete='SET NULL'), nullable=True
    )

    owner: Mapped[User | None] = relationship(back_populates='benchmark_runs', foreign_keys=[owner_id])
    # No cascade -- ondelete=SET NULL at the DB level, same pattern as
    # ImportRun.jobs. Deleting a run explicitly deletes each variant Job
    # first (app/services/benchmark_runs.py), so no variant is orphaned.
    jobs: Mapped[list[Job]] = relationship(back_populates='benchmark_run')


class MailMessage(Base):
    """One ingested raw RFC-822 email (see docs/integrations/mail-ingestion.md).

    POST /api/v1/mail/messages parses the raw bytes with stdlib `email`
    (BytesParser + policy.default) and stores everything here -- the
    verbatim .eml, the decoded envelope, the rendered body markdown and a
    per-part manifest -- following the same DB-is-the-source-of-truth
    convention as Job.upload_content/result_markdown (disk under storage/
    is a best-effort cache the worker rehydrates from the DB, never relied
    on; the Helm chart's shared RWX PVC is optional and no code path
    depends on it). Each supported attachment becomes an ordinary Job
    linked back via Job.mail_message_id.

    content_sha256 (sha256 over the raw .eml bytes) is the idempotency key
    -- the same primitive as Job.content_sha256, lifted to message level.
    A replayed POST with identical bytes returns the existing row (200)
    instead of re-ingesting, which is what makes sender-side retry loops
    (gateway outbox, external retry-on-fail) safe. rfc_message_id (the parsed
    Message-ID header) is a lookup convenience only, never the dedup key --
    it is sender-controlled, spoofable, and not always present.
    """

    __tablename__ = 'mail_messages'
    __table_args__ = (
        # Dedup scope = owning user. Postgres/SQLite both treat NULLs as
        # distinct, so rows orphaned by user deletion (owner_id NULL) never
        # collide with each other here -- the scoped lookup in the ingest
        # handler (own + team + admin visibility), not this constraint, is
        # what catches same-team duplicates. This is only the last-resort
        # backstop for a concurrent duplicate racing to commit within one
        # owner (caught as IntegrityError -> rollback -> re-fetch -> 200).
        UniqueConstraint('owner_id', 'content_sha256', name='uq_mail_messages_owner_id_content_sha256'),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    # NULL = owning user was later deleted (SET NULL), mirrors
    # Job.owner_id/ImportRun.owner_id/BenchmarkRun.owner_id semantics.
    owner_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True
    )
    # sha256 hex over the raw .eml bytes -- see class docstring. Indexed on
    # its own (in addition to the composite unique constraint above)
    # because the dedup lookup and the ?sha256= retrieval filter are scoped
    # by the caller's full visibility (own + team + admin), not just
    # owner_id.
    content_sha256: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    # Parsed Message-ID header. NULL when absent -- not every sender sets
    # one, and identity never rests on this (see docstring).
    rfc_message_id: Mapped[str | None] = mapped_column(String(998), nullable=True, index=True)
    subject: Mapped[str] = mapped_column(String(998), default='', server_default='', nullable=False)
    from_address: Mapped[str] = mapped_column(String(998), default='', server_default='', nullable=False)
    # {"to": [...], "cc": [...]} decoded address lists.
    recipients: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # 'api' for POST /mail/messages, 'upload' for .eml files uploaded via UI.
    # Not validated against a fixed set; free-form extensible for future origins.
    source: Mapped[str] = mapped_column(String(64), default='api', server_default='api', nullable=False)
    # The original .eml, verbatim -- served by the raw-download endpoint.
    # Must be deferred on every list/lookup query except that one (mirror
    # _JOB_BLOB_DEFER_OPTIONS / _ARTIFACT_BLOB_DEFER_OPTIONS via
    # _MAIL_BLOB_DEFER_OPTIONS = (defer(MailMessage.raw_content),)).
    raw_content: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    raw_size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    # 'text/plain' | 'text/html' -- which MIME part body_markdown came
    # from. NULL for a body-less (attachment-only) message.
    body_format: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # Rendered body incl. YAML frontmatter (source/subject/from/to/date/
    # message_id/content_sha256/ingested_by/ingested_at). NULL for a
    # body-less message -- that is a valid ingest, not an error.
    body_markdown: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Per-part manifest in MIME-tree walk order:
    # [{index, filename, content_type, size_bytes,
    #   outcome: 'job'|'inline'|'skipped', job_id?, skip_reason?}, ...].
    # Authoritative -- the part-content endpoint re-walks the MIME tree and
    # cross-checks filename/content_type against this manifest before
    # serving.
    parts: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    # Reserved for future use: normal parse failures reject the POST (422)
    # without storing a row at all, so this stays NULL in practice today.
    parse_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
        onupdate=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    owner: Mapped[User | None] = relationship(back_populates='mail_messages')
    # No cascade -- ondelete=SET NULL at the DB level, same pattern as
    # ImportRun.jobs/BenchmarkRun.jobs. DELETE /mail/messages explicitly
    # NULLs jobs.mail_message_id itself before deleting this row (SQLite
    # here runs without PRAGMA foreign_keys, so relying on the FK's SET
    # NULL alone is inert -- delete_import_run does exactly this, for
    # exactly this reason).
    jobs: Mapped[list[Job]] = relationship(back_populates='mail_message')


class JobArtifact(Base):
    """Binary payload (inline image or attachment) captured for an imported
    page's Job. The bytes are a StoredObject (app/services/object_store.py);
    only the content endpoints read them.
    """

    __tablename__ = 'job_artifacts'
    __table_args__ = (
        UniqueConstraint('job_id', 'filename', name='uq_job_artifacts_job_id_filename'),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    job_id: Mapped[str] = mapped_column(
        String(36), ForeignKey('jobs.id', ondelete='CASCADE'), nullable=False, index=True
    )
    kind: Mapped[str] = mapped_column(String(16), nullable=False)  # 'image' | 'attachment'
    # Sanitized and de-duplicated per job (suffix "-2", "-3", ...).
    filename: Mapped[str] = mapped_column(String(512), nullable=False)
    # Our validated classification (extension + magic bytes), never the
    # remote server's header.
    content_type: Mapped[str] = mapped_column(String(128), nullable=False)
    object_id: Mapped[str] = mapped_column(String(36), ForeignKey('stored_objects.id'), nullable=False, index=True)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    # Original Confluence download URL (provenance only, never re-fetched).
    source_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

    job: Mapped[Job] = relationship(back_populates='artifacts')


class WorkerLogEntry(Base):
    """A single Celery worker log record, mirrored here by
    app.workers.log_capture.WorkerLogDBHandler so the admin UI can tail
    worker container logs without docker.sock/kubectl access -- the EKS/k8s
    deployment runs the worker as Deployments with N replicas and optional
    autoscaling (deploy/charts/weave: two pools, ingest-worker and
    ingest-worker-io, templates/ingest-worker-deployment.yaml; the standalone
    charts/weave-ingest: one worker-deployment.yaml), so there is no
    single node-local log file to read either, and compose has no shared
    volume mounted read-only into the backend for the same purpose.

    Retention is a row-count cap (settings.worker_log_retention_max_rows),
    pruned opportunistically by the handler itself on write -- there is no
    beat/cron worker in this deployment to run a scheduled prune job.
    """

    __tablename__ = 'worker_log_entries'

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False, index=True
    )
    level: Mapped[str] = mapped_column(String(16), nullable=False, index=True)  # DEBUG/INFO/WARNING/ERROR/CRITICAL
    service: Mapped[str] = mapped_column(String(64), nullable=False, index=True, default='ingest-worker')
    logger_name: Mapped[str] = mapped_column(String(255), nullable=False)
    # Container/pod hostname (socket.gethostname()) -- unique per worker
    # replica in the k8s Deployment; stable for the container's lifetime in
    # compose, changes across a restart.
    worker_name: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    task_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    task_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # The job the task was working on (log_capture._job_id_of), so one
    # job's lines can be read across every pod it ran on.
    job_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    exc_text: Mapped[str | None] = mapped_column(Text, nullable=True)


class WebhookConnection(Base):
    """A saved generic outbound-export target plus an optional
    write-only signing secret and the subset of events it should receive
    (see app/schemas/webhooks.py's WEBHOOK_EVENTS for the fixed set).

    `secret_encrypted` is Fernet-encrypted at rest with a key derived via
    HKDF-SHA256(SECRET_KEY, info="webhook-connection-secret") -- see
    app/services/security.py. The secret is optional (a connection may be
    created with none at all, e.g. while its receiving end has no signature verification set
    up yet) -- see app/schemas/webhooks.py's write-only update contract for
    how PATCH distinguishes "leave unchanged" from "clear it". It is
    write-only at the API either way: no response schema carries it (only a
    `has_secret` boolean), and it is decrypted only inside POST .../test and
    the delivery worker task (app/workers/webhook_tasks.py).

    Unlike ImportSource (CASCADE on owner delete -- a Confluence credential
    must not survive its owner), this is SET NULL: deliveries already made
    through a connection stay attributable (via WebhookDelivery.connection_name)
    even after the connection or its owner is gone.
    """

    __tablename__ = 'webhook_connections'

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    # A target URL commonly carries a meaningful path and/or query-string
    # token of its own, so only scheme/host/credentials are validated -- see
    # app/api/webhook_routes._validate_webhook_url.
    url: Mapped[str] = mapped_column(String(2048), nullable=False)
    secret_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default='1', nullable=False)
    # Subset of WEBHOOK_EVENTS this connection should receive; validated at
    # the API layer (app/schemas/webhooks.py), never at the DB level -- same
    # discipline as other extensible status fields in this model.
    events: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    owner_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc)
    )

    owner: Mapped[User | None] = relationship(back_populates='webhook_connections')
    # No cascade -- ondelete=SET NULL because delivery history outlives the
    # connection.
    deliveries: Mapped[list['WebhookDelivery']] = relationship(back_populates='connection')


class WebhookDelivery(Base):
    """One outbound-webhook delivery attempt: a snapshot of what was sent
    (or attempted) for one event, processed by the `deliver_webhook` Celery
    task with retry/backoff (see app/workers/webhook_tasks.py).

    `connection_name` is a snapshot taken at creation time so history stays
    readable after the connection is deleted or renamed.
    `job_id`/`import_run_id`/`collection_id`
    are all SET NULL (not CASCADE): a delivery row is an audit/log entry of
    an attempted HTTP call and must outlive the job, import run, or
    collection it was about, same reasoning as ImportPageState.job_id.
    Current exports use job_id or import_run_id. collection_id is retained
    only for historical delivery rows created before registry notifications
    moved to the dedicated Knowledge channel.
    """

    __tablename__ = 'webhook_deliveries'
    __table_args__ = (
        Index('ix_webhook_deliveries_owner_id_created_at', 'owner_id', 'created_at'),
        Index('ix_webhook_deliveries_status_next_attempt_at', 'status', 'next_attempt_at'),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    connection_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('webhook_connections.id', ondelete='SET NULL'), nullable=True, index=True
    )
    connection_name: Mapped[str] = mapped_column(String(255), nullable=False)
    owner_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True
    )
    # 'job.finished' | 'job.failed' | 'import_run.finished' |
    # 'document.processed' -- plain String (not a native/CHECK enum).
    event: Mapped[str] = mapped_column(String(32), nullable=False)
    job_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('jobs.id', ondelete='SET NULL'), nullable=True, index=True
    )
    import_run_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('import_runs.id', ondelete='SET NULL'), nullable=True, index=True
    )
    collection_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('collections.id', ondelete='SET NULL'), nullable=True, index=True
    )
    # 'pending' | 'sent' | 'failed' -- plain String, same discipline as event.
    status: Mapped[str] = mapped_column(String(16), default='pending', server_default='pending', nullable=False)
    http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default='0', nullable=False)
    # Lease of the deliver_webhook run that holds the row (same shape as
    # DocumentRelease): a second message for the row is a no-op while the
    # lease lives, and a worker killed mid-send gives the row back when it
    # runs out. next_attempt_at is when the next send is due: the scheduled
    # retry, or the moment the reconciler re-sent a row whose message was
    # lost (app/workers/webhook_tasks.py's reconcile_pending_webhooks).
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    lease_token: Mapped[str | None] = mapped_column(String(36), nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc)
    )

    connection: Mapped[WebhookConnection | None] = relationship(back_populates='deliveries')
    job: Mapped[Job | None] = relationship(back_populates='webhook_deliveries')
    owner: Mapped[User | None] = relationship(back_populates='webhook_deliveries')


class LoginHandoffCode(Base):
    """One-time code that hands an identity authenticated HERE over to
    Weave-API, so the chat UI can rely on this service's users, teams and
    OIDC connections instead of keeping a second account world of its own.

    Same never-store-the-raw-value discipline as Session and ApiToken
    above: only sha256(code) is persisted. This code is the one credential
    in the platform that deliberately travels in a URL query string -- the
    place most likely to end up in somebody's access log -- so it is built
    to be worthless the moment it has been used: single-use (`used_at`,
    claimed under a conditional UPDATE so two concurrent exchanges cannot
    both win), valid for about a minute, and useless on its own to anyone
    who does not also hold the shared handoff secret.
    """

    __tablename__ = 'login_handoff_codes'

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    code_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class KnowledgeWithdrawal(Base):
    __tablename__ = 'knowledge_withdrawals'

    job_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    status: Mapped[str] = mapped_column(String(16), default='pending', nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)


class KnowledgeMetadataUpdate(Base):
    """Outbox of the `document.metadata` event: released documents whose
    classification or review dates Knowledge does not have yet. Holds no
    values -- app/workers/publication_tasks.py's deliver_document_metadata
    reads them from the Job when it sends, and deletes the row once
    Knowledge has them. `requested_at` moves with every change, so one made
    while a delivery is in flight keeps the row. The lease keeps deliveries
    of one document from overtaking each other."""

    __tablename__ = 'knowledge_metadata_updates'

    job_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    requested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False
    )
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default='0', nullable=False)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    lease_token: Mapped[str | None] = mapped_column(String(36), nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class DocumentRelease(Base):
    """Immutable approval snapshot and durable outbox row for the portal.

    The job foreign key deliberately uses RESTRICT: an issued release must
    never become an orphaned download. The snapshot and frozen event payload
    are the source for delivery and download; the current Job markdown is
    never read by consumers after this row has been created.
    """

    __tablename__ = 'document_releases'
    __table_args__ = (
        # Snapshot inline or offloaded, never neither (see _offloaded_text).
        CheckConstraint(
            'markdown_snapshot IS NOT NULL OR markdown_object_id IS NOT NULL',
            name='ck_document_releases_markdown_present',
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    job_id: Mapped[str] = mapped_column(
        String(36), ForeignKey('jobs.id', ondelete='RESTRICT'), nullable=False, unique=True, index=True
    )
    owner_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False
    )
    # Inline or (S3 backend) a StoredObject; use .markdown_snapshot (see
    # _offloaded_text).
    _markdown_snapshot: Mapped[str | None] = mapped_column('markdown_snapshot', Text, nullable=True)
    markdown_object_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('stored_objects.id'), nullable=True, index=True
    )
    markdown_snapshot = _offloaded_text('_markdown_snapshot', 'markdown_object_id')
    markdown_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    status: Mapped[str] = mapped_column(String(16), default='pending', server_default='pending', nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default='0', nullable=False)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc), nullable=False
    )
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    lease_token: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    # When the change_notification_tick matched this release against the
    # topic subscriptions (app/services/change_feed.py); NULL = still to do.
    # Migration 0063 backfilled every older release as done (no flood).
    subscribers_notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


# Accepted credentials of a technical identity on the MCP surface, see
# TechnicalIdentity.auth_mode.
TECHNICAL_IDENTITY_AUTH_MODES = ('bearer', 'mtls', 'bearer_mtls')


class TechnicalIdentity(Base):
    """A standalone integration's (or external MCP agent's) own credential
    -- Step 5's "technische Identitaet": granted EXACTLY the collections
    listed in `allowed_collections` (default `[]`, i.e. no knowledge access
    at all until an admin explicitly grants some), never a user's or team's
    wider rights. Weave-Tools resolves a caller's bearer token against this
    table (via POST /api/v1/internal/technical-identities/introspect below)
    the same way it resolves a Personal-Token against Weave-API -- see that
    service's app/services/scope.py.

    Same never-store-the-raw-value discipline as ApiToken/Session: only
    sha256(token) lives in `token_hash` (app/services/security.hash_session_
    token, reused here); the plaintext is returned exactly once, at
    creation or rotation time. `token_prefix` (the first characters of the
    raw `wti_...` token) lets the admin list recognize an identity without
    ever re-displaying the full value.

    `revoked_at` (set) is the irreversible, audited hard-stop -- once set it
    is never cleared. `enabled` is the reversible admin on/off toggle for
    day-to-day use (e.g. temporarily pausing an integration without losing
    its token/grants). Both are checked wherever a credential is verified:
    a revoked OR disabled OR expired identity must introspect as inactive.

    `auth_mode` (migration 0075) says what the caller must present on the
    MCP surface: 'bearer' (the token alone, the behaviour before 0075 and
    the default for every existing row), 'mtls' (only the client
    certificate in `client_certificate_id`; the token is still minted but
    never accepted) or 'bearer_mtls' (both). Weave-Tools forwards the
    fingerprint of the certificate an edge proxy verified; the matching
    happens in the introspection endpoint.
    """

    __tablename__ = 'technical_identities'
    __table_args__ = (
        _one_of('technical_identities', 'auth_mode', TECHNICAL_IDENTITY_AUTH_MODES),
        CheckConstraint(
            "auth_mode = 'bearer' OR client_certificate_id IS NOT NULL",
            name='ck_technical_identities_client_certificate',
        ),
        CheckConstraint(
            'rate_limit_per_minute BETWEEN 1 AND 6000', name='ck_technical_identities_rate_limit_per_minute'
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Collection slugs this identity may read -- default [] means NO
    # knowledge access at all (Step 5: "neue Integrationen bekommen KEINEN
    # Wissenszugriff, bis Sammlungen freigegeben werden"). Narrowing-only
    # semantics against a caller-supplied `collection` parameter are already
    # enforced generically by Weave-Tools' scope intersection -- nothing
    # here needs to re-check that.
    allowed_collections: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    # Bots this identity may chat with (managed or Runtime YAML ids) and the
    # APIs it may use (schemas.technical_identities.IdentityScope), both
    # migration 0081. The defaults are what an identity could do before:
    # search only.
    allowed_bots: Mapped[list[str]] = mapped_column(JSON, default=list, server_default='[]', nullable=False)
    scopes: Mapped[list[str]] = mapped_column(
        JSON, default=lambda: ['search'], server_default='["search"]', nullable=False
    )
    # Migration 0083, all three for Weave-API only: values its /v1/search uses
    # for fields the caller does not send (schemas.technical_identities.
    # SearchDefaults, {} = none), the identity's own rate limit (NULL = the
    # gateway's general one), and whether questions without hits may be stored.
    search_defaults: Mapped[dict] = mapped_column(JSON, default=dict, server_default='{}', nullable=False)
    rate_limit_per_minute: Mapped[int | None] = mapped_column(Integer, nullable=True)
    log_search_questions: Mapped[bool] = mapped_column(Boolean, default=False, server_default='0', nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default='1', nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    token_prefix: Mapped[str] = mapped_column(String(12), nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Touched at most once/60s by the introspection endpoint, same bound as
    # ApiToken.last_used_at.
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    auth_mode: Mapped[str] = mapped_column(String(16), default='bearer', server_default='bearer', nullable=False)
    # RESTRICT: a certificate still selected by a connection cannot be
    # deleted (the admin API answers 409 first).
    client_certificate_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey('client_certificates.id', ondelete='RESTRICT', name='fk_technical_identities_client_certificate_id'),
        nullable=True,
        index=True,
    )
    created_by: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
        nullable=False,
    )

    client_certificate: Mapped['ClientCertificate | None'] = relationship(lazy='joined')


class ClientCertificate(Base):
    """Centrally managed client certificate for mTLS on the MCP surface
    (migration 0075). Only the PUBLIC certificate is stored -- the private
    key stays with the external client; the admin API rejects any PEM that
    contains one. `fingerprint_sha256` (lowercase hex SHA-256 over the DER)
    is what Weave-Tools computes from the certificate an edge proxy
    verified, and what the introspection endpoint matches against. The
    certificate itself is immutable; replacing it means a new entry.
    """

    __tablename__ = 'client_certificates'

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    certificate_pem: Mapped[str] = mapped_column(Text, nullable=False)
    fingerprint_sha256: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    subject: Mapped[str] = mapped_column(String(1024), nullable=False)
    issuer: Mapped[str] = mapped_column(String(1024), nullable=False)
    serial_number: Mapped[str] = mapped_column(String(64), nullable=False)
    not_before: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    not_after: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_by: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
        nullable=False,
    )


class TechnicalIdentityAudit(Base):
    """Audit trail for TechnicalIdentity administration and
    introspection, per Step 5's "Administration, Tokenausgabe, Ablauf,
    Widerruf und Audit-Logging". One row per create/rotate/revoke/update;
    DENIED introspection attempts share one row per identity, reasons and
    hour, with `count` and `last_seen_at` in `details` (a successful
    introspection is not audited -- that would be one row per tool call; see
    TechnicalIdentity.last_used_at for "was this identity used recently").

    SET NULL on the identity FK (mirrors WebhookDelivery.connection_id):
    the audit trail is a log and must outlive the identity row it is about,
    same reasoning throughout this module. `details` is JSON and must never
    contain the raw token or any other secret -- only descriptive fields
    (e.g. which collections changed).
    """

    __tablename__ = 'technical_identity_audit'

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    identity_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('technical_identities.id', ondelete='SET NULL'), nullable=True, index=True
    )
    # 'created' | 'rotated' | 'revoked' | 'updated' | 'introspected_denied'
    # | 'certificate_created' | 'certificate_deleted' (identity_id NULL)
    event: Mapped[str] = mapped_column(String(32), nullable=False)
    actor: Mapped[str | None] = mapped_column(String(255), nullable=True)
    details: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now(), nullable=False, index=True
    )


class BackupRunKind(str, enum.Enum):
    EXPORT = 'export'
    IMPORT = 'import'


class BackupRunStatus(str, enum.Enum):
    QUEUED = 'queued'
    RUNNING = 'running'
    FINISHED = 'finished'
    FAILED = 'failed'


class BackupRun(Base):
    """One disaster-recovery export or import execution (see
    app/services/backup.py).

    Mirrors ImportRun's progress-tracking shape (id/status/started_at/
    finished_at) for the same reason: a long-running operation with no
    Celery worker guaranteed to run locally, driven instead by an in-process
    background thread that opens its own SessionLocal() and writes progress
    here as it goes. Only one run may be active (queued/running) at a time
    -- enforced by the API layer, not a DB constraint.

    This table is itself excluded from every export/import cycle (see
    app/services/backup.EXCLUDED_TABLES): a backup must not contain a record
    of the run that produced it, and importing one archive must not
    resurrect another archive's run history.
    """

    __tablename__ = 'backup_runs'
    __table_args__ = (
        _one_of('backup_runs', 'kind', [member.name for member in BackupRunKind]),
        _one_of('backup_runs', 'status', [member.name for member in BackupRunStatus]),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    kind: Mapped[BackupRunKind] = mapped_column(
        Enum(BackupRunKind, name='backup_run_kind', native_enum=False, validate_strings=True, length=16), nullable=False
    )
    status: Mapped[BackupRunStatus] = mapped_column(
        Enum(BackupRunStatus, name='backup_run_status', native_enum=False, validate_strings=True, length=16),
        default=BackupRunStatus.QUEUED,
        server_default=BackupRunStatus.QUEUED.name,
        nullable=False,
        index=True,
    )
    file_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    size_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # {'table': str, 'rows_done': int, 'tables_done': int, 'tables_total': int}
    # snapshot, overwritten as the run progresses -- polled by the admin UI.
    progress: Mapped[dict] = mapped_column(JSON, default=dict, server_default=sql_text("'{}'"), nullable=False)
    # Final report once the run finishes or fails -- shape documented on
    # app/services/backup.py's export_backup/import_backup return values.
    report: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
        onupdate=lambda: datetime.now(timezone.utc),
        nullable=False,
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)


class ReingestRunStatus(str, enum.Enum):
    RUNNING = 'running'
    CANCELLING = 'cancelling'
    FINISHED = 'finished'
    FAILED = 'failed'
    CANCELLED = 'cancelled'


REINGEST_ACTIVE_STATUSES = (ReingestRunStatus.RUNNING, ReingestRunStatus.CANCELLING)


class ReingestRun(Base):
    """One admin re-ingest of every document and connection (see
    app/services/reingest.py): re-converts with the current pipeline and,
    when the admin chose so, releases again what was released before.

    The work list lives in ReingestItem rows; the run is advanced in small
    lease-guarded steps by the worker (task `reingest_advance`, nudged when a
    re-ingested job or import run finishes, plus the publication tick as a
    safety net), so it survives worker restarts and the Celery time limit.
    Only one run may be active at a time -- enforced by the API under an
    advisory lock. Excluded from backups like backup_runs.
    """

    __tablename__ = 'reingest_runs'
    __table_args__ = (_one_of('reingest_runs', 'status', [member.name for member in ReingestRunStatus]),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    status: Mapped[ReingestRunStatus] = mapped_column(
        Enum(ReingestRunStatus, name='reingest_run_status', native_enum=False, validate_strings=True, length=16),
        default=ReingestRunStatus.RUNNING,
        server_default=ReingestRunStatus.RUNNING.name,
        nullable=False,
        index=True,
    )
    # The admin's decision: include_documents, include_connections,
    # rerelease, accept_quality_warnings, include_edited.
    options: Mapped[dict] = mapped_column(JSON, default=dict, server_default=sql_text("'{}'"), nullable=False)
    # Final counts by item status/result, written when the run ends.
    summary: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True
    )
    lease_token: Mapped[str | None] = mapped_column(String(36), nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
        onupdate=lambda: datetime.now(timezone.utc),
        nullable=False,
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ReingestItem(Base):
    """One document (chain head) or connection (ImportSync) of a re-ingest
    run. status: pending -> queued -> done | failed, or skipped (with the
    reason in `result`). `carry` keeps what process_job drops at its claim
    (review decision, original upload time, webhook connection) until the
    item is finalized."""

    __tablename__ = 'reingest_items'

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(
        String(36), ForeignKey('reingest_runs.id', ondelete='CASCADE'), nullable=False, index=True
    )
    kind: Mapped[str] = mapped_column(String(16), nullable=False)  # document | connection
    # document: rerelease (new version) | reprocess (in place); connection: reimport
    action: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(16), default='pending', server_default='pending', nullable=False, index=True)
    result: Mapped[str | None] = mapped_column(String(32), nullable=True)
    message: Mapped[str | None] = mapped_column(Text, nullable=True)
    label: Mapped[str | None] = mapped_column(String(255), nullable=True)
    job_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('jobs.id', ondelete='SET NULL'), nullable=True, index=True
    )
    new_job_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('jobs.id', ondelete='SET NULL'), nullable=True, index=True
    )
    sync_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('import_syncs.id', ondelete='SET NULL'), nullable=True
    )
    import_run_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('import_runs.id', ondelete='SET NULL'), nullable=True
    )
    carry: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
        onupdate=lambda: datetime.now(timezone.utc),
        nullable=False,
    )


class ReviewTaskKind(str, enum.Enum):
    KNOWLEDGE_GAP = 'knowledge_gap'
    ANSWER_FEEDBACK = 'answer_feedback'
    REVIEW_DUE = 'review_due'
    CONTRADICTION = 'contradiction'


class ReviewTaskStatus(str, enum.Enum):
    OPEN = 'open'
    IN_PROGRESS = 'in_progress'
    DONE = 'done'
    DISMISSED = 'dismissed'


REVIEW_TASK_ACTIVE_STATUSES = (ReviewTaskStatus.OPEN.value, ReviewTaskStatus.IN_PROGRESS.value)
REVIEW_TASK_CLOSED_STATUSES = (ReviewTaskStatus.DONE.value, ReviewTaskStatus.DISMISSED.value)


class ReviewTask(Base):
    """A 'Prüfaufgabe' for the knowledge owners of one space (owners and
    members of the collection, plus admins -- app/api/review_tasks.py).

    Created and updated only by app/services/quality_tasks.py, the single
    writer for every kind: knowledge gaps and answer feedback from the chat
    (POST /api/v1/quality/signals), and -- reusing `ensure_task` there --
    due reviews and possible contradictions. `kind`/`status` are plain
    strings (ReviewTaskKind/ReviewTaskStatus values), like
    DocumentRelease.status, so a later kind needs no migration.

    `cluster_key` deduplicates: at most one *active* (open/in_progress) task
    per (collection_id, kind, cluster_key). Enforced in code, not by a
    unique index, because closed tasks with the same key must coexist -- a
    done/dismissed task is never reopened, a new matching signal opens a new
    task. `details` is kind-specific JSON (see quality_tasks.py) and always
    recomputed from the linked QualitySignal rows, never patched in place.
    """

    __tablename__ = 'review_tasks'
    __table_args__ = (
        Index('ix_review_tasks_collection_status', 'collection_id', 'status'),
        Index('ix_review_tasks_kind', 'kind'),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    collection_id: Mapped[str] = mapped_column(
        String(36), ForeignKey('collections.id', ondelete='CASCADE'), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), default=ReviewTaskStatus.OPEN.value, server_default='open', nullable=False
    )
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    cluster_key: Mapped[str] = mapped_column(String(255), nullable=False)
    # The document concerned (a specific version) and, for contradictions,
    # the other document. SET NULL: a task outlives a deleted version.
    job_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('jobs.id', ondelete='SET NULL'), nullable=True, index=True
    )
    related_job_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('jobs.id', ondelete='SET NULL'), nullable=True, index=True
    )
    details: Mapped[dict] = mapped_column(JSON, default=dict, server_default=sql_text("'{}'"), nullable=False)
    occurrence_count: Mapped[int] = mapped_column(Integer, default=1, server_default='1', nullable=False)
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False
    )
    assignee_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True
    )
    resolved_by_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('users.id', ondelete='SET NULL'), nullable=True
    )
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolution_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
        onupdate=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    collection: Mapped[Collection] = relationship(foreign_keys=[collection_id])
    job: Mapped[Job | None] = relationship(foreign_keys=[job_id])
    related_job: Mapped[Job | None] = relationship(foreign_keys=[related_job_id])
    assignee: Mapped[User | None] = relationship(foreign_keys=[assignee_id])


class QualitySignal(Base):
    """One anonymous quality signal (chat feedback, unanswered question,
    possible contradiction) attributed to one target -- a collection, or a
    document of it. Never carries a chat user's identity.

    `signal_key` is the sender's idempotency key (e.g. Weave-API's
    `feedback:<uuid>`), suffixed internally with `|<job_id>` or
    `|<collection_id>` when one signal is attributed to several targets
    (app/services/quality_tasks.py), so a resent or updated signal upserts
    exactly the same rows. `retracted` rows stay for history but count
    nowhere. `task_id` links the row to the ReviewTask it feeds, if any.
    """

    __tablename__ = 'quality_signals'

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    signal_key: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    kind: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    rating: Mapped[str | None] = mapped_column(String(16), nullable=True)
    collection_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('collections.id', ondelete='CASCADE'), nullable=True, index=True
    )
    job_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('jobs.id', ondelete='SET NULL'), nullable=True, index=True
    )
    task_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('review_tasks.id', ondelete='SET NULL'), nullable=True, index=True
    )
    payload: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    retracted: Mapped[bool] = mapped_column(Boolean, default=False, server_default='0', nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
        onupdate=lambda: datetime.now(timezone.utc),
        nullable=False,
    )


class TopicSubscription(Base):
    """A user's 'Thema abonnieren': a knowledge space and/or keywords whose
    released new versions should show up in the user's change feed
    (/api/v1/portal/changes). At least one of `collection_id`/`query` is
    set (checked by the API). `query` is matched with the gap clustering's
    normaliser minus change-question filler words
    (app/services/change_feed.query_terms); every keyword must occur. Matching is done by the change_notification_tick
    (app/services/change_feed.py), which also re-checks read access."""

    __tablename__ = 'topic_subscriptions'

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True
    )
    collection_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('collections.id', ondelete='CASCADE'), nullable=True, index=True
    )
    query: Mapped[str | None] = mapped_column(String(200), nullable=True)
    label: Mapped[str] = mapped_column(String(120), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now(), nullable=False
    )

    collection: Mapped[Collection | None] = relationship(foreign_keys=[collection_id])


class ChangeNotification(Base):
    """One entry of a user's change feed: a released new version (`new`) or
    update (`updated`, `previous_job_id` = the version released before) that
    matched one of the user's TopicSubscriptions. `summary` holds the
    document_diff stats and up to 10 German summary lines; at most one row
    per (subscription, job)."""

    __tablename__ = 'change_notifications'
    __table_args__ = (
        UniqueConstraint('subscription_id', 'job_id', name='uq_change_notifications_subscription_job'),
        Index('ix_change_notifications_user_read', 'user_id', 'read_at'),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id: Mapped[str] = mapped_column(String(36), ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    subscription_id: Mapped[str] = mapped_column(
        String(36), ForeignKey('topic_subscriptions.id', ondelete='CASCADE'), nullable=False, index=True
    )
    job_id: Mapped[str] = mapped_column(
        String(36), ForeignKey('jobs.id', ondelete='CASCADE'), nullable=False, index=True
    )
    previous_job_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('jobs.id', ondelete='SET NULL'), nullable=True
    )
    collection_id: Mapped[str] = mapped_column(
        String(36), ForeignKey('collections.id', ondelete='CASCADE'), nullable=False, index=True
    )
    change_type: Mapped[str] = mapped_column(String(16), nullable=False)
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    summary: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    matched_terms: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now(), nullable=False
    )

    subscription: Mapped[TopicSubscription] = relationship(foreign_keys=[subscription_id])
    collection: Mapped[Collection] = relationship(foreign_keys=[collection_id])


class GlossaryEntryStatus(str, enum.Enum):
    PROPOSED = 'proposed'
    APPROVED = 'approved'
    REJECTED = 'rejected'


class GlossaryEntry(Base):
    """One abbreviation of the customer glossary in the source catalog
    (Wissensbereiche › Quellenkatalog › Glossar). The installation is the
    customer, so the glossary is installation-wide. Any portal user may
    propose an entry; admins (the people responsible for the source catalog)
    review, edit and delete. Only `approved` entries are listed for everyone,
    selectable by a knowledge space and sent to the bot.

    `term` has no unique constraint: one abbreviation may carry several
    approved meanings. app/api/glossary.py blocks exact duplicates (same term
    case-insensitively and same meaning) among non-rejected entries."""

    __tablename__ = 'glossary_entries'
    __table_args__ = (
        _one_of('glossary_entries', 'status', [member.value for member in GlossaryEntryStatus]),
        Index('ix_glossary_entries_status', 'status'),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    term: Mapped[str] = mapped_column(String(64), nullable=False)
    meaning: Mapped[str] = mapped_column(Text, nullable=False)
    note: Mapped[str] = mapped_column(Text, default='', server_default='', nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), default=GlossaryEntryStatus.PROPOSED.value, server_default='proposed', nullable=False
    )
    proposed_by_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True
    )
    reviewed_by_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('users.id', ondelete='SET NULL'), nullable=True
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
        nullable=False,
    )

    proposed_by: Mapped[User | None] = relationship(foreign_keys=[proposed_by_id])


class CollectionGlossarySelection(Base):
    """A glossary entry a knowledge space (collection) uses, chosen by the
    space's owner. `override_meaning` NULL means the catalog meaning applies;
    a value is the space's own meaning and takes precedence for this space.
    Deleting the entry or the space removes the selection (CASCADE); a
    rejected entry is deselected by app/api/glossary.py, and only approved
    entries are ever effective."""

    __tablename__ = 'collection_glossary_selections'
    __table_args__ = (
        UniqueConstraint('collection_id', 'entry_id', name='uq_collection_glossary_selections_collection_entry'),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    collection_id: Mapped[str] = mapped_column(
        String(36), ForeignKey('collections.id', ondelete='CASCADE'), nullable=False
    )
    entry_id: Mapped[str] = mapped_column(
        String(36), ForeignKey('glossary_entries.id', ondelete='CASCADE'), nullable=False, index=True
    )
    override_meaning: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_by_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey('users.id', ondelete='SET NULL'), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
        nullable=False,
    )

    entry: Mapped[GlossaryEntry] = relationship(foreign_keys=[entry_id])


OFFLOADED_TEXT.update({
    Job: (('_result_markdown', 'result_markdown_object_id', 'result_markdown'),),
    JobMarkdownVersion: (('_content', 'content_object_id', 'content'),),
    DocumentRelease: (('_markdown_snapshot', 'markdown_object_id', 'markdown_snapshot'),),
})
