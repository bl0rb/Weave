"""GET /api/v1/portal/sidebar-summary: the sidebar's three badges and its
activity count in one request instead of six on every route change.

Each value is computed by the code behind the endpoint it replaces, so it
equals what that endpoint reports for the same caller and shares its
visibility rules (no second copy of any access check):

- review_documents   GET /portal/documents?review_state=review -> total
- review_tasks_open  GET /portal/review-tasks/count -> open
- changes_unread     GET /portal/changes/count -> unread
- active_work        GET /search?status=RUNNING|PENDING&limit=0 -> total (each)
                     + GET /import/runs?active=true -> number of items

Registered in app/main.py behind the same require_knowledge_access +
origin_guard gates as those routers. The individual endpoints stay.
"""

from fastapi import APIRouter, Depends
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.api.document_freshness import count_unread_changes
from app.api.import_routes import _visible_run_filter
from app.api.portal import list_portal_documents
from app.api.review_tasks import count_review_tasks
from app.api.routes import _job_count
from app.database.session import get_db
from app.models.models import ImportRun, ImportRunStatus, JobStatus, User
from app.schemas.portal import SidebarSummaryResponse

router = APIRouter(prefix='/api/v1/portal')


def _active_import_runs(db: Session, user: User) -> int:
    # Same filter as list_import_runs(active=True).
    query = select(func.count(ImportRun.id)).where(ImportRun.status.in_([ImportRunStatus.PENDING, ImportRunStatus.RUNNING]))
    visible_filter = _visible_run_filter(user, db)
    if visible_filter is not None:
        query = query.where(visible_filter)
    return db.scalar(query) or 0


@router.get('/sidebar-summary', response_model=SidebarSummaryResponse)
def sidebar_summary(db: Session = Depends(get_db), user: User = Depends(get_current_user)) -> SidebarSummaryResponse:
    # Called as plain functions, every parameter is passed explicitly (an
    # omitted one would be its FastAPI Query() marker, not its default).
    # limit=0: only `total` is needed, so no document row is resolved.
    review_documents = list_portal_documents(
        collection_id=None, review_only=False, review_state='review', quality_grade=None, import_scope=None,
        q=None, source=None, released_by_me=False, offset=0, limit=0, db=db, user=user,
    ).total
    return SidebarSummaryResponse(
        review_documents=review_documents,
        review_tasks_open=count_review_tasks(db=db, user=user).open,
        changes_unread=count_unread_changes(db=db, user=user).unread,
        active_work=(
            _job_count(db, user, status_filter=JobStatus.RUNNING)
            + _job_count(db, user, status_filter=JobStatus.PENDING)
            + _active_import_runs(db, user)
        ),
    )
