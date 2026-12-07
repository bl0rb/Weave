"""Shared TestClient/DB wiring for the backend test suite.

Mirrors Weave-Ingest's backend/tests/conftest.py: a dedicated sqlite file
(not :memory: -- FastAPI's TestClient runs endpoint code in a worker thread,
and an in-memory sqlite db is private to the connection that created it, so
a second thread would see an empty database) with get_db overridden once,
process-wide, before any test module runs.

The shared `client` carries the read API's service token by default (same
reasoning as tests/test_events_api.py signing its webhooks by default):
every test here is about what the endpoints DO, and having each of them
restate the credential would bury that. The credential's own behaviour --
missing, wrong, unconfigured -- is tested deliberately, in
tests/test_read_api_auth.py, with clients that do not carry it.
"""

import os
import secrets

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

os.environ.setdefault('WEAVE_INGEST_API_TOKEN', secrets.token_urlsafe(32))

from app.core.config import settings  # noqa: E402

TEST_TOKEN = 'test-service-token'
settings.knowledge_api_token = TEST_TOKEN
AUTH_HEADERS = {'Authorization': f'Bearer {TEST_TOKEN}'}

from app.core.db import Base, get_db  # noqa: E402
from app.main import app  # noqa: E402
from app.models import models  # noqa: F401,E402 -- registers all tables on Base.metadata

TEST_DB = 'sqlite:///./test.db'
engine = create_engine(TEST_DB, future=True)
TestingSessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)

Base.metadata.drop_all(bind=engine)
Base.metadata.create_all(bind=engine)


def override_get_db():
    db = TestingSessionLocal()
    try:
        yield db
    finally:
        db.close()


app.dependency_overrides[get_db] = override_get_db

client = TestClient(app, headers=AUTH_HEADERS)


import pytest  # noqa: E402

from app.workers import tasks as _tasks  # noqa: E402


@pytest.fixture(autouse=True)
def _post_index_runs_synchronously(monkeypatch):
    """The index pipeline hands the S3 Vectors mirror and the contradiction
    check to the `post_index_document` task (app/workers/tasks.py); there is
    no broker in tests, so run it right away -- what the worker would do.
    tests/test_contradictions.py checks the enqueue itself."""
    monkeypatch.setattr(_tasks.post_index_document, 'delay', lambda *args: _tasks.post_index_document(*args))


class FakeReplayStore:
    """In-memory stand-in for the Redis SET NX EX the ingest-event route
    uses to reserve event ids (app/api/events.py, contract v2)."""

    def __init__(self):
        self.keys: dict[str, int | None] = {}

    def set(self, key, value, nx=False, ex=None):
        if nx and key in self.keys:
            return None
        self.keys[key] = ex
        return True


@pytest.fixture(autouse=True)
def replay_store(monkeypatch):
    from app.api import events as _events

    store = FakeReplayStore()
    monkeypatch.setattr(_events, '_replay_store', lambda: store)
    return store


# --- Real PostgreSQL -------------------------------------------------
#
# Everything above runs on SQLite. Tests whose claim only holds on the
# database this service is deployed against (migrations, locking, pgvector,
# JSONB, full text) are marked `@pytest.mark.postgres` and take the
# `postgres_url` fixture below. They need WEAVE_TEST_DATABASE_URL: an admin
# URL of a local, throwaway server (deploy/test/docker-compose.test.yml).
# Without it they are skipped locally and FAIL under CI -- a PostgreSQL test
# that did not run never counts as passed. The plain suite deselects them
# with `-m "not postgres"`; CI runs them in their own step with `-m postgres`.
# Same block in services/{ingest,knowledge}/backend/tests/conftest.py (only the database prefix differs).

POSTGRES_URL_ENV = 'WEAVE_TEST_DATABASE_URL'
_LOCAL_HOSTS = {'127.0.0.1', 'localhost', '::1'}


def pytest_configure(config):
    config.addinivalue_line('markers', f'postgres: needs a real PostgreSQL server via {POSTGRES_URL_ENV}')


@pytest.fixture
def postgres_url(monkeypatch):
    """URL of a fresh, empty PostgreSQL database created for this one test
    and dropped afterwards. `settings.database_url` points at it, so Alembic
    (alembic/env.py) migrates exactly this database. The schema is whatever
    the test builds -- normally `alembic upgrade <revision>`, never
    `create_all`. lock_timeout/statement_timeout turn a lock wait in a
    race test into an error instead of a hung run."""
    import os
    import uuid

    from sqlalchemy.engine import make_url
    from sqlalchemy.exc import OperationalError

    raw = os.environ.get(POSTGRES_URL_ENV)
    if not raw:
        message = (
            f'{POSTGRES_URL_ENV} is not set: start deploy/test/docker-compose.test.yml and export '
            f'{POSTGRES_URL_ENV}=postgresql+psycopg://weave_test:weave_test@127.0.0.1:55432/postgres'
        )
        if os.environ.get('CI'):
            pytest.fail(message)
        pytest.skip(message)
    admin_url = make_url(raw)
    if admin_url.get_backend_name() != 'postgresql' or admin_url.host not in _LOCAL_HOSTS:
        pytest.fail(f'{POSTGRES_URL_ENV} must be a postgresql URL on {sorted(_LOCAL_HOSTS)}, got {admin_url!r}')

    name = f'weave_test_knowledge_{uuid.uuid4().hex[:12]}'
    admin = create_engine(admin_url, isolation_level='AUTOCOMMIT', future=True)
    try:
        with admin.connect() as connection:
            connection.exec_driver_sql(f'CREATE DATABASE "{name}"')
            # On the database, not in the URL: Alembic's ini parser rejects
            # the '%' an encoded `options=` query parameter needs.
            connection.exec_driver_sql(f'ALTER DATABASE "{name}" SET lock_timeout = \'10s\'')
            connection.exec_driver_sql(f'ALTER DATABASE "{name}" SET statement_timeout = \'120s\'')
    except OperationalError as exc:
        admin.dispose()
        pytest.fail(f'PostgreSQL at {admin_url!r} ({POSTGRES_URL_ENV}) is not reachable: {exc}')

    url = admin_url.set(database=name).render_as_string(hide_password=False)
    monkeypatch.setattr(settings, 'database_url', url)
    try:
        yield url
    finally:
        with admin.connect() as connection:
            connection.exec_driver_sql(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        admin.dispose()
