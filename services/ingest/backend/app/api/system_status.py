from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, require_admin
from app.database.session import get_db
from app.schemas.system_status import AdminSystemStatusResponse, SystemStatusResponse
from app.services.system_status import system_status, version_report

router = APIRouter(prefix='/api/v1/system-status', tags=['system-status'], dependencies=[Depends(get_current_user)])
router_admin = APIRouter(
    prefix='/api/v1/auth/admin/system-status', tags=['system-status-admin'], dependencies=[Depends(require_admin)]
)


@router.get('', response_model=SystemStatusResponse)
def get_system_status(db: Session = Depends(get_db)) -> dict:
    return system_status(db)


@router_admin.get('', response_model=AdminSystemStatusResponse)
def get_admin_system_status(
    refresh: bool = False,
    frontend_version: str | None = Query(None, max_length=64, pattern=r'^[0-9A-Za-z.+-]+$'),
    db: Session = Depends(get_db),
) -> dict:
    """Every component with latency and detail; ``refresh`` skips the short cache.

    ``frontend_version`` is the portal's own WEAVE_VERSION (it has no health
    route to probe) and joins the version comparison.
    """
    result = system_status(db, refresh=refresh)
    # The probe round is cached and shared: build the report on a copy.
    return {**result, 'versions': version_report(result, frontend_version)}
