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
from app.models.models import ImportAuthType, ImportSource, User, UserRole
from app.schemas.import_ import ImportRunCreateRequest
from app.services import security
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
