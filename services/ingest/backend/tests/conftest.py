"""Shared TestClient/DB wiring for the backend test suite.

Centralized here (rather than duplicated per test file, as test_api.py used
to do) because app.dependency_overrides lives on the single `app` singleton
that's shared process-wide across every test module: two files independently
assigning app.dependency_overrides[get_db] would race on which one "wins"
for the whole session, since the assignment happens at import time (before
any test runs) and the last import wins. conftest.py is guaranteed by pytest
to be imported before any test module in this directory, so it's the one
place this can safely be set up once.

Auth is deliberately NOT bypassed here: only get_db is overridden.
test_api.py (pre-auth business-logic tests, written before Step 2) opts
into bypassing app.api.deps.get_current_user via its own autouse fixture;
test_auth_api.py exercises the real cookie-based login flow against this
same client.
"""

import os
import secrets
import time

# Configuration has no insecure fallbacks (app/core/config.py): the suite
# names its database and a per-run SECRET_KEY before the app is imported.
os.environ.setdefault('DATABASE_URL', 'sqlite:///./weave_ingest.db')
os.environ.setdefault('SECRET_KEY', secrets.token_hex(32))

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.database.session import get_db
from app.main import app
from app.models.models import Base, Collection, CollectionGrant, CollectionRole, User, UserRole
from app.services.collection_access import backfill_legacy_grants
from app.services import object_store
from app.services import security as security_module
from app.services.security import hash_password

TEST_DB = 'sqlite:///./test.db'
engine = create_engine(TEST_DB, future=True)
TestingSessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


@event.listens_for(engine, 'connect')
def _enforce_sqlite_foreign_keys(dbapi_connection, connection_record) -> None:
    """SQLite ignores every FOREIGN KEY constraint unless this pragma is set
    per connection; PostgreSQL -- the only database this app is deployed
    against -- always enforces them. Without it the test suite silently
    accepts writes that abort a real transaction, which is exactly how the
    Confluence importer shipped an ImportPageState row referencing a jobs
    row that SQLAlchemy had not inserted yet: green here, ForeignKeyViolation
    on every imported page in production. Keep this on.
    """
    cursor = dbapi_connection.cursor()
    cursor.execute('PRAGMA foreign_keys=ON')
    cursor.close()


Base.metadata.drop_all(bind=engine)
Base.metadata.create_all(bind=engine)


# --- Fake Redis for the rate limiter -----------------------------------------
#
# app.services.security.RedisRateLimiter talks to Redis (INCR/EXPIRE) so
# limits hold across replicas in real deployments (see security.py). There's
# no real Redis server in this test environment, so we swap in a tiny
# in-process fake implementing just the handful of redis-py calls the
# limiter makes, once, process-wide, before any test runs -- the same way
# `get_db` is overridden above.
class _FakeRedis:
    def __init__(self) -> None:
        # Shared by both the INCR-based rate limiter and the SET NX EX-based
        # connection-test cooldown --
        # one flat key/value store, same as a real Redis instance; keys() /
        # delete() below deliberately don't care which call created a key.
        self._counts: dict[str, int | str] = {}
        self._expires_at: dict[str, float] = {}
        # Broker queues: Kombu LPUSHes, so index -1 is the oldest.
        self._lists: dict[str, list] = {}

    def _evict_if_expired(self, key: str) -> None:
        expires_at = self._expires_at.get(key)
        if expires_at is not None and expires_at <= time.time():
            self._counts.pop(key, None)
            self._expires_at.pop(key, None)

    def incr(self, key: str) -> int:
        self._evict_if_expired(key)
        self._counts[key] = self._counts.get(key, 0) + 1
        return self._counts[key]

    def expire(self, key: str, seconds: int) -> bool:
        self._expires_at[key] = time.time() + seconds
        return True

    def set(self, key: str, value, nx: bool = False, ex: int | None = None):
        """Minimal SET [NX] [EX seconds]: returns True if the key was set,
        None if nx=True and the key already existed -- mirrors redis-py's
        return contract closely enough for the cooldown's own truthiness
        check."""
        self._evict_if_expired(key)
        if nx and key in self._counts:
            return None
        self._counts[key] = value
        if ex is not None:
            self._expires_at[key] = time.time() + ex
        else:
            self._expires_at.pop(key, None)
        return True

    def ttl(self, key: str) -> int:
        """Seconds remaining before expiry; -2 if the key doesn't exist, -1
        if it has no expiry -- mirrors redis-py's TTL contract."""
        self._evict_if_expired(key)
        if key not in self._counts:
            return -2
        expires_at = self._expires_at.get(key)
        if expires_at is None:
            return -1
        return max(int(expires_at - time.time()), 0)

    def keys(self, pattern: str) -> list[str]:
        prefix = pattern[:-1] if pattern.endswith('*') else pattern
        return [key for key in self._counts if key.startswith(prefix)]

    def delete(self, *keys: str) -> int:
        deleted = 0
        for key in keys:
            if self._counts.pop(key, None) is not None or self._lists.pop(key, None) is not None:
                deleted += 1
            self._expires_at.pop(key, None)
        return deleted

    def lpush(self, key: str, *values) -> int:
        items = self._lists.setdefault(key, [])
        for value in values:
            items.insert(0, value)
        return len(items)

    def llen(self, key: str) -> int:
        return len(self._lists.get(key, []))

    def lindex(self, key: str, index: int):
        items = self._lists.get(key, [])
        return items[index] if -len(items) <= index < len(items) else None

    def ping(self) -> bool:
        # AV-03: /api/v1/ready pings the broker via this same fake client.
        return True

    # GET / MGET / non-transactional pipeline: the indexing status memory
    # (app/services/indexing_status.py) batches its calls this way.
    def get(self, key: str):
        self._evict_if_expired(key)
        value = self._counts.get(key)
        return None if value is None else str(value)

    def mget(self, keys: list[str]) -> list:
        return [self.get(key) for key in keys]

    def pipeline(self, transaction: bool = True) -> '_FakePipeline':
        return _FakePipeline(self)


class _FakePipeline:
    def __init__(self, redis: _FakeRedis) -> None:
        self._redis = redis
        self._calls: list = []

    def __getattr__(self, name: str):
        def queue(*args, **kwargs):
            self._calls.append((getattr(self._redis, name), args, kwargs))
            return self
        return queue

    def execute(self) -> list:
        calls, self._calls = self._calls, []
        return [method(*args, **kwargs) for method, args, kwargs in calls]


security_module._redis_client = _FakeRedis()


def override_get_db():
    db = TestingSessionLocal()
    try:
        yield db
    finally:
        db.close()


app.dependency_overrides[get_db] = override_get_db



# Browsers always send Origin on a state-changing request; origin_guard now
# relies on that (a cookie-carrying POST without Origin or Referer is treated
# as cross-site and rejected). The TestClient does not set the header on its
# own, so both clients below carry the configured frontend origin to stay a
# faithful stand-in for a real browser.
BROWSER_HEADERS = {'Origin': settings.cors_origins[0]}

client = TestClient(app, headers=BROWSER_HEADERS)


# --- Step 3 authz test helpers -----------------------------------------------
#
# Shared by any test module that needs a real, DB-backed user (and
# optionally a team) rather than the `get_current_user` dependency-override
# bypass `test_api.py` uses for its pre-existing business-logic tests: row
# visibility (`_visible_job_filter`/`_owner_visible`) joins against the real
# `users` table (owner_id, team_id), so authz tests need actual persisted
# users to exercise that path rather than a stand-in object.

DEFAULT_TEST_PASSWORD = 'TestPassw0rd1'


def stored_upload(data: bytes = b'%PDF-1.4 test upload') -> str:
    """Store `data` in the object store and return the object id -- the
    test-side stand-in for an upload (`Job(upload_object_id=...)`)."""
    with TestingSessionLocal() as db:
        stored = object_store.put_bytes(db, data)
        db.commit()
        return stored.id


def stored_bytes(object_id: str | None) -> bytes | None:
    """Read an object back (None for a job without a stored upload)."""
    if object_id is None:
        return None
    with TestingSessionLocal() as db:
        return object_store.read_bytes(db, object_id)


def create_test_user(
    *,
    username: str,
    email: str,
    password: str | None = DEFAULT_TEST_PASSWORD,
    role: UserRole = UserRole.USER,
    team_id: str | None = None,
    is_active: bool = True,
    knowledge_access: bool = True,
) -> User:
    """Persist a user directly (bypassing /auth/setup and /auth/admin/users)
    for test setup. Returns a detached instance safe to read after the
    session that created it is closed.

    The portal access gate (deps.require_knowledge_access) stays active in
    the whole suite: a non-admin test user gets a real
    reader grant on a space of its own (`access-<username>`, see
    `grant_knowledge_access`) unless `knowledge_access=False` -- the state
    the gate tests need."""
    db = TestingSessionLocal()
    try:
        user = User(
            username=username,
            email=email,
            password_hash=hash_password(password) if password else None,
            role=role,
            team_id=team_id,
            is_active=is_active,
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        db.expunge(user)
    finally:
        db.close()
    if knowledge_access and role != UserRole.ADMIN:
        grant_knowledge_access(user.id, slug=f'access-{username}')
    return user


def grant_knowledge_access(user_id: str, *, slug: str) -> None:
    """An explicit reader grant for `user_id` on a restricted space of its
    own -- the least that passes the access gate."""
    db = TestingSessionLocal()
    try:
        collection = Collection(slug=slug, name=f'Zugang {slug}')
        db.add(collection)
        db.flush()
        db.add(CollectionGrant(collection_id=collection.id, user_id=user_id, role=CollectionRole.READER))
        db.commit()
    finally:
        db.close()


def login_as(identifier: str, password: str = DEFAULT_TEST_PASSWORD) -> TestClient:
    """A fresh, isolated-cookie-jar TestClient logged in as the given user
    (matched by username or email, same as the real /auth/login endpoint)."""
    authed_client = TestClient(app, headers=BROWSER_HEADERS)
    resp = authed_client.post('/api/v1/auth/login', json={'identifier': identifier, 'password': password})
    assert resp.status_code == 200, resp.text
    return authed_client


def add_legacy_collection(db, *, owner_id=None, read_teams=None, read_users=None, **fields) -> Collection:
    """A collection whose grants come from the pre-ADR-0008 fields, exactly
    as migration 0035 and backup restore derive them: the owner, readers
    for `read_users`, member teams for `read_teams` and the owner's primary
    team."""
    collection = Collection(**fields)
    db.add(collection)
    db.flush()
    backfill_legacy_grants(
        db, {collection.id: {'owner_id': owner_id, 'read_teams': read_teams or [], 'read_users': read_users or []}}
    )
    return collection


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

    name = f'weave_test_ingest_{uuid.uuid4().hex[:12]}'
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


# An interactive job (single upload, restart, reprocess, comparison
# variant) goes out with process_job.apply_async(queue=<interactive lane>).
# Tests stub process_job.delay; this sends those calls there as well, so a
# stub sees every job, and records the lane: process_job_lanes lists
# (job_id, queue) of every interactive send. A plain delay() -- whose real
# implementation calls apply_async without a queue -- passes through.
@pytest.fixture(autouse=True)
def process_job_lanes(monkeypatch):
    from app.workers import tasks as worker_tasks

    lanes: list[tuple[str, str]] = []
    original = worker_tasks.process_job.apply_async

    def apply_async(args=None, kwargs=None, **options):
        queue = options.get('queue')
        if queue is None:
            return original(args, kwargs, **options)
        lanes.append((args[0], queue))
        return worker_tasks.process_job.delay(*(args or ()), **(kwargs or {}))

    monkeypatch.setattr(worker_tasks.process_job, 'apply_async', apply_async)
    return lanes


def approve_global_llm(collection_id: str) -> None:
    """A space may use the global LLM only once an admin approved it (ADR 0011)."""
    from app.models.models import CollectionLlmAccess

    with TestingSessionLocal() as db:
        db.merge(CollectionLlmAccess(collection_id=collection_id, global_status='approved'))
        db.commit()
