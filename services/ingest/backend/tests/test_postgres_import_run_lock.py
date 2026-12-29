"""Run creation with a title-only page link on real PostgreSQL.

The /display/KEY/Title lookup is outbound HTTP. It must run before the
source row is locked and without an open transaction, so a slow Confluence
holds neither a row lock nor a pool connection.
"""

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from app.api import import_routes
from app.core.config import settings
from app.models.models import ImportAuthType, ImportPageState, ImportRun, ImportRunStatus, ImportSource, Job, JobStatus, User, UserRole
from app.schemas.import_ import ImportRunCreateRequest
from app.services import security
from app.workers import import_tasks
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from starlette.requests import Request

pytestmark = pytest.mark.postgres

BACKEND_DIR = Path(__file__).resolve().parent.parent


def test_title_lookup_holds_no_source_row_lock_or_transaction(postgres_url, monkeypatch):
    cfg = Config()
    cfg.set_main_option('script_location', str(BACKEND_DIR / 'alembic'))
    command.upgrade(cfg, 'head')

    engine = create_engine(postgres_url, future=True)
    Session = sessionmaker(bind=engine, future=True, autoflush=False, expire_on_commit=False)
    try:
        with Session() as db:
            user = User(username='importer', email='importer@example.com', password_hash='x', role=UserRole.USER, is_active=True)
            db.add(user)
            db.flush()
            source = ImportSource(
                owner_id=user.id,
                name='Confluence',
                base_url='https://acme.example.com',
                server_kind='cloud',
                api_base_path='/wiki/api/v2',
                auth_type=ImportAuthType.CLOUD_BASIC,
                auth_username='user@example.com',
                credential_encrypted=security.encrypt_import_credential('token'),
            )
            db.add(source)
            db.commit()
            user_id, source_id = user.id, source.id

        observed: dict = {}

        with Session() as handler_db:

            class FakeClient:
                def resolve_page_by_title(self, space_key, title):
                    # Lock not held: NOWAIT fails at once if it were.
                    with engine.connect() as other:
                        other.execute(
                            text('SELECT id FROM import_sources WHERE id = :id FOR UPDATE NOWAIT'), {'id': source_id}
                        )
                        other.rollback()
                    observed['request_transaction_open'] = handler_db.in_transaction()
                    observed['free_probe_slots'] = import_routes._probe_semaphore._value
                    return '4711'

            monkeypatch.setattr(import_routes, 'create_client', lambda **kwargs: FakeClient())
            monkeypatch.setattr(import_routes.celery_app, 'send_task', lambda *args, **kwargs: None)
            request = Request({'type': 'http', 'client': ('127.0.0.1', 50000), 'headers': []})
            payload = ImportRunCreateRequest(
                source_id=source_id,
                scope={'type': 'page', 'value': 'https://acme.example.com/display/DOC/Page+Title'},
            )
            response = import_routes.create_import_run(request, payload, db=handler_db, user=handler_db.get(User, user_id))

        assert response.scope_value == '4711'
        assert observed == {
            'request_transaction_open': False,
            'free_probe_slots': settings.import_probe_concurrency - 1,  # lookup ran in a probe slot
        }
    finally:
        engine.dispose()


def test_run_list_and_missing_pages_read_only_parts_of_the_stored_state(postgres_url):
    cfg = Config()
    cfg.set_main_option('script_location', str(BACKEND_DIR / 'alembic'))
    command.upgrade(cfg, 'head')

    engine = create_engine(postgres_url, future=True)
    Session = sessionmaker(bind=engine, future=True, autoflush=False, expire_on_commit=False)
    try:
        with Session() as db:
            user = User(username='importer', email='importer@example.com', password_hash='x', role=UserRole.USER, is_active=True)
            db.add(user)
            db.flush()
            source = ImportSource(
                owner_id=user.id, name='Website', kind='website', base_url='https://acme.example.com',
                auth_type=ImportAuthType.NONE, auth_username='', credential_encrypted='',
            )
            db.add(source)
            db.add(Job(id='job', original_filename='gone.md', upload_path='', status=JobStatus.FINISHED))
            db.flush()
            db.add(ImportPageState(source_id=source.id, page_id='gone', page_version=1, job_id='job', title='Gone', url=''))
            states = [{'visited': {'gone': 'job', 'kept': 'job'}}, {'visited': {'kept': 'job'}}, {'visited': {'kept': 'job'}}]
            runs = [
                ImportRun(
                    owner_id=user.id, source_id=source.id, kind='website', scope_type='url', scope_value='https://acme.example.com/',
                    status=ImportRunStatus.FINISHED, options={'is_refresh': True}, state=state,
                )
                for state in states
            ]
            for run in runs:
                db.add(run)
                db.flush()
            current = runs[2]
            state = import_tasks._RunState(current)
            import_tasks._detect_missing_pages(db, current, state)
            assert [entry['page_id'] for entry in state.missing_pages] == ['gone']
            current.state = {'visited': {}, 'missing_pages': state.missing_pages}
            db.commit()

        with Session() as db:
            listed = import_routes.list_import_runs(active=False, offset=0, limit=2, db=db, user=db.get(User, user.id))
            assert listed.total == 3
            assert [item.missing_page_count for item in listed.items] == [1, 0]
    finally:
        engine.dispose()
