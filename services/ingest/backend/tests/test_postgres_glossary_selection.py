"""Two replacements of one knowledge space's glossary selection at the same
time, on real PostgreSQL (app/api/glossary.py)."""

import threading
import time
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.api import glossary as glossary_api
from app.models.models import (
    Collection,
    CollectionGlossarySelection,
    GlossaryEntry,
    GlossaryEntryStatus,
    User,
    UserRole,
)
from app.schemas.glossary import CollectionGlossaryUpdateRequest

pytestmark = pytest.mark.postgres

BACKEND_DIR = Path(__file__).resolve().parent.parent


@pytest.fixture
def sessions(postgres_url, monkeypatch):
    cfg = Config()
    cfg.set_main_option('script_location', str(BACKEND_DIR / 'alembic'))
    command.upgrade(cfg, 'head')
    monkeypatch.setattr(glossary_api, 'enforce_rate_limit', lambda request: None)
    engine = create_engine(postgres_url, future=True)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    with factory() as db:
        db.add(User(
            id='admin', username='admin', email='admin@example.com', password_hash='x', role=UserRole.ADMIN, is_active=True,
        ))
        db.add(Collection(id='space', slug='space', name='Space', description='Zweck'))
        for entry_id in ('a', 'b'):
            db.add(GlossaryEntry(
                id=entry_id, term=entry_id, meaning=f'Bedeutung {entry_id}', status=GlossaryEntryStatus.APPROVED.value,
            ))
        db.commit()
    yield factory
    engine.dispose()


@pytest.mark.parametrize('second_entry', ['a', 'b'])
def test_concurrent_replacements_leave_the_later_selection(sessions, second_entry):
    ready, go_on = threading.Event(), threading.Event()
    results: dict[str, object] = {}

    def replace(name, entry_id):
        with sessions() as db:
            if name == 'first':
                commit = db.commit

                def paused():
                    ready.set()
                    go_on.wait(timeout=10)
                    commit()

                db.commit = paused
            try:
                payload = CollectionGlossaryUpdateRequest(items=[{'entry_id': entry_id, 'override_meaning': name}])
                response = glossary_api.update_collection_glossary('space', payload, None, db=db, user=db.get(User, 'admin'))
                results[name] = [item.entry_id for item in response.items]
            except Exception as exc:  # noqa: BLE001 - compared below
                results[name] = exc

    first = threading.Thread(target=replace, args=('first', 'a'))
    second = threading.Thread(target=replace, args=('second', second_entry))
    first.start()
    assert ready.wait(timeout=10)
    second.start()
    time.sleep(0.5)
    go_on.set()
    for thread in (first, second):
        thread.join(timeout=20)
    assert results['second'] == [second_entry]
    assert not isinstance(results['first'], Exception), results['first']
    with sessions() as db:
        stored = db.execute(
            select(CollectionGlossarySelection.entry_id, CollectionGlossarySelection.override_meaning)
        ).all()
    assert stored == [(second_entry, 'second')]
