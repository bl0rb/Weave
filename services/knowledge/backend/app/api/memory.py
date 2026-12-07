"""Knowledge memory admin surface (ADR-0009) for Weave-Ingest's admin UI:
metrics and a manual rebuild. Same internal admin credential as the
reindex routes (app/api/reindex.py, `require_admin_token`); Ingest proxies
both, the browser never talks to this service directly."""

from fastapi import APIRouter, Body, Depends
from sqlalchemy.orm import Session

from app.core.auth import require_admin_token
from app.core.db import get_db
from app.services import memory

router = APIRouter(
    prefix='/api/v1/internal/memory', tags=['internal-memory'], dependencies=[Depends(require_admin_token)]
)


@router.get('/status')
def memory_status(db: Session = Depends(get_db)) -> dict:
    return memory.memory_status(db)


@router.post('/rebuild')
def memory_rebuild(
    collection: str | None = Body(default=None, embed=True),
    full: bool = Body(default=True, embed=True),
    db: Session = Depends(get_db),
) -> dict:
    busy: list[str] = []
    queued = memory.request_rebuild(db, collection, full=full, busy=busy)
    return {'queued': queued, 'busy': busy}
