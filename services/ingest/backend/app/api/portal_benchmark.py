"""Profile comparison of a portal document ('Profile vergleichen').

The document's stored upload is processed with three profiles, each as a
hidden variant job (Job.benchmark_run_id, see BenchmarkRun). From the first
FINISHED variant on the results are aligned section by section
(document_diff.align_sections; variants without a result yet count as
none), and the user adopts one FINISHED variant:
its complete extraction replaces the document's in place, the same way
'Neu verarbeiten' (portal.reprocess_portal_document -> routes.restart_job)
replaces it, and the other variants are deleted. The API itself accepts a
FINISHED variant before the others are terminal; variants still running are
then deleted too and their worker stops before its next page or chunk
without writing a result (benchmark_runs.delete_variant_jobs; the heartbeat
finds the claim gone). Variants run as ordinary process_job tasks on the OCR
queue, with no per-profile timeout or restart; a single queued or running
variant can be cancelled (FAILED, execution.status 'cancelled'). The run
status is derived from the variants on every read (_run_status).

Offered exactly where reprocessing is: the same people (_job_is_controlled)
and the same preconditions (unreleased, not protected, FINISHED or FAILED,
not an imported page, import run finished, not running), checked again on
adoption together with the markdown_sha256 optimistic lock. Reading a
comparison needs only the document's visibility. One open comparison per
document: starting a new one deletes the previous unadopted one.

Variant jobs carry no collection_id, webhook_connection_id, lineage or
predecessor, so they never surface as documents, chain onto the document or
fire webhooks; every listing already excludes benchmark_run_id rows.
"""

from __future__ import annotations

import copy
import logging
import uuid
from datetime import datetime, timezone

import yaml
from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select

from app.api.deps import get_current_user
from app.api.portal import (
    _collection_for_job,
    _import_run_finished,
    _job_is_controlled,
    _load_visible_job,
    _protected,
    _settings_for_job,
)
from app.api.routes import _active_process_job_ids, _delete_job_outputs, _enabled_vl_connections, _is_import_page_job
from app.database.session import get_db
from app.models.models import BenchmarkRun, Collection, DocumentRelease, Job, JobArtifact, JobStatus, User
from app.schemas.portal_benchmark import (
    PortalBenchmarkAdoptRequest,
    PortalBenchmarkResponse,
    PortalBenchmarkStartRequest,
    PortalBenchmarkVariant,
)
from app.services import job_attempts
from app.services.benchmark_runs import delete_run, delete_variant_jobs
from app.services.document_diff import align_sections
from app.services.paddle_service import effective_pipeline_profile_id, get_paddle_capabilities, resolve_profile_selection
from app.services.publications import PublicationValidationError, _parse_frontmatter, canonical_snapshot
from app.services.security import enforce_rate_limit
from app.workers import webhook_tasks
from app.workers.tasks import enqueue_process_job, process_job  # noqa: F401 (process_job: tests patch its delay here)

logger = logging.getLogger(__name__)
router = APIRouter(prefix='/api/v1/portal')

# Each start queues three full conversions (VL profiles call an external
# API): a budget of its own, separate from the general request limit.
_BENCHMARK_STARTS_PER_MINUTE = 5
_TERMINAL = (JobStatus.FINISHED, JobStatus.FAILED)


def _str(value) -> str | None:
    return value if isinstance(value, str) else None


def _require_control(db, job: Job, user: User) -> Collection:
    """The reprocess gate (portal.reprocess_portal_document), in its order."""
    collection = _collection_for_job(db, job)
    if collection is None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='Job has no known collection')
    if not _job_is_controlled(db, job, collection, user):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail='User cannot compare profiles for this document')
    if db.scalar(select(DocumentRelease.id).where(DocumentRelease.job_id == job.id)) is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail='Job has an issued portal release; a new document version is required',
        )
    _protected(job)
    if job.status not in _TERMINAL:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='Job is not eligible for a profile comparison')
    if _is_import_page_job(job):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='Imported pages cannot be reprocessed')
    if not _import_run_finished(db, job):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='Import run is not finished')
    if job.id in _active_process_job_ids(db):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='Job is currently running')
    return collection


def _current_digest(db, job: Job, collection: Collection) -> str:
    try:
        _snapshot, digest, _frontmatter = canonical_snapshot(db, job, collection)
    except PublicationValidationError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return digest


def _require_digest(db, job: Job, collection: Collection, supplied: str) -> str:
    digest = _current_digest(db, job, collection)
    if digest != supplied.lower():
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='Markdown changed; refresh the document preview')
    return digest


def _run_status(statuses: list[JobStatus]) -> str:
    """pending while nothing started; completed when all are terminal and one
    FINISHED; failed when all are terminal and none FINISHED; else running."""
    if not statuses or all(value == JobStatus.PENDING for value in statuses):
        return 'pending'
    if all(value in _TERMINAL for value in statuses):
        return 'completed' if any(value == JobStatus.FINISHED for value in statuses) else 'failed'
    return 'running'


def _variant_jobs(db, run: BenchmarkRun) -> list[Job]:
    jobs = db.scalars(select(Job).where(Job.benchmark_run_id == run.id)).all()

    def order(job: Job):
        index = _settings_for_job(job).get('variant_index')
        return (index if isinstance(index, int) else 99, job.created_at)

    return sorted(jobs, key=order)


def _variant(job: Job, labels: dict[str, str]) -> PortalBenchmarkVariant:
    info = job.processing_info if isinstance(job.processing_info, dict) else {}
    settings_info = _settings_for_job(job)
    execution = info.get('execution') if isinstance(info.get('execution'), dict) else {}
    profile_id = _str(settings_info.get('requested_profile_id')) or _str(settings_info.get('profile_id')) or ''
    variant_label = _str(settings_info.get('variant_label'))
    label = labels.get(profile_id) or (f'VL: {variant_label}' if variant_label else profile_id)
    finished = job.status == JobStatus.FINISHED
    quality = execution.get('quality_gate') if isinstance(execution.get('quality_gate'), dict) else {}
    duration = execution.get('duration_seconds')
    page_count = execution.get('page_count')
    markdown = job.result_markdown if finished else None
    return PortalBenchmarkVariant(
        job_id=job.id,
        profile_id=profile_id,
        label=label,
        kind='vl' if profile_id.startswith('vl:') else 'ocr',
        status=job.status.value if hasattr(job.status, 'value') else str(job.status),
        error_message=job.error_message if job.status == JobStatus.FAILED else None,
        quality_grade=_str(quality.get('grade')) if finished else None,
        duration_seconds=duration if isinstance(duration, (int, float)) and not isinstance(duration, bool) else None,
        page_count=page_count if finished and isinstance(page_count, int) else None,
        used_fallback=bool(execution.get('used_fallback')) if finished else None,
        output_chars=len(markdown) if markdown is not None else None,
        cancelled=job.status == JobStatus.FAILED and execution.get('status') == 'cancelled',
    )


def _response(db, job: Job, run: BenchmarkRun) -> PortalBenchmarkResponse:
    jobs = _variant_jobs(db, run)
    labels = {
        profile['value']: profile['label']
        for profile in get_paddle_capabilities(vl_connections=_enabled_vl_connections(db))['profiles']
    }
    statuses = [variant.status for variant in jobs]
    collection = _collection_for_job(db, job)
    try:
        current = canonical_snapshot(db, job, collection)[1] if collection is not None else None
    except PublicationValidationError:
        current = None
    sections = None
    # From the first finished variant on; a variant still processing
    # counts as without a result until it finishes.
    # Also once every variant is terminal without a result (all failed or
    # cancelled): an empty list, no 'still processing'.
    if run.adopted_at is None and jobs and (
        any(value == JobStatus.FINISHED for value in statuses) or all(value in _TERMINAL for value in statuses)
    ):
        aligned = align_sections([
            variant.result_markdown if variant.status == JobStatus.FINISHED else None for variant in jobs
        ])
        sections = aligned['sections']
    adopted_by = db.get(User, run.adopted_by_id) if run.adopted_by_id else None
    return PortalBenchmarkResponse(
        id=run.id,
        document_id=job.id,
        status=_run_status(statuses),
        created_at=run.created_at,
        stale=current is None or current != run.source_markdown_sha256,
        adopted_job_id=run.adopted_job_id,
        adopted_at=run.adopted_at,
        adopted_by=adopted_by.username if adopted_by is not None else None,
        variants=[_variant(variant, labels) for variant in jobs],
        sections=sections,
    )


def _with_document_identity(markdown: str, job: Job) -> str:
    """The variant's markdown with the document's identity in its frontmatter,
    as the worker would have written it for the document itself (restart_job):
    the variant ran as its own hidden job, without collection or lineage.
    The body stays byte-for-byte unchanged."""
    try:
        variant_frontmatter, body = _parse_frontmatter(markdown)
    except PublicationValidationError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    settings_info = _settings_for_job(job)
    collection_slug = _str(settings_info.get('collection_slug'))
    collection_name = _str(settings_info.get('collection_name'))
    frontmatter: dict = {}
    for key, value in variant_frontmatter.items():
        if key in ('collection', 'collection_name', 'previous_job_id'):
            continue
        if key == 'job_id':
            if collection_slug:
                frontmatter['collection'] = collection_slug
            if collection_name:
                frontmatter['collection_name'] = collection_name
            value = job.id
        elif key == 'document_version':
            value = job.document_version
        elif key == 'content_sha256':
            value = job.content_sha256
        frontmatter[key] = value
        if key == 'content_sha256' and job.previous_job_id:
            frontmatter['previous_job_id'] = job.previous_job_id
    frontmatter['job_id'] = job.id
    frontmatter['document_version'] = job.document_version
    if job.content_sha256:
        frontmatter['content_sha256'] = job.content_sha256
    if job.previous_job_id:
        frontmatter['previous_job_id'] = job.previous_job_id
    dumped = yaml.safe_dump(frontmatter, default_flow_style=False, allow_unicode=True, sort_keys=False)
    return f'---\n{dumped}---\n{body}'


def _latest_run(db, job_id: str) -> BenchmarkRun | None:
    return db.scalars(
        select(BenchmarkRun)
        .where(BenchmarkRun.source_job_id == job_id)
        .order_by(BenchmarkRun.created_at.desc())
        .limit(1)
    ).first()


@router.post(
    '/documents/{job_id}/benchmark',
    response_model=PortalBenchmarkResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
def start_portal_benchmark(
    job_id: str,
    request: Request,
    payload: PortalBenchmarkStartRequest,
    db=Depends(get_db),
    user: User = Depends(get_current_user),
) -> PortalBenchmarkResponse:
    enforce_rate_limit(request)
    job = _load_visible_job(db, job_id, user, for_update=True)
    collection = _require_control(db, job, user)
    digest = _require_digest(db, job, collection, payload.markdown_sha256)
    enforce_rate_limit(request, bucket='portal-benchmark', per_minute=_BENCHMARK_STARTS_PER_MINUTE)

    # The same access rule as restart_job: any profile the server offers.
    known = {
        profile['value'] for profile in get_paddle_capabilities(vl_connections=_enabled_vl_connections(db))['profiles']
    }
    for profile_id in payload.profile_ids:
        if profile_id not in known:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=f"Unknown profile '{profile_id}'")
    resolved = [resolve_profile_selection(db, profile_id) for profile_id in payload.profile_ids]

    # One open comparison per document: an unadopted older one goes.
    for previous in db.scalars(
        select(BenchmarkRun).where(BenchmarkRun.source_job_id == job.id, BenchmarkRun.adopted_at.is_(None))
    ).all():
        delete_run(db, previous)

    document_settings = _settings_for_job(job)
    mode = _str(document_settings.get('mode'))
    email = _str(document_settings.get('email'))
    department = _str(document_settings.get('department'))
    run = BenchmarkRun(
        id=str(uuid.uuid4()),
        owner_id=user.id,
        original_filename=job.original_filename,
        content_sha256=job.content_sha256 or '',
        source_job_id=job.id,
        source_markdown_sha256=digest,
    )
    db.add(run)
    variants: list[tuple[Job, str]] = []
    for index, (profile_id, fields) in enumerate(zip(payload.profile_ids, resolved)):
        # Only what the conversion needs: no collection_id (portal lists),
        # no webhook_connection_id (webhooks), no import/reingest/review
        # state. The worker writes the frontmatter from mode/email/
        # department and the tags, so they are the document's own.
        variant_settings: dict = {
            'mode': mode,
            'email': email,
            'department': department,
            'profile_id': profile_id,
            'requested_profile_id': profile_id,
            'benchmark_run_id': run.id,
            'variant_kind': 'vl' if profile_id.startswith('vl:') else 'ocr',
            'variant_index': index,
            **fields,
        }
        if isinstance(document_settings.get('transcript_instructions'), str):
            variant_settings['transcript_instructions'] = document_settings['transcript_instructions']
        variant = Job(
            id=str(uuid.uuid4()),
            original_filename=job.original_filename,
            # All three process the document's stored upload: same object.
            upload_path=job.upload_path,
            upload_object_id=job.upload_object_id,
            upload_mime_type=job.upload_mime_type,
            upload_size_bytes=job.upload_size_bytes,
            status=JobStatus.PENDING,
            # Sent right after the commit below; the PENDING sweep re-sends a lost one.
            processing_info=job_attempts.with_lane(job_attempts.mark_queued({'settings': variant_settings}), True),
            owner_id=job.owner_id,
            technical_identity_id=job.technical_identity_id,
            content_sha256=job.content_sha256,
            # Its own lineage (no previous_job_id/lineage_id): never part of
            # the document's version chain.
            document_version=1,
            previous_job_id=None,
            benchmark_run_id=run.id,
            tags=list(job.tags),
        )
        db.add(variant)
        variants.append((variant, profile_id))
    db.commit()

    for variant, profile_id in variants:
        # Someone waits for the comparison: the interactive lane.
        enqueue_process_job(
            variant.id, effective_pipeline_profile_id(profile_id), mode, email, department, interactive=True,
        )
    return _response(db, job, run)


@router.get('/documents/{job_id}/benchmark', response_model=PortalBenchmarkResponse | None)
def get_portal_benchmark(
    job_id: str, db=Depends(get_db), user: User = Depends(get_current_user)
) -> PortalBenchmarkResponse | None:
    """The document's latest comparison, or null when it has none."""
    job = _load_visible_job(db, job_id, user)
    _protected(job)
    if _collection_for_job(db, job) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Document collection not found')
    run = _latest_run(db, job.id)
    return _response(db, job, run) if run is not None else None


@router.post('/documents/{job_id}/benchmark/variants/{variant_id}/cancel', response_model=PortalBenchmarkResponse)
def cancel_portal_benchmark_variant(
    job_id: str,
    variant_id: str,
    request: Request,
    db=Depends(get_db),
    user: User = Depends(get_current_user),
) -> PortalBenchmarkResponse:
    """Stop one variant that is still queued or running. It ends FAILED
    (execution.status 'cancelled', `cancelled` in the response) and its claim
    is withdrawn: the worker stops the conversion at its next page or chunk,
    and neither its result nor a still queued message is written. The same
    people who may start a comparison may cancel."""
    enforce_rate_limit(request)
    job = _load_visible_job(db, job_id, user, for_update=True)
    collection = _collection_for_job(db, job)
    if collection is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Document collection not found')
    if not _job_is_controlled(db, job, collection, user):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail='User cannot compare profiles for this document')
    _protected(job)
    variant = db.get(Job, variant_id, with_for_update=True)
    run = db.get(BenchmarkRun, variant.benchmark_run_id) if variant is not None and variant.benchmark_run_id else None
    if run is None or run.source_job_id != job.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Comparison result not found')
    if run.adopted_at is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='A result of this comparison was already adopted')
    if variant.status not in (JobStatus.PENDING, JobStatus.RUNNING):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='This result is no longer processing')
    now = datetime.now(timezone.utc)
    info = job_attempts.close_attempt(
        variant.processing_info, outcome=job_attempts.LOST, cause=job_attempts.CAUSE_CANCELLED, ended_at=now,
    )
    execution = info.get('execution') if isinstance(info.get('execution'), dict) else {}
    info['execution'] = {**execution, 'status': 'cancelled', 'cancelled_at': now.isoformat(), 'cancelled_by': user.id}
    variant.processing_info = info
    variant.status = JobStatus.FAILED
    variant.claim_token = None
    variant.error_message = 'Cancelled'
    db.commit()
    logger.info('benchmark variant %s of document %s cancelled by user %s', variant.id, job.id, user.id)
    return _response(db, job, run)


@router.post('/documents/{job_id}/benchmark/adopt', response_model=PortalBenchmarkResponse)
def adopt_portal_benchmark(
    job_id: str,
    request: Request,
    payload: PortalBenchmarkAdoptRequest,
    db=Depends(get_db),
    user: User = Depends(get_current_user),
) -> PortalBenchmarkResponse:
    enforce_rate_limit(request)
    job = _load_visible_job(db, job_id, user, for_update=True)
    collection = _require_control(db, job, user)
    digest = _require_digest(db, job, collection, payload.markdown_sha256)

    variant = db.get(Job, payload.variant_job_id, with_for_update=True)
    run = db.get(BenchmarkRun, variant.benchmark_run_id) if variant is not None and variant.benchmark_run_id else None
    if run is None or run.source_job_id != job.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Comparison result not found')
    if run.adopted_at is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='A result of this comparison was already adopted')
    if run.source_markdown_sha256 != digest:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail='The document changed after the comparison started; start a new comparison',
        )
    markdown = variant.result_markdown if variant.status == JobStatus.FINISHED else None
    if not markdown or not markdown.strip():
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='This result is not finished')
    markdown = _with_document_identity(markdown, job)

    variant_info = variant.processing_info if isinstance(variant.processing_info, dict) else {}
    variant_settings = _settings_for_job(variant)
    variant_execution = variant_info.get('execution') if isinstance(variant_info.get('execution'), dict) else {}
    profile_id = _str(variant_settings.get('requested_profile_id')) or _str(variant_settings.get('profile_id'))

    # Replace the complete extraction in place, like restart_job: the
    # editor history goes with the old result, the previous profile is kept.
    _delete_job_outputs(job)
    info = copy.deepcopy(job.processing_info) if isinstance(job.processing_info, dict) else {}
    # A skip/park decision was about the old result.
    info.pop('portal_review', None)
    next_settings = dict(info.get('settings')) if isinstance(info.get('settings'), dict) else {}
    current_profile = _str(next_settings.get('profile_id'))
    next_settings.pop('vl_connection_id', None)
    next_settings.pop('variant_label', None)
    next_settings['previous_profile_id'] = current_profile
    next_settings['requested_profile_id'] = profile_id
    next_settings['profile_id'] = _str(variant_settings.get('profile_id')) or profile_id
    for key in ('vl_connection_id', 'variant_label', 'default_profile', 'timeout_seconds'):
        if key in variant_settings:
            next_settings[key] = variant_settings[key]
    info['settings'] = next_settings
    info['execution'] = {
        **copy.deepcopy(variant_execution),
        'detail': f'Adopted from profile comparison {run.id} with profile {profile_id} (previous: {current_profile}).',
        # Adoption is a reviewer's action without an inline auto-release:
        # the auto-release sweep must not read the variant's
        # finished_at as a missed one.
        'adopted_from_comparison': run.id,
    }
    if isinstance(variant_info.get('runtime'), dict):
        info['runtime'] = copy.deepcopy(variant_info['runtime'])
    job.processing_info = info
    job.result_markdown = markdown
    job.status = JobStatus.FINISHED
    job.error_message = None

    variant_artifacts = db.scalars(select(JobArtifact).where(JobArtifact.job_id == variant.id)).all()
    if variant_artifacts:
        for artifact in db.scalars(select(JobArtifact).where(JobArtifact.job_id == job.id)).all():
            db.delete(artifact)
        db.flush()  # uq_job_artifacts_job_id_filename
        for artifact in variant_artifacts:
            db.add(JobArtifact(
                job_id=job.id, kind=artifact.kind, filename=artifact.filename, content_type=artifact.content_type,
                object_id=artifact.object_id, size_bytes=artifact.size_bytes, source_url=artifact.source_url,
                sha256=artifact.sha256,
            ))

    run.adopted_job_id = variant.id
    run.adopted_at = datetime.now(timezone.utc)
    run.adopted_by_id = user.id
    # The adopted variant stays as the record of what was adopted.
    delete_variant_jobs(db, run, keep_job_id=variant.id)
    # New processed content, like the end of a reprocess (tasks.process_job):
    # the document's own webhook subscription is told about it. Staged so the
    # deliveries commit with the adoption and are enqueued after it.
    staged: list = []
    for event in ('job.finished', 'document.processed'):
        try:
            staged += webhook_tasks.stage_job_event(db, job, event)
        except Exception:  # pragma: no cover - webhooks must never break the adoption
            logger.exception('webhook dispatch failed for job %s (%s)', job.id, event)
    db.commit()
    logger.info('document %s adopted comparison variant %s (profile %s)', job.id, variant.id, profile_id)
    webhook_tasks.enqueue_deliveries(staged)
    return _response(db, job, run)
