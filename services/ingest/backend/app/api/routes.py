import logging
import re
import threading
import uuid
from datetime import date, datetime, time, timezone
from pathlib import Path
import tempfile
from time import monotonic
import zipfile
from urllib.parse import unquote

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import JSONResponse, PlainTextResponse, Response, StreamingResponse
from redis import Redis
from sqlalchemy import and_, false, func, or_, select, text
from sqlalchemy.orm import Session, aliased, defer, selectinload

from app.api.deps import (
    get_current_user,
    identity_is_current,
    require_admin,
    require_knowledge_registry_reader,
    require_service_caller,
)
from app.api.http_utils import (  # noqa: F401 -- _content_disposition re-exported for app.api.portal
    EXPORT_SPOOL_BYTES,
    EXPORTS_PER_MINUTE,
    _content_disposition,
    stream_spooled_file,
)
from app.api.managed_bots import _runtime_bots
from app.core.config import settings
from app.database.session import get_db
from app.models.models import (
    BenchmarkRun,
    BotGrant,
    BotRole,
    BotTombstone,
    Collection,
    CollectionGrant,
    CollectionRole,
    CollectionSlugTombstone,
    CollectionVisibility,
    DocumentRelease,
    ImportRun,
    ImportRunStatus,
    Job,
    KnowledgeWithdrawal,
    JobArtifact,
    JobStatus,
    ManagedBot,
    Tag,
    Team,
    TechnicalIdentity,
    User,
    UserRole,
    user_teams,
    VlConnection,
    WebhookConnection,
    inherited_tags,
    normalize_tags,
)
from app.schemas.jobs import (
    ContainerState,
    CollectionCreateRequest,
    CollectionGrantInput,
    CollectionGrantResponse,
    CollectionListResponse,
    CollectionRegistryEntry,
    CollectionRegistryResponse,
    CollectionResponse,
    CollectionStartRequest,
    CollectionStartResponse,
    CollectionTeamRef,
    CollectionUpdateRequest,
    DashboardStatsResponse,
    DirectoryTeamEntry,
    DirectoryTeamsResponse,
    DirectoryUserEntry,
    DirectoryUsersResponse,
    FolderActionResponse,
    JobCollectionEntry,
    JobCollectionResponse,
    JobVersionEntry,
    JobVersionsResponse,
    JobListResponse,
    JobOwner,
    JobRestartRequest,
    JobResponse,
    JobSaveRequest,
    JobSaveResponse,
    JobSearchResponse,
    OwnedCollectionsResponse,
    PaddleCapabilitiesResponse,
    PaddleSettingsResponse,
    PaddleSettingsUpdate,
    PaddleStatusResponse,
    RuntimeCapabilityInfo,
    UploadResponse,
)
from app.schemas.import_ import JobArtifactListResponse, JobArtifactResponse
from app.services.benchmark_runs import delete_runs_for_document
from app.services.document_freshness import newer_release_exists, newer_version_exists, withdrawn_exists
from app.services.collection_access import (
    collection_role,
    user_team_roles,
    member_collection_filter,
    owns_any_collection,
    registry_acl,
    role_at_least,
)
from app.services.paddle_service import (
    effective_pipeline_profile_id,
    get_paddle_capabilities,
    get_paddle_settings,
    get_paddle_status,
    resolve_profile_selection,
    update_paddle_settings,
)
from app.services.markdown_edit import record_markdown_version
from app.services.security import DUMMY_PASSWORD_HASH, enforce_rate_limit, hash_password, verify_password
from app.services import job_attempts, object_store, transcript_refine
from app.services.storage import inspect_upload
from app.services.technical_identity import identity_names, technical_grant
from app.workers import publication_tasks
from app.workers.celery_app import celery_app
from app.workers.tasks import active_running_job_ids, enqueue_process_job, lost_running_job_filter, process_job, redispatch_job

logger = logging.getLogger(__name__)

router = APIRouter(prefix='/api/v1')
knowledge_router = APIRouter(prefix='/api/v1')

UPLOAD_MODE_VALUES = {'single', 'collection'}
_JOB_LIST_PAGE_LIMIT_MAX = 500

# Job.result_markdown can be large and most listing/administrative queries
# never read it. Deferring it keeps those queries cheap. (Original bytes are
# not on the row at all: see app/services/object_store.py.)
_JOB_BLOB_DEFER_OPTIONS = (defer(Job._result_markdown),)
# Artifact content types allowed to render inline in the browser; everything
# else (notably SVG, which is never stored as kind='image' anyway) is served
# as an attachment download.
_ARTIFACT_INLINE_CONTENT_TYPES = frozenset({'image/png', 'image/jpeg', 'image/gif', 'image/webp', 'application/pdf'})
_LOWER_PROFILE_RETRY_MAP = {
    'ppocrv6_medium_structurev3': 'ppocrv6_small_structurev3',
    'ppocrv6_small_structurev3': 'ppocrv6_tiny_structurev3',
    'ppocrv6_medium': 'ppocrv6_tiny',
    'ppocrv6_small': 'ppocrv6_tiny',
}


def _active_process_job_ids(db: Session) -> set[str]:
    """RUNNING jobs whose worker is still heartbeating (see
    app/workers/tasks.py's active_running_job_ids)."""
    return active_running_job_ids(db)


def _count_active_process_jobs(db: Session) -> int:
    return len(_active_process_job_ids(db))


def _parse_tags(raw_tags: str) -> list[str]:
    # Upload form field and an import run's `tags`: comma or line separated,
    # then normalize_tags (trimmed, lowercased, cut to the column width,
    # deduplicated).
    return normalize_tags(raw_tags.replace('\n', ',').split(','))


def _without_quotes(processing_info: dict | None) -> dict | None:
    if not isinstance(processing_info, dict):
        return processing_info
    info = {key: value for key, value in processing_info.items() if key != 'portal_analysis'}
    execution = info.get('execution')
    quality = execution.get('quality_gate') if isinstance(execution, dict) else None
    if isinstance(quality, dict):
        quality = {key: value for key, value in quality.items() if key not in ('findings', 'issues')}
        info['execution'] = {**execution, 'quality_gate': quality}
    return info


def _job_to_response(job: Job, user: User, owner: JobOwner | None = None) -> JobResponse:
    processing_info = _without_quotes(job.processing_info) if job.password_hash else job.processing_info
    return JobResponse(
        id=job.id,
        original_filename=job.original_filename,
        status=job.status,
        tags=[tag.name for tag in job.tags],
        error_message=job.error_message,
        # Holds quotes from the document (quality findings, the cached
        # analysis) and names of people. A technical identity gets the status
        # here; content only through the routes that need `documents:read`.
        processing_info=processing_info if technical_grant(user) is None else None,
        content_sha256=job.content_sha256,
        document_version=job.document_version,
        previous_job_id=job.previous_job_id,
        benchmark_run_id=job.benchmark_run_id,
        created_at=job.created_at,
        updated_at=job.updated_at,
        owner=owner,
    )


def _load_job_owners(db: Session, jobs: list[Job], user: User) -> dict[str, JobOwner]:
    """Batch-resolve who uploaded each of a set of jobs, keyed by job id, in
    one query per kind of uploader instead of one per job row: the owner,
    or the technical identity of a job that has none. Legacy jobs (neither
    set) are simply absent from the result. A technical identity is told
    only about its own uploads, never who the others are from."""
    technical = technical_grant(user)
    if technical is not None:
        own = JobOwner(id=technical.identity_id, username=technical.name)
        return {job.id: own for job in jobs if job.technical_identity_id == technical.identity_id}
    owner_ids = {job.owner_id for job in jobs if job.owner_id}
    names = {
        owner_id: username
        for owner_id, username in db.execute(select(User.id, User.username).where(User.id.in_(owner_ids))).all()
    } if owner_ids else {}
    names |= identity_names(db, (job.technical_identity_id for job in jobs if not job.owner_id))
    uploaders = {job.id: job.owner_id or job.technical_identity_id for job in jobs}
    return {
        job_id: JobOwner(id=uploader_id, username=names[uploader_id])
        for job_id, uploader_id in uploaders.items() if uploader_id in names
    }


def _collection_control_filter(db: Session, user: User):
    """SQL counterpart of `_can_manage_collection` for non-admins: a
    Collection predicate matching every collection where ``user`` is at
    least a member (ADR 0008). Readers never appear here."""
    return member_collection_filter(db, user)


def _collection_control_job_filter(db: Session, user: User):
    """Return a job predicate for member contributors to shared collections.

    Collection uploads may be owned by another user, while a member of the
    collection (ADR 0008) is still allowed to operate those documents.  Keep this separate from the ordinary owner/team job boundary
    so a reader membership never becomes a write grant.
    """
    collection_id_expr = Job.processing_info['settings']['collection_id'].as_string()
    return Job.id.in_(
        select(Job.id)
        .join(Collection, Collection.id == collection_id_expr)
        .where(_collection_control_filter(db, user))
    )


def _visible_job_filter(user: User, db: Session | None = None):
    """SQL WHERE fragment enforcing row-level job visibility, composed into
    `_apply_job_filters`/`_job_query`/`_job_count` and applied ad hoc to the
    `/folders/*` queries below.

    admin => None (no extra filter, sees everything).
    A job in a knowledge space follows only the space's roles (ADR 0008):
    members and owners see and operate it, readers use it in chat only, and
    whoever loses the grant loses their own uploads there too.
    Any other job => owner_id == user.id, OR owner_id belongs to a user
    whose CURRENT team_id matches user.team_id (only when the caller is on
    a team). Ownerless rows stay admin-only until claimed via POST
    /auth/admin/jobs/claim-ownerless. Without a database session the
    space roles cannot be resolved, so that legacy personal rule applies
    to every job (every current caller passes one).
    """
    if user.role == UserRole.ADMIN:
        return None
    if technical_grant(user) is not None:
        # Its spaces and nothing else; it owns no job outside of them.
        return false() if db is None else _collection_control_job_filter(db, user)
    conditions = [Job.owner_id == user.id]
    if user.team_ids:
        teammate_ids = select(User.id).where(User.team_id.in_(user.team_ids))
        conditions.append(Job.owner_id.in_(teammate_ids))
    if db is None:
        return or_(*conditions)
    collection_id_expr = Job.processing_info['settings']['collection_id'].as_string()
    # Aliased and never correlated: callers may already join `collections`.
    space = aliased(Collection)
    outside_any_collection = ~select(space.id).where(space.id == collection_id_expr).correlate_except(space).exists()
    return or_(and_(outside_any_collection, or_(*conditions)), _collection_control_job_filter(db, user))


def _apply_visible_filter(query, user: User, *, db: Session | None = None):
    # Benchmark-variant children (portal profile comparison, see
    # app/api/portal_benchmark.py) are excluded
    # here for the same reason `_apply_job_filters` excludes them: every
    # browse/aggregate surface built on this helper (/stats,
    # /folders/* download-restart-delete, collections)
    # must never treat them as normal documents -- they bypass the
    # duplicate-409/version-chain logic and are surfaced only via GET
    # /portal/documents/{id}/benchmark, though each stays individually
    # fetchable by id.
    query = query.where(Job.benchmark_run_id.is_(None))
    visible_filter = _visible_job_filter(user, db)
    if visible_filter is not None:
        query = query.where(visible_filter)
    return query


def _owner_visible(db: Session, owner_id: str | None, user: User) -> bool:
    """Same visibility rule as `_visible_job_filter`, evaluated for a single
    already-loaded owner_id (job or collection) rather than as a query
    fragment. Legacy owner_id=None is admin-only.
    """
    if user.role == UserRole.ADMIN:
        return True
    if owner_id is None or technical_grant(user) is not None:
        return False
    if owner_id == user.id:
        return True
    if not user.team_ids:
        return False
    owner_team_id = db.scalar(select(User.team_id).where(User.id == owner_id))
    return owner_team_id in user.team_ids


def _job_visible(db: Session, job: Job, user: User) -> bool:
    """Python counterpart of `_visible_job_filter`: a job in a knowledge
    space needs member rights there, any other job the owner/team rule.
    A portal comparison variant carries no collection of its own, so it is
    exactly as visible as its source document (space roles, chat_only)."""
    if job.benchmark_run_id is not None:
        run = db.get(BenchmarkRun, job.benchmark_run_id)
        if run is not None and run.source_job_id is not None:
            source = db.get(Job, run.source_job_id)
            return source is not None and source.benchmark_run_id is None and _job_visible(db, source, user)
    collection_id = None
    info = job.processing_info if isinstance(job.processing_info, dict) else {}
    settings_info = info.get('settings') if isinstance(info.get('settings'), dict) else {}
    if isinstance(settings_info.get('collection_id'), str):
        collection_id = settings_info['collection_id']
    collection = db.get(Collection, collection_id) if collection_id else None
    if collection is not None:
        return _can_manage_collection(db, collection, user)
    return _owner_visible(db, job.owner_id, user)


def _require_visible(db: Session, job: Job, user: User) -> None:
    """Use 404 to avoid disclosing jobs outside the caller's access."""
    if not _job_visible(db, job, user):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Job not found')


def _can_read_collection(db: Session, collection: Collection, user: User) -> bool:
    return collection_role(db, collection, user) is not None


def _require_visible_collection(db: Session, collection: Collection, user: User) -> None:
    if not _can_read_collection(db, collection, user):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Collection not found')


def _can_manage_collection(db: Session, collection: Collection, user: User) -> bool:
    """Member rights (ADR 0008): upload and operate the space's documents."""
    return role_at_least(collection_role(db, collection, user), CollectionRole.MEMBER)


def _can_own_collection(db: Session, collection: Collection, user: User) -> bool:
    """Owner rights (ADR 0008): settings, sharing and deletion."""
    return role_at_least(collection_role(db, collection, user), CollectionRole.OWNER)


def _can_share_any_collection(db: Session, user: User) -> bool:
    """Gate for the directory endpoints (list_directory_users/
    list_directory_teams): an admin or an owner of at least one collection
    or bot may look somebody up to share it with them; nobody else gets a
    system-wide listing of accounts/teams merely for having an ordinary
    login."""
    if user.role == UserRole.ADMIN or owns_any_collection(db, user):
        return True
    return db.scalar(
        select(BotGrant.id).where(BotGrant.user_id == user.id, BotGrant.role == BotRole.OWNER).limit(1)
    ) is not None


def _require_collection_owner_control(db: Session, collection: Collection, user: User) -> None:
    if not _can_own_collection(db, collection, user):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail='Only a collection owner or an admin can do this')


def _require_collection_control(db: Session, collection: Collection, user: User) -> None:
    """Members of a collection may upload and operate its documents, while
    collection settings remain owner-only."""
    if not _can_manage_collection(db, collection, user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail='Only a collection owner, a member, or an admin can do this'
        )


def _require_unreleased_job(db: Session, job: Job) -> None:
    if db.scalar(select(DocumentRelease.id).where(DocumentRelease.job_id == job.id)) is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail='Job has an issued portal release; a new document version is required',
        )


def _released_job_ids(db: Session, job_ids: list[str]) -> set[str]:
    if not job_ids:
        return set()
    return set(db.scalars(select(DocumentRelease.job_id).where(DocumentRelease.job_id.in_(job_ids))).all())


def _lock_jobs(db: Session, job_ids: list[str]) -> list[Job]:
    """Lock a batch in a stable order before release/mutation guards.

    PostgreSQL serializes a collection start against a release, save, or
    restart touching any of the same jobs. SQLite ignores FOR UPDATE and
    provides its single-writer serialization instead.
    """
    if not job_ids:
        return []
    return db.scalars(
        select(Job)
        .where(Job.id.in_(job_ids))
        .order_by(Job.id)
        .with_for_update()
        .options(*_JOB_BLOB_DEFER_OPTIONS)
    ).all()


_COLLECTION_SLUG_RE = re.compile(r'^[a-z0-9]+(-[a-z0-9]+)*$')


def _slugify(value: str) -> str:
    """Lowercase, non-alphanumeric runs collapsed to single hyphens, leading/
    trailing hyphens stripped -- e.g. 'Kundenservice 2026!' -> 'kundenservice-2026'."""
    return re.sub(r'[^a-z0-9]+', '-', value.strip().lower()).strip('-')


def _unique_collection_slug(db: Session, base: str) -> str:
    """Auto-derive a unique slug from `base` (the collection's name/folder)
    when the caller doesn't supply one explicitly on POST /collections.
    Collisions get a numeric suffix rather than a 409 -- an auto-derived
    value was never something the caller chose and asserted uniqueness over,
    unlike an explicit `slug` (see create_collection). Slugs of deleted
    collections count as taken (see CollectionSlugTombstone)."""
    base_slug = _slugify(base) or 'collection'
    candidate = base_slug
    suffix = 2
    while _collection_slug_taken(db, candidate):
        candidate = f'{base_slug}-{suffix}'
        suffix += 1
    return candidate


_COLLECTION_NAME_TAKEN = 'A knowledge space with this name already exists'


def _visible_collection_name_taken(db: Session, user: User, name: str, exclude_id: str | None = None) -> bool:
    """Whether a knowledge space the caller can see already has this name
    (case-insensitive). Spaces the caller cannot see never count: a 409 for
    them would reveal that a restricted space exists (ADR 0008)."""
    query = select(Collection).where(func.lower(Collection.name) == func.lower(name))
    if exclude_id is not None:
        query = query.where(Collection.id != exclude_id)
    matches = db.scalars(query).all()
    if not matches:
        return False
    team_roles = user_team_roles(db, user)
    return any(_collection_to_response(db, match, user, team_roles=team_roles).role is not None for match in matches)


def _collection_slug_taken(db: Session, slug: str) -> bool:
    return (
        db.scalar(select(Collection.id).where(Collection.slug == slug)) is not None
        or db.get(CollectionSlugTombstone, slug) is not None
    )


def _validated_team_id(db: Session, team_id: str | None) -> str | None:
    """`responsible_team_id`: None/blank clears it, anything else must be an
    existing team (422 otherwise)."""
    cleaned = (team_id or '').strip()
    if not cleaned:
        return None
    if db.get(Team, cleaned) is None:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=f'Unknown team: {cleaned}')
    return cleaned


def _validated_grants(db: Session, grants: list[CollectionGrantInput]) -> list[CollectionGrantInput]:
    """422 on unknown users/teams and on one subject named twice with
    different roles; exact duplicates collapse."""
    by_subject: dict[tuple[str, str], CollectionGrantInput] = {}
    for grant in grants:
        key = ('user', grant.user_id) if grant.user_id is not None else ('team', grant.team_id)
        previous = by_subject.get(key)
        if previous is not None and previous.role != grant.role:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=f'Conflicting roles for {key[0]} {key[1]}'
            )
        by_subject[key] = grant
    user_ids = [subject for kind, subject in by_subject if kind == 'user']
    team_ids = [subject for kind, subject in by_subject if kind == 'team']
    known_users = set(db.scalars(select(User.id).where(User.id.in_(user_ids))).all()) if user_ids else set()
    known_teams = set(db.scalars(select(Team.id).where(Team.id.in_(team_ids))).all()) if team_ids else set()
    unknown = [user_id for user_id in user_ids if user_id not in known_users]
    unknown += [team_id for team_id in team_ids if team_id not in known_teams]
    if unknown:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=f"Unknown user or team id(s): {', '.join(unknown)}"
        )
    return list(by_subject.values())


def _replace_grants(collection: Collection, grants: list[CollectionGrantInput]) -> None:
    """Replace the access list in place. A subject that stays keeps its row
    and only changes its role -- deleting and re-inserting it would trip
    the unique constraint, since the unit of work inserts before it
    deletes."""
    wanted = {(grant.user_id, grant.team_id): grant.role for grant in grants}
    for existing in list(collection.grants):
        key = (existing.user_id, existing.team_id)
        if key in wanted:
            existing.role = wanted.pop(key)
        else:
            collection.grants.remove(existing)
    for (user_id, team_id), role in wanted.items():
        collection.grants.append(CollectionGrant(user_id=user_id, team_id=team_id, role=role))


_ROLE_ORDER = {CollectionRole.OWNER: 0, CollectionRole.MEMBER: 1, CollectionRole.READER: 2}


def _grant_responses(collection: Collection, role: CollectionRole | None) -> list[CollectionGrantResponse]:
    """Owners first, then members and readers; persons before teams.

    The full list only for members and owners; a reader -- also
    any user of a public space -- sees just the owners as contacts."""
    items = []
    visible = collection.grants if role_at_least(role, CollectionRole.MEMBER) else [
        grant for grant in collection.grants if grant.role == CollectionRole.OWNER
    ]
    for grant in visible:
        if grant.user is not None:
            items.append(CollectionGrantResponse(
                user_id=grant.user_id, role=grant.role, name=grant.user.username,
                team=grant.user.team.name if grant.user.team else None, is_active=grant.user.is_active,
            ))
        elif grant.team is not None:
            items.append(CollectionGrantResponse(team_id=grant.team_id, role=grant.role, name=grant.team.name))
    return sorted(items, key=lambda item: (_ROLE_ORDER[item.role], item.team_id is not None, item.name.lower()))


def _collection_to_response(
    db: Session,
    collection: Collection,
    user: User,
    *,
    job_ids: list[str] | None = None,
    team_roles: dict[str, CollectionRole] | None = None,
) -> CollectionResponse:
    role = collection_role(db, collection, user, team_roles=team_roles)
    # A technical identity is an outside system: it learns nothing about the
    # people and teams behind a space, and may upload only with that scope.
    technical = technical_grant(user)
    return CollectionResponse(
        collection_id=collection.id,
        can_manage=role_at_least(role, CollectionRole.OWNER),
        can_upload=role_at_least(role, CollectionRole.MEMBER)
        and (technical is None or 'documents:write' in technical.scopes),
        role=role,
        slug=collection.slug,
        name=collection.name,
        description=collection.description,
        visibility=collection.visibility,
        grants=_grant_responses(collection, role) if technical is None else [],
        created_by=JobOwner(id=collection.created_by.id, username=collection.created_by.username)
        if collection.created_by and technical is None else None,
        responsible_team=CollectionTeamRef(id=collection.responsible_team.id, name=collection.responsible_team.name)
        if collection.responsible_team and technical is None else None,
        email=collection.email if technical is None else '',
        department=collection.department if technical is None else '',
        folder=collection.folder,
        subfolder=collection.subfolder,
        job_ids=job_ids or [],
        review_interval_days=collection.review_interval_days,
        memory_cards_enabled=collection.memory_cards_enabled,
        chat_only=collection.chat_only,
        classification=collection.classification,
    )


def _apply_job_filters(
    query,
    q: str | None = None,
    tag: str | None = None,
    from_date: date | None = None,
    to_date: date | None = None,
    status_filter: JobStatus | None = None,
    visible_filter=None,
):
    # Benchmark-variant children (portal profile comparison, see
    # app/api/portal_benchmark.py) are excluded
    # from every normal job listing by construction -- both GET /jobs
    # (_job_query) and GET /search's total (_job_count) go through this
    # helper. They remain individually fetchable by id (GET /jobs/{id},
    # /preview, /download, /export.json) and are surfaced instead via
    # GET /portal/documents/{id}/benchmark.
    query = query.where(Job.benchmark_run_id.is_(None))

    if q:
        pattern = f'%{q.strip().lower()}%'
        query = query.where(func.lower(Job.original_filename).like(pattern))

    if tag:
        normalized_tag = tag.strip().lower()
        if normalized_tag:
            query = query.join(Job.tags).where(func.lower(Tag.name) == normalized_tag)

    if from_date:
        query = query.where(Job.created_at >= datetime.combine(from_date, time.min, tzinfo=timezone.utc))
    if to_date:
        query = query.where(Job.created_at <= datetime.combine(to_date, time.max, tzinfo=timezone.utc))
    if status_filter:
        query = query.where(Job.status == status_filter)
    if visible_filter is not None:
        query = query.where(visible_filter)

    return query


def _job_query(
    db: Session,
    user: User,
    q: str | None = None,
    tag: str | None = None,
    from_date: date | None = None,
    to_date: date | None = None,
    status_filter: JobStatus | None = None,
    limit: int | None = None,
    offset: int | None = None,
) -> list[Job]:
    query = _apply_job_filters(
        select(Job).order_by(Job.created_at.desc()).options(*_JOB_BLOB_DEFER_OPTIONS),
        q=q, tag=tag, from_date=from_date, to_date=to_date, status_filter=status_filter,
        visible_filter=_visible_job_filter(user, db),
    )

    # Absent limit/offset (the default) preserves the historical unbounded
    # behavior so existing frontend callers are unaffected.
    if offset is not None:
        query = query.offset(offset)
    if limit is not None:
        query = query.limit(limit)

    jobs = db.scalars(query).unique().all()
    return jobs


def _job_count(
    db: Session,
    user: User,
    q: str | None = None,
    tag: str | None = None,
    from_date: date | None = None,
    to_date: date | None = None,
    status_filter: JobStatus | None = None,
) -> int:
    query = _apply_job_filters(
        select(func.count(Job.id.distinct())),
        q=q, tag=tag, from_date=from_date, to_date=to_date, status_filter=status_filter,
        visible_filter=_visible_job_filter(user, db),
    )
    return db.scalar(query) or 0


DOCUMENT_PASSWORD_HEADER = 'X-Document-Password'


def document_password(
    password: str | None = None,
    header_password: str | None = Header(default=None, alias=DOCUMENT_PASSWORD_HEADER),
) -> str | None:
    """The document password of a request: the `X-Document-Password` header
    (percent-encoded UTF-8, since header values cannot carry arbitrary
    text) wins over the legacy `?password=` query parameter, which keeps
    working for existing API clients but lands in access logs."""
    if header_password is not None:
        return unquote(header_password)
    return password


def _check_job_password(job: Job, password: str | None) -> None:
    """Verify a job password, if the job is protected.

    Same discipline as the login path in app/api/auth.py: one bcrypt
    verification is always performed and every failure mode gets the same
    generic 401, so neither the response time nor the message reveals whether
    a given job carries a password at all.
    """
    password_hash = job.password_hash or DUMMY_PASSWORD_HASH
    password_ok = verify_password(password or '', password_hash)

    if not job.password_hash:
        return

    if not password or not password_ok:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='Invalid password')


def _is_import_page_job(job: Job) -> bool:
    """True for jobs that ARE an imported Confluence page (settings.mode ==
    'import'). Restarting one would wipe result_markdown -- the converted
    page, unrecoverable short of re-running the whole import -- and feed the
    stored export_view HTML into the OCR pipeline. 'import_attachment'
    children deliberately do NOT match: re-OCRing their stored bytes through
    the untouched pipeline is legitimate."""
    info = job.processing_info if isinstance(job.processing_info, dict) else {}
    settings_info = info.get('settings') if isinstance(info.get('settings'), dict) else {}
    return settings_info.get('mode') == 'import'


def _reject_benchmark_child_job(job: Job) -> None:
    """Benchmark-variant children (Job.benchmark_run_id set: the hidden
    variant jobs of a portal profile comparison, app/api/portal_benchmark.py)
    are only replaced or removed through the comparison itself -- starting a
    new comparison deletes the unadopted run and adopting deletes the other
    variants (both behind portal_benchmark.py's _require_control); deleting
    the document deletes its runs (app/services/benchmark_runs.py). There is
    no per-variant cancel or restart. The general
    job endpoints below instead apply ordinary owner/teammate *visibility*
    (see _require_visible) -- without this guard, anyone who can only
    *see* the compared document (read != control, same distinction
    portal_benchmark.py draws) could delete or restart one of its variant jobs out
    from under the run owner via the pre-existing single-job endpoints,
    silently corrupting a run they don't control. Applies regardless of
    caller, including the run owner/admin themselves -- they still go
    through the benchmark endpoint so the run's job set stays consistent."""
    if job.benchmark_run_id is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail='This job is part of a benchmark run; manage it via the benchmark.',
        )


def _base_processing_info(
    mode: str,
    email: str,
    department: str | None,
    profile_id: str | None = None,
    collection_id: str | None = None,
    folder: str | None = None,
    subfolder: str | None = None,
) -> dict:
    payload: dict[str, object] = {
        'settings': {
            'mode': mode,
            'email': email,
            'department': department,
            'profile_id': profile_id,
            'collection_id': collection_id,
            'folder': folder,
            'subfolder': subfolder,
        }
    }
    return payload


def _sanitize_storage_path(value: str) -> str:
    cleaned_parts: list[str] = []
    for raw_part in value.replace('\\', '/').split('/'):
        part = raw_part.strip()
        if not part:
            continue
        if part in {'.', '..'}:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail='Invalid folder name')
        if any(character in part for character in ('\0',)):
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail='Invalid folder name')
        cleaned_parts.append(part)
    return '/'.join(cleaned_parts)


def _storage_folder(
    job_id: str,
    folder: str = '',
    subfolder: str = '',
) -> str:
    parts: list[str] = []
    folder_path = '/'.join(filter(None, [_sanitize_storage_path(folder), _sanitize_storage_path(subfolder)]))
    if folder_path:
        parts.extend(folder_path.split('/'))
    else:
        parts.append('inbox')
    parts.append(job_id)
    return '/'.join(parts)


def _job_folder_path(job: Job) -> str:
    return _folder_path_from_info(job.processing_info)


def _folder_path_from_info(processing_info: object) -> str:
    """`_job_folder_path` on a bare `processing_info` value, so folder
    actions can match folders without loading whole Job rows."""
    info = processing_info if isinstance(processing_info, dict) else {}
    settings_info = info.get('settings') if isinstance(info.get('settings'), dict) else {}
    folder = settings_info.get('folder') if isinstance(settings_info.get('folder'), str) else ''
    subfolder = settings_info.get('subfolder') if isinstance(settings_info.get('subfolder'), str) else ''
    joined = '/'.join(filter(None, [_sanitize_storage_path(folder), _sanitize_storage_path(subfolder)]))
    if joined:
        return joined

    storage_folder = settings_info.get('storage_folder') if isinstance(settings_info.get('storage_folder'), str) else ''
    if not storage_folder:
        return 'inbox'
    parts = [part for part in storage_folder.split('/') if part]
    if len(parts) <= 1:
        return 'inbox'
    return '/'.join(parts[:-1])


_FOLDER_JOB_LOAD_CHUNK = 1000


def _folder_job_ids(db: Session, candidates, normalized: str) -> list[str]:
    return [
        job_id
        for job_id, info in db.execute(candidates).all()
        if (fp := _folder_path_from_info(info)) == normalized or fp.startswith(f'{normalized}/')
    ]


def _load_folder_jobs(db: Session, candidates, normalized: str, options: tuple) -> list[Job]:
    """Jobs of folder `normalized` (and its subfolders) in two passes:
    `candidates` selects only `(Job.id, Job.processing_info)` with the
    caller's filters, the folder is matched in Python exactly as
    `_job_folder_path` does, and only the matching rows are then loaded as
    full Jobs with `options` (chunked to stay under bind-parameter limits)."""
    ids = _folder_job_ids(db, candidates, normalized)
    jobs: list[Job] = []
    for start in range(0, len(ids), _FOLDER_JOB_LOAD_CHUNK):
        chunk = ids[start:start + _FOLDER_JOB_LOAD_CHUNK]
        jobs.extend(db.scalars(select(Job).where(Job.id.in_(chunk)).options(*options)).all())
    return jobs


def _delete_job_outputs(job: Job) -> None:
    """Clear generated outputs while keeping the original upload for reprocessing."""
    info = job.processing_info if isinstance(job.processing_info, dict) else {}
    next_info = {**info}
    if isinstance(next_info.get('editor'), dict):
        next_info.pop('editor', None)
    job.processing_info = next_info
    job.result_markdown = None


def _attach_tags(db: Session, job: Job, tags: list[str]) -> None:
    """Resolve `tags` to Tag rows (creating any that don't exist yet) and
    attach them to `job`. The session is `autoflush=False` (see
    app/database/session.py), so a `db.flush()` after adding a brand-new Tag
    is required, not optional: mail ingestion calls this once per attachment
    Job, all inside one uncommitted transaction (app/api/mail_routes.py's
    ingest_mail_message), and without the flush a second call's `SELECT ...
    WHERE name IN (...)` cannot see the first call's still-pending Tag insert
    -- it creates a second Tag row with the identical (unique) name, which
    only surfaces as an IntegrityError at commit time, indistinguishable
    there from the message-hash dedup race the caller's except-IntegrityError
    branch is actually meant to catch."""
    if not tags:
        return
    existing_tags = {tag.name: tag for tag in db.scalars(select(Tag).where(Tag.name.in_(tags))).all()}
    for tag_name in tags:
        tag_obj = existing_tags.get(tag_name)
        if tag_obj is None:
            tag_obj = Tag(name=tag_name)
            db.add(tag_obj)
            db.flush()
            existing_tags[tag_name] = tag_obj
        if tag_obj not in job.tags:
            job.tags.append(tag_obj)


class DuplicateUploadError(Exception):
    """Raised by create_job_from_upload when the uploaded bytes are an exact
    sha256 match for the latest version of a same-named document already
    visible to the uploading user. No Job row, upload file, or result
    directory is left behind for this attempt -- callers turn this into a
    409 JSONResponse via `_duplicate_upload_response` (see FEATURE 1: content
    hash + document versioning)."""

    def __init__(self, predecessor: Job) -> None:
        self.predecessor = predecessor


def _duplicate_upload_response(predecessor: Job) -> JSONResponse:
    return JSONResponse(
        status_code=status.HTTP_409_CONFLICT,
        content={
            'detail': f'Identical file content already processed as version {predecessor.document_version} of this document',
            'duplicate_of': predecessor.id,
            'existing_version': predecessor.document_version,
        },
    )


def _lock_document_chain(db: Session, filename: str, collection_id: str | None) -> None:
    """Serialize uploads of the same document name in the same place.

    Without it, two concurrent uploads (e.g. on two API replicas) both read
    the same latest version, both become version n+1 of the same
    predecessor, and the duplicate-content check misses the second one.
    Transaction-scoped: released when the caller commits or rolls back.
    Keyed coarser than the visibility rule (no owner), which only means
    unrelated same-named uploads wait a moment for each other.
    """
    if db.bind.dialect.name != 'postgresql':
        return
    key = f'job-chain:{collection_id or "-"}:{filename}'
    db.execute(text('SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))'), {'key': key})


def _find_predecessor_job(db: Session, user: User, filename: str, collection_id: str | None = None) -> Job | None:
    """Latest version of a document named `filename` visible to `user`
    (same row-visibility rule as `_visible_job_filter`, space roles
    included) and in the same place as the new upload: the target knowledge
    space (`collection_id`), or outside any space for a plain upload. A
    chain never crosses spaces -- otherwise a release in one space would
    supersede a same-named document in another in Knowledge, and the 409
    below would disclose a job id from a space the uploader has no role on
    (ADR 0008). The highest
    document_version, tie-broken by newest created_at. Used both to compute
    the next version number on upload and to detect an exact re-upload via
    content_sha256 (see DuplicateUploadError). Benchmark-variant children
    are never candidates -- `_apply_visible_filter` excludes them. Mail-
    attachment children (`Job.mail_message_id` set) are excluded here too --
    chaining e.g. `invoice.pdf` from an unrelated sender's mail into an
    unrelated upload's version history would be wrong; unlike the benchmark
    exclusion this is scoped to this lookup only, so mail-attachment jobs
    still appear normally on the browsing surfaces that reuse
    `_apply_visible_filter` (stats, /folders/*)."""
    collection_id_expr = Job.processing_info['settings']['collection_id'].as_string()
    query = _apply_visible_filter(
        select(Job)
        .where(Job.original_filename == filename)
        .where(Job.mail_message_id.is_(None))
        .where(collection_id_expr == collection_id if collection_id else collection_id_expr.is_(None))
        .options(*_JOB_BLOB_DEFER_OPTIONS),
        user,
        db=db,
    )
    query = query.order_by(Job.document_version.desc(), Job.created_at.desc())
    return db.scalars(query).first()


def _enabled_vl_connections(db: Session) -> list[VlConnection]:
    """Loaded here (not inside paddle_service, which has never had a DB
    dependency) and handed to get_paddle_capabilities -- shared by the
    /paddle/capabilities endpoint and restart_job's profile validator, same
    order (`VlConnection.name`) as benchmarks.list_vl_connections /
    auth.admin_list_vl_connections."""
    return list(
        db.scalars(select(VlConnection).where(VlConnection.enabled.is_(True)).order_by(VlConnection.name)).all()
    )


def _validated_webhook_connection(db: Session, user: User, connection_id: str) -> WebhookConnection:
    """Validates a client-supplied webhook_connection_id for the job/run
    surfaces that let a task opt into outbound-webhook delivery (POST
    /upload, POST /collections/{id}/start below, and
    app/api/import_routes.py's create_import_run, which imports this
    helper). Raises 422 'Unknown webhook connection' when the row is
    missing OR owned by another user -- collapsed into one message/status so
    a cross-user connection id can't be distinguished from a nonexistent one
    (no existence leak, same discipline as webhook_routes._get_owned_connection's
    404-not-403, just 422 here to match resolve_profile_selection's
    'Unknown profile' wording for an invalid selection made at job-creation
    time). A separate 422 'Webhook connection is disabled' covers an
    otherwise-valid, owned connection that is simply switched off."""
    connection = db.get(WebhookConnection, connection_id)
    if connection is None or connection.owner_id != user.id:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail='Unknown webhook connection')
    if not connection.enabled:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail='Webhook connection is disabled')
    return connection


def create_job_from_upload(
    db: Session,
    file: UploadFile,
    *,
    user: User,
    storage_folder: str,
    mode: str,
    email: str,
    department: str | None,
    profile_id: str | None,
    folder: str | None,
    subfolder: str | None,
    tags: list[str],
    extra_settings: dict | None = None,
    password_hash: str | None = None,
    benchmark_run_id: str | None = None,
    upload_object_id: str | None = None,
) -> Job:
    """Shared job-creation path for both the single-file (`/upload`) and
    collection (`/collections/{id}/upload`) upload handlers, previously
    inlined and duplicated in each. `storage_folder` is the logical folder
    built by `_storage_folder(job_id, folder, subfolder)` -- both callers
    already compute it before invoking this, and it always ends in the job
    id, which is what's used for the DB row here. The upload's bytes go to
    the object store in the same transaction as the job row. Does not
    commit; the caller commits once it's done with any other work for the
    same request (e.g. tracking the job against a collection).

    `upload_object_id` and `benchmark_run_id` are passed by no caller
    today: they served the removed upload-based benchmark, and portal
    comparison variants are created directly in app/api/portal_benchmark.py.
    `upload_object_id` reuses an object stored by an earlier call for the
    same file instead of storing the bytes again.

    `benchmark_run_id` makes this a benchmark-variant child: the predecessor
    lookup and duplicate-409/version-chain logic are skipped entirely --
    uploading the same bytes twice as separate benchmark variants (or as a
    variant AND a normal upload) is expected, not an error -- and the job is
    always document_version=1 with no previous_job_id.

    Raises DuplicateUploadError (before anything is stored) if the content
    hash exactly matches the latest version of a same-named document already
    visible to `user`. Never raised when `benchmark_run_id` is set.
    """
    file_id = storage_folder.rsplit('/', 1)[-1]
    filename = file.filename or 'upload'
    if len(filename) > Job.original_filename.type.length:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f'File name must not be longer than {Job.original_filename.type.length} characters',
        )
    upload = inspect_upload(file)
    content_sha256 = upload.sha256

    collection_id = (extra_settings or {}).get('collection_id')
    if not benchmark_run_id:
        _lock_document_chain(db, filename, collection_id)
    predecessor = None if benchmark_run_id else _find_predecessor_job(db, user, filename, collection_id)

    if predecessor is not None and predecessor.content_sha256 == content_sha256:
        raise DuplicateUploadError(predecessor)

    if upload_object_id is None:
        upload_object_id = object_store.put_file(
            db, upload.file, sha256=upload.sha256, size_bytes=upload.size_bytes, content_type=file.content_type
        ).id

    technical = technical_grant(user)
    job = Job(
        id=file_id,
        original_filename=filename,
        upload_path=f'{storage_folder}/{file_id}{upload.suffix}',
        upload_object_id=upload_object_id,
        upload_mime_type=file.content_type,
        upload_size_bytes=upload.size_bytes,
        status=JobStatus.PENDING,
        password_hash=password_hash,
        # A technical identity has no `users` row to reference.
        owner_id=user.id if technical is None else None,
        technical_identity_id=technical.identity_id if technical is not None else None,
        content_sha256=content_sha256,
        document_version=(predecessor.document_version + 1) if predecessor else 1,
        previous_job_id=predecessor.id if predecessor else None,
        benchmark_run_id=benchmark_run_id,
        # A new version keeps the tags of the lineage; the form adds to them.
        tags=inherited_tags(db, predecessor.id if predecessor else None),
    )
    job.processing_info = _base_processing_info(
        mode=mode,
        email=email,
        department=department,
        profile_id=profile_id,
        folder=folder,
        subfolder=subfolder,
    )
    job.processing_info['settings']['storage_folder'] = storage_folder
    if extra_settings:
        job.processing_info['settings'].update(extra_settings)

    db.add(job)
    _attach_tags(db, job, tags)
    return job


def _database_size_bytes() -> int | None:
    if not settings.database_url.startswith('sqlite:'):
        return None
    database_path = settings.database_url.removeprefix('sqlite:///')
    if not database_path or database_path == ':memory:':
        return None
    path = Path(database_path)
    if not path.is_absolute():
        path = Path.cwd() / path
    if not path.exists():
        return None
    return path.stat().st_size


def _estimate_database_payload_bytes(db: Session) -> int:
    upload_total = db.scalar(select(func.coalesce(func.sum(Job.upload_size_bytes), 0))) or 0
    markdown_total = db.scalar(select(func.coalesce(func.sum(func.length(Job._result_markdown)), 0))) or 0
    artifact_total = db.scalar(select(func.coalesce(func.sum(JobArtifact.size_bytes), 0))) or 0
    return int(upload_total) + int(markdown_total) + int(artifact_total)


def _resolve_database_size_bytes(db: Session) -> int:
    sqlite_size = _database_size_bytes()
    if sqlite_size is not None:
        return sqlite_size

    if settings.database_url.startswith(('postgresql://', 'postgresql+psycopg://', 'postgres://')):
        try:
            row = db.execute(text('SELECT pg_database_size(current_database())')).first()
            if row and row[0] is not None:
                return int(row[0])
        except Exception:
            pass

    return _estimate_database_payload_bytes(db)


def _collection_job_ids(db: Session, collection_id: str, user: User) -> list[str]:
    """Jobs are linked to a collection via processing_info.settings.collection_id
    (there is no FK column for it), the same pattern already used for
    folder membership (`_job_folder_path`) elsewhere in this file. Scoped by
    `_apply_visible_filter` so a non-admin only ever sees/starts the subset
    of a collection's jobs they're allowed to see -- relevant mainly for
    admin-created collections a regular member later uploads into.
    """
    collection_id_expr = Job.processing_info['settings']['collection_id'].as_string()
    query = select(Job.id).where(collection_id_expr == collection_id)
    return list(db.scalars(_apply_visible_filter(query, user, db=db)))


def _collection_size_statement(collection_ids: list[str]):
    """One aggregate over every listed space: (collection_id, document
    count, sum of Job.upload_size_bytes). A document is the current version
    of a lineage, whatever its state; superseded versions are left out
    because edits and re-ingests copy upload_size_bytes, which would count
    the same file again. Benchmark variants are no documents. The only GROUP
    BY is on the extracted collection-id text (no JSON comparison on
    PostgreSQL), like portal_management._build_admin_collections_query."""
    collection_id_expr = Job.processing_info['settings']['collection_id'].as_string()
    return (
        select(
            collection_id_expr.label('collection_id'),
            func.count(Job.id),
            func.coalesce(func.sum(Job.upload_size_bytes), 0),
        )
        .where(
            collection_id_expr.in_(collection_ids),
            Job.benchmark_run_id.is_(None),
            ~newer_version_exists(),
        )
        .group_by(collection_id_expr)
    )


def _collection_size_stats(db: Session, collection_ids: list[str]) -> dict[str, tuple[int, int]]:
    if not collection_ids:
        return {}
    rows = db.execute(_collection_size_statement(collection_ids)).all()
    return {collection_id: (int(count), int(size)) for collection_id, count, size in rows}


@router.post('/collections', response_model=CollectionResponse)
def create_collection(
    request: Request, payload: CollectionCreateRequest, db: Session = Depends(get_db), user: User = Depends(get_current_user)
) -> CollectionResponse:
    enforce_rate_limit(request)
    email = payload.email.strip()
    department = payload.department.strip()
    folder_clean = _sanitize_storage_path(payload.folder)
    subfolder_clean = _sanitize_storage_path(payload.subfolder)
    password_hash = None
    if payload.password.strip():
        password_hash = hash_password(payload.password.strip())

    name = payload.name.strip()
    if payload.slug is not None and payload.slug.strip():
        # Explicit slug: the caller is asserting this exact identity, so an
        # invalid format or a collision is an error (422/409) rather than
        # something this endpoint silently works around.
        slug = payload.slug.strip().lower()
        if not _COLLECTION_SLUG_RE.match(slug):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail='slug must be lowercase letters, digits and hyphens (e.g. "kundenservice-2026")',
            )
        if _collection_slug_taken(db, slug):
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='Collection slug already exists')
    else:
        slug = _unique_collection_slug(db, name or folder_clean or 'collection')
    if not name:
        name = slug
    if _visible_collection_name_taken(db, user, name):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=_COLLECTION_NAME_TAKEN)

    description = (payload.description or '').strip()
    if not description:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail='description (purpose) is required')
    responsible_team_id = _validated_team_id(db, payload.responsible_team_id)
    grants = [grant for grant in _validated_grants(db, payload.grants) if grant.user_id != user.id]
    # Fail closed (ADR 0008): public only when explicitly requested; the
    # creator's owner grant keeps a restricted space usable.
    visibility = payload.visibility or CollectionVisibility.RESTRICTED

    collection = Collection(
        created_by_id=user.id,
        responsible_team_id=responsible_team_id,
        slug=slug,
        name=name,
        description=description,
        visibility=visibility,
        email=email,
        department=department,
        folder=folder_clean,
        subfolder=subfolder_clean,
        password_hash=password_hash,
        review_interval_days=payload.review_interval_days,
        memory_cards_enabled=payload.memory_cards_enabled,
        chat_only=payload.chat_only,
        classification=payload.classification,
    )
    # The creator is always an owner (ADR 0008).
    collection.grants.append(CollectionGrant(user_id=user.id, role=CollectionRole.OWNER))
    for grant in grants:
        collection.grants.append(CollectionGrant(user_id=grant.user_id, team_id=grant.team_id, role=grant.role))
    db.add(collection)
    db.commit()
    try:
        # Avoid touching the Celery broker in installations that do not use
        # the Knowledge publication channel. The periodic registry pull in
        # Knowledge remains the fallback once the channel is configured.
        if publication_tasks.publication_configured():
            publication_tasks.notify_collection_registry_changed.delay(collection.slug)
    except Exception:  # pragma: no cover - notification must never break collection creation
        logger.exception('Knowledge registry notification failed for collection %s', collection.id)
    return _collection_to_response(db, collection, user)


@router.get('/collections', response_model=CollectionListResponse)
def list_collections(db: Session = Depends(get_db), user: User = Depends(get_current_user)) -> CollectionListResponse:
    """Every collection the caller may read (ADR 0008 grants, public
    spaces, admins everything). Does not populate `job_ids` per item -- use
    GET /collections/{id} for a single collection's job membership.
    Each item carries the space's size (`document_count`,
    `total_upload_bytes`, see `_collection_size_statement`) for readers
    too: an aggregate that names no document."""
    collections = db.scalars(select(Collection).order_by(Collection.created_at.desc())).all()
    team_roles = user_team_roles(db, user)
    items = []
    for collection in collections:
        response = _collection_to_response(db, collection, user, team_roles=team_roles)
        if response.role is not None:
            items.append(response)
    stats = _collection_size_stats(db, [item.collection_id for item in items])
    for item in items:
        item.document_count, item.total_upload_bytes = stats.get(item.collection_id, (0, 0))
    return CollectionListResponse(items=items)


@knowledge_router.get('/collections/registry', response_model=CollectionRegistryResponse)
def get_collections_registry(
    db: Session = Depends(get_db), user: User | None = Depends(require_knowledge_registry_reader)
) -> CollectionRegistryResponse:
    """Sync source for Weave-Knowledge's `collections` registry table (see
    the Collections contract in README.md) and, transitively, for
    Weave-Retrieval's per-team read authorization -- NOT scoped by the
    caller's own visibility (unlike GET /collections above): a sync
    consumer needs the full registry to answer "which collections can team
    X read" for every team, not just the collections the syncing token's
    own user happens to own or share a team with.

    Admin-only (`require_admin`, not just `get_current_user`): unlike GET
    /collections/{id} or a single job, this single call hands back every
    collection's slug + full `read_teams` ACL in one response -- the
    complete cross-team access map of the system. Any authenticated user
    being able to enumerate that would itself be an information leak (which
    teams can read which collections, system-wide), even though no document
    content or job data is ever included. Weave-Knowledge's own sync token
    must therefore belong to an admin account (see README's Collections
    section).

    Deliberately never returns anything document-shaped: no job_ids, no
    folder/subfolder/email/department, no document content of any kind --
    only the ACL/identity fields the contract defines
    (CollectionRegistryEntry): slug/name/description plus `visibility` (the
    single authoritative public/restricted flag) and the two additive ACLs,
    `read_teams`/`read_users`, computed from the grants (ADR 0008), plus
    `memory_cards_enabled`, the per-space switch for Knowledge's cards,
    `chat_only` ("Nur im Chat") and `classification`.
    """
    collections = db.scalars(select(Collection).order_by(Collection.slug)).all()
    items = []
    for collection in collections:
        read_teams, read_users = registry_acl(collection)
        items.append(CollectionRegistryEntry(
            slug=collection.slug,
            name=collection.name,
            description=collection.description,
            visibility=collection.visibility,
            read_teams=read_teams,
            read_users=read_users,
            memory_cards_enabled=collection.memory_cards_enabled,
            chat_only=collection.chat_only,
            classification=collection.classification,
        ))
    return CollectionRegistryResponse(items=items)


_JOB_COLLECTION_LOOKUP_MAX = 100


@knowledge_router.get('/collections/registry/jobs', response_model=JobCollectionResponse)
def get_job_collections(
    job_id: list[str] = Query(default=[]),
    db: Session = Depends(get_db),
    user: User | None = Depends(require_knowledge_registry_reader),
) -> JobCollectionResponse:
    """Which space each of the given jobs belongs to -- the source for
    Weave-Knowledge's `reconcile-collections` (audit finding F41): legacy
    Knowledge rows without `collection_slug` whose job has since been put
    into a space get that space's slug, so its grants decide access instead
    of the uploader's team (ADR 0008).

    Same reader as the registry above. Answers only for the job ids the
    caller already holds, and only slug/name -- jobs without a space or with
    a deleted one are simply absent from the response.
    """
    if len(job_id) > _JOB_COLLECTION_LOOKUP_MAX:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f'at most {_JOB_COLLECTION_LOOKUP_MAX} job_id values per request',
        )
    if not job_id:
        return JobCollectionResponse()
    collection_id_expr = Job.processing_info['settings']['collection_id'].as_string()
    rows = db.execute(
        select(Job.id, Collection.slug, Collection.name)
        .join(Collection, Collection.id == collection_id_expr)
        .where(Job.id.in_(job_id))
        .order_by(Job.id)
    ).all()
    return JobCollectionResponse(items=[
        JobCollectionEntry(job_id=row_job_id, collection=slug, collection_name=name)
        for row_job_id, slug, name in rows
    ])


@knowledge_router.get(
    '/internal/owned-collections/{user_id}', response_model=OwnedCollectionsResponse,
    dependencies=[Depends(require_service_caller('api'))],
)
def get_owned_collections(user_id: str, db: Session = Depends(get_db)) -> OwnedCollectionsResponse:
    """The spaces a person owns, for Weave-API: whose search statistics they
    may see. The registry above names who may read, not who owns, and an
    admin's wider rights are not in this answer (Weave-API knows who is one).

    A known person without a space gets an empty list, so that 404 only ever
    means "no such person" -- or, from an older Weave-Ingest, no such route.
    "Nur im Chat" spaces are left out: they are never searched there."""
    user = db.get(User, user_id)
    if user is None or not identity_is_current(user):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Identity unavailable')
    return OwnedCollectionsResponse(collections=list(db.scalars(
        select(Collection.slug)
        .join(CollectionGrant, CollectionGrant.collection_id == Collection.id)
        .where(
            CollectionGrant.user_id == user.id, CollectionGrant.role == CollectionRole.OWNER,
            Collection.chat_only.is_(False),
        )
        .order_by(Collection.slug)
    )))


@router.get('/collections/{collection_id}', response_model=CollectionResponse)
def get_collection(collection_id: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)) -> CollectionResponse:
    collection = db.get(Collection, collection_id)
    if collection is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Collection not found')
    _require_visible_collection(db, collection, user)
    # An identity that only uploads follows its own jobs; walking through
    # everybody's is reading.
    technical = technical_grant(user)
    may_list = technical is None or 'documents:read' in technical.scopes
    return _collection_to_response(
        db, collection, user, job_ids=_collection_job_ids(db, collection.id, user) if may_list else [],
    )


@router.patch('/collections/{collection_id}', response_model=CollectionResponse)
def update_collection(
    collection_id: str,
    payload: CollectionUpdateRequest,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> CollectionResponse:
    enforce_rate_limit(request)
    collection = db.get(Collection, collection_id)
    if collection is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Collection not found')
    _require_visible_collection(db, collection, user)
    _require_collection_owner_control(db, collection, user)

    if payload.name is not None:
        name = payload.name.strip()
        if not name:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail='name cannot be empty')
        # Only a real rename can collide: legacy spaces that already share a name stay editable.
        if name.lower() != collection.name.lower() and _visible_collection_name_taken(
            db, user, name, exclude_id=collection.id
        ):
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=_COLLECTION_NAME_TAKEN)
        collection.name = name
    if payload.description is not None:
        description = payload.description.strip()
        if not description:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail='description (purpose) cannot be empty')
        collection.description = description
    if payload.responsible_team_id is not None:
        collection.responsible_team_id = _validated_team_id(db, payload.responsible_team_id)
    if payload.grants is not None:
        grants = _validated_grants(db, payload.grants)
        if not any(grant.role == CollectionRole.OWNER for grant in grants):
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail='A collection needs at least one owner')
        if payload.expected_grants is not None:
            db.execute(select(Collection.id).where(Collection.id == collection.id).with_for_update())
            db.refresh(collection, attribute_names=['grants'])
            expected = {(grant.user_id, grant.team_id, grant.role) for grant in payload.expected_grants}
            if expected != {(grant.user_id, grant.team_id, grant.role) for grant in collection.grants}:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT, detail='The access list has changed meanwhile; reload it and try again',
                )
        _replace_grants(collection, grants)
    if payload.visibility is not None:
        collection.visibility = payload.visibility
    if 'review_interval_days' in payload.model_fields_set:
        # Owner rights already required above (_require_collection_owner_control).
        collection.review_interval_days = payload.review_interval_days
    if payload.memory_cards_enabled is not None:
        collection.memory_cards_enabled = payload.memory_cards_enabled
    if payload.chat_only is not None:
        collection.chat_only = payload.chat_only
    if payload.classification is not None:
        collection.classification = payload.classification

    db.commit()
    try:
        # Every PATCH nudges Knowledge to pull the authoritative registry.
        # The internal event carries no ACL and never fans out to user-owned
        # webhook targets.
        if publication_tasks.publication_configured():
            publication_tasks.notify_collection_registry_changed.delay(collection.slug)
    except Exception:  # pragma: no cover - notification must never break an update
        logger.exception('Knowledge registry notification failed for collection %s', collection.id)
    return _collection_to_response(db, collection, user, job_ids=_collection_job_ids(db, collection.id, user))


@router.delete('/collections/{collection_id}')
def delete_collection(
    collection_id: str,
    request: Request,
    with_content: bool = False,
    confirm_name: str | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, str]:
    """Delete a collection controlled by the caller.

    By default only an empty collection: documents are never cascaded by
    accident, since a release may already have reached the shared RAG
    store. With `with_content` (and the collection's exact name as
    `confirm_name`) an owner deletes it with every document; released ones
    are withdrawn from Knowledge on the way (ADR 0008). Password-protected
    documents still have to be deleted one by one. Pending/running
    Confluence imports block deletion either way so they cannot create
    orphaned jobs after this transaction commits, and so does any bot or
    active technical identity naming the slug -- a later collection with
    the same slug would otherwise inherit that access. The slug itself is
    tombstoned and never handed out again: withdrawals reach Knowledge
    asynchronously, and documents indexed before the release gate may
    still carry it.
    """
    enforce_rate_limit(request)
    # Row lock: an upload into this space holds a share lock on
    # the same row until it commits, so its job is seen below and nothing is
    # left behind pointing at a deleted space.
    collection = db.get(Collection, collection_id, with_for_update=True)
    if collection is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Collection not found')
    _require_visible_collection(db, collection, user)
    _require_collection_owner_control(db, collection, user)
    slug = collection.slug
    if with_content and (confirm_name or '').strip() != collection.name:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail='Zum Löschen mit allen Inhalten muss der Name des Wissensbereichs bestätigt werden.',
        )

    collection_ref = Job.processing_info['settings']['collection_id'].as_string()
    jobs = db.scalars(select(Job).where(collection_ref == collection.id).options(*_JOB_BLOB_DEFER_OPTIONS)).all()
    if jobs and not with_content:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail='Der Wissensbereich enthält noch Dokumente und kann deshalb nicht gelöscht werden.',
        )
    if any(job.password_hash for job in jobs):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail='Der Wissensbereich enthält passwortgeschützte Dokumente. Bitte lösche sie zuerst einzeln.',
        )

    import_collection_ref = ImportRun.options['collection_id'].as_string()
    if db.scalar(
        select(ImportRun.id)
        .where(
            ImportRun.status.in_([ImportRunStatus.PENDING, ImportRunStatus.RUNNING]),
            import_collection_ref == collection.id,
        )
        .limit(1)
    ) is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail='Für diesen Wissensbereich läuft noch ein Import. Bitte warte, bis er abgeschlossen ist.',
        )

    # An empty ManagedBot.collections list means "all collections the user
    # may read". Silently removing this slug from the last-item list would
    # therefore widen the bot rather than merely clean up a reference. Block
    # deletion until an administrator has made that policy change explicit.
    # Subagents name their own spaces, and Runtime's local YAML bots (not
    # overridden or deleted here) count as assignments too; while Runtime is
    # unreachable only Ingest's own rows can be checked -- the slug
    # tombstone below still keeps a later space from inheriting them.
    managed_scopes = db.execute(select(ManagedBot.id, ManagedBot.collections, ManagedBot.agent_config)).all()
    assigned = any(slug in _bot_collection_slugs(collections, agent) for _, collections, agent in managed_scopes)
    if not assigned:
        known_bot_ids = {bot_id for bot_id, _, _ in managed_scopes} | set(db.scalars(select(BotTombstone.id)).all())
        assigned = any(
            slug in _bot_collection_slugs(bot.collections, bot.agent)
            for bot in _runtime_bots(db) if bot.id not in known_bot_ids
        )
    if assigned:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail='Der Wissensbereich ist noch einem Bot zugeordnet. Bitte entferne zuerst diese Zuordnung.',
        )
    identity_scopes = db.scalars(
        select(TechnicalIdentity.allowed_collections).where(TechnicalIdentity.revoked_at.is_(None))
    ).all()
    if any(slug in (scopes or []) for scopes in identity_scopes):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail='Der Wissensbereich ist noch einer technischen Identität zugeordnet. Bitte entferne zuerst diese Zuordnung.',
        )

    withdrawn = [job.id for job in jobs if _withdraw_and_delete_job(db, job)]
    db.delete(collection)
    if db.get(CollectionSlugTombstone, slug) is None:
        db.add(CollectionSlugTombstone(slug=slug, deleted_by_id=user.id))
    db.commit()
    dispatch_withdrawals(withdrawn)
    try:
        if publication_tasks.publication_configured():
            publication_tasks.notify_collection_registry_changed.delay(slug)
    except Exception:  # pragma: no cover - notification must never break deletion
        logger.exception('Knowledge registry notification failed for deleted collection %s', collection_id)
    return {'status': 'deleted'}


def _bot_collection_slugs(collections: list[str] | None, agent: dict | None) -> set[str]:
    """Every space a bot searches: its own list plus its subagents'."""
    slugs = set(collections or [])
    subagents = agent.get('subagents') if isinstance(agent, dict) else None
    for subagent in subagents if isinstance(subagents, list) else []:
        if isinstance(subagent, dict) and isinstance(subagent.get('collections'), list):
            slugs.update(value for value in subagent['collections'] if isinstance(value, str))
    return slugs


def _require_directory_access(db: Session, user: User) -> None:
    """Shared 403 gate for both directory endpoints below: an admin or an
    owner of at least one collection may search the user/team directory to
    share a space; nobody else gets a system-wide listing of accounts or
    teams just for having an ordinary login."""
    if not _can_share_any_collection(db, user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='Only an admin or a collection owner may use the directory',
        )


@router.get('/directory/users', response_model=DirectoryUsersResponse)
def list_directory_users(
    q: str = Query(default=''),
    limit: int = Query(default=20, ge=1, le=50),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> DirectoryUsersResponse:
    """Person-picker search for a collection's person grants (see
    CollectionUpdateRequest's docstring). Case-insensitive substring match
    on username or (primary) team name -- there is no per-user display name
    field on this service's `User` model, so `display_name` is always null
    here (see DirectoryUserEntry's own docstring). Active users only; never
    returns email or any other personal field."""
    _require_directory_access(db, user)
    query = (
        select(User)
        .where(User.is_active.is_(True))
        .outerjoin(Team, Team.id == User.team_id)
        .options(selectinload(User.team))
    )
    cleaned = q.strip().lower()
    if cleaned:
        pattern = f'%{cleaned}%'
        query = query.where(or_(func.lower(User.username).like(pattern), func.lower(Team.name).like(pattern)))
    users = db.scalars(query.order_by(User.username).limit(limit)).all()
    return DirectoryUsersResponse(
        items=[
            DirectoryUserEntry(id=u.id, username=u.username, display_name=None, team=u.team.name if u.team else None)
            for u in users
        ]
    )


def _team_member_counts(db: Session) -> dict[str, int]:
    """Every team's member count for GET /directory/teams -- the union of
    explicit `user_teams` membership rows and each user's own legacy
    `users.team_id` primary team, same "both count" treatment `User.
    team_ids` already gives a single user (see that property's own
    docstring) generalized across every team in one query instead of one
    per team."""
    pairs = select(user_teams.c.team_id, user_teams.c.user_id).union(
        select(User.team_id, User.id).where(User.team_id.is_not(None))
    ).subquery()
    return dict(db.execute(select(pairs.c.team_id, func.count(func.distinct(pairs.c.user_id))).group_by(pairs.c.team_id)).all())


@router.get('/directory/teams', response_model=DirectoryTeamsResponse)
def list_directory_teams(db: Session = Depends(get_db), user: User = Depends(get_current_user)) -> DirectoryTeamsResponse:
    """Team-picker listing for a collection's team grants -- same
    authorization gate as GET /directory/users."""
    _require_directory_access(db, user)
    counts = _team_member_counts(db)
    teams = db.scalars(select(Team).order_by(Team.name)).all()
    return DirectoryTeamsResponse(
        items=[DirectoryTeamEntry(id=team.id, name=team.name, member_count=counts.get(team.id, 0)) for team in teams]
    )


@router.post('/collections/{collection_id}/upload', response_model=UploadResponse)
def upload_document_to_collection(
    request: Request,
    collection_id: str,
    file: UploadFile = File(...),
    folder: str = Form(''),
    subfolder: str = Form(''),
    tags: str = Form(''),
    # Free-text clean-up instructions for a .vtt meeting transcript, applied
    # by the central chat provider after conversion (app/services/
    # transcript_refine.py). Stored in processing_info.settings so a restart
    # applies them again; ignored for every other file type.
    transcript_instructions: str = Form(''),
    # Given, the new job is started right away with this profile (what the
    # portal's file upload does) -- one request per file instead of an
    # upload plus a rate-limited POST /jobs/{id}/restart, which left jobs of
    # large batches PENDING forever once the limit was hit. Empty = upload
    # only (start later via POST /collections/{id}/start).
    profile_id: str = Form(''),
    # Someone waits for this document (the portal sends it for an
    # upload of a few files): it goes to the interactive OCR lane instead of
    # queueing behind a collection start. Default: the bulk lane.
    interactive: bool = Form(False),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> UploadResponse:
    # Intentionally skip per-file rate limiting here so large collection
    # uploads (100+ files) are not blocked mid-batch.
    try:
        instructions = transcript_refine.normalize_instructions(transcript_instructions)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    # Share lock until commit: a concurrent delete of the space
    # waits for this upload, and an upload after the delete finds no space.
    collection = db.get(Collection, collection_id, with_for_update={'read': True})
    if collection is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Collection not found')
    _require_visible_collection(db, collection, user)
    _require_collection_control(db, collection, user)
    start_profile_id = profile_id.strip() or None
    if start_profile_id is None and technical_grant(user) is not None:
        # It cannot call /start, so the document would wait forever.
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail='profile_id is required for technical identities'
        )
    profile_settings: dict = {}
    if start_profile_id is not None:
        known_profile_ids = {
            p['value'] for p in get_paddle_capabilities(vl_connections=_enabled_vl_connections(db))['profiles']
        }
        if start_profile_id not in known_profile_ids:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Unknown profile '{start_profile_id}'",
            )
        profile_settings = resolve_profile_selection(db, start_profile_id)

    file_id = str(uuid.uuid4())
    folder_value = folder.strip() or collection.folder or ''
    subfolder_value = subfolder.strip() or collection.subfolder or ''
    storage_folder = _storage_folder(file_id, folder_value, subfolder_value)

    try:
        job = create_job_from_upload(
            db,
            file,
            user=user,
            storage_folder=storage_folder,
            mode='collection',
            email=collection.email,
            department=collection.department,
            profile_id=start_profile_id,
            folder=folder_value or None,
            subfolder=subfolder_value or None,
            tags=_parse_tags(tags),
            # collection_slug/collection_name ride along here too (not just
            # set on /start below) so a job that never gets started via
            # POST /collections/{id}/start still carries its collection
            # identity in processing_info.settings.
            extra_settings={
                'collection_id': collection_id,
                'collection_slug': collection.slug,
                'collection_name': collection.name,
                **({'transcript_instructions': instructions} if instructions else {}),
                **profile_settings,
            },
            password_hash=collection.password_hash,
        )
    except DuplicateUploadError as exc:
        return _duplicate_upload_response(exc.predecessor)
    if start_profile_id is not None:
        # The PENDING sweep re-sends it should the message be lost,
        # to the same lane.
        job.processing_info = job_attempts.with_lane(job_attempts.mark_queued(job.processing_info), interactive)
    db.commit()

    if start_profile_id is not None:
        try:
            enqueue_process_job(
                job.id, effective_pipeline_profile_id(start_profile_id), 'collection', collection.email,
                collection.department, interactive=interactive,
            )
        except Exception:
            logger.exception('could not queue uploaded job %s', job.id)
            return UploadResponse(job_id=job.id, status=job.status, start_error='Processing could not be queued')
    return UploadResponse(job_id=job.id, status=job.status)


@router.post('/collections/{collection_id}/start', response_model=CollectionStartResponse)
def start_collection_processing(
    collection_id: str,
    payload: CollectionStartRequest,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> CollectionStartResponse:
    collection = db.get(Collection, collection_id)
    if collection is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Collection not found')
    _require_visible_collection(db, collection, user)
    _require_collection_control(db, collection, user)

    # Raises 422 for an unknown/disabled 'vl:<connection_id>' selection;
    # {} for a static profile (see resolve_profile_selection). Resolved once
    # up front -- every job in the collection gets the same profile.
    profile_settings = resolve_profile_selection(db, payload.profile_id)
    dispatch_profile_id = effective_pipeline_profile_id(payload.profile_id)

    # Same "validate once up front, apply to every job" discipline as the
    # profile above: an unknown/foreign/disabled webhook_connection_id fails
    # the whole start rather than partially wiring up some jobs in the batch.
    if payload.webhook_connection_id:
        _validated_webhook_connection(db, user, payload.webhook_connection_id)

    job_ids = _collection_job_ids(db, collection_id, user)
    if not job_ids:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='No files uploaded to collection')

    locked_jobs = _lock_jobs(db, job_ids)
    # Released versions are immutable and imported pages must never be
    # re-OCRed (see restart_job): both are skipped and reported, so adding
    # new files to a space that already has released documents still works.
    released_job_ids = _released_job_ids(db, job_ids)

    started = 0
    skipped_import_jobs = 0
    skipped_released_jobs = 0
    skipped_processed_jobs = 0
    for job in locked_jobs:
        if _is_import_page_job(job):
            skipped_import_jobs += 1
            continue
        if job.id in released_job_ids:
            skipped_released_jobs += 1
            continue
        if job.status != JobStatus.PENDING:
            skipped_processed_jobs += 1
            continue
        info = job.processing_info if isinstance(job.processing_info, dict) else {}
        settings_info = dict(info.get('settings')) if isinstance(info.get('settings'), dict) else {}
        # Clear any stale vl_connection_id/variant_label/webhook_connection_id
        # before applying the new selection so switching away from a vl:
        # profile, or away from a configured webhook, never leaves orphaned
        # fields behind (same discipline as restart_job).
        settings_info.pop('vl_connection_id', None)
        settings_info.pop('variant_label', None)
        settings_info.pop('webhook_connection_id', None)
        settings_info['profile_id'] = payload.profile_id
        settings_info.update(profile_settings)
        settings_info['mode'] = 'collection'
        settings_info['email'] = collection.email
        settings_info['department'] = collection.department
        settings_info['collection_id'] = collection_id
        # Frontmatter identity for RAG (see app/workers/tasks.py's
        # metadata dict / _build_rag_frontmatter's 'collection'/
        # 'collection_name' fields) -- refreshed here too so a rename via
        # PATCH /collections/{id} before /start is reflected even if the
        # job's own settings were stamped at an earlier /upload.
        settings_info['collection_slug'] = collection.slug
        settings_info['collection_name'] = collection.name
        if payload.webhook_connection_id:
            settings_info['webhook_connection_id'] = payload.webhook_connection_id
        started_info = {**info, 'settings': settings_info}
        job.processing_info = job_attempts.with_lane(job_attempts.mark_queued(started_info), False)
        process_job.delay(
            job.id,
            dispatch_profile_id,
            'collection',
            collection.email,
            collection.department,
        )
        started += 1
    db.commit()

    return CollectionStartResponse(
        collection_id=collection_id,
        started_jobs=started,
        profile_id=payload.profile_id,
        skipped_import_jobs=skipped_import_jobs,
        skipped_released_jobs=skipped_released_jobs,
        skipped_processed_jobs=skipped_processed_jobs,
    )


@router.post('/upload', response_model=UploadResponse)
def upload_document(
    request: Request,
    file: UploadFile = File(...),
    profile_id: str = Form('ppocrv6_tiny'),
    email: str = Form(''),
    mode: str = Form('single'),
    folder: str = Form(''),
    subfolder: str = Form(''),
    tags: str = Form(''),
    password: str = Form(''),
    webhook_connection_id: str = Form(''),
    # Opt-in, like the collection upload: an integration that loops
    # over many files stays on the bulk lane unless it asks.
    interactive: bool = Form(False),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> UploadResponse:
    enforce_rate_limit(request)
    mode_clean = mode.strip().lower()
    if mode_clean not in UPLOAD_MODE_VALUES:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail='mode must be single or collection')
    if mode_clean != 'single':
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail='Use collection endpoints for collection mode')
    email_clean = email.strip()
    folder_clean = folder.strip()
    subfolder_clean = subfolder.strip()
    password_hash = None
    if password.strip():
        password_hash = hash_password(password.strip())

    # Raises 422 only for an unknown/disabled 'vl:<connection_id>' selection
    # -- a bad *static* profile_id stays un-validated here (unchanged
    # behavior: create_job_from_upload/paddle_service silently clamp it to
    # the default profile downstream). See resolve_profile_selection.
    profile_settings = resolve_profile_selection(db, profile_id)

    # Same 422 semantics as the vl: profile check above -- an unknown,
    # foreign, or disabled webhook_connection_id fails the upload outright
    # rather than silently uploading without the requested delivery target.
    webhook_connection_id_clean = webhook_connection_id.strip()
    if webhook_connection_id_clean:
        _validated_webhook_connection(db, user, webhook_connection_id_clean)

    file_id = str(uuid.uuid4())
    storage_folder = _storage_folder(file_id, folder_clean, subfolder_clean)

    # Both extra-settings sources merge into one dict: a vl: profile's
    # vl_connection_id/variant_label and the opt-in webhook_connection_id
    # are independent selections and can both be present on the same job.
    extra_settings = dict(profile_settings)
    if webhook_connection_id_clean:
        extra_settings['webhook_connection_id'] = webhook_connection_id_clean

    try:
        job = create_job_from_upload(
            db,
            file,
            user=user,
            storage_folder=storage_folder,
            mode='single',
            email=email_clean,
            department=None,
            profile_id=profile_id,
            folder=folder_clean or None,
            subfolder=subfolder_clean or None,
            tags=_parse_tags(tags),
            password_hash=password_hash,
            extra_settings=extra_settings or None,
        )
    except DuplicateUploadError as exc:
        return _duplicate_upload_response(exc.predecessor)
    # The PENDING sweep re-sends it should the message be lost.
    job.processing_info = job_attempts.with_lane(job_attempts.mark_queued(job.processing_info), interactive)
    db.commit()

    enqueue_process_job(
        file_id, effective_pipeline_profile_id(profile_id), 'single', email_clean, None, interactive=interactive,
    )
    return UploadResponse(job_id=job.id, status=job.status)


@router.get('/jobs/{job_id}', response_model=JobResponse)
def get_job(job_id: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)) -> JobResponse:
    job = db.get(Job, job_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Job not found')
    _require_visible(db, job, user)
    return _job_to_response(job, user, owner=_load_job_owners(db, [job], user).get(job.id))


def _document_chain(db: Session, job: Job) -> list[Job]:
    """Every Job row of the same logical document as `job` (same
    lineage_id), oldest version first. Visibility is NOT applied here --
    callers filter the result (see GET /jobs/{job_id}/versions)."""
    return list(db.scalars(
        select(Job).where(Job.lineage_id == job.lineage_id).order_by(Job.document_version)
        .options(*_JOB_BLOB_DEFER_OPTIONS)
    ))


@router.get('/jobs/{job_id}/versions', response_model=JobVersionsResponse)
def get_job_versions(
    job_id: str, request: Request, db: Session = Depends(get_db), user: User = Depends(get_current_user)
) -> JobVersionsResponse:
    enforce_rate_limit(request)

    job = db.get(Job, job_id, options=list(_JOB_BLOB_DEFER_OPTIONS))
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Job not found')
    _require_visible(db, job, user)

    chain = _document_chain(db, job)
    visible_chain = [member for member in chain if _job_visible(db, member, user)]
    # is_current is relative to the VISIBLE slice, not the full chain: a
    # caller who can't see the newest version must not learn (by seeing
    # every visible entry flagged not-current) that a newer, invisible
    # version exists at all.
    max_version = max((member.document_version for member in visible_chain), default=job.document_version)

    owners = _load_job_owners(db, visible_chain, user)
    ordered = sorted(visible_chain, key=lambda member: member.document_version, reverse=True)
    return JobVersionsResponse(
        items=[
            JobVersionEntry(
                job_id=member.id,
                document_version=member.document_version,
                content_sha256=member.content_sha256,
                status=member.status,
                created_at=member.created_at,
                uploaded_by=owners[member.id].username if member.id in owners else None,
                is_current=member.document_version == max_version,
            )
            for member in ordered
        ]
    )


@router.get('/jobs', response_model=JobListResponse)
def list_jobs(
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
    q: str | None = None,
    tag: str | None = None,
    from_date: date | None = None,
    to_date: date | None = None,
    status_filter: JobStatus | None = Query(default=None, alias='status'),
    limit: int | None = Query(default=None, ge=0, le=_JOB_LIST_PAGE_LIMIT_MAX),
    offset: int | None = Query(default=None, ge=0),
) -> JobListResponse:
    jobs = _job_query(
        db, user, q=q, tag=tag, from_date=from_date, to_date=to_date, status_filter=status_filter, limit=limit, offset=offset
    )
    owners = _load_job_owners(db, jobs, user)
    items = [_job_to_response(job, user, owner=owners.get(job.id)) for job in jobs]

    # UI normalization: if any RUNNING job still heartbeats, show RUNNING
    # entries without a fresh heartbeat as pending to avoid stale RUNNING noise.
    active_job_ids = _active_process_job_ids(db)
    if active_job_ids:
        for item in items:
            if item.status == JobStatus.RUNNING and item.id not in active_job_ids:
                item.status = JobStatus.PENDING

    return JobListResponse(items=items)


@router.get('/search', response_model=JobSearchResponse)
def search_documents(
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
    q: str | None = None,
    tag: str | None = None,
    from_date: date | None = None,
    to_date: date | None = None,
    status_filter: JobStatus | None = Query(default=None, alias='status'),
    limit: int | None = Query(default=None, ge=0, le=_JOB_LIST_PAGE_LIMIT_MAX),
    offset: int | None = Query(default=None, ge=0),
) -> JobSearchResponse:
    jobs = _job_query(
        db, user, q=q, tag=tag, from_date=from_date, to_date=to_date, status_filter=status_filter, limit=limit, offset=offset
    )
    owners = _load_job_owners(db, jobs, user)
    items = [_job_to_response(job, user, owner=owners.get(job.id)) for job in jobs]

    active_job_ids = _active_process_job_ids(db)
    if active_job_ids:
        for item in items:
            if item.status == JobStatus.RUNNING and item.id not in active_job_ids:
                item.status = JobStatus.PENDING

    # With pagination active, len(items) is only the page size; report the
    # true match count instead so callers can build pagination UI on it.
    if limit is not None or offset is not None:
        total = _job_count(db, user, q=q, tag=tag, from_date=from_date, to_date=to_date, status_filter=status_filter)
    else:
        total = len(items)
    return JobSearchResponse(items=items, total=total)


@router.post('/jobs/restart-pending')
def restart_pending_jobs(request: Request, db: Session = Depends(get_db), user: User = Depends(require_admin)) -> dict[str, int]:
    enforce_rate_limit(request)

    # Keep RUNNING jobs whose worker is still heartbeating; requeue only the
    # ones whose worker is gone. By identity, never by count: a count would
    # reset whichever jobs happen to sort last, live ones included. Locked
    # and judged under the lock, like the reaper: a job a worker is claiming
    # right now is skipped, and one it claimed a moment ago has a fresh
    # heartbeat -- its new attempt must not be overwritten.
    stuck_running = db.scalars(
        select(Job)
        .where(lost_running_job_filter(datetime.now(timezone.utc)))
        .order_by(Job.updated_at.desc())
        .options(*_JOB_BLOB_DEFER_OPTIONS)
        .with_for_update(skip_locked=True)
    ).all()

    for job in stuck_running:
        existing = job.processing_info if isinstance(job.processing_info, dict) else {}
        execution = existing.get('execution') if isinstance(existing.get('execution'), dict) else {}
        job.processing_info = {
            **existing,
            'execution': {
                **execution,
                'status': 'requeued',
                'detail': 'Job was stuck in RUNNING state and has been requeued.',
            },
        }
        job.status = JobStatus.PENDING
        _fence_out_attempt(job)
    if stuck_running:
        db.commit()

    pending_jobs = db.scalars(
        select(Job).where(Job.status == JobStatus.PENDING).options(*_JOB_BLOB_DEFER_OPTIONS)
    ).all()
    restarted = 0
    for job in pending_jobs:
        redispatch_job(job)
        restarted += 1

    return {
        'pending_jobs': len(pending_jobs),
        'queued_jobs': restarted,
        'recovered_running': len(stuck_running),
    }


def _fence_out_attempt(job: Job) -> None:
    """A job requeued by hand (restart, restart-pending, lower profile,
    folder restart): fence out a presumed-lost attempt -- its heartbeat and
    result write find the claim gone -- and close it in the attempt history
    as lost/admin_requeue. A job that was not running has no open
    attempt and keeps its history as it is."""
    job.processing_info = job_attempts.close_attempt(
        job.processing_info,
        outcome=job_attempts.LOST,
        cause=job_attempts.CAUSE_ADMIN_REQUEUE,
        ended_at=datetime.now(timezone.utc),
    )
    job.claim_token = None


def _prepare_requeue(
    db: Session, job: Job, requested_profile_id: str | None, detail: str = 'Job was manually restarted from the jobs list.',
    *, interactive: bool = False,
) -> tuple[str | None, str | None, str | None, str | None]:
    """Resets ``job`` for another processing run (outputs deleted, PENDING,
    error cleared) without committing. Returns the ``(profile_id, mode,
    email, department)`` to hand to :func:`_enqueue_requeued` once the
    caller has committed. ``requested_profile_id`` must already be
    validated; None keeps the job's current profile."""
    info = job.processing_info if isinstance(job.processing_info, dict) else {}
    settings_info = info.get('settings') if isinstance(info.get('settings'), dict) else {}

    current_profile = settings_info.get('profile_id') if isinstance(settings_info.get('profile_id'), str) else None
    profile_id = requested_profile_id or current_profile
    mode = settings_info.get('mode') if isinstance(settings_info.get('mode'), str) else None
    email = settings_info.get('email') if isinstance(settings_info.get('email'), str) else None
    department = settings_info.get('department') if isinstance(settings_info.get('department'), str) else None

    _delete_job_outputs(job)
    info = job.processing_info if isinstance(job.processing_info, dict) else {}
    settings_payload = info.get('settings') if isinstance(info.get('settings'), dict) else {}
    execution = info.get('execution') if isinstance(info.get('execution'), dict) else {}
    if requested_profile_id:
        # Validated by the caller (known_profile_ids), so this never raises
        # here -- just resolves the vl_connection_id/variant_label fields
        # ({} for a static profile).
        resolved = resolve_profile_selection(db, requested_profile_id)
        next_settings = dict(settings_payload)
        # Clear any stale vl_connection_id/variant_label from a previous
        # selection before applying the new one, so a vl: -> static switch
        # never leaves orphaned VL fields behind, and a vl: -> different
        # vl: switch never mixes fields from two connections.
        next_settings.pop('vl_connection_id', None)
        next_settings.pop('variant_label', None)
        next_settings['previous_profile_id'] = current_profile
        next_settings['requested_profile_id'] = requested_profile_id
        next_settings['profile_id'] = requested_profile_id
        next_settings.update(resolved)
        job.processing_info = {
            **info,
            'settings': next_settings,
            'execution': {
                **execution,
                'status': 'requeued',
                'detail': f'Job was manually restarted with profile {requested_profile_id} (previous: {current_profile}).',
            },
        }
    else:
        job.processing_info = {
            **info,
            'execution': {
                **execution,
                'status': 'requeued',
                'detail': detail,
            },
        }
    # The lane of this send, for a re-send of an unclaimed message.
    job.processing_info = job_attempts.with_lane(job.processing_info, interactive)
    job.status = JobStatus.PENDING
    _fence_out_attempt(job)
    job.error_message = None
    return profile_id, mode, email, department


def _enqueue_requeued(
    job_id: str, profile_id: str | None, mode: str | None, email: str | None, department: str | None,
    *, interactive: bool = False,
) -> None:
    """`interactive` for a restart of one job (also the portal's
    reprocess); a bulk action leaves it on the bulk lane."""
    enqueue_process_job(
        job_id, effective_pipeline_profile_id(profile_id), mode, email, department, interactive=interactive,
    )


@router.post('/jobs/{job_id}/restart')
def restart_job(
    job_id: str,
    request: Request,
    payload: JobRestartRequest | None = None,
    password: str | None = Depends(document_password),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, str]:
    enforce_rate_limit(request)

    requested_profile_id = payload.profile_id if payload is not None else None

    job = db.get(Job, job_id, with_for_update=True)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Job not found')
    _require_visible(db, job, user)
    _reject_benchmark_child_job(job)
    # A restart discards the edited result: protected like a delete.
    _check_job_password(job, password)
    _require_unreleased_job(db, job)
    if _is_import_page_job(job):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='Imported pages cannot be restarted')

    # Allow requeue for stale RUNNING records, but block truly active jobs.
    active_job_ids = _active_process_job_ids(db)
    if job.status == JobStatus.RUNNING and job.id in active_job_ids:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='Job is currently running')

    if requested_profile_id is not None:
        known_profile_ids = {
            p['value'] for p in get_paddle_capabilities(vl_connections=_enabled_vl_connections(db))['profiles']
        }
        if requested_profile_id not in known_profile_ids:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Unknown profile '{requested_profile_id}'",
            )

    profile_id, mode, email, department = _prepare_requeue(db, job, requested_profile_id, interactive=True)
    db.commit()

    _enqueue_requeued(job.id, profile_id, mode, email, department, interactive=True)

    return {
        'job_id': job.id,
        'status': 'queued',
        'profile_id': profile_id,
    }


@router.post('/jobs/{job_id}/retry-lower-profile')
def retry_job_with_lower_profile(
    job_id: str,
    request: Request,
    password: str | None = Depends(document_password),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, str]:
    enforce_rate_limit(request)

    job = db.get(Job, job_id, with_for_update=True)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Job not found')
    _require_visible(db, job, user)
    _reject_benchmark_child_job(job)
    _check_job_password(job, password)
    _require_unreleased_job(db, job)
    if _is_import_page_job(job):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='Imported pages cannot be restarted')

    active_job_ids = _active_process_job_ids(db)
    if job.status == JobStatus.RUNNING and job.id in active_job_ids:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='Job is currently running')

    info = job.processing_info if isinstance(job.processing_info, dict) else {}
    settings_info = info.get('settings') if isinstance(info.get('settings'), dict) else {}

    current_profile = (
        settings_info.get('profile_id') if isinstance(settings_info.get('profile_id'), str) else None
    ) or (
        settings_info.get('requested_profile_id') if isinstance(settings_info.get('requested_profile_id'), str) else None
    )
    if not current_profile:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='Job has no profile configured')

    lower_profile = _LOWER_PROFILE_RETRY_MAP.get(current_profile)
    if not lower_profile:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f'No lower profile available for {current_profile}',
        )

    mode = settings_info.get('mode') if isinstance(settings_info.get('mode'), str) else None
    email = settings_info.get('email') if isinstance(settings_info.get('email'), str) else None
    department = settings_info.get('department') if isinstance(settings_info.get('department'), str) else None

    _delete_job_outputs(job)

    info = job.processing_info if isinstance(job.processing_info, dict) else {}
    settings = info.get('settings') if isinstance(info.get('settings'), dict) else {}
    execution = info.get('execution') if isinstance(info.get('execution'), dict) else {}

    job.processing_info = {
        **info,
        'settings': {
            **settings,
            'previous_profile_id': current_profile,
            'requested_profile_id': lower_profile,
            'profile_id': lower_profile,
        },
        'execution': {
            **execution,
            'status': 'requeued',
            'detail': f'Job retried manually with lower profile {lower_profile} (previous: {current_profile}).',
            'lane': job_attempts.LANE_INTERACTIVE,
        },
    }
    job.status = JobStatus.PENDING
    _fence_out_attempt(job)
    job.error_message = None
    db.commit()

    enqueue_process_job(job.id, lower_profile, mode, email, department, interactive=True)
    return {
        'job_id': job.id,
        'status': 'queued',
        'profile_id': lower_profile,
    }


def _require_expected_folder_jobs(jobs: list[Job], expected_jobs: int | None) -> None:
    if expected_jobs is not None and len(jobs) != expected_jobs:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail='The folder content has changed; check the number of jobs and confirm again',
        )


@router.post('/folders/{folder_path:path}/restart')
def restart_folder(
    folder_path: str, request: Request, expected_jobs: int | None = Query(default=None, ge=0),
    db: Session = Depends(get_db), user: User = Depends(get_current_user),
) -> dict[str, int | str]:
    enforce_rate_limit(request)

    normalized = _sanitize_storage_path(folder_path)
    if not normalized:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail='Folder path required')

    active_job_ids = _active_process_job_ids(db)
    candidates = _load_folder_jobs(
        db, _apply_visible_filter(select(Job.id, Job.processing_info), user, db=db), normalized, _JOB_BLOB_DEFER_OPTIONS
    )
    _require_expected_folder_jobs(candidates, expected_jobs)
    # Row locks first, release check after: a release committed
    # meanwhile is seen and skipped, never wiped by this restart.
    folder_jobs = _lock_jobs(db, [job.id for job in candidates])

    # A released version is immutable (see restart_job): those are skipped
    # and reported like imported pages.
    released_job_ids = _released_job_ids(db, [job.id for job in folder_jobs])
    restarted = 0
    skipped_import_jobs = 0
    skipped_released_jobs = 0
    skipped_protected_jobs = 0
    for job in folder_jobs:
        # Imported pages are skipped and reported rather than failing the
        # whole folder: restarting them would bulk-wipe converted markdown.
        if _is_import_page_job(job):
            skipped_import_jobs += 1
            continue
        if job.id in released_job_ids:
            skipped_released_jobs += 1
            continue
        # Password-protected documents need their password, one by one
        # (same as the folder download and delete).
        if job.password_hash:
            skipped_protected_jobs += 1
            continue
        if job.status == JobStatus.RUNNING and job.id in active_job_ids:
            continue

        info = job.processing_info if isinstance(job.processing_info, dict) else {}
        settings_info = info.get('settings') if isinstance(info.get('settings'), dict) else {}
        profile_id = settings_info.get('profile_id') if isinstance(settings_info.get('profile_id'), str) else None
        mode = settings_info.get('mode') if isinstance(settings_info.get('mode'), str) else None
        email = settings_info.get('email') if isinstance(settings_info.get('email'), str) else None
        department = settings_info.get('department') if isinstance(settings_info.get('department'), str) else None

        _delete_job_outputs(job)

        info = job.processing_info if isinstance(job.processing_info, dict) else {}
        execution = info.get('execution') if isinstance(info.get('execution'), dict) else {}
        job.processing_info = {
            **info,
            'execution': {
                **execution,
                'status': 'requeued',
                'detail': 'Job was manually restarted from the folder action.',
                'lane': job_attempts.LANE_BULK,
            },
        }
        job.status = JobStatus.PENDING
        _fence_out_attempt(job)
        job.error_message = None
        process_job.delay(job.id, effective_pipeline_profile_id(profile_id), mode, email, department)
        restarted += 1

    db.commit()
    return {
        'path': normalized,
        'restarted_jobs': restarted,
        'skipped_import_jobs': skipped_import_jobs,
        'skipped_released_jobs': skipped_released_jobs,
        'skipped_protected_jobs': skipped_protected_jobs,
    }


@router.get('/stats', response_model=DashboardStatsResponse)
def dashboard_stats(db: Session = Depends(get_db), user: User = Depends(get_current_user)) -> DashboardStatsResponse:
    processed_documents = db.scalar(
        _apply_visible_filter(select(func.count()).select_from(Job).where(Job.status == JobStatus.FINISHED), user, db=db)
    ) or 0
    failed_documents = db.scalar(
        _apply_visible_filter(select(func.count()).select_from(Job).where(Job.status == JobStatus.FAILED), user, db=db)
    ) or 0
    finished_jobs = db.scalars(
        _apply_visible_filter(select(Job).where(Job.status == JobStatus.FINISHED).options(*_JOB_BLOB_DEFER_OPTIONS), user, db=db)
    ).all()
    processed_pages = 0
    for job in finished_jobs:
        info = job.processing_info if isinstance(job.processing_info, dict) else {}
        execution = info.get('execution') if isinstance(info.get('execution'), dict) else {}
        page_count = execution.get('page_count')
        if not isinstance(page_count, int):
            structure = execution.get('structure') if isinstance(execution.get('structure'), dict) else {}
            page_count = structure.get('page_count')
        if isinstance(page_count, int):
            processed_pages += page_count

    return DashboardStatsResponse(
        processed_documents=processed_documents,
        processed_pages=processed_pages,
        errors=failed_documents,
        database_size_bytes=_resolve_database_size_bytes(db),
    )


@router.get('/jobs/{job_id}/download')
def download_markdown(
    job_id: str,
    request: Request,
    password: str | None = Depends(document_password),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> Response:
    enforce_rate_limit(request)

    job = db.get(Job, job_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Job not found')
    _require_visible(db, job, user)
    if job.status != JobStatus.FINISHED:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='Job not finished')

    # Login + visibility above are the real gate now; a per-job password (if
    # set) is only an extra defense-in-depth check for a caller who is
    # already authorized to see this job -- it never grants access on its
    # own.
    _check_job_password(job, password)

    filename = f'{job_id}.md'

    if job.result_markdown is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Result file not found')
    return Response(
        content=job.result_markdown,
        media_type='text/markdown',
        headers={'Content-Disposition': f'attachment; filename="{filename}"'},
    )


def _resolve_markdown_content(job: Job) -> str | None:
    """The job's markdown, or None -- shared by /preview and /export.json."""
    return job.result_markdown or None


@router.get('/jobs/{job_id}/preview')
def preview_markdown(
    job_id: str,
    request: Request,
    password: str | None = Depends(document_password),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> PlainTextResponse:
    enforce_rate_limit(request)

    job = db.get(Job, job_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Preview not available')
    _require_visible(db, job, user)

    _check_job_password(job, password)

    content = _resolve_markdown_content(job)
    if content is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Preview not available')
    return PlainTextResponse(content)


@router.get('/jobs/{job_id}/export.json')
def export_job_json(
    job_id: str,
    request: Request,
    password: str | None = Depends(document_password),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> Response:
    enforce_rate_limit(request)

    job = db.get(Job, job_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Job not found')
    _require_visible(db, job, user)
    if job.status != JobStatus.FINISHED:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='Job not finished')

    _check_job_password(job, password)

    content = _resolve_markdown_content(job)
    if content is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Result file not found')

    info = job.processing_info if isinstance(job.processing_info, dict) else {}
    settings_info = info.get('settings') if isinstance(info.get('settings'), dict) else {}
    execution = info.get('execution') if isinstance(info.get('execution'), dict) else {}

    owner_username: str | None = None
    owner_team: str | None = None
    if job.owner_id:
        owner = db.get(User, job.owner_id)
        if owner is not None:
            owner_username = owner.username
            if owner.team_id:
                team = db.get(Team, owner.team_id)
                owner_team = team.name if team is not None else None
    else:
        owner_username = identity_names(db, [job.technical_identity_id]).get(job.technical_identity_id)

    stem = Path(job.original_filename).stem.strip() or job.id
    filename = f'{stem}-{job.id}.json'

    payload = {
        'schema': 'weave-ingest.job-export/1',
        'job': {
            'id': job.id,
            'status': job.status.value,
            'created_at': job.created_at.isoformat(),
            'updated_at': job.updated_at.isoformat(),
        },
        'document': {
            'source_filename': job.original_filename,
            'content_sha256': job.content_sha256,
            'document_version': job.document_version,
            'previous_job_id': job.previous_job_id,
            'tags': [tag.name for tag in job.tags],
            'folder': settings_info.get('folder'),
        },
        'uploader': {
            'username': owner_username,
            'team': owner_team,
        },
        'processing': {
            'profile_id': execution.get('profile_id'),
            'profile_label': execution.get('profile_label'),
            'engine': execution.get('engine'),
            'used_fallback': execution.get('used_fallback'),
            'page_count': execution.get('page_count'),
            'quality_gate': execution.get('quality_gate'),
            'structure': execution.get('structure'),
            'converter': execution.get('converter'),
        },
        'markdown': content,
    }

    return JSONResponse(
        content=payload,
        headers={'Content-Disposition': _content_disposition('attachment', filename)},
    )


@router.get('/jobs/{job_id}/artifacts', response_model=JobArtifactListResponse)
def list_job_artifacts(
    job_id: str,
    request: Request,
    password: str | None = Depends(document_password),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> JobArtifactListResponse:
    enforce_rate_limit(request)

    job = db.get(Job, job_id, options=list(_JOB_BLOB_DEFER_OPTIONS))
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Job not found')
    _require_visible(db, job, user)

    # Same gate as /preview and /download: a password-protected job must not
    # leak artifact filenames/types/sizes without the password.
    _check_job_password(job, password)

    artifacts = db.scalars(
        select(JobArtifact)
        .where(JobArtifact.job_id == job_id)
        .order_by(JobArtifact.filename)
    ).all()
    return JobArtifactListResponse(items=[JobArtifactResponse.model_validate(artifact) for artifact in artifacts])


@router.get('/jobs/{job_id}/artifacts/{artifact_id}/content')
def get_job_artifact_content(
    job_id: str,
    artifact_id: str,
    request: Request,
    password: str | None = Depends(document_password),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> Response:
    enforce_rate_limit(request)

    job = db.get(Job, job_id, options=list(_JOB_BLOB_DEFER_OPTIONS))
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Job not found')
    _require_visible(db, job, user)
    _check_job_password(job, password)

    # The (artifact_id AND job_id) binding lives in the query itself: passing
    # your own visible job_id plus a foreign artifact_id must 404, never
    # return the foreign bytes (IDOR). Never load-by-id-then-check.
    artifact = db.scalar(
        select(JobArtifact).where(JobArtifact.id == artifact_id, JobArtifact.job_id == job_id)
    )
    if artifact is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Artifact not found')

    disposition = 'inline' if artifact.content_type in _ARTIFACT_INLINE_CONTENT_TYPES else 'attachment'
    return Response(
        content=object_store.read_bytes(db, artifact.object_id),
        # Our validated stored classification, never the remote's header.
        media_type=artifact.content_type,
        headers={
            'Content-Disposition': _content_disposition(disposition, artifact.filename),
            'X-Content-Type-Options': 'nosniff',
            'Cache-Control': 'private, max-age=3600',
        },
    )


@router.put('/jobs/{job_id}/save', response_model=JobSaveResponse)
def save_markdown(
    job_id: str,
    payload: JobSaveRequest,
    request: Request,
    password: str | None = Depends(document_password),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> JobSaveResponse:
    enforce_rate_limit(request)

    # Row lock serializes concurrent saves on the same job so the
    # max(version)+1 read below cannot race into the (job_id, version)
    # unique constraint. No-op on SQLite (single writer anyway).
    job = db.get(Job, job_id, with_for_update=True)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Job not found')
    _require_visible(db, job, user)
    _require_unreleased_job(db, job)
    if job.status != JobStatus.FINISHED:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='Job not finished')

    _check_job_password(job, password)

    content = payload.markdown.strip()
    if not content:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail='Markdown content cannot be empty')
    if not content.startswith('---\n'):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail='Markdown must start with YAML frontmatter')

    now = datetime.now(timezone.utc)
    version = record_markdown_version(db, job, payload.markdown, now)
    db.commit()

    return JobSaveResponse(
        job_id=job.id,
        version=version,
        path=None,
        updated_at=now,
    )


@router.delete('/jobs/{job_id}')
def delete_job(
    job_id: str,
    request: Request,
    password: str | None = Depends(document_password),
    withdraw: bool = False,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, str]:
    enforce_rate_limit(request)

    job = db.get(Job, job_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Job not found')
    _require_visible(db, job, user)
    _reject_benchmark_child_job(job)

    _check_job_password(job, password)

    if not withdraw and db.scalar(select(DocumentRelease.id).where(DocumentRelease.job_id == job.id)) is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail='Job has an issued portal release and cannot be deleted',
        )

    withdrawn = _withdraw_and_delete_job(db, job)
    db.commit()
    dispatch_withdrawals([job_id] if withdrawn else [])
    return {'status': 'deleted'}


def _withdraw_and_delete_job(db: Session, job: Job) -> bool:
    """Delete a job; a released one is withdrawn from Knowledge on the way
    (ADR 0008). Knowledge keeps a tombstone per job id and ignores any later
    release of it, so a release still in flight cannot bring it back.
    Returns whether a withdrawal was queued -- dispatch it after commit.

    A job without a release may have reached Knowledge too: the legacy
    document.processed workflow indexed jobs before the release gate existed,
    and a later restart leaves such a job in any status. Every deleted job is
    withdrawn as well whenever the Knowledge channel is configured; Knowledge
    treats a withdrawal of an unknown job as a no-op."""
    releases = db.scalars(select(DocumentRelease).where(DocumentRelease.job_id == job.id)).all()
    may_be_indexed = bool(releases) or publication_tasks.publication_configured()
    queued = False
    if may_be_indexed and db.get(KnowledgeWithdrawal, job.id) is None:
        db.add(KnowledgeWithdrawal(job_id=job.id))
        queued = True
    if releases:
        for release in releases:
            db.delete(release)
        # `document_releases.job_id` is ON DELETE RESTRICT.
        db.flush()
        _confirm_previous_release(db, job)
    # Profile comparisons of this document: no FK cascades from the
    # document to them, so their variant jobs go explicitly. The row lock
    # first: a comparison start holds it until its run is committed, so the
    # lookup below sees that run instead of leaving it orphaned.
    db.execute(select(Job.id).where(Job.id == job.id).with_for_update())
    delete_runs_for_document(db, job.id)
    db.delete(job)
    return queued


def _confirm_previous_release(db: Session, job: Job) -> None:
    if not publication_tasks.publication_configured():
        return
    previous = db.scalar(
        select(DocumentRelease)
        .join(Job, Job.id == DocumentRelease.job_id)
        .where(
            Job.lineage_id == job.lineage_id,
            Job.document_version < job.document_version,
            DocumentRelease.status == 'sent',
            ~newer_release_exists(),
            ~withdrawn_exists(),
        )
    )
    if previous is not None:
        previous.status = 'pending'
        previous.attempts = 0
        previous.next_attempt_at = datetime.now(timezone.utc)


def dispatch_withdrawals(job_ids: list[str]) -> None:
    """Best effort: the periodic reconciler delivers anything left pending."""
    for job_id in job_ids:
        try:
            celery_app.send_task('deliver_knowledge_withdrawal', args=[job_id])
        except Exception:  # pragma: no cover - broker outage must not fail the delete
            logger.exception('Knowledge withdrawal dispatch failed for job %s', job_id)


# The Paddle probe is a broker broadcast that blocks for seconds;
# one result is shared for _PADDLE_PROBE_CACHE_SECONDS so
# polling this admin endpoint cannot fan out a broadcast per call.
# The lock is held while probing on purpose: concurrent callers
# wait for the one probe in flight. Process-local, like the probe itself.
_PADDLE_PROBE_CACHE_SECONDS = 10.0
_paddle_probe_lock = threading.Lock()
_paddle_probe_cached: tuple[float, tuple[str, str | None, dict | None, int]] | None = None


def _paddle_probe(db: Session) -> tuple[str, str | None, dict | None, int]:
    """(status, detail, runtime capabilities, OCR worker count)."""
    global _paddle_probe_cached
    with _paddle_probe_lock:
        now = monotonic()
        if _paddle_probe_cached is None or now - _paddle_probe_cached[0] >= _PADDLE_PROBE_CACHE_SECONDS:
            _paddle_probe_cached = (now, get_paddle_status(db))
        return _paddle_probe_cached[1]


@router.get('/paddle/status', response_model=PaddleStatusResponse, dependencies=[Depends(require_admin)])
def paddle_status(db: Session = Depends(get_db)) -> PaddleStatusResponse:
    pending_jobs = db.scalar(select(func.count()).select_from(Job).where(Job.status == JobStatus.PENDING)) or 0
    db_running_jobs = db.scalar(select(func.count()).select_from(Job).where(Job.status == JobStatus.RUNNING)) or 0
    active_process_jobs = _count_active_process_jobs(db)
    running_jobs = active_process_jobs if active_process_jobs > 0 else int(db_running_jobs)

    # If DB has more RUNNING than actual active tasks, treat the delta as queued.
    if int(db_running_jobs) > running_jobs:
        pending_jobs = int(pending_jobs) + (int(db_running_jobs) - running_jobs)

    queue_total = int(pending_jobs) + int(running_jobs)

    status_name, detail, runtime_dict, running_workers = _paddle_probe(db)

    effective_status = status_name
    effective_detail = detail

    if status_name in {'stopped', 'failed'} and active_process_jobs > 0:
        effective_status = 'running'
        backlog_detail = f'Worker probe is degraded, but {active_process_jobs} job(s) are running.'
        effective_detail = f'{detail}. {backlog_detail}' if detail else backlog_detail

    runtime = RuntimeCapabilityInfo(**runtime_dict) if runtime_dict and all(
        k in runtime_dict for k in ('torch_available', 'cuda_available', 'selected_device', 'platform')
    ) else None

    # Generic details only: exception texts name hosts, ports and
    # credentials-bearing URLs; the full error goes to the log.
    database_state = 'running'
    database_detail = None
    try:
        db.execute(text('SELECT 1'))
    except Exception:
        logger.warning('paddle status: database check failed', exc_info=True)
        database_state = 'stopped'
        database_detail = 'Datenbank nicht erreichbar'

    redis_state = 'running'
    redis_detail = None
    try:
        Redis.from_url(settings.redis_url, decode_responses=True).ping()
    except Exception:
        logger.warning('paddle status: redis check failed', exc_info=True)
        redis_state = 'stopped'
        redis_detail = 'Redis nicht erreichbar'

    worker_state = 'running' if running_workers else 'stopped'
    if queue_total > 0 and not running_workers:
        worker_state = 'degraded'

    containers = [
        ContainerState(name='frontend', state='unknown', detail='Reported by browser UI only'),
        ContainerState(name='backend', state='running'),
        ContainerState(name='worker', state=worker_state, detail=f'{running_workers} Worker' if running_workers else None),
        ContainerState(name='redis', state=redis_state, detail=redis_detail),
        ContainerState(name='database', state=database_state, detail=database_detail),
    ]

    return PaddleStatusResponse(
        status=effective_status,
        detail=effective_detail,
        runtime=runtime,
        pending_jobs=int(pending_jobs),
        running_jobs=int(running_jobs),
        queue_total=queue_total,
        running_workers=running_workers,
        containers=containers,
    )


@router.get('/paddle/settings', response_model=PaddleSettingsResponse)
def get_paddle_runtime_settings(db: Session = Depends(get_db)) -> PaddleSettingsResponse:
    return PaddleSettingsResponse(**get_paddle_settings(db))


@router.get('/paddle/capabilities', response_model=PaddleCapabilitiesResponse)
def get_paddle_capability_options(db: Session = Depends(get_db)) -> PaddleCapabilitiesResponse:
    return PaddleCapabilitiesResponse(**get_paddle_capabilities(vl_connections=_enabled_vl_connections(db)))


@router.put('/paddle/settings', response_model=PaddleSettingsResponse)
def update_paddle_runtime_settings(
    payload: PaddleSettingsUpdate, db: Session = Depends(get_db), user: User = Depends(require_admin)
) -> PaddleSettingsResponse:
    update_paddle_settings(db, default_profile=payload.default_profile)
    return PaddleSettingsResponse(**get_paddle_settings(db))


def _safe_filename_stem(original_filename: str) -> str:
    """One flat, portable file stem (may be empty): only the basename after
    '/' or '\\' counts, and anything but word characters, spaces and
    `.()-` becomes '_', so no archive entry can carry a path or control
    characters out of an upload's file name."""
    basename = original_filename.replace('\\', '/').rsplit('/', 1)[-1]
    stem = Path(basename).stem.strip()
    return re.sub(r'[^\w .()\-]+', '_', stem, flags=re.UNICODE).strip(' .')


@router.get('/folders/{folder_path:path}/download')
def download_folder_markdown(
    folder_path: str, request: Request, db: Session = Depends(get_db), user: User = Depends(get_current_user)
) -> StreamingResponse:
    normalized = _sanitize_storage_path(folder_path)
    if not normalized:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail='Folder path required')
    enforce_rate_limit(request, bucket=f'portal-export:{user.id}', per_minute=EXPORTS_PER_MINUTE)

    job_ids = _folder_job_ids(
        db,
        _apply_visible_filter(select(Job.id, Job.processing_info).where(Job.status == JobStatus.FINISHED), user, db=db),
        normalized,
    )
    if not job_ids:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='No finished jobs found in this folder')

    archive = tempfile.SpooledTemporaryFile(max_size=EXPORT_SPOOL_BYTES, mode='w+b')
    exported_files = 0
    with zipfile.ZipFile(archive, mode='w', compression=zipfile.ZIP_DEFLATED) as zip_file:
        for job_id in job_ids:
            job = db.get(Job, job_id)
            if job is None or job.password_hash:
                continue

            job_folder = _job_folder_path(job)
            relative_folder = job_folder[len(normalized):].lstrip('/') if job_folder.startswith(normalized) else ''
            stem = _safe_filename_stem(job.original_filename) or job.id
            archive_name = '/'.join(filter(None, [relative_folder, f'{stem}-{job.id}.md']))

            if job.result_markdown is None:
                continue
            zip_file.writestr(archive_name, job.result_markdown)
            exported_files += 1

    if exported_files == 0:
        archive.close()
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='No downloadable markdown files found in this folder',
        )

    archive.seek(0)
    filename = f"{normalized.replace('/', '_')}-markdown.zip"
    headers = {
        'Content-Disposition': _content_disposition('attachment', filename),
    }
    return StreamingResponse(stream_spooled_file(archive), media_type='application/zip', headers=headers)


@router.delete('/folders/{folder_path:path}', response_model=FolderActionResponse)
def delete_folder(
    folder_path: str, expected_jobs: int | None = Query(default=None, ge=0),
    db: Session = Depends(get_db), user: User = Depends(get_current_user),
) -> FolderActionResponse:
    normalized = _sanitize_storage_path(folder_path)
    if not normalized:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail='Folder path required')

    folder_jobs = _load_folder_jobs(
        db, _apply_visible_filter(select(Job.id, Job.processing_info), user, db=db), normalized, _JOB_BLOB_DEFER_OPTIONS
    )
    _require_expected_folder_jobs(folder_jobs, expected_jobs)

    release_job_ids = (
        db.scalars(
            select(DocumentRelease.job_id).where(
                DocumentRelease.job_id.in_([job.id for job in folder_jobs])
            )
        ).all()
        if folder_jobs
        else []
    )
    if release_job_ids:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail='Folder contains jobs with issued portal releases and cannot be deleted',
        )
    # Deleting a protected document needs its password (single and bulk
    # delete ask for it), which a folder-wide delete cannot supply.
    if any(job.password_hash for job in folder_jobs):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail='Folder contains password-protected jobs; delete them one by one first',
        )

    withdrawn = [job.id for job in folder_jobs if _withdraw_and_delete_job(db, job)]
    deleted_jobs = len(folder_jobs)
    db.commit()
    dispatch_withdrawals(withdrawn)

    return FolderActionResponse(path=normalized, deleted_jobs=deleted_jobs)
