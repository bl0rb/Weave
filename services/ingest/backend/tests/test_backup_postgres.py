"""Disaster-recovery restore on real PostgreSQL.

Covers what SQLite cannot show: the transaction advisory lock that keeps a
second restore (API on another pod, CLI) out while one runs, the rollback
of a failed restore after its wipe, and the run-holder lock that tells a
live run from one whose process died.
"""

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import sessionmaker

import app.core.config as config_module
from app.models.models import Job, JobStatus, Team, User, UserRole
from app.services import backup
from app.services.security import hash_password
from test_backup_engine import _import, _write_minimal_archive

pytestmark = pytest.mark.postgres

BACKEND_DIR = Path(__file__).resolve().parent.parent


@pytest.fixture
def pg_session(postgres_url, monkeypatch, tmp_path):
    cfg = Config()
    cfg.set_main_option('script_location', str(BACKEND_DIR / 'alembic'))
    command.upgrade(cfg, 'head')
    monkeypatch.setattr(config_module.settings, 'backup_dir', tmp_path / 'backups')
    engine = create_engine(postgres_url, future=True)
    Session = sessionmaker(bind=engine, future=True, autoflush=False, expire_on_commit=False)
    with Session() as db:
        admin = User(
            username='bootstrap', email='bootstrap@example.com', password_hash=hash_password('Boots1'),
            role=UserRole.ADMIN,
        )
        db.add(admin)
        db.add(Job(id='keep-me', original_filename='keep.pdf', upload_path='keep.pdf', status=JobStatus.FINISHED))
        db.commit()
    try:
        yield Session, admin.id
    finally:
        engine.dispose()


def _archive(tmp_path: Path, **tables) -> Path:
    path = tmp_path / 'pg.weave-backup'
    _write_minimal_archive(path, 'pw', tables or {'teams': [{'id': 'team-t', 'name': 'From Archive'}]})
    return path


def _untouched(Session) -> bool:
    with Session() as db:
        return (
            db.get(Job, 'keep-me') is not None
            and db.get(Team, 'team-t') is None
            and [user.username for user in db.scalars(select(User))] == ['bootstrap']
        )


def test_a_second_restore_is_refused_while_one_runs(pg_session, tmp_path):
    Session, admin_id = pg_session
    path = _archive(tmp_path)
    with Session() as first:
        # The first restore's transaction holds the import lock ...
        assert first.scalar(text('SELECT pg_try_advisory_xact_lock(:key)'), {'key': backup._IMPORT_LOCK_KEY})
        with Session() as second:
            with pytest.raises(backup.BackupError, match='bereits eine Wiederherstellung'):
                _import(second, path, 'pw', admin_id, force=True)
        assert _untouched(Session)
        first.rollback()
    # ... and only as long as it runs.
    with Session() as db:
        report = _import(db, path, 'pw', admin_id, force=True)
    assert report['tables']['teams'] == 1
    with Session() as db:
        assert db.get(Team, 'team-t') is not None
        assert db.get(Job, 'keep-me') is None  # force wiped it, committed


def test_failed_restore_keeps_the_data(pg_session, tmp_path):
    Session, admin_id = pg_session
    path = _archive(
        tmp_path,
        teams=[{'id': 'team-t', 'name': 'From Archive'}],
        jobs=[{'id': 'bad-job', 'original_filename': None, 'upload_path': 'x', 'status': 'finished'}],
    )
    with Session() as db:
        with pytest.raises(Exception):
            _import(db, path, 'pw', admin_id, force=True)
    assert _untouched(Session)
    incoming = backup.incoming_dir()
    assert not list(incoming.iterdir())


def test_run_holder_marks_the_live_run_across_connections(pg_session):
    Session, _admin_id = pg_session
    with Session() as db, Session() as other:
        holder = backup.acquire_run_holder(db, 'run-pg')
        try:
            # Another process (here: another connection) sees it as live and
            # cannot become a holder itself.
            assert backup.run_is_live(other, 'some-other-row')
            assert backup.acquire_run_holder(other, 'run-2') is None
        finally:
            holder.release()
        # The holder's process is gone: no run is live any more.
        assert not backup.run_is_live(other, 'some-other-row')
        second = backup.acquire_run_holder(other, 'run-2')
        assert second is not None
        second.release()
