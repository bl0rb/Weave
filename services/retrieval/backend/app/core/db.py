from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from app.core.config import settings


# Server-side cap on any single statement of this read-only service. Far
# above a healthy search (callers give up after ~10 s), it only ends
# runaway queries that would otherwise hold a pooled connection.
STATEMENT_TIMEOUT_MS = 30_000


class Base(DeclarativeBase):
    pass


def _engine_kwargs(database_url: str) -> dict:
    """create_engine kwargs for `database_url`.

    pool_pre_ping revalidates pooled connections on checkout so a stale or
    dropped server-side connection (DB restart, idle timeout) surfaces as a
    transparent reconnect instead of an OperationalError mid-request -- cheap
    and dialect-agnostic, so it stays on unconditionally.

    prepare_threshold=None: after some repetitions of a prepared statement
    Postgres may plan it without looking at its values, and which index a
    fulltext search should use depends on the words asked for.

    hide_parameters keeps bound values, above all a caller's question, out of
    the text of database errors and so out of the log.

    pool_size/max_overflow/pool_recycle/pool_timeout are QueuePool-specific
    (see settings.db_pool_* in app/core/config.py) and only make sense for a
    real server backend: sqlite's default pool implementation
    (SingletonThreadPool for a file DB, NullPool for :memory:) does not
    accept those kwargs at all -- passing them unconditionally would break
    every sqlite-backed deployment (local dev, and the entire pytest suite).
    Mirrors Weave-Knowledge's app/core/db.py, which mirrors Weave-Ingest's
    app/database/session.py:_engine_kwargs in turn.
    """
    kwargs: dict = {'future': True, 'pool_pre_ping': True, 'hide_parameters': True}
    if database_url.startswith('sqlite'):
        return kwargs
    kwargs.update(
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        pool_recycle=settings.db_pool_recycle_seconds,
        pool_timeout=settings.db_pool_timeout_seconds,
        connect_args={'options': f'-c statement_timeout={STATEMENT_TIMEOUT_MS}', 'prepare_threshold': None},
    )
    return kwargs


engine = create_engine(settings.database_url, **_engine_kwargs(settings.database_url))
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
