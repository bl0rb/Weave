"""Parallel wrong passwords on real PostgreSQL.

Every attempt loads the account first (as /auth/login does), then all of
them count at once. Without the row lock each one wrote the same stale
count + 1 and the lockout threshold was never reached.
"""

import threading
from datetime import datetime, timezone
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

import app.api.auth as auth_module
from app.models.models import User, UserRole

pytestmark = pytest.mark.postgres

BACKEND_DIR = Path(__file__).resolve().parent.parent


def test_parallel_failed_logins_all_count_and_lock_the_account(postgres_url):
    cfg = Config()
    cfg.set_main_option('script_location', str(BACKEND_DIR / 'alembic'))
    command.upgrade(cfg, 'head')

    attempts = auth_module._LOGIN_MAX_FAILED_ATTEMPTS
    engine = create_engine(postgres_url, future=True, pool_size=attempts + 1)
    Session = sessionmaker(bind=engine, future=True)
    try:
        with Session() as db:
            user = User(username='race', email='race@example.com', password_hash='x', role=UserRole.USER, is_active=True)
            db.add(user)
            db.commit()
            user_id = user.id

        barrier = threading.Barrier(attempts)
        errors: list[BaseException] = []

        def attempt() -> None:
            try:
                with Session() as db:
                    account = db.scalar(select(User).where(User.id == user_id))
                    barrier.wait(timeout=30)
                    auth_module._register_failed_login(db, account, datetime.now(timezone.utc))
            except BaseException as exc:  # surfaced below
                errors.append(exc)

        threads = [threading.Thread(target=attempt) for _ in range(attempts)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        assert not errors, errors

        with Session() as db:
            account = db.get(User, user_id)
            assert account.locked_until is not None
    finally:
        engine.dispose()
