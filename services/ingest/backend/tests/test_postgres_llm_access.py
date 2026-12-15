"""Two changes to the LLM access of one knowledge space at the same time, on
real PostgreSQL: the second waits for the first and then decides on its
result (app/api/llm_access.py)."""

import threading
import time
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.api import llm_access as llm_access_api
from app.models.models import Collection, CollectionLlmAccess, User, UserRole
from app.schemas.llm_access import GlobalAccessDecision, GlobalAccessRequest

pytestmark = pytest.mark.postgres

BACKEND_DIR = Path(__file__).resolve().parent.parent


@pytest.fixture
def sessions(postgres_url, monkeypatch):
    cfg = Config()
    cfg.set_main_option('script_location', str(BACKEND_DIR / 'alembic'))
    command.upgrade(cfg, 'head')
    monkeypatch.setattr(llm_access_api, 'enforce_rate_limit', lambda request: None)
    engine = create_engine(postgres_url, future=True)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    with factory() as db:
        db.add(User(
            id='admin', username='admin', email='admin@example.com', password_hash='x', role=UserRole.ADMIN, is_active=True,
        ))
        db.add(Collection(id='space', slug='space', name='Space', description='Zweck'))
        db.commit()
    yield factory
    engine.dispose()


def _race(sessions, monkeypatch, first, second):
    """Run `second` while `first` has read the access row but not yet written."""
    read, go_on = threading.Event(), threading.Event()
    note = llm_access_api._note

    def pause(raw):
        if threading.current_thread().name == 'first':
            read.set()
            go_on.wait(timeout=10)
        return note(raw)

    monkeypatch.setattr(llm_access_api, '_note', pause)
    results: dict[str, object] = {}

    def run(name, change):
        with sessions() as db:
            try:
                results[name] = change(db, db.get(User, 'admin'))
            except Exception as exc:  # noqa: BLE001 - compared below
                results[name] = exc

    threads = [threading.Thread(target=run, args=args, name=args[0]) for args in (('first', first), ('second', second))]
    threads[0].start()
    assert read.wait(timeout=10)
    threads[1].start()
    time.sleep(0.5)
    waited = threads[1].is_alive()
    go_on.set()
    for thread in threads:
        thread.join(timeout=20)
    assert waited, 'the second change did not wait for the first'
    return results


def _approve(db, admin):
    return llm_access_api.decide_global_llm_access(
        GlobalAccessDecision(collection_ids=['space'], approved=True), None, admin=admin, db=db,
    )


def test_a_first_request_during_an_approval_waits_and_is_refused(sessions, monkeypatch):
    def ask(db, user):
        return llm_access_api.request_global_llm_access('space', GlobalAccessRequest(), None, db=db, user=user)

    results = _race(sessions, monkeypatch, _approve, ask)
    assert results['first'].items[0].effective == 'global'
    assert isinstance(results['second'], HTTPException) and results['second'].status_code == 409
    with sessions() as db:
        assert db.get(CollectionLlmAccess, 'space').global_status == 'approved'


def test_withdrawing_a_request_does_not_undo_a_concurrent_approval(sessions, monkeypatch):
    with sessions() as db:
        db.add(CollectionLlmAccess(collection_id='space', global_status='requested'))
        db.commit()

    def withdraw(db, user):
        return llm_access_api.withdraw_global_llm_request('space', None, db=db, user=user)

    results = _race(sessions, monkeypatch, _approve, withdraw)
    assert results['second'].global_status == 'approved'
    with sessions() as db:
        assert db.get(CollectionLlmAccess, 'space').global_status == 'approved'
