"""Tests for the disaster-recovery admin API (app/api/backup.py).

The background export/import threads open their own SessionLocal() (see
app/api/backup.py's module docstring) -- app.database.session.SessionLocal
is bound to settings.database_url at import time, which is NOT the sqlite
test.db conftest.py's `get_db` override points requests at. `_use_test_db`
below monkeypatches app.api.backup's own module-level `SessionLocal` name
(the "module-object access ... keeps them monkeypatchable in tests"
discipline import_routes.py already documents) so background runs land in
the same database the TestClient's requests read back from.

Polling for a run to finish reads BackupRun directly via TestingSessionLocal
rather than through the authenticated API: a force-import wipes and
re-populates `users`, which -- with SQLite FK enforcement on (see
conftest.py) -- cascades to `sessions` and invalidates the very session
cookie the polling client would otherwise be using.
"""

import asyncio
import logging
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, update
from starlette.requests import ClientDisconnect

from app.api.deps import session_cookie_name
from app.core.config import settings
from app.main import app
from app.models.models import BackupRun, BackupRunKind, BackupRunStatus, Session as SessionModel, StoredObject, User, UserRole
from app.schemas.backup import BackupExportRequest
from app.services import backup as backup_engine
from app.services.security import hash_session_token
from conftest import BROWSER_HEADERS, DEFAULT_TEST_PASSWORD, TestingSessionLocal, create_test_user, login_as

import app.api.backup as backup_api


@pytest.fixture(autouse=True)
def _use_test_db(monkeypatch, tmp_path):
    monkeypatch.setattr(backup_api, 'SessionLocal', TestingSessionLocal)
    # Isolated, disposable archive location per test -- backups_dir() (see
    # app/services/backup.py) is settings.backup_dir, covering both the
    # export and the incoming-import archives.
    monkeypatch.setattr(settings, 'backup_dir', tmp_path / 'backups')


# Admins created by _admin() sign in with DEFAULT_TEST_PASSWORD and confirm it
# as step-up.
_EXPORT = {'passphrase': 'a-decent-passphrase-1234', 'current_password': DEFAULT_TEST_PASSWORD}


def _admin(prefix: str):
    unique = f'{prefix}-{uuid.uuid4().hex[:8]}'
    user = create_test_user(username=unique, email=f'{unique}@example.com', role=UserRole.ADMIN)
    return login_as(user.username), user


def _wait_for_run(run_id: str, timeout: float = 10.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        with TestingSessionLocal() as db:
            run = db.get(BackupRun, run_id)
            if run is not None and run.status in (BackupRunStatus.FINISHED, BackupRunStatus.FAILED):
                return {
                    'status': run.status,
                    'report': run.report,
                    'error_message': run.error_message,
                    'file_name': run.file_name,
                }
        time.sleep(0.02)
    raise AssertionError(f'run {run_id} did not finish within {timeout}s')


def _build_archive(passphrase: str, tmp_path: Path) -> Path:
    """Build a valid archive of the current DB state directly through the
    engine (already covered by tests/test_backup_engine.py) -- bypasses the
    API/background-thread path so import tests can set up a known-good
    fixture archive without waiting on an export run."""
    out_path = tmp_path / f'seed-{uuid.uuid4().hex[:8]}.weave-backup'
    with TestingSessionLocal() as db:
        backup_engine.export_backup(db, passphrase=passphrase, out_path=out_path)
    return out_path


def test_non_admin_cannot_start_export():
    user = create_test_user(username=f'backup-user-{uuid.uuid4().hex[:8]}', email=f'u-{uuid.uuid4().hex[:8]}@example.com')
    client = login_as(user.username)
    resp = client.post('/api/v1/admin/backup/exports', json=_EXPORT)
    assert resp.status_code == 403, resp.text


def test_export_streams_the_archive_and_records_the_run(tmp_path, caplog):
    admin, user = _admin('backup-export')

    with caplog.at_level(logging.INFO, logger='app.audit'):
        resp = admin.post('/api/v1/admin/backup/exports', json=_EXPORT)
    assert resp.status_code == 200, resp.text
    assert resp.headers['cache-control'] == 'no-store'
    assert resp.headers['content-disposition'].startswith('attachment; filename="')
    assert resp.headers['content-disposition'].endswith('.weave-backup"')
    assert resp.content[:8] == b'WEAVEBK2'  # format 2, encrypted as a whole
    audit = [record.getMessage() for record in caplog.records if 'backup_audit' in record.getMessage()]
    assert any('action=export outcome=started' in line and f'user_id={user.id}' in line for line in audit)
    assert any('action=export outcome=finished' in line for line in audit)

    # The streamed archive is a complete, importable backup.
    archive = tmp_path / 'streamed.weave-backup'
    archive.write_bytes(resp.content)
    manifest = backup_engine.inspect_backup(archive, 'a-decent-passphrase-1234')
    assert manifest['tables']['jobs'] >= 0

    listed = admin.get('/api/v1/admin/backup/runs')
    assert listed.status_code == 200, listed.text
    run = next(row for row in listed.json()['runs'] if row['kind'] == 'export' and row['size_bytes'] == len(resp.content))
    assert run['status'] == 'finished'
    assert 'jobs' in run['report']['tables']

    # Nothing was kept on the pod: the old download route is gone.
    assert admin.get(f"/api/v1/admin/backup/exports/{run['id']}/download").status_code in (404, 405)
    assert not list((settings.backup_dir).rglob('*.tar')) if settings.backup_dir.exists() else True


def test_export_and_import_of_objects_without_content_are_marked_incomplete(caplog):
    admin, _user = _admin('backup-incomplete')
    with TestingSessionLocal() as db:
        db.add(StoredObject(id='object-without-content', sha256='a' * 64, size_bytes=5, backend='db', chunk_bytes=65536))
        db.commit()
    try:
        with caplog.at_level(logging.INFO, logger='app.audit'):
            exported = admin.post('/api/v1/admin/backup/exports', json=_EXPORT)
            assert exported.status_code == 200, exported.text
            run = next(row for row in admin.get('/api/v1/admin/backup/runs').json()['runs'] if row['size_bytes'] == len(exported.content))
            assert run['status'] == 'finished'
            assert run['report']['missing_objects'] == 1
            assert 'object-without-content' in run['report']['warnings'][0]

            started = admin.post(
                '/api/v1/admin/backup/imports',
                files={'file': ('b.weave-backup', exported.content, 'application/octet-stream')},
                data={**_EXPORT, 'force': 'true'},
            )
            assert started.status_code == 202, started.text
            report = _wait_for_run(started.json()['id'])['report']
        assert report['missing_objects'] == 1
        audit = [record.getMessage() for record in caplog.records if 'backup_audit' in record.getMessage()]
        assert any('action=export outcome=incomplete' in line for line in audit)
        assert any('action=import outcome=incomplete' in line for line in audit)
    finally:
        with TestingSessionLocal() as db:
            db.execute(delete(StoredObject).where(StoredObject.id == 'object-without-content'))
            db.commit()


def test_export_whose_client_left_before_the_first_byte_does_not_block_the_next_run():
    admin, user = _admin('backup-gone-client')
    with TestingSessionLocal() as db:
        response = backup_api.create_export(BackupExportRequest(**_EXPORT), db=db, user=db.get(User, user.id))
        run_id = backup_api._active_run(db).id

    async def receive():
        return {'type': 'http.disconnect'}

    async def send(message):
        raise OSError('client is gone')

    with pytest.raises(ClientDisconnect):
        asyncio.run(response({'type': 'http', 'asgi': {'spec_version': '2.4'}}, receive, send))

    with TestingSessionLocal() as db:
        assert not backup_engine.run_is_live(db, run_id)
        abandoned = db.get(BackupRun, run_id)
        assert abandoned.status == BackupRunStatus.FAILED
        assert 'abgebrochen' in abandoned.error_message
    assert admin.post('/api/v1/admin/backup/exports', json=_EXPORT).status_code == 200


def test_run_history_cannot_be_deleted():
    """The history is evidence of who exported or restored what;
    there is no route that removes an entry."""
    admin, user = _admin('backup-history')
    with TestingSessionLocal() as db:
        run = BackupRun(kind=BackupRunKind.EXPORT, status=BackupRunStatus.FINISHED, created_by=user.id)
        db.add(run)
        db.commit()
        run_id = run.id

    assert admin.delete(f'/api/v1/admin/backup/exports/{run_id}').status_code in (404, 405)
    assert any(row['id'] == run_id for row in admin.get('/api/v1/admin/backup/runs').json()['runs'])


def test_a_run_whose_pod_died_stops_blocking_new_runs():
    """No holder (its process is gone) -> failed at once, whatever its age."""
    admin, _ = _admin('backup-stale')
    with TestingSessionLocal() as db:
        lost = BackupRun(kind='export', status=BackupRunStatus.RUNNING)
        db.add(lost)
        db.commit()
        lost_id = lost.id

    resp = admin.post('/api/v1/admin/backup/exports', json=_EXPORT)
    assert resp.status_code == 200, resp.text
    with TestingSessionLocal() as db:
        lost = db.get(BackupRun, lost_id)
        assert lost.status == BackupRunStatus.FAILED
        assert 'nicht abgeschlossen' in lost.error_message


def test_second_concurrent_run_is_refused():
    """A live run (its holder is held) blocks, even when it is old."""
    admin, _ = _admin('backup-conflict')
    with TestingSessionLocal() as db:
        active = BackupRun(
            kind='export', status=BackupRunStatus.RUNNING, created_at=datetime.now(timezone.utc) - timedelta(days=1),
        )
        db.add(active)
        db.commit()
        active_id = active.id
        holder = backup_engine.acquire_run_holder(db, active_id)

    try:
        resp = admin.post('/api/v1/admin/backup/exports', json=_EXPORT)
        assert resp.status_code == 409, resp.text
        with TestingSessionLocal() as db:
            assert db.get(BackupRun, active_id).status == BackupRunStatus.RUNNING
    finally:
        holder.release()
        # This run was never "finished" by a real background thread --
        # clear it so it doesn't block every later test in this module from
        # starting its own run (BackupRun rows persist across tests, unlike
        # tests/test_backup_engine.py's dedicated per-test sqlite files).
        with TestingSessionLocal() as db:
            db.get(BackupRun, active_id).status = BackupRunStatus.FINISHED
            db.commit()


def test_import_wrong_passphrase_rejected_before_any_write(tmp_path):
    admin, _ = _admin('backup-wrongpass')
    archive_path = _build_archive('the-correct-passphrase-1', tmp_path)

    runs_before = admin.get('/api/v1/admin/backup/runs').json()['runs']

    resp = admin.post(
        '/api/v1/admin/backup/imports',
        files={'file': ('backup.weave-backup', archive_path.read_bytes(), 'application/octet-stream')},
        data={'passphrase': 'totally-the-wrong-passphrase', 'force': 'true', 'current_password': DEFAULT_TEST_PASSWORD},
    )
    assert resp.status_code == 422, resp.text
    assert 'Passphrase' in resp.json()['detail']

    runs_after = admin.get('/api/v1/admin/backup/runs').json()['runs']
    assert len(runs_after) == len(runs_before)

    incoming_dir = settings.backup_dir / 'incoming'
    assert not incoming_dir.exists() or not list(incoming_dir.iterdir())


def test_import_refused_when_target_not_fresh(tmp_path):
    admin, _ = _admin('backup-notfresh')
    # A second user makes `users` non-fresh (see target_state's own "more
    # than the bootstrap admin" rule in app/services/backup.py).
    create_test_user(username=f'backup-extra-{uuid.uuid4().hex[:8]}', email=f'extra-{uuid.uuid4().hex[:8]}@example.com')
    archive_path = _build_archive('the-correct-passphrase-2', tmp_path)

    resp = admin.post(
        '/api/v1/admin/backup/imports',
        files={'file': ('backup.weave-backup', archive_path.read_bytes(), 'application/octet-stream')},
        data={'passphrase': 'the-correct-passphrase-2', 'current_password': DEFAULT_TEST_PASSWORD},
    )
    assert resp.status_code == 409, resp.text
    assert 'überschreiben' in resp.json()['detail']


def test_import_with_force_overwrites_and_reports(tmp_path, monkeypatch):
    branding_invalidations = []
    monkeypatch.setattr(backup_api, 'invalidate_branding_cache', lambda: branding_invalidations.append(True))
    admin, _ = _admin('backup-force')
    archive_path = _build_archive('the-correct-passphrase-3', tmp_path)

    resp = admin.post(
        '/api/v1/admin/backup/imports',
        files={'file': ('backup.weave-backup', archive_path.read_bytes(), 'application/octet-stream')},
        data={'passphrase': 'the-correct-passphrase-3', 'force': 'true', 'current_password': DEFAULT_TEST_PASSWORD},
    )
    assert resp.status_code == 202, resp.text
    run_id = resp.json()['id']
    assert resp.json()['kind'] == 'import'

    finished = _wait_for_run(run_id, timeout=15.0)
    assert finished['status'] == BackupRunStatus.FINISHED, finished
    report = finished['report']
    assert report is not None
    assert 'users' in report['tables']
    assert report['requires_relogin'] is True
    assert 'indexing_note' in report
    # The restored branding is served at once, not after the cache TTL.
    assert branding_invalidations == [True]

    # The verified plaintext is gone once the run ended.
    assert not list((settings.backup_dir / 'incoming').iterdir())


def _upload(client, data: bytes, passphrase: str, force: bool = True, current_password: str | None = DEFAULT_TEST_PASSWORD):
    form = {'passphrase': passphrase, 'force': 'true' if force else 'false'}
    if current_password is not None:
        form['current_password'] = current_password
    return client.post(
        '/api/v1/admin/backup/imports',
        files={'file': ('backup.weave-backup', data, 'application/octet-stream')},
        data=form,
    )


@pytest.mark.parametrize('change', ['flip_middle', 'cut', 'format_1'])
def test_import_of_a_changed_or_old_archive_is_refused_before_any_run(tmp_path, change):
    admin, _ = _admin(f'backup-tamper-{change}')
    data = bytearray(_build_archive('the-correct-passphrase-4', tmp_path).read_bytes())
    if change == 'flip_middle':
        data[len(data) // 2] ^= 0x01
    elif change == 'cut':
        del data[-5:]
    else:
        data = bytearray(b'\x1f\x8b' + bytes(data[2:]))  # what a format-1 .tar.gz starts with
    runs_before = len(admin.get('/api/v1/admin/backup/runs').json()['runs'])

    resp = _upload(admin, bytes(data), 'the-correct-passphrase-4')
    assert resp.status_code == 422, resp.text
    assert ('alten Format' if change == 'format_1' else 'verändert') in resp.json()['detail']
    assert len(admin.get('/api/v1/admin/backup/runs').json()['runs']) == runs_before
    incoming_dir = settings.backup_dir / 'incoming'
    assert not incoming_dir.exists() or not list(incoming_dir.iterdir())


def test_oversized_import_is_refused(tmp_path, monkeypatch):
    admin, _ = _admin('backup-too-large')
    data = _build_archive('the-correct-passphrase-5', tmp_path).read_bytes()
    monkeypatch.setattr(settings, 'backup_max_upload_bytes', len(data) - 1)
    resp = _upload(admin, data, 'the-correct-passphrase-5')
    assert resp.status_code == 413, resp.text
    incoming_dir = settings.backup_dir / 'incoming'
    assert not incoming_dir.exists() or not list(incoming_dir.iterdir())


def test_api_token_cannot_reach_backup_routes():
    admin, _ = _admin('backup-pat')
    raw_token = admin.post('/api/v1/auth/tokens', json={'name': 'backup-script'}).json()['token']
    bare = TestClient(app, headers=BROWSER_HEADERS)
    bearer = {'Authorization': f'Bearer {raw_token}'}
    assert bare.get('/api/v1/admin/backup/runs', headers=bearer).status_code == 403
    resp = bare.post('/api/v1/admin/backup/exports', json=_EXPORT, headers=bearer)
    assert resp.status_code == 403


def test_starting_a_run_needs_a_recent_sign_in(tmp_path):
    admin, user = _admin('backup-stale-session')
    with TestingSessionLocal() as db:
        db.execute(
            update(SessionModel).where(SessionModel.user_id == user.id)
            .values(created_at=datetime.now(timezone.utc) - timedelta(minutes=16))
        )
        db.commit()
    # Reading still works with the older session ...
    assert admin.get('/api/v1/admin/backup/runs').status_code == 200
    # ... starting an export or a restore does not.
    resp = admin.post('/api/v1/admin/backup/exports', json=_EXPORT)
    assert resp.status_code == 403, resp.text
    assert 'erneut an' in resp.json()['detail']
    archive_path = _build_archive('the-correct-passphrase-6', tmp_path)
    assert _upload(admin, archive_path.read_bytes(), 'the-correct-passphrase-6').status_code == 403


def _failed_logins(user_id: str) -> int:
    with TestingSessionLocal() as db:
        return db.get(User, user_id).failed_login_count


def test_starting_a_run_needs_the_current_password(tmp_path):
    """Password step-up: a missing or wrong password is refused with one
    generic 403 and counts towards the login lockout; the right one works
    and resets the count."""
    admin, user = _admin('backup-step-up')
    archive = _build_archive('the-correct-passphrase-7', tmp_path).read_bytes()
    refusals = [
        admin.post('/api/v1/admin/backup/exports', json={'passphrase': 'a-decent-passphrase-1234'}),
        admin.post('/api/v1/admin/backup/exports', json={**_EXPORT, 'current_password': 'not-the-password'}),
        _upload(admin, archive, 'the-correct-passphrase-7', current_password=None),
        _upload(admin, archive, 'the-correct-passphrase-7', current_password='not-the-password'),
        admin.post('/api/v1/admin/backup/s3/exports', json={**_EXPORT, 'current_password': 'not-the-password'}),
        admin.post('/api/v1/admin/backup/s3/imports', json={'key': 'x', 'passphrase': 'p'}),
    ]
    assert [resp.status_code for resp in refusals] == [403] * 6
    assert len({resp.json()['detail'] for resp in refusals}) == 1
    assert _failed_logins(user.id) == 6

    resp = admin.post('/api/v1/admin/backup/exports', json=_EXPORT)
    assert resp.status_code == 200, resp.text
    assert _failed_logins(user.id) == 0
    # The S3 routes check the password before anything else.
    resp = admin.post('/api/v1/admin/backup/s3/exports', json=_EXPORT)
    assert resp.status_code == 409 and 'S3' in resp.json()['detail']


def _set_reauthenticated_at(user_id: str, value) -> None:
    with TestingSessionLocal() as db:
        db.execute(update(SessionModel).where(SessionModel.user_id == user_id).values(reauthenticated_at=value))
        db.commit()


def test_admin_without_password_needs_an_idp_reauthentication(tmp_path):
    """Without a local password a brand-new session is not
    enough -- every start route needs the session's own re-authentication at
    the identity provider, at most 5 minutes old. A password sent instead
    does not help."""
    admin, user = _admin('backup-oidc-only')
    with TestingSessionLocal() as db:
        db.execute(update(User).where(User.id == user.id).values(password_hash=None))
        db.commit()
    assert admin.get('/api/v1/auth/me').json()['has_password'] is False
    archive = _build_archive('the-correct-passphrase-8', tmp_path).read_bytes()
    with TestingSessionLocal() as db:
        runs_before = db.query(BackupRun).count()

    def starts():
        return [
            admin.post('/api/v1/admin/backup/exports', json={'passphrase': 'a-decent-passphrase-1234'}),
            admin.post('/api/v1/admin/backup/exports', json=_EXPORT),
            _upload(admin, archive, 'the-correct-passphrase-8', current_password=None),
            admin.post('/api/v1/admin/backup/s3/exports', json={'passphrase': 'a-decent-passphrase-1234'}),
            admin.post('/api/v1/admin/backup/s3/imports', json={'key': 'x', 'passphrase': 'p'}),
        ]

    for stale in (None, datetime.now(timezone.utc) - timedelta(minutes=5, seconds=5)):
        _set_reauthenticated_at(user.id, stale)
        refusals = starts()
        assert [resp.status_code for resp in refusals] == [403] * 5
        assert all('Identitätsanbieter' in resp.json()['detail'] for resp in refusals)
    with TestingSessionLocal() as db:
        assert db.query(BackupRun).count() == runs_before

    _set_reauthenticated_at(user.id, datetime.now(timezone.utc) - timedelta(minutes=4))
    resp = admin.post('/api/v1/admin/backup/exports', json={'passphrase': 'a-decent-passphrase-1234'})
    assert resp.status_code == 200, resp.text


def test_reauthentication_counts_only_for_its_own_session():
    """The proof sits on one session row: a second session of the same admin
    (another browser, a stolen cookie) does not inherit it."""
    admin, user = _admin('backup-oidc-bound')
    other = login_as(user.username)
    with TestingSessionLocal() as db:
        db.execute(update(User).where(User.id == user.id).values(password_hash=None))
        first = db.query(SessionModel).filter(SessionModel.user_id == user.id).order_by(SessionModel.created_at).first()
        first.reauthenticated_at = datetime.now(timezone.utc)
        db.commit()
        marked = first.token_hash
    clients = {hash_session_token(c.cookies.get(session_cookie_name())): c for c in (admin, other)}
    unmarked = next(c for h, c in clients.items() if h != marked)
    resp = unmarked.post('/api/v1/admin/backup/exports', json={'passphrase': 'a-decent-passphrase-1234'})
    assert resp.status_code == 403
    resp = clients[marked].post('/api/v1/admin/backup/exports', json={'passphrase': 'a-decent-passphrase-1234'})
    assert resp.status_code == 200, resp.text


def test_password_account_is_not_let_in_by_a_reauthentication_marker():
    """An account with a local password keeps its own rule (fresh session +
    password); a re-authentication marker on its session replaces neither."""
    admin, user = _admin('backup-password-marker')
    _set_reauthenticated_at(user.id, datetime.now(timezone.utc))
    resp = admin.post('/api/v1/admin/backup/exports', json={'passphrase': 'a-decent-passphrase-1234'})
    assert resp.status_code == 403
    with TestingSessionLocal() as db:
        db.execute(
            update(SessionModel).where(SessionModel.user_id == user.id)
            .values(created_at=datetime.now(timezone.utc) - timedelta(minutes=16))
        )
        db.commit()
    assert admin.post('/api/v1/admin/backup/exports', json=_EXPORT).status_code == 403


def test_me_reports_a_local_password():
    admin, _ = _admin('backup-has-password')
    assert admin.get('/api/v1/auth/me').json()['has_password'] is True


def test_failed_run_shows_no_exception_text():
    """Unexpected errors stay in the server log."""
    with TestingSessionLocal() as db:
        run = BackupRun(kind=BackupRunKind.EXPORT, status=BackupRunStatus.RUNNING)
        db.add(run)
        db.commit()
        run_id = run.id
    with TestingSessionLocal() as db:
        backup_api._fail_run(db, run_id, RuntimeError('/var/lib/weave/secret.db: password=hunter2'))
    with TestingSessionLocal() as db:
        run = db.get(BackupRun, run_id)
        assert run.status == BackupRunStatus.FAILED
        assert run.error_message == 'Interner Fehler – Details im Server-Log.'


def test_s3_failure_detail_names_only_the_error_code(monkeypatch):
    from botocore.exceptions import ClientError

    admin, _ = _admin('backup-s3-error')
    monkeypatch.setattr(settings, 's3_bucket', 'secret-bucket')
    leaky = 'https://s3.internal.example:9000/secret-bucket/backups/x'

    class _Client:
        def __init__(self, exc):
            self.exc = exc

        def get_paginator(self, name):
            raise self.exc

    monkeypatch.setattr(backup_api, '_listing_s3_client', lambda: _Client(ClientError(
        {'Error': {'Code': 'AccessDenied', 'Message': f'denied for {leaky}'}}, 'ListObjectsV2',
    )))
    resp = admin.get('/api/v1/admin/backup/s3')
    assert resp.status_code == 502
    assert resp.json()['detail'] == 'S3-Zugriff fehlgeschlagen (AccessDenied).'

    monkeypatch.setattr(backup_api, '_listing_s3_client', lambda: _Client(RuntimeError(f'cannot reach {leaky}')))
    resp = admin.get('/api/v1/admin/backup/s3')
    assert resp.status_code == 502
    assert resp.json()['detail'] == 'S3-Zugriff fehlgeschlagen.'
