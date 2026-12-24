"""Rejected introspections of one identity at the same time, on real
PostgreSQL (app/api/technical_identities.py)."""

import threading
from datetime import datetime, timezone
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.api import technical_identities as identities_api
from app.models.models import TechnicalIdentity, TechnicalIdentityAudit
from app.schemas.technical_identities import TechnicalIdentityIntrospectionRequest
from app.services.security import hash_session_token

pytestmark = pytest.mark.postgres

BACKEND_DIR = Path(__file__).resolve().parent.parent
CALLERS, CALLS = 8, 5


def test_concurrent_denials_share_one_row_and_none_is_lost(postgres_url, monkeypatch):
    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 22, 10, 30, tzinfo=timezone.utc)

    monkeypatch.setattr(identities_api, 'datetime', FixedClock)
    cfg = Config()
    cfg.set_main_option('script_location', str(BACKEND_DIR / 'alembic'))
    command.upgrade(cfg, 'head')
    engine = create_engine(postgres_url, future=True, pool_size=CALLERS)
    sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    with sessions() as db:
        db.add(TechnicalIdentity(
            id='agent', name='Agent', token_hash=hash_session_token('wti_agent'), token_prefix='wti_agent',
            revoked_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        ))
        db.commit()
    barrier = threading.Barrier(CALLERS)
    failures: list[Exception] = []

    def denied():
        try:
            barrier.wait(timeout=10)
            for _ in range(CALLS):
                with sessions() as db:
                    answer = identities_api.introspect_technical_identity(
                        TechnicalIdentityIntrospectionRequest(token='wti_agent'), db=db,
                    )
                    assert answer.active is False
        except Exception as exc:  # noqa: BLE001 - compared below
            failures.append(exc)

    threads = [threading.Thread(target=denied) for _ in range(CALLERS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert failures == []
    with sessions() as db:
        rows = db.scalars(select(TechnicalIdentityAudit)).all()
        assert [row.details.get('count') for row in rows] == [CALLERS * CALLS]
    engine.dispose()
