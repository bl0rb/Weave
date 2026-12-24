"""Shared TestClient/DB wiring for the backend test suite.

`settings.database_url` is pointed at a dedicated sqlite file BEFORE
`app.core.db` is imported anywhere else in the process -- that module
creates its module-level `engine`/`SessionLocal` at import time, bound to
whatever `settings.database_url` holds right then. Doing this first (rather
than only overriding FastAPI's `get_db` dependency, as some sibling
services do) means app/cli.py's subcommands -- which open sessions via
`app.core.db.SessionLocal` directly, with no FastAPI dependency-injection
in the picture at all -- land in the exact same database the HTTP tests use
(see tests/test_cli.py), not a second, disconnected `weave_api.db`.

A dedicated file (not `:memory:`) because FastAPI's TestClient runs
endpoint code in a worker thread, and an in-memory sqlite database is
private to the connection that created it -- a second thread would see an
empty database.
"""

import hashlib
import os
import secrets
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError

from app.core.config import settings

TEST_DB_URL = 'sqlite:///./test.db'
settings.database_url = TEST_DB_URL
# A strong per-run SECRET_KEY, also set before app.main is imported: that
# module refuses to start with the public default (see
# app.core.config.insecure_secret_key_reason).
settings.secret_key = secrets.token_hex(32)

from app.core import ratelimit  # noqa: E402
from app.core.db import Base, engine, get_db  # noqa: E402
from app.main import app  # noqa: E402
from app.models.models import ApiToken, User  # noqa: E402
from app.services import deep_health, http_client  # noqa: E402

Base.metadata.drop_all(bind=engine)
Base.metadata.create_all(bind=engine)

client = TestClient(app)


@pytest.fixture(autouse=True)
def _reset_rate_limiter():
    """Every test starts with a fresh rate-limit budget -- otherwise
    request volume from an earlier test (or an earlier assertion in the
    same test) would bleed into the next test's 429 expectations."""
    ratelimit.rate_limiter.reset()
    yield
    ratelimit.rate_limiter.reset()


@pytest.fixture(autouse=True)
def _nothing_kept_between_tests():
    """Clients built while another test had patched httpx, and the last answer
    of /health?deep=1."""
    http_client._build.cache_clear()
    deep_health.reset()
    yield
    http_client._build.cache_clear()
    deep_health.reset()


@pytest.fixture(autouse=True)
def _grant_knowledge_access(monkeypatch):
    """Every authenticated request asks Weave-Retrieval whether the caller
    holds any knowledge-space grant (app/core/auth.py's
    has_knowledge_access). Tests about other behaviour run as a user who
    does; tests/test_knowledge_access.py re-patches this to cover the gate."""
    monkeypatch.setattr('app.core.auth.has_explicit_collection_access', lambda **_: True)


@pytest.fixture(autouse=True)
def _clean_tables():
    """Truncate every table between tests so row-scoping assertions (e.g.
    "a fresh user sees zero conversations") never depend on test order."""
    yield
    with engine.begin() as connection:
        for table in reversed(Base.metadata.sorted_tables):
            connection.execute(table.delete())


def hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode('utf-8')).hexdigest()


def make_user_with_token(
    db,
    *,
    username: str = 'alice',
    team: str | None = None,
    disabled: bool = False,
    is_admin: bool = False,
    expires_at: datetime | None = None,
    oidc_subject: str | None = None,
) -> tuple[User, str]:
    """Seed a User plus one ApiToken for it directly against the test
    database, returning `(user, raw_token)`. The raw token is never stored
    anywhere -- callers wrap it in an `Authorization: Bearer <token>`
    header via `auth_headers()` below, exactly like a real caller would."""
    user = User(
        id=uuid.uuid4(), username=username, team=team, disabled=disabled, is_admin=is_admin, oidc_subject=oidc_subject
    )
    db.add(user)
    db.flush()

    raw_token = secrets.token_urlsafe(32)
    token = ApiToken(
        user_id=user.id,
        token_sha256=hash_token(raw_token),
        label='test-token',
        expires_at=expires_at,
    )
    db.add(token)
    db.commit()
    db.refresh(user)
    return user, raw_token


def auth_headers(raw_token: str) -> dict[str, str]:
    return {'Authorization': f'Bearer {raw_token}'}


@pytest.fixture
def db_session():
    gen = get_db()
    session = next(gen)
    try:
        yield session
    finally:
        try:
            next(gen)
        except StopIteration:
            pass


@pytest.fixture
def expired_timestamp() -> datetime:
    return datetime.now(timezone.utc) - timedelta(days=1)


POSTGRES_URL_ENV = 'WEAVE_TEST_DATABASE_URL'
_LOCAL_HOSTS = {'127.0.0.1', 'localhost', '::1'}


def pytest_configure(config):
    config.addinivalue_line('markers', f'postgres: needs a real PostgreSQL server via {POSTGRES_URL_ENV}')


@pytest.fixture
def postgres_url(monkeypatch):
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

    name = f'weave_test_api_{uuid.uuid4().hex[:12]}'
    admin = create_engine(admin_url, isolation_level='AUTOCOMMIT', future=True)
    try:
        with admin.connect() as connection:
            connection.exec_driver_sql(f'CREATE DATABASE "{name}"')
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
