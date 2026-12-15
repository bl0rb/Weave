"""Memory build claims on real PostgreSQL: the build claim travels as ISO 8601 text in a
message header and is compared with `building_since` (timestamptz) -- the
equality must hold to the microsecond and fail for any other claim."""

from datetime import datetime, timedelta, timezone

import pytest
from alembic import command
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.models.models import KnowledgeMemory
from app.services import memory
from tests.test_postgres_migrations import _config

pytestmark = pytest.mark.postgres


def test_build_claim_cas_roundtrip_postgres(postgres_url, monkeypatch):
    command.upgrade(_config(), 'head')
    engine = create_engine(postgres_url, future=True)
    sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(memory, 'refresh_settings', lambda: None)
    monkeypatch.setattr(memory, 'enabled', lambda: True)
    try:
        with sessions() as db:
            db.add(KnowledgeMemory(
                kind=memory.KIND_COLLECTION, collection_slug='personal',
                dirty_since=datetime.now(timezone.utc) - timedelta(days=1),
            ))
            db.commit()
            [(slug, claimed_at)] = memory.claim_due_builds(db)
            assert slug == 'personal' and '.' in claimed_at  # microseconds survive

            older = (datetime.fromisoformat(claimed_at) - timedelta(microseconds=1)).isoformat()
            assert not memory._take_claim(db, slug, older, building_since=None)
            assert memory._take_claim(db, slug, claimed_at, building_since=None)
            assert db.get(KnowledgeMemory, db.query(KnowledgeMemory.id).scalar()).building_since is None
    finally:
        engine.dispose()
