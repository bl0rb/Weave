"""GET /api/v1/health/providers -- for Weave-API's GET /health?deep=1 only. The
probes of this service itself use GET /health (app/main.py), which never asks a
provider: a slow reranker must not get healthy pods restarted."""

from fastapi import APIRouter, Depends
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.auth import require_caller
from app.core.db import get_db
from app.schemas.health import ProvidersHealth
from app.services.provider_health import providers_health

router = APIRouter(prefix='/api/v1')


@router.get('/health/providers', response_model=ProvidersHealth, dependencies=[Depends(require_caller('api'))])
def get_providers_health(db: Session = Depends(get_db)) -> ProvidersHealth:
    # Without the index there is no search at all: that fails as it does there.
    db.execute(text('SELECT 1'))
    db.rollback()  # gives the connection back while the providers are asked
    return providers_health()
