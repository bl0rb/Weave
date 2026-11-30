import hmac
from datetime import datetime

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Query, status
from sqlalchemy import and_, case, func, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.db import get_db
from app.models.models import Chunk, Document, DocumentStatus, KnowledgeCard
from app.services import reindex_runs
from app.services.embeddings import refresh_control_plane
from app.workers.tasks import ONLY_STALE_HEADER, REINDEX_TASK_NAME, RUN_ID_HEADER, reindex_all

router = APIRouter(prefix='/api/v1/internal/reindex', tags=['internal-reindex'])


def _require_reindex_token(x_weave_reindex_token: str | None) -> None:
    expected = settings.weave_ingest_webhook_secret
    if not expected:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail='service misconfigured')
    if not x_weave_reindex_token or not hmac.compare_digest(x_weave_reindex_token, expected):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='invalid reindex token')


@router.post('')
def start_reindex(
    only_stale: bool = Body(default=False, embed=True),
    x_weave_reindex_token: str | None = Header(default=None),
    db: Session = Depends(get_db),
) -> dict[str, str]:
    """Claim and enqueue a re-embedding run (`only_stale`: only documents not
    on the current model yet). 409 while one is queued or running -- see
    app/services/reindex_runs.py."""
    _require_reindex_token(x_weave_reindex_token)
    # A run still embedding with a model the admin has since replaced is
    # superseded instead of blocking the new one (its worker stops at its
    # next heartbeat).
    refresh_control_plane()
    run_id = reindex_runs.claim(db, only_stale=only_stale, model=settings.embedding_model)
    if run_id is None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='reindex already running')
    try:
        task = reindex_all.apply_async(headers={RUN_ID_HEADER: run_id, ONLY_STALE_HEADER: only_stale})
    except Exception as exc:  # broker down: free the claim again
        reindex_runs.release(db, run_id)
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail='queue unavailable') from exc
    return {'status': 'started', 'task_id': task.id, 'task_name': REINDEX_TASK_NAME, 'run_id': run_id}


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _per_document(db: Session, table, model: str):
    """(document_id, collection_slug, rows, rows on `model`) of `table`
    for indexed documents -- one pass over the table."""
    current = and_(table.embedding_model == model, table.embedding.is_not(None))
    slug = table.collection_slug if table is KnowledgeCard else Document.collection_slug
    return db.execute(
        select(table.document_id, slug, func.count(), func.coalesce(func.sum(case((current, 1), else_=0)), 0))
        .select_from(table)
        .join(Document, Document.id == table.document_id)
        .where(Document.status == DocumentStatus.INDEXED)
        .group_by(table.document_id, slug)
    ).all()


@router.get('/status')
def reindex_status(
    provider: str | None = Query(default=None, max_length=32),
    base_url: str | None = Query(default=None, max_length=1024),
    model: str | None = Query(default=None, max_length=255),
    x_weave_reindex_token: str | None = Header(default=None),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """Progress of a model change for Weave-Ingest's admin UI (its
    reindex-status proxy). Counted from the data, not estimated: how many
    chunks and cards of indexed documents carry a vector of the configured
    model -- Retrieval ignores every other one -- plus the run state.
    `full_run_current` says whether the last complete full run used the
    configured provider, endpoint and model (None: no such run recorded):
    a provider change under the same model name is invisible in the rows.
    Weave-Ingest passes its configuration as `provider`/`base_url`/`model`;
    without them this service asks Ingest itself.
    `total`/`by_status`/`newest_updated_at` are the older document counts."""
    _require_reindex_token(x_weave_reindex_token)
    rows = db.execute(select(Document.status, func.count()).group_by(Document.status)).all()
    by_status = {(value.value if hasattr(value, 'value') else value): count for value, count in rows}
    total = sum(by_status.values())
    newest_updated_at = db.scalar(select(func.max(Document.updated_at)))

    if model is None:
        refresh_control_plane()
        provider, base_url, model = settings.embedding_provider, settings.embedding_base_url, settings.embedding_model
    stale: set = set()
    chunks_total = chunks_current = cards_total = cards_current = 0
    for document_id, _slug, count, on_model in _per_document(db, Chunk, model):
        chunks_total += count
        chunks_current += on_model
        if on_model < count:
            stale.add(document_id)
    stale_cards: dict[str, int] = {}
    for document_id, slug, count, on_model in _per_document(db, KnowledgeCard, model):
        cards_total += count
        cards_current += on_model
        if on_model < count:
            stale.add(document_id)
            stale_cards[slug] = stale_cards.get(slug, 0) + int(count - on_model)
    run = reindex_runs.state(db)
    fingerprint = reindex_runs.fingerprint(provider or '', base_url or '', model)
    return {
        'total': total,
        'by_status': by_status,
        'newest_updated_at': _iso(newest_updated_at),
        'model': model,
        'documents_stale': len(stale),
        'chunks_total': int(chunks_total),
        'chunks_current': int(chunks_current),
        'cards_total': int(cards_total),
        'cards_current': int(cards_current),
        'cards_stale_by_collection': stale_cards,
        'full_run_current': None if run.full_fingerprint is None else run.full_fingerprint == fingerprint,
        'run': {
            'phase': reindex_runs.phase(run),
            'only_stale': run.only_stale,
            'model': run.model,
            'requested_at': _iso(run.requested_at),
            'started_at': _iso(run.started_at),
            'finished_at': _iso(run.finished_at),
            'total': run.total,
            'processed': run.processed,
            'failed': run.failed,
            'error': run.error,
        },
    }
