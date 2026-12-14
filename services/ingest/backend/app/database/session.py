from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.config import settings


def _engine_kwargs(database_url: str) -> dict:
    """create_engine kwargs for `database_url`.

    pool_pre_ping revalidates pooled connections on checkout so a stale or
    dropped server-side connection (DB restart, idle timeout) surfaces as a
    transparent reconnect instead of an OperationalError mid-request -- cheap
    and dialect-agnostic, so it stays on unconditionally.

    pool_size/max_overflow/pool_recycle/pool_timeout are QueuePool-specific
    (see settings.db_pool_* in app/core/config.py) and only make sense for a
    real server backend: sqlite's default pool implementation
    (SingletonThreadPool for a file DB, NullPool for :memory:) does not
    accept those kwargs at all -- passing them unconditionally would break
    every sqlite-backed deployment (local dev, and the entire pytest suite --
    see tests/conftest.py's own separate sqlite engine). Split out as its own
    function (rather than inlined below) so the pool-selection logic itself
    is unit-testable without constructing a real engine.

    hide_parameters keeps bound values (passwords, tokens, document text) out
    of the text of database exceptions, which ends up in logs and, through
    str(exc), in error fields.
    """
    kwargs: dict = {'future': True, 'pool_pre_ping': True, 'hide_parameters': True}
    if database_url.startswith('sqlite'):
        return kwargs
    kwargs.update(
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        pool_recycle=settings.db_pool_recycle_seconds,
        pool_timeout=settings.db_pool_timeout_seconds,
    )
    return kwargs


def bounded_connect_args(database_url: str, statement_timeout_ms: int) -> dict:
    """connect_args that bound how long one connection can hang on
    PostgreSQL: connect, a statement, a lock wait, and unacknowledged TCP
    data (a blackholed server). For code that must never stall for long --
    writes and log lines from the Celery master (K13). Empty on sqlite."""
    if database_url.startswith('sqlite'):
        return {}
    return {
        'connect_timeout': 3,
        'tcp_user_timeout': statement_timeout_ms + 1000,
        'options': f'-c statement_timeout={statement_timeout_ms} -c lock_timeout=2000',
    }


engine = create_engine(settings.database_url, **_engine_kwargs(settings.database_url))
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
