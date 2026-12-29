"""Tests for the disaster-recovery export/import engine (app/services/backup.py).

Round-trips a rich source dataset into a SECOND, independent SQLite database
under a DIFFERENT SECRET_KEY and a different backup_dir, the way a real
"fresh install, then restore" disaster-recovery flow works.

Both the source and target databases here are dedicated per-test SQLite
files (via `_new_engine`), deliberately NOT the shared conftest.py
`TestingSessionLocal`/test.db -- that database persists across every test in
the whole backend suite, and this module needs a source dataset it fully
controls (exact row counts, no cross-test accumulation) to assert against.
"""

import hashlib
import json
import tarfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker

import app.core.config as config_module
from app.models.models import (
    AuthProvider,
    BackupRun,
    BackupRunKind,
    BackupRunStatus,
    Base,
    BrandingAsset,
    BrandingConfig,
    ChatProviderConfig,
    Collection,
    CollectionLlmAccess,
    CollectionVisibility,
    DocumentRelease,
    ImportAuthType,
    ImportSource,
    Job,
    JobArtifact,
    JobStatus,
    KnowledgeMetadataUpdate,
    KnowledgeWithdrawal,
    ManagedBot,
    QualitySignal,
    RetrievalProviderConfig,
    ReviewTask,
    Session as SessionModel,
    Team,
    User,
    UserRole,
    VlConnection,
    WebhookConnection,
)
from app.services import backup, object_store
from app.services.security import (
    encrypt_client_secret,
    encrypt_import_credential,
    encrypt_managed_bot_auth_token,
    encrypt_webhook_secret,
    hash_password,
    hash_session_token,
)


# Larger than one 64 KiB test chunk (see _build_source_data).
UPLOAD_BYTES = b'%PDF-1.4 ' + bytes(range(256)) * 400


def _new_engine(tmp_path: Path, name: str):
    engine = create_engine(f'sqlite:///{tmp_path / name}', future=True)
    Base.metadata.create_all(bind=engine)
    return engine, sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


def _use_backup_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, label: str) -> None:
    monkeypatch.setattr(config_module.settings, 'backup_dir', tmp_path / label / 'backups')


def _build_source_data(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, SourceSession) -> dict:
    """Populate a dedicated source DB with one row touching every mechanism
    the engine needs to prove: an encrypted column, stored objects (chunked
    blobs) referenced by a job and an artifact, a self-referential job
    chain, a delivered and a withdrawn DocumentRelease, and one
    excluded-table row."""
    monkeypatch.setattr(config_module.settings, 'secret_key', 'source-instance-secret-key')
    _use_backup_dir(monkeypatch, tmp_path, 'source')
    # Two chunks per upload, so the round trip covers multi-chunk objects.
    monkeypatch.setattr(config_module.settings, 'object_chunk_bytes', 64 * 1024)

    unique = uuid.uuid4().hex[:8]

    db = SourceSession()
    try:
        team = Team(name=f'Team A {unique}')
        db.add(team)
        db.flush()

        owner_username = f'regular-{unique}'
        owner_email = f'Regular-{unique}@Example.com'
        owner = User(
            username=owner_username, email=owner_email, password_hash=hash_password('IrrelevantPw1'),
            role=UserRole.USER, team_id=team.id,
        )
        db.add(owner)
        db.flush()

        auth_provider = AuthProvider(
            slug=f'keycloak-{unique}', display_name='Keycloak', issuer_url='https://idp.example.com',
            client_id='client-1', client_secret_encrypted=encrypt_client_secret('oidc-secret-value'),
        )
        import_source = ImportSource(
            owner_id=owner.id, name='Docs Space', base_url='https://confluence.example.com',
            auth_type=ImportAuthType.PAT_BEARER, credential_encrypted=encrypt_import_credential('confluence-token'),
        )
        managed_bot = ManagedBot(
            id=f'bot-{unique}', name='Bot One', auth_token_encrypted=encrypt_managed_bot_auth_token('bot-token-value'),
        )
        webhook_connection = WebhookConnection(
            name='Hook', url='https://hooks.example.com/x', secret_encrypted=encrypt_webhook_secret('hook-secret'),
        )
        collection = Collection(slug=f'docs-{unique}', name='Docs', classification='public')
        db.add_all([auth_provider, import_source, managed_bot, webhook_connection, collection])
        db.flush()

        upload = object_store.put_bytes(db, UPLOAD_BYTES, content_type='application/pdf')
        job1 = Job(
            original_filename='job1.pdf', upload_path='folder1/job1/job1.pdf', upload_object_id=upload.id,
            result_markdown='# Result', status=JobStatus.FINISHED, owner_id=owner.id,
        )
        db.add(job1)
        db.flush()

        job2 = Job(
            original_filename='job1.pdf', upload_path='folder1/job2/job2.pdf', upload_object_id=upload.id,
            status=JobStatus.FINISHED, owner_id=owner.id, previous_job_id=job1.id, document_version=2,
            classification='confidential',
        )
        db.add(job2)
        db.flush()

        artifact_object = object_store.put_bytes(db, b'artifact bytes', content_type='image/png')
        artifact = JobArtifact(
            job_id=job1.id, kind='attachment', filename='img.png', content_type='image/png',
            object_id=artifact_object.id, size_bytes=13, sha256=hashlib.sha256(b'artifact bytes').hexdigest(),
        )
        db.add(artifact)

        # The lineage head (job2) is live; the older version (job1) was
        # withdrawn -- and is superseded by job2's release anyway.
        release_live = DocumentRelease(
            job_id=job2.id, owner_id=owner.id, markdown_snapshot='snap', markdown_sha256='a' * 64,
            payload={'event': 'document.released', 'job_id': job2.id}, status='sent', attempts=1,
            lease_token='stale-token',
        )
        release_withdrawn = DocumentRelease(
            job_id=job1.id, owner_id=owner.id, markdown_snapshot='snap2', markdown_sha256='b' * 64,
            payload={'event': 'document.released', 'job_id': job1.id}, status='sent', attempts=1,
        )
        db.add_all([release_live, release_withdrawn])
        db.flush()

        withdrawal = KnowledgeWithdrawal(job_id=job1.id, status='sent')
        db.add(withdrawal)

        # Excluded-table row: must never appear in the archive.
        db.add(SessionModel(
            token_hash=hash_session_token(f'irrelevant-token-{unique}'), user_id=owner.id,
            expires_at=job1.created_at,
        ))

        db.commit()

        return {
            'team_id': team.id, 'owner_id': owner.id, 'owner_username': owner_username, 'owner_email': owner_email,
            'job1_id': job1.id, 'job2_id': job2.id,
            'artifact_id': artifact.id, 'auth_provider_id': auth_provider.id,
            'import_source_id': import_source.id, 'managed_bot_id': managed_bot.id,
            'webhook_connection_id': webhook_connection.id, 'collection_id': collection.id,
        }
    finally:
        db.close()


def test_round_trip_preserves_data_ids_files_blobs_and_reencrypts(monkeypatch, tmp_path):
    source_engine, SourceSession = _new_engine(tmp_path, 'source.db')
    ids = _build_source_data(monkeypatch, tmp_path, SourceSession)

    archive_path = tmp_path / 'export.weave-backup'
    db = SourceSession()
    try:
        manifest = backup.export_backup(db, passphrase='correct horse battery', out_path=archive_path)
    finally:
        db.close()
    assert manifest['format_version'] == 2
    assert manifest['tables']['jobs'] == 2

    # Import onto a fresh, independent target DB under a DIFFERENT
    # SECRET_KEY and a different storage layout.
    target_engine, TargetSession = _new_engine(tmp_path, 'target.db')
    monkeypatch.setattr(config_module.settings, 'secret_key', 'target-instance-secret-key')
    _use_backup_dir(monkeypatch, tmp_path, 'target')

    target_db = TargetSession()
    try:
        admin = User(username='bootstrap', email='bootstrap@example.com', password_hash=hash_password('Boots1'), role=UserRole.ADMIN)
        target_db.add(admin)
        target_db.commit()
        target_db.refresh(admin)
        admin_id = admin.id

        report = _import(target_db, archive_path, 'correct horse battery', admin_id)
        target_db.commit()

        assert report['tables']['jobs'] == 2
        assert report['files_restored'] == 0
        assert report['requires_relogin'] is True

        job1 = target_db.get(Job, ids['job1_id'])
        job2 = target_db.get(Job, ids['job2_id'])
        assert job1 is not None and job2 is not None
        # ids preserved, self-referential FK fixed up by the deferred pass.
        assert job2.previous_job_id == job1.id
        # stored objects restored, shared by both job versions
        assert object_store.read_bytes(target_db, job1.upload_object_id) == UPLOAD_BYTES
        assert job2.upload_object_id == job1.upload_object_id
        artifact = target_db.get(JobArtifact, ids['artifact_id'])
        assert object_store.read_bytes(target_db, artifact.object_id) == b'artifact bytes'
        assert job1.result_markdown == '# Result'

        # every *_encrypted column decrypts correctly under the TARGET's key
        from app.services.security import (
            decrypt_client_secret, decrypt_import_credential, decrypt_managed_bot_auth_token, decrypt_webhook_secret,
        )
        auth_provider = target_db.get(AuthProvider, ids['auth_provider_id'])
        assert decrypt_client_secret(auth_provider.client_secret_encrypted) == 'oidc-secret-value'
        import_source = target_db.get(ImportSource, ids['import_source_id'])
        assert decrypt_import_credential(import_source.credential_encrypted) == 'confluence-token'
        managed_bot = target_db.get(ManagedBot, ids['managed_bot_id'])
        assert decrypt_managed_bot_auth_token(managed_bot.auth_token_encrypted) == 'bot-token-value'
        webhook_connection = target_db.get(WebhookConnection, ids['webhook_connection_id'])
        assert decrypt_webhook_secret(webhook_connection.secret_encrypted) == 'hook-secret'

        # release whose job has NO KnowledgeWithdrawal is re-queued...
        release_live = target_db.scalar(select(DocumentRelease).where(DocumentRelease.job_id == ids['job2_id']))
        assert release_live.status == 'pending'
        assert release_live.attempts == 0
        assert release_live.next_attempt_at is not None
        assert release_live.lease_token is None
        # ...one whose job WAS withdrawn is left alone (but leases cleared).
        release_withdrawn = target_db.scalar(select(DocumentRelease).where(DocumentRelease.job_id == ids['job1_id']))
        assert release_withdrawn.status == 'sent'
        assert release_withdrawn.lease_token is None
        assert report['requeued_releases'] == 1
        # Classification is restored; Knowledge gets it and the review dates
        # for the live document again, whatever it holds by now.
        assert job2.classification == 'confidential'
        assert target_db.get(Collection, ids['collection_id']).classification == 'public'
        assert target_db.scalars(select(KnowledgeMetadataUpdate.job_id)).all() == [ids['job2_id']]
    finally:
        target_db.close()


def test_transient_tables_excluded_from_archive(monkeypatch, tmp_path):
    source_engine, SourceSession = _new_engine(tmp_path, 'source.db')
    _build_source_data(monkeypatch, tmp_path, SourceSession)
    archive_path = tmp_path / 'export.weave-backup'
    db = SourceSession()
    try:
        manifest = backup.export_backup(db, passphrase='pw', out_path=archive_path)
    finally:
        db.close()

    assert set(backup.EXCLUDED_TABLES) == {'sessions', 'login_handoff_codes', 'backup_runs', 'reingest_runs', 'reingest_items'}
    for excluded in backup.EXCLUDED_TABLES:
        assert excluded not in manifest['tables']
    archive = backup.open_archive(archive_path, 'pw')
    try:
        with tarfile.open(archive.path, 'r:') as tar:
            names = tar.getnames()
    finally:
        archive.discard()
    assert 'tables/jobs.jsonl.gz' in names
    for excluded in backup.EXCLUDED_TABLES:
        assert f'tables/{excluded}.jsonl.gz' not in names


def test_branding_colours_and_asset_bytes_round_trip(monkeypatch, tmp_path):
    source_engine, SourceSession = _new_engine(tmp_path, 'source.db')
    monkeypatch.setattr(config_module.settings, 'secret_key', 'source-instance-secret-key')
    _use_backup_dir(monkeypatch, tmp_path, 'source')
    logo = b'<svg xmlns="http://www.w3.org/2000/svg"/>'
    db = SourceSession()
    try:
        db.add(BrandingConfig(id='default', primary_color='#1d6a53'))
        db.add(BrandingAsset(
            kind='logo', content_type='image/svg+xml', data=logo, sha256=hashlib.sha256(logo).hexdigest(),
            size_bytes=len(logo),
        ))
        db.commit()
        archive_path = tmp_path / 'export.weave-backup'
        manifest = backup.export_backup(db, passphrase='pw', out_path=archive_path)
    finally:
        db.close()
    assert (manifest['tables']['branding_config'], manifest['tables']['branding_assets']) == (1, 1)

    target_engine, TargetSession = _new_engine(tmp_path, 'target.db')
    _use_backup_dir(monkeypatch, tmp_path, 'target')
    target_db = TargetSession()
    try:
        admin = User(username='bootstrap', email='bootstrap@example.com', password_hash=hash_password('Boots1'), role=UserRole.ADMIN)
        target_db.add(admin)
        target_db.commit()
        _import(target_db, archive_path, 'pw', admin.id)
        target_db.commit()
        assert target_db.get(BrandingConfig, 'default').primary_color == '#1d6a53'
        assert target_db.get(BrandingAsset, 'logo').data == logo
    finally:
        target_db.close()


def test_wrong_passphrase_rejected_before_any_write(monkeypatch, tmp_path):
    source_engine, SourceSession = _new_engine(tmp_path, 'source.db')
    _build_source_data(monkeypatch, tmp_path, SourceSession)
    archive_path = tmp_path / 'export.weave-backup'
    db = SourceSession()
    try:
        backup.export_backup(db, passphrase='right-passphrase', out_path=archive_path)
    finally:
        db.close()

    with pytest.raises(backup.WrongPassphraseError):
        backup.inspect_backup(archive_path, 'wrong-passphrase')

    target_engine, TargetSession = _new_engine(tmp_path, 'target_wrong_pw.db')
    target_db = TargetSession()
    try:
        admin = User(username='bootstrap', email='bootstrap@example.com', password_hash=hash_password('Boots1'), role=UserRole.ADMIN)
        target_db.add(admin)
        target_db.commit()
        target_db.refresh(admin)

        with pytest.raises(backup.WrongPassphraseError):
            _import(target_db, archive_path, 'wrong-passphrase', admin.id)
        # Refused before any write: still exactly the one bootstrap admin.
        assert target_db.scalar(select(Job).limit(1)) is None
        assert len(target_db.scalars(select(User)).all()) == 1
    finally:
        target_db.close()


def test_non_fresh_target_refused_then_wiped_with_force(monkeypatch, tmp_path):
    source_engine, SourceSession = _new_engine(tmp_path, 'source.db')
    _build_source_data(monkeypatch, tmp_path, SourceSession)
    archive_path = tmp_path / 'export.weave-backup'
    db = SourceSession()
    try:
        backup.export_backup(db, passphrase='pw', out_path=archive_path)
    finally:
        db.close()

    target_engine, TargetSession = _new_engine(tmp_path, 'target_nonfresh.db')
    monkeypatch.setattr(config_module.settings, 'secret_key', 'target-secret')
    _use_backup_dir(monkeypatch, tmp_path, 'target_nonfresh')
    target_db = TargetSession()
    try:
        admin = User(username='bootstrap', email='bootstrap@example.com', password_hash=hash_password('Boots1'), role=UserRole.ADMIN)
        target_db.add(admin)
        # Pre-existing data makes this target non-fresh.
        stray_job = Job(original_filename='stray.pdf', upload_path='/tmp/stray.pdf', status=JobStatus.PENDING)
        target_db.add(stray_job)
        target_db.commit()
        target_db.refresh(admin)
        stray_job_id = stray_job.id

        state = backup.target_state(target_db)
        assert state['fresh'] is False
        assert any('Dokumente' in reason for reason in state['reasons'])

        with pytest.raises(backup.TargetNotFreshError):
            _import(target_db, archive_path, 'pw', admin.id, force=False)
        target_db.rollback()

        report = _import(target_db, archive_path, 'pw', admin.id, force=True)
        target_db.commit()
        assert report['tables']['jobs'] == 2
        # The stray pre-existing job is gone -- force wiped it.
        assert target_db.get(Job, stray_job_id) is None
    finally:
        target_db.close()


def test_admin_merge_matched_username_keeps_login(monkeypatch, tmp_path):
    source_engine, SourceSession = _new_engine(tmp_path, 'source.db')
    ids = _build_source_data(monkeypatch, tmp_path, SourceSession)
    archive_path = tmp_path / 'export.weave-backup'
    db = SourceSession()
    try:
        backup.export_backup(db, passphrase='pw', out_path=archive_path)
    finally:
        db.close()

    target_engine, TargetSession = _new_engine(tmp_path, 'target_merge.db')
    monkeypatch.setattr(config_module.settings, 'secret_key', 'target-secret')
    _use_backup_dir(monkeypatch, tmp_path, 'target_merge')
    target_db = TargetSession()
    try:
        # The importing admin happens to share the exported source owner's
        # username -- that exported row must end up as an admin, carrying
        # the importing admin's own current password hash.
        new_hash = hash_password('BrandNewPw1')
        admin = User(
            username=ids['owner_username'], email='someone-else@example.com', password_hash=new_hash,
            role=UserRole.ADMIN,
        )
        target_db.add(admin)
        target_db.commit()
        target_db.refresh(admin)

        report = _import(target_db, archive_path, 'pw', admin.id)
        target_db.commit()

        users = target_db.scalars(select(User)).all()
        # Exactly the exported users -- no extra "additional admin" row.
        assert {u.username for u in users} == {ids['owner_username']}
        merged = target_db.scalar(select(User).where(User.username == ids['owner_username']))
        assert merged.id == ids['owner_id']
        assert merged.role == UserRole.ADMIN
        assert merged.password_hash == new_hash
        assert report['requires_relogin'] is True
    finally:
        target_db.close()


def test_admin_merge_no_match_keeps_additional_admin(monkeypatch, tmp_path):
    source_engine, SourceSession = _new_engine(tmp_path, 'source.db')
    ids = _build_source_data(monkeypatch, tmp_path, SourceSession)
    archive_path = tmp_path / 'export.weave-backup'
    db = SourceSession()
    try:
        backup.export_backup(db, passphrase='pw', out_path=archive_path)
    finally:
        db.close()

    target_engine, TargetSession = _new_engine(tmp_path, 'target_nomerge.db')
    monkeypatch.setattr(config_module.settings, 'secret_key', 'target-secret')
    _use_backup_dir(monkeypatch, tmp_path, 'target_nomerge')
    target_db = TargetSession()
    try:
        admin = User(username='new-admin', email='new-admin@example.com', password_hash=hash_password('Boots1'), role=UserRole.ADMIN)
        target_db.add(admin)
        target_db.commit()
        target_db.refresh(admin)
        admin_id, admin_username = admin.id, admin.username

        _import(target_db, archive_path, 'pw', admin_id)
        target_db.commit()

        users = target_db.scalars(select(User)).all()
        usernames = {u.username for u in users}
        assert ids['owner_username'] in usernames  # exported user, unmodified role
        assert admin_username in usernames  # importing admin kept as additional admin
        kept = target_db.get(User, admin_id)
        assert kept is not None
        assert kept.role == UserRole.ADMIN
        exported = target_db.scalar(select(User).where(User.username == ids['owner_username']))
        assert exported.role == UserRole.USER
    finally:
        target_db.close()


def test_admin_merge_resets_lockout_and_deactivation(monkeypatch, tmp_path):
    """An archived account that matches the importing admin by identity but
    was deactivated or lockout-throttled at export time must not leave the
    importing admin locked out of the very system they just restored --
    see the admin-identity merge in `import_backup`."""
    from datetime import datetime, timedelta, timezone

    source_engine, SourceSession = _new_engine(tmp_path, 'source_lockout.db')
    monkeypatch.setattr(config_module.settings, 'secret_key', 'source-instance-secret-key')
    _use_backup_dir(monkeypatch, tmp_path, 'source_lockout')

    unique = uuid.uuid4().hex[:8]
    owner_username = f'locked-admin-{unique}'
    db = SourceSession()
    try:
        owner = User(
            username=owner_username, email=f'{owner_username}@example.com',
            password_hash=hash_password('OldArchivedPw1'), role=UserRole.ADMIN,
            is_active=False, locked_until=datetime.now(timezone.utc) + timedelta(hours=1),
            failed_login_count=5,
        )
        db.add(owner)
        db.commit()
    finally:
        db.close()

    archive_path = tmp_path / 'export_lockout.weave-backup'
    db = SourceSession()
    try:
        backup.export_backup(db, passphrase='pw', out_path=archive_path)
    finally:
        db.close()

    target_engine, TargetSession = _new_engine(tmp_path, 'target_lockout.db')
    monkeypatch.setattr(config_module.settings, 'secret_key', 'target-secret')
    _use_backup_dir(monkeypatch, tmp_path, 'target_lockout')
    target_db = TargetSession()
    try:
        new_hash = hash_password('CurrentLoginPw1')
        admin = User(
            username=owner_username, email='someone-else@example.com', password_hash=new_hash,
            role=UserRole.ADMIN,
        )
        target_db.add(admin)
        target_db.commit()
        target_db.refresh(admin)

        _import(target_db, archive_path, 'pw', admin.id)
        target_db.commit()

        merged = target_db.scalar(select(User).where(User.username == owner_username))
        assert merged.role == UserRole.ADMIN
        assert merged.password_hash == new_hash
        assert merged.is_active is True
        assert merged.locked_until is None
        assert merged.failed_login_count == 0
    finally:
        target_db.close()


def _import(db, path: Path, passphrase: str, admin_id: str, **kwargs) -> dict:
    """Decrypt + authenticate, then restore (commits itself); the verified
    temp file is always removed, like the API and CLI do."""
    archive = backup.open_archive(path, passphrase)
    try:
        return backup.import_backup(db, archive=archive, importing_admin_id=admin_id, **kwargs)
    finally:
        archive.discard()


def _encrypt_plain_tar(path: Path, passphrase: str, plain: bytes) -> None:
    encryptor = backup._ArchiveEncryptor(passphrase)
    path.write_bytes(encryptor.prefix + encryptor.update(plain) + encryptor.finalize())


def _write_minimal_archive(
    path: Path, passphrase: str, tables: dict, members: dict | None = None, manifest_bytes: bytes | None = None,
) -> None:
    """Hand-build a minimal, valid (encrypted, authenticated) archive for one
    or two small tables -- used to exercise the column-mapping rules
    (unknown column -> warning, missing column -> default) without going
    through a full export."""
    import gzip
    import io
    from datetime import datetime, timezone

    manifest = {
        'format_version': backup.FORMAT_VERSION,
        'created_at': datetime.now(timezone.utc).isoformat(),
        'source': {'alembic_revision': None, 'instance_name': 'test'},
        'tables': {name: len(rows) for name, rows in tables.items()},
    }
    plain = io.BytesIO()
    with tarfile.open(fileobj=plain, mode='w') as tar:
        backup._add_bytes(tar, 'manifest.json', manifest_bytes or json.dumps(manifest).encode('utf-8'))
        for name, rows in tables.items():
            content = '\n'.join(json.dumps(row) for row in rows).encode('utf-8')
            backup._add_bytes(tar, f'tables/{name}.jsonl.gz', gzip.compress(content))
        for name, data in (members or {}).items():
            backup._add_bytes(tar, name, data)
    _encrypt_plain_tar(path, passphrase, plain.getvalue())


def _bootstrap_admin(SessionFactory):
    db = SessionFactory()
    admin = User(username='bootstrap', email='bootstrap@example.com', password_hash=hash_password('Boots1'), role=UserRole.ADMIN)
    db.add(admin)
    db.commit()
    db.refresh(admin)
    return db, admin


def test_oversized_manifest_and_member_flood_are_refused_before_reading(monkeypatch, tmp_path):
    """A padded manifest.json (or a flood of tiny members) is
    refused, never loaded -- the budgets hold after authentication too."""
    path = tmp_path / 'big-manifest.weave-backup'
    _use_backup_dir(monkeypatch, tmp_path, 'manifest')
    _write_minimal_archive(
        path, 'pw', {}, manifest_bytes=b'{"format_version": 2' + b' ' * backup._MAX_MANIFEST_BYTES + b'}',
    )
    with pytest.raises(backup.IncompatibleArchiveError, match='zu groß'):
        backup.inspect_backup(path, 'pw')

    path = tmp_path / 'flood.weave-backup'
    _write_minimal_archive(path, 'pw', {'teams': []}, members={f'junk/{index}': b'' for index in range(20)})
    with pytest.raises(backup.IncompatibleArchiveError, match='mehr als 2 Einträge'):
        backup.inspect_backup(path, 'pw')


def test_member_limit_follows_the_rows_and_size_of_the_archive():
    rows = {'stored_objects': 300_000, 'stored_object_chunks': 900_000}
    assert backup._max_members({'tables': rows}, 0) == 1_200_003
    assert backup._max_members({'tables': {}}, 10 * backup._MIN_CHUNK_BYTES) == 11
    for tables in ([], {'jobs': -1}, {'jobs': '5'}, {'jobs': True}):
        with pytest.raises(backup.IncompatibleArchiveError, match='ungültig'):
            backup._max_members({'tables': tables}, 0)


def test_archive_members_are_found_without_scanning_the_archive(monkeypatch, tmp_path):
    path = tmp_path / 'members.tar'
    with tarfile.open(path, 'w') as tar:
        for index in range(20):
            backup._add_bytes(tar, f'blobs/x/{index}.bin', b'%d' % index)

    def scan(*_args, **_kwargs):
        raise AssertionError('linear scan')

    monkeypatch.setattr(tarfile.TarFile, '_getmember', scan)
    with backup._ArchiveTar.open(path, 'r:') as tar:
        assert [backup._read_member(tar, f'blobs/x/{index}.bin') for index in range(20)] == [b'%d' % index for index in range(20)]
        with pytest.raises(KeyError):
            tar.getmember('blobs/x/missing.bin')


def _stored_object_row(object_id: str, **overrides) -> dict:
    row = {
        'id': object_id, 'sha256': 'a' * 64, 'size_bytes': 5, 'content_type': 'text/plain', 'backend': 's3',
        'storage_key': 'objects/source-key', 'chunk_bytes': 64 * 1024, '$object_parts': 1,
    }
    row.update(overrides)
    return row


@pytest.mark.parametrize('overrides', [
    {'chunk_bytes': 0},  # rechunk looped forever, appending empty chunks
    {'chunk_bytes': -1},
    {'chunk_bytes': 2**40},
    {'chunk_bytes': '65536'},
    {'size_bytes': -5},
    {'$object_parts': -1},
    {'$object_parts': 10**9},
    {'backend': 'db', 'chunk_bytes': 0},  # breaks every later chunked read
])
def test_invalid_object_metadata_from_the_archive_is_refused(monkeypatch, tmp_path, overrides):
    object_id = str(uuid.uuid4())
    path = tmp_path / 'objects.weave-backup'
    _write_minimal_archive(
        path, 'pw', {'stored_objects': [_stored_object_row(object_id, **overrides)]},
        members={f'objects/{object_id}/0.bin': b'hello'},
    )
    _, TargetSession = _new_engine(tmp_path, 'target_objects.db')
    _use_backup_dir(monkeypatch, tmp_path, 'target_objects')
    target_db, admin = _bootstrap_admin(TargetSession)
    try:
        with pytest.raises(backup.IncompatibleArchiveError, match='Objekt-Metadaten'):
            _import(target_db, path, 'pw', admin.id)
    finally:
        target_db.rollback()
        target_db.close()


def test_valid_object_metadata_restores_and_oversized_parts_are_refused(monkeypatch, tmp_path):
    object_id = str(uuid.uuid4())
    path = tmp_path / 'objects.weave-backup'
    _write_minimal_archive(
        path, 'pw', {'stored_objects': [_stored_object_row(object_id)]},
        members={f'objects/{object_id}/0.bin': b'hello'},
    )
    _, TargetSession = _new_engine(tmp_path, 'target_objects_ok.db')
    _use_backup_dir(monkeypatch, tmp_path, 'target_objects_ok')
    target_db, admin = _bootstrap_admin(TargetSession)
    try:
        _import(target_db, path, 'pw', admin.id)
        target_db.commit()
        assert object_store.read_bytes(target_db, object_id) == b'hello'
    finally:
        target_db.close()

    monkeypatch.setattr(backup, '_MAX_MEMBER_BYTES', 4)
    _, TargetSession = _new_engine(tmp_path, 'target_objects_big.db')
    target_db, admin = _bootstrap_admin(TargetSession)
    try:
        with pytest.raises(backup.IncompatibleArchiveError, match='zu groß'):
            _import(target_db, path, 'pw', admin.id)
    finally:
        target_db.rollback()
        target_db.close()


def test_unknown_column_tolerated_missing_column_defaulted(monkeypatch, tmp_path):
    archive_path = tmp_path / 'minimal.weave-backup'
    _write_minimal_archive(archive_path, 'pw', {
        'teams': [
            {'id': 'team-x', 'name': 'From Archive', 'nonexistent_future_column': 'surprise'},
        ],
    })

    target_engine, TargetSession = _new_engine(tmp_path, 'target_unknown_col.db')
    _use_backup_dir(monkeypatch, tmp_path, 'target_unknown_col')
    target_db = TargetSession()
    try:
        admin = User(username='bootstrap', email='bootstrap@example.com', password_hash=hash_password('Boots1'), role=UserRole.ADMIN)
        target_db.add(admin)
        target_db.commit()
        target_db.refresh(admin)

        report = _import(target_db, archive_path, 'pw', admin.id)
        target_db.commit()

        team = target_db.get(Team, 'team-x')
        assert team is not None
        assert team.name == 'From Archive'
        # created_at was missing from the archived row entirely -- the
        # column's own Python default filled it in rather than erroring.
        assert team.created_at is not None
        assert any('unbekannte Spalte' in warning for warning in report['warnings'])
    finally:
        target_db.close()


def test_client_certificates_restore_and_pre_mtls_identities_stay_bearer(monkeypatch, tmp_path):
    """Migration 0075: a certificate and an mTLS connection restore with
    their selection; an identity from an older archive (no auth_mode
    column) restores as 'bearer' and keeps working as before."""
    from app.models.models import ClientCertificate, TechnicalIdentity

    archive_path = tmp_path / 'mtls.weave-backup'
    _write_minimal_archive(archive_path, 'pw', {
        'client_certificates': [{
            'id': 'cert-1', 'name': 'Agent', 'certificate_pem': 'pem', 'fingerprint_sha256': 'a' * 64,
            'subject': 'CN=agent', 'issuer': 'CN=agent', 'serial_number': '01',
            'not_before': '2026-01-01T00:00:00+00:00', 'not_after': '2027-01-01T00:00:00+00:00',
        }],
        'technical_identities': [
            {'id': 'ti-legacy', 'name': 'Legacy', 'token_hash': 'h' * 64, 'token_prefix': 'wti_legac'},
            {
                'id': 'ti-mtls', 'name': 'mTLS', 'token_hash': 'm' * 64, 'token_prefix': 'wti_mtlsx',
                'auth_mode': 'bearer_mtls', 'client_certificate_id': 'cert-1',
                'search_defaults': {'filters': {'max_classification': 'public'}},
                'rate_limit_per_minute': 600, 'log_search_questions': True,
            },
        ],
    })
    target_engine, TargetSession = _new_engine(tmp_path, 'target_mtls.db')
    _use_backup_dir(monkeypatch, tmp_path, 'target_mtls')
    target_db = TargetSession()
    try:
        admin = User(username='bootstrap', email='bootstrap@example.com', password_hash=hash_password('Boots1'), role=UserRole.ADMIN)
        target_db.add(admin)
        target_db.commit()
        _import(target_db, archive_path, 'pw', admin.id)
        target_db.commit()
        legacy = target_db.get(TechnicalIdentity, 'ti-legacy')
        assert (legacy.auth_mode, legacy.client_certificate_id) == ('bearer', None)
        mtls = target_db.get(TechnicalIdentity, 'ti-mtls')
        assert (mtls.auth_mode, mtls.client_certificate_id) == ('bearer_mtls', 'cert-1')
        # Migration 0081: a pre-scopes identity keeps search and gains nothing.
        assert (legacy.scopes, legacy.allowed_bots) == (['search'], [])
        # Migration 0083: nor does it get search settings, unless archived with some.
        assert (legacy.search_defaults, legacy.rate_limit_per_minute, legacy.log_search_questions) == ({}, None, False)
        assert mtls.search_defaults == {'filters': {'max_classification': 'public'}}
        assert (mtls.rate_limit_per_minute, mtls.log_search_questions) == (600, True)
        assert target_db.get(ClientCertificate, 'cert-1').fingerprint_sha256 == 'a' * 64
    finally:
        target_db.close()


def test_pre_visibility_archive_keeps_team_restricted_collections_restricted(monkeypatch, tmp_path):
    """An archive from before 0032_collection_visibility has no `visibility`
    column: restore must derive it exactly like that migration's backfill,
    never fall back to the model's default for either kind of row. Being
    older than 0035_collection_grants too, its `read_teams` become member
    grants exactly like that migration's backfill."""
    archive_path = tmp_path / 'pre-0032.weave-backup'
    _write_minimal_archive(archive_path, 'pw', {
        'teams': [{'id': 'team-k', 'name': 'Kundenservice'}],
        'collections': [
            {'id': 'c-public', 'slug': 'oeffentlich', 'name': 'Öffentlich', 'description': '', 'read_teams': []},
            {'id': 'c-team', 'slug': 'service', 'name': 'Service', 'description': '', 'read_teams': ['Kundenservice']},
        ],
    })

    target_engine, TargetSession = _new_engine(tmp_path, 'target_pre_0032.db')
    _use_backup_dir(monkeypatch, tmp_path, 'target_pre_0032')
    target_db = TargetSession()
    try:
        admin = User(username='bootstrap', email='bootstrap@example.com', password_hash=hash_password('Boots1'), role=UserRole.ADMIN)
        target_db.add(admin)
        target_db.commit()

        report = _import(target_db, archive_path, 'pw', admin.id)
        target_db.commit()

        assert target_db.get(Collection, 'c-public').visibility == CollectionVisibility.PUBLIC
        assert target_db.get(Collection, 'c-public').grants == []
        team_collection = target_db.get(Collection, 'c-team')
        assert team_collection.visibility == CollectionVisibility.RESTRICTED
        assert [(grant.team_id, grant.role.value) for grant in team_collection.grants] == [('team-k', 'member')]
        assert not any('unbekannte Spalte' in warning for warning in report['warnings'])
    finally:
        target_db.close()


@pytest.mark.parametrize('archived,managed', [
    ({'embedding_provider': 'openai', 'embedding_model': 'e5'}, True),
    ({'embedding_provider': 'fake', 'embedding_model': 'fake-embed', 'embedding_base_url': ''}, False),
])
def test_older_archive_keeps_a_saved_retrieval_configuration(monkeypatch, tmp_path, archived, managed):
    archive_path = tmp_path / 'pre-0085.weave-backup'
    _write_minimal_archive(archive_path, 'pw', {'retrieval_provider_config': [{'id': 'default', 'updated_by_id': None, **archived}]})
    target_engine, TargetSession = _new_engine(tmp_path, 'target_pre_0085.db')
    _use_backup_dir(monkeypatch, tmp_path, 'target_pre_0085')
    with TargetSession() as db:
        admin = User(username='bootstrap', email='bootstrap@example.com', password_hash=hash_password('Boots1'), role=UserRole.ADMIN)
        db.add(admin)
        db.commit()
        _import(db, archive_path, 'pw', admin.id)
        db.commit()
        assert db.get(RetrievalProviderConfig, 'default').managed is managed


def test_restore_keeps_an_unconfirmed_provider_assignment_and_defaults_it_for_older_archives(monkeypatch, tmp_path):
    archive_path = tmp_path / 'assignments.weave-backup'
    _write_minimal_archive(archive_path, 'pw', {
        'auth_providers': [_archive_provider()],
        'users': [
            _archive_user(oidc_provider_id='archived-provider', oidc_subject='s1', oidc_assignment_pending=True),
            _archive_user(id='older', username='older', email='older@example.com'),
        ],
    })
    _, TargetSession = _new_engine(tmp_path, 'target_assignments.db')
    _use_backup_dir(monkeypatch, tmp_path, 'target_assignments')
    with TargetSession() as db:
        admin = User(username='bootstrap', email='bootstrap@example.com', password_hash=hash_password('Boots1'), role=UserRole.ADMIN)
        db.add(admin)
        db.commit()
        _import(db, archive_path, 'pw', admin.id)
        db.commit()
        assert dict(db.execute(select(User.username, User.oidc_assignment_pending)).all()) == {
            'archived': True, 'older': False, 'bootstrap': False,
        }


def test_older_archive_loses_answer_excerpts_shared_between_spaces(monkeypatch, tmp_path):
    archive_path = tmp_path / 'pre-0086.weave-backup'
    payload = {'answer_excerpt': 'geteilt', 'question': 'Q', 'collections': []}
    seen = {'first_seen_at': '2026-12-01T00:00:00+00:00', 'last_seen_at': '2026-12-01T00:00:00+00:00'}
    _write_minimal_archive(archive_path, 'pw', {
        'collections': [
            {'id': 'c-a', 'slug': 'a', 'name': 'A', 'description': '', 'visibility': 'restricted'},
            {'id': 'c-b', 'slug': 'b', 'name': 'B', 'description': '', 'visibility': 'restricted'},
        ],
        'review_tasks': [{
            'id': 't-a', 'collection_id': 'c-a', 'kind': 'answer_feedback', 'status': 'done', 'title': 'T', 'cluster_key': 'k',
            'details': {'samples': [{'answer_excerpt': excerpt} for excerpt in ('geteilt', 'nur A', 'ohne Bereich')]}, **seen,
        }],
        'quality_signals': [
            {'id': 's-a', 'signal_key': 'f1|a', 'kind': 'feedback', 'collection_id': 'c-a', 'task_id': 't-a', 'payload': payload},
            {'id': 's-b', 'signal_key': 'f1|b', 'kind': 'feedback', 'collection_id': 'c-b', 'payload': payload},
            {
                'id': 's-single', 'signal_key': 'f2|a', 'kind': 'feedback', 'collection_id': 'c-a', 'task_id': 't-a',
                'payload': {'answer_excerpt': 'nur A', 'collections': ['a']},
            },
            {
                'id': 's-unplaced', 'signal_key': 'f3|a', 'kind': 'feedback', 'collection_id': 'c-a', 'task_id': 't-a',
                'payload': {'answer_excerpt': 'ohne Bereich', 'collections': ['a'], 'sources': [{'source_job_id': 'j', 'collection': None}]},
            },
        ],
    })
    target_engine, TargetSession = _new_engine(tmp_path, 'target_pre_0086.db')
    _use_backup_dir(monkeypatch, tmp_path, 'target_pre_0086')
    with TargetSession() as db:
        admin = User(username='bootstrap', email='bootstrap@example.com', password_hash=hash_password('Boots1'), role=UserRole.ADMIN)
        db.add(admin)
        db.commit()
        _import(db, archive_path, 'pw', admin.id)
        db.commit()
    with TargetSession() as db:
        rows = {row.id: row.payload['answer_excerpt'] for row in db.scalars(select(QualitySignal))}
        assert rows == {'s-a': None, 's-b': None, 's-single': 'nur A', 's-unplaced': None}
        assert [sample['answer_excerpt'] for sample in db.get(ReviewTask, 't-a').details['samples']] == [None, 'nur A', None]


def test_pre_bot_grants_archive_turns_bot_teams_into_user_grants(monkeypatch, tmp_path):
    """An archive from before 0036_bot_grants names teams on each bot:
    an empty list stays usable by everyone, a known team becomes a user
    grant -- the same rules as that migration."""
    archive_path = tmp_path / 'pre-0036.weave-backup'
    _write_minimal_archive(archive_path, 'pw', {
        'teams': [{'id': 'team-legal', 'name': 'legal'}],
        'managed_bots': [
            {'id': 'open-bot', 'name': 'Open', 'webhook_url': 'https://n8n.example.com/webhook/a', 'teams': [], 'collections': []},
            {'id': 'legal-bot', 'name': 'Legal', 'webhook_url': 'https://n8n.example.com/webhook/b', 'teams': ['legal', 'gone'], 'collections': []},
        ],
    })

    target_engine, TargetSession = _new_engine(tmp_path, 'target_pre_0036.db')
    _use_backup_dir(monkeypatch, tmp_path, 'target_pre_0036')
    target_db = TargetSession()
    try:
        admin = User(username='bootstrap', email='bootstrap@example.com', password_hash=hash_password('Boots1'), role=UserRole.ADMIN)
        target_db.add(admin)
        target_db.commit()

        report = _import(target_db, archive_path, 'pw', admin.id)
        target_db.commit()

        assert target_db.get(ManagedBot, 'open-bot').public is True
        legal = target_db.get(ManagedBot, 'legal-bot')
        assert legal.public is False
        assert [(grant.team_id, grant.role.value) for grant in legal.grants] == [('team-legal', 'user')]
        assert not any('unbekannte Spalte' in warning for warning in report['warnings'])
    finally:
        target_db.close()


def test_pre_space_scoped_page_states_archive_keeps_page_state_per_space(monkeypatch, tmp_path):
    """An archive from before 0040_space_scoped_page_states has no
    `collection_id` on its page states: restore moves each row to its job's
    space and gives a space that lost its row to another space one back --
    the same rules as that migration -- so a sync never chains onto or
    skips against another space's copy of a page."""
    from app.models.models import ImportPageState

    def page_job(job_id, run_id, space, page_id, version, created_at):
        settings = {'mode': 'import', 'import': {'source_page_id': page_id, 'source_page_version': version}}
        if space:
            settings['collection_id'] = space
        return {
            'id': job_id, 'owner_id': 'u-imp', 'import_run_id': run_id, 'original_filename': f'{page_id}.md',
            'upload_path': f'{job_id}.md', 'status': 'completed', 'created_at': created_at,
            'processing_info': {'settings': settings},
        }

    def page_state(state_id, page_id, version, job_id):
        return {'id': state_id, 'source_id': 's-1', 'page_id': page_id, 'page_version': version, 'job_id': job_id}

    archive_path = tmp_path / 'pre-0040.weave-backup'
    _write_minimal_archive(archive_path, 'pw', {
        'users': [{'id': 'u-imp', 'username': 'importer', 'email': 'importer@example.com', 'password_hash': 'x', 'role': 'user'}],
        'collections': [
            {'id': 'space-a', 'slug': 'a', 'name': 'A', 'description': ''},
            {'id': 'space-b', 'slug': 'b', 'name': 'B', 'description': ''},
        ],
        'collection_grants': [],
        'bot_grants': [],
        'import_sources': [{
            'id': 's-1', 'owner_id': 'u-imp', 'name': 'Wiki', 'base_url': 'https://wiki.example.com',
            'auth_type': 'pat_bearer', 'credential_encrypted': '',
        }],
        'import_runs': [
            {'id': f'r-{space}', 'source_id': 's-1', 'owner_id': 'u-imp', 'kind': 'confluence', 'status': 'finished',
             'scope_type': 'page', 'scope_value': 'P1', 'options': {'collection_id': f'space-{space}'}, 'state': {}}
            for space in ('a', 'b', 'gone')
        ],
        'jobs': [
            page_job('job-a-x', 'r-a', 'space-a', 'X', 1, '2026-01-01T00:00:00+00:00'),
            page_job('job-a-y', 'r-a', 'space-a', 'Y', 1, '2026-01-01T00:00:01+00:00'),
            page_job('job-b-y', 'r-b', 'space-b', 'Y', 2, '2026-01-02T00:00:00+00:00'),
            page_job('job-gone-z', 'r-gone', 'space-gone', 'Z', 1, '2026-01-02T00:00:01+00:00'),
        ],
        # One row per (source, page): Y points at B's copy, which A lost.
        'import_page_states': [
            page_state('st-x', 'X', 1, 'job-a-x'),
            page_state('st-y', 'Y', 2, 'job-b-y'),
            page_state('st-z', 'Z', 1, 'job-gone-z'),
            page_state('st-w', 'W', 1, None),
        ],
    })

    target_engine, TargetSession = _new_engine(tmp_path, 'target_pre_0040.db')
    _use_backup_dir(monkeypatch, tmp_path, 'target_pre_0040')
    target_db = TargetSession()
    try:
        admin = User(username='bootstrap', email='bootstrap@example.com', password_hash=hash_password('Boots1'), role=UserRole.ADMIN)
        target_db.add(admin)
        target_db.commit()

        _import(target_db, archive_path, 'pw', admin.id)
        target_db.commit()

        states = target_db.scalars(select(ImportPageState)).all()
        assert sorted((state.collection_id or '', state.page_id, state.job_id or '') for state in states) == [
            ('', 'W', ''),
            ('space-a', 'X', 'job-a-x'),
            ('space-a', 'Y', 'job-a-y'),
            ('space-b', 'Y', 'job-b-y'),
        ]
    finally:
        target_db.close()


# --- Format 2: authenticated encryption ---------------------------------

def _multi_segment_archive(monkeypatch, tmp_path: Path) -> Path:
    """Three plaintext segments and a short final one (random filler member)."""
    import os

    _use_backup_dir(monkeypatch, tmp_path, 'tamper')
    path = tmp_path / 'multi.weave-backup'
    _write_minimal_archive(
        path, 'pw', {'teams': [{'id': 'team-t', 'name': 'From Archive'}]},
        members={'filler/random.bin': os.urandom(3 * backup._SEGMENT_BYTES)},
    )
    return path


def _target_with_existing_data(tmp_path: Path, name: str):
    _, TargetSession = _new_engine(tmp_path, name)
    db, admin = _bootstrap_admin(TargetSession)
    db.add(Job(id='keep-me', original_filename='keep.pdf', upload_path='keep.pdf', status=JobStatus.FINISHED))
    db.commit()
    return db, admin


def _assert_untouched(db) -> None:
    db.rollback()
    assert db.get(Job, 'keep-me') is not None
    assert [user.username for user in db.scalars(select(User)).all()] == ['bootstrap']
    assert db.get(Team, 'team-t') is None
    incoming = backup.incoming_dir()
    assert not incoming.exists() or not list(incoming.iterdir())


def _prefix_length(data: bytes) -> int:
    return len(backup._MAGIC) + 4 + int.from_bytes(data[8:12], 'big')


@pytest.mark.parametrize('where', ['nonce_prefix', 'length', 'middle_segment', 'final_segment'])
def test_a_changed_byte_is_refused_before_any_write(monkeypatch, tmp_path, where):
    path = _multi_segment_archive(monkeypatch, tmp_path)
    data = bytearray(path.read_bytes())
    if where == 'nonce_prefix':
        # Still valid base64 and the right length: only authentication can tell.
        start = data.index(b'"nonce_prefix":"') + len(b'"nonce_prefix":"')
        data[start] = ord('A') if data[start] != ord('A') else ord('B')
    elif where == 'length':
        data[11] ^= 0x01
    elif where == 'middle_segment':
        data[_prefix_length(data) + backup._SEGMENT_BYTES + backup._TAG_BYTES + 100] ^= 0x01
    else:
        data[-1] ^= 0x01
    path.write_bytes(bytes(data))

    db, admin = _target_with_existing_data(tmp_path, f'target_tamper_{where}.db')
    try:
        with pytest.raises(backup.IncompatibleArchiveError):
            _import(db, path, 'pw', admin.id, force=True)
        _assert_untouched(db)
    finally:
        db.close()


@pytest.mark.parametrize('change', ['cut_tail', 'cut_at_segment_boundary', 'drop_middle_segment', 'append'])
def test_truncated_reordered_or_extended_archives_are_refused(monkeypatch, tmp_path, change):
    path = _multi_segment_archive(monkeypatch, tmp_path)
    data = path.read_bytes()
    prefix = _prefix_length(data)
    sealed = backup._SEGMENT_BYTES + backup._TAG_BYTES
    if change == 'cut_tail':
        data = data[:-10]
    elif change == 'cut_at_segment_boundary':
        data = data[:prefix + 2 * sealed]
    elif change == 'drop_middle_segment':
        data = data[:prefix + sealed] + data[prefix + 2 * sealed:]
    else:
        data = data + b'\x00' * 32
    path.write_bytes(data)

    db, admin = _target_with_existing_data(tmp_path, f'target_cut_{change}.db')
    try:
        with pytest.raises(backup.IncompatibleArchiveError, match='verändert'):
            _import(db, path, 'pw', admin.id, force=True)
        _assert_untouched(db)
    finally:
        db.close()


def test_wrong_key_and_format_1_archives_are_refused(monkeypatch, tmp_path):
    path = _multi_segment_archive(monkeypatch, tmp_path)
    db, admin = _target_with_existing_data(tmp_path, 'target_wrong_key.db')
    try:
        with pytest.raises(backup.WrongPassphraseError):
            _import(db, path, 'not-the-passphrase', admin.id, force=True)
        _assert_untouched(db)

        # A format-1 archive is a plain .tar.gz: refused, never read.
        legacy = tmp_path / 'legacy.weave-backup.tar.gz'
        with tarfile.open(legacy, 'w:gz') as tar:
            backup._add_bytes(tar, 'manifest.json', b'{"format_version": 1}')
        with pytest.raises(backup.IncompatibleArchiveError, match='alten Format'):
            _import(db, legacy, 'pw', admin.id, force=True)
        assert legacy.exists()  # never deleted or rewritten
        _assert_untouched(db)
    finally:
        db.close()


def test_header_parameters_other_than_the_fixed_ones_are_refused(monkeypatch, tmp_path):
    path = _multi_segment_archive(monkeypatch, tmp_path)
    data = path.read_bytes()
    weaker = data.replace(b'"iterations":600000', b'"iterations":100000')
    header_length = int.from_bytes(weaker[8:12], 'big')
    weaker = weaker[:8] + header_length.to_bytes(4, 'big') + weaker[12:]
    path.write_bytes(weaker)
    with pytest.raises(backup.IncompatibleArchiveError, match='Verschlüsselungsparameter'):
        backup.inspect_backup(path, 'pw')


def test_archive_contains_no_plaintext(monkeypatch, tmp_path):
    source_engine, SourceSession = _new_engine(tmp_path, 'source.db')
    _build_source_data(monkeypatch, tmp_path, SourceSession)
    marker = 'PLAINTEXT-MARKER-4711'
    db = SourceSession()
    try:
        db.add(Collection(slug='marker-space', name=marker))
        db.commit()
        archive_path = tmp_path / 'export.weave-backup'
        backup.export_backup(db, passphrase='correct horse battery', out_path=archive_path)
    finally:
        db.close()
    data = archive_path.read_bytes()
    assert data.startswith(backup._MAGIC)
    for needle in (marker.encode(), UPLOAD_BYTES[:64], b'oidc-secret-value', b'manifest.json', b'jobs'):
        assert needle not in data


def test_failed_restore_after_the_wipe_rolls_everything_back(monkeypatch, tmp_path):
    """A valid, authenticated archive whose rows cannot be inserted fails
    after the wipe; the single transaction restores the old data."""
    _use_backup_dir(monkeypatch, tmp_path, 'rollback')
    path = tmp_path / 'bad-row.weave-backup'
    _write_minimal_archive(path, 'pw', {
        'teams': [{'id': 'team-t', 'name': 'From Archive'}],
        'jobs': [{'id': 'bad-job', 'original_filename': None, 'upload_path': 'x', 'status': 'finished'}],
    })
    db, admin = _target_with_existing_data(tmp_path, 'target_rollback.db')
    try:
        with pytest.raises(Exception):
            _import(db, path, 'pw', admin.id, force=True)
        _assert_untouched(db)
    finally:
        db.close()


def test_restore_reads_the_verified_plain_tar_directly(monkeypatch, tmp_path):
    """No gzip-stream random access any more -- the importer
    opens only the decrypted plain tar ('r:') and seeks to each member."""
    _use_backup_dir(monkeypatch, tmp_path, 'linear')
    path = tmp_path / 'many.weave-backup'
    _write_minimal_archive(path, 'pw', {
        'teams': [{'id': f'team-{index}', 'name': f'Team {index}'} for index in range(3000)],
    })
    modes = []
    real_open = backup._ArchiveTar.open

    def spy(*args, **kwargs):
        modes.append(kwargs.get('mode', args[1] if len(args) > 1 else 'r'))
        return real_open(*args, **kwargs)

    monkeypatch.setattr(backup._ArchiveTar, 'open', spy)
    _, TargetSession = _new_engine(tmp_path, 'target_linear.db')
    db, admin = _bootstrap_admin(TargetSession)
    try:
        report = _import(db, path, 'pw', admin.id)
        assert report['tables']['teams'] == 3000
    finally:
        db.close()
    assert modes and set(modes) == {'r:'}


def test_clear_incoming_removes_leftovers(monkeypatch, tmp_path):
    _use_backup_dir(monkeypatch, tmp_path, 'startup')
    incoming = backup.incoming_dir()
    incoming.mkdir(parents=True)
    (incoming / 'left-over.tar').write_bytes(b'x')
    assert backup.clear_incoming() == 1
    assert not list(incoming.iterdir())


def test_verified_plaintext_is_private_and_discarded(monkeypatch, tmp_path):
    path = _multi_segment_archive(monkeypatch, tmp_path)
    archive = backup.open_archive(path, 'pw')
    assert archive.path.parent == backup.incoming_dir()
    assert archive.path.stat().st_mode & 0o777 == 0o600
    archive.discard()
    assert not archive.path.exists()


def test_run_liveness_follows_the_holder(tmp_path):
    _, TargetSession = _new_engine(tmp_path, 'liveness.db')
    db = TargetSession()
    try:
        holder = backup.acquire_run_holder(db, 'run-1')
        assert backup.run_is_live(db, 'run-1')
        holder.release()
        holder.release()  # idempotent
        assert not backup.run_is_live(db, 'run-1')
    finally:
        db.close()


def test_cli_import_requires_an_admin_and_export_a_long_passphrase(monkeypatch, tmp_path, capsys):
    import app.cli as cli

    path = _multi_segment_archive(monkeypatch, tmp_path)
    _, TargetSession = _new_engine(tmp_path, 'target_cli.db')
    db = TargetSession()
    db.add(User(username='plain', email='plain@example.com', password_hash=hash_password('Plain1'), role=UserRole.USER))
    db.commit()
    db.close()
    monkeypatch.setattr(cli, 'SessionLocal', TargetSession)
    monkeypatch.setenv('WEAVE_BACKUP_PASSPHRASE', 'pw')
    assert cli.run_backup_import(file=str(path), admin_username='plain', force=True) == 1
    assert 'not an administrator' in capsys.readouterr().err

    assert cli.run_backup_export(out=str(tmp_path / 'short.weave-backup')) == 1
    assert 'at least 12 characters' in capsys.readouterr().err
    assert not (tmp_path / 'short.weave-backup').exists()


def test_cli_import_restores_and_removes_the_temp_file(monkeypatch, tmp_path, capsys):
    import app.cli as cli

    path = _multi_segment_archive(monkeypatch, tmp_path)
    _, TargetSession = _new_engine(tmp_path, 'target_cli_ok.db')
    db, _admin = _bootstrap_admin(TargetSession)
    db.close()
    monkeypatch.setattr(cli, 'SessionLocal', TargetSession)
    monkeypatch.setenv('WEAVE_BACKUP_PASSPHRASE', 'pw')
    assert cli.run_backup_import(file=str(path), admin_username='bootstrap', force=False) == 0, capsys.readouterr()
    with TargetSession() as check:
        assert check.get(Team, 'team-t') is not None
    assert not list(backup.incoming_dir().iterdir())


def _enforce_foreign_keys(engine) -> None:
    """Like conftest.py's shared engine: SQLite applies ON DELETE only with
    this pragma, PostgreSQL always does."""
    @event.listens_for(engine, 'connect')
    def _on_connect(dbapi_connection, connection_record) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute('PRAGMA foreign_keys=ON')
        cursor.close()

    engine.dispose()  # connections opened by create_all predate the listener


def test_restore_leaves_runs_of_removed_users_unattributed(monkeypatch, tmp_path):
    """A run whose creator the restore removed keeps created_by
    NULL -- the history is never re-attributed to the importing admin."""
    source_engine, SourceSession = _new_engine(tmp_path, 'source.db')
    _build_source_data(monkeypatch, tmp_path, SourceSession)
    archive_path = tmp_path / 'export.weave-backup'
    with SourceSession() as db:
        backup.export_backup(db, passphrase='pw', out_path=archive_path)

    target_engine, TargetSession = _new_engine(tmp_path, 'target_runs.db')
    _enforce_foreign_keys(target_engine)
    monkeypatch.setattr(config_module.settings, 'secret_key', 'target-secret')
    _use_backup_dir(monkeypatch, tmp_path, 'target_runs')
    target_db, admin = _bootstrap_admin(TargetSession)
    try:
        # Not in the archive: removed by the restore.
        other_admin = User(
            username='other-admin', email='other@example.com', password_hash=hash_password('Other1'),
            role=UserRole.ADMIN,
        )
        target_db.add(other_admin)
        target_db.flush()
        orphaned = BackupRun(kind=BackupRunKind.EXPORT, status=BackupRunStatus.FINISHED, created_by=other_admin.id)
        target_db.add(orphaned)
        target_db.commit()
        orphaned_id, other_admin_id = orphaned.id, other_admin.id

        _import(target_db, archive_path, 'pw', admin.id, force=True)

        target_db.expire_all()
        assert target_db.get(User, other_admin_id) is None
        assert target_db.get(User, admin.id) is not None
        run = target_db.get(BackupRun, orphaned_id)
        assert run is not None  # the history survives the restore
        assert run.created_by is None
    finally:
        target_db.close()


def test_key_change_by_export_and_forced_import_into_the_same_database(monkeypatch, tmp_path):
    """The documented manual SECRET_KEY change: export under key
    A, then restore with force into the SAME database under key B; every
    *_encrypted column must decrypt under B afterwards."""
    from app.services import security

    engine, SessionFactory = _new_engine(tmp_path, 'instance.db')
    _enforce_foreign_keys(engine)
    monkeypatch.setattr(config_module.settings, 'secret_key', 'old-instance-secret-key')
    _use_backup_dir(monkeypatch, tmp_path, 'instance')

    def plain(table: str, column: str) -> str:
        return f'{table}.{column}-value'

    db, admin = _bootstrap_admin(SessionFactory)
    try:
        db.add(Collection(id='llm-space', slug='llm-space', name='LLM'))
        db.flush()
        db.add_all([
            AuthProvider(
                slug='kc', display_name='Keycloak', issuer_url='https://idp.example.com', client_id='client-1',
                client_secret_encrypted=security.encrypt_client_secret(plain('auth_providers', 'client_secret_encrypted')),
            ),
            ImportSource(
                owner_id=admin.id, name='Docs', base_url='https://confluence.example.com',
                auth_type=ImportAuthType.PAT_BEARER,
                credential_encrypted=security.encrypt_import_credential(plain('import_sources', 'credential_encrypted')),
            ),
            VlConnection(
                name='VL', base_url='https://vl.example.com', model='m',
                api_key_encrypted=security.encrypt_vl_api_key(plain('vl_connections', 'api_key_encrypted')),
            ),
            CollectionLlmAccess(
                collection_id='llm-space',
                api_key_encrypted=security.encrypt_chat_provider_api_key(
                    plain('collection_llm_access', 'api_key_encrypted')
                ),
            ),
            ChatProviderConfig(
                api_key_encrypted=security.encrypt_chat_provider_api_key(
                    plain('chat_provider_config', 'api_key_encrypted')
                ),
            ),
            RetrievalProviderConfig(
                embedding_api_key_encrypted=security.encrypt_retrieval_provider_api_key(
                    plain('retrieval_provider_config', 'embedding_api_key_encrypted')
                ),
                rerank_api_key_encrypted=security.encrypt_retrieval_provider_api_key(
                    plain('retrieval_provider_config', 'rerank_api_key_encrypted')
                ),
            ),
            ManagedBot(
                id='bot-key-change', name='Bot',
                auth_token_encrypted=security.encrypt_managed_bot_auth_token(
                    plain('managed_bots', 'auth_token_encrypted')
                ),
            ),
            WebhookConnection(
                name='Hook', url='https://hooks.example.com/x',
                secret_encrypted=security.encrypt_webhook_secret(plain('webhook_connections', 'secret_encrypted')),
            ),
        ])
        db.commit()

        archive_path = tmp_path / 'key-change.weave-backup'
        backup.export_backup(db, passphrase='key change passphrase', out_path=archive_path)
        db.rollback()

        monkeypatch.setattr(config_module.settings, 'secret_key', 'new-instance-secret-key')
        # Before the restore the stored values do not decrypt under B.
        stored = db.scalar(select(WebhookConnection.secret_encrypted))
        with pytest.raises(ValueError):
            security.decrypt_webhook_secret(stored)

        _import(db, archive_path, 'key change passphrase', admin.id, force=True)

        db.expire_all()
        for table_name, columns in backup.ENCRYPTED_COLUMNS.items():
            table = Base.metadata.tables[table_name]
            for column_name, (decrypt, _encrypt) in columns.items():
                values = db.execute(select(table.c[column_name])).scalars().all()
                assert values, f'{table_name}.{column_name} has no row to check'
                for value in values:
                    assert decrypt(value) == plain(table_name, column_name), f'{table_name}.{column_name}'
    finally:
        db.close()


_SSO_PROVIDER = {
    'display_name': 'SSO', 'issuer_url': 'https://idp.example.com/realm', 'client_id': 'weave', 'enabled': True,
}


def _sso_only_admin(SessionFactory):
    db = SessionFactory()
    provider = AuthProvider(slug='target-sso', client_secret_encrypted=encrypt_client_secret('x'), **_SSO_PROVIDER)
    db.add(provider)
    db.flush()
    admin = User(
        username='sso-admin', email='sso-admin@example.com', role=UserRole.ADMIN,
        oidc_provider_id=provider.id, oidc_subject='subject-1', oidc_object_id='object-1',
        oidc_validated_at=datetime.now(timezone.utc),
    )
    db.add(admin)
    db.commit()
    return db, admin


def _archive_provider(**overrides) -> dict:
    return {
        'id': 'archived-provider', 'slug': 'archived-sso', 'client_secret_encrypted': '', **_SSO_PROVIDER, **overrides,
    }


def _archive_user(**overrides) -> dict:
    return {
        'id': 'archived-user', 'username': 'archived', 'email': 'archived@example.com', 'role': 'user',
        'password_hash': 'archived-hash', **overrides,
    }


@pytest.mark.parametrize(('providers', 'users', 'expected'), [
    (
        [], [_archive_user(email='SSO-Admin@example.com')],
        {'id': 'archived-user', 'password_hash': 'archived-hash', 'oidc_provider_id': None, 'oidc_subject': None},
    ),
    (
        [_archive_provider()], [_archive_user(email='sso-admin@example.com')],
        {'id': 'archived-user', 'password_hash': 'archived-hash', 'oidc_provider_id': 'archived-provider', 'oidc_subject': 'subject-1'},
    ),
    (
        [_archive_provider()], [_archive_user()],
        {'username': 'sso-admin', 'password_hash': None, 'oidc_provider_id': 'archived-provider', 'oidc_subject': 'subject-1'},
    ),
    (
        [_archive_provider()],
        [
            _archive_user(id='local', username='sso-admin', email='local@example.com'),
            _archive_user(password_hash=None, oidc_provider_id='archived-provider', oidc_subject='subject-1'),
        ],
        {'id': 'archived-user', 'password_hash': None, 'oidc_provider_id': 'archived-provider', 'oidc_subject': 'subject-1'},
    ),
    (
        [_archive_provider()],
        [_archive_user(oidc_provider_id='archived-provider', oidc_subject='subject-1', oidc_assignment_pending=True)],
        {'id': 'archived-user', 'oidc_subject': 'subject-1', 'oidc_assignment_pending': False},
    ),
])
def test_restore_keeps_the_sign_in_of_an_admin_without_password(monkeypatch, tmp_path, providers, users, expected):
    _use_backup_dir(monkeypatch, tmp_path, 'sso')
    path = tmp_path / 'sso.weave-backup'
    _write_minimal_archive(path, 'pw', {'auth_providers': providers, 'users': users})
    _, TargetSession = _new_engine(tmp_path, 'target_sso.db')
    db, admin = _sso_only_admin(TargetSession)
    try:
        _import(db, path, 'pw', admin.id, force=True)
        db.expire_all()
        restored = db.scalars(select(User).where(User.role == UserRole.ADMIN)).one()
        assert {key: getattr(restored, key) for key in expected} == expected
    finally:
        db.close()


@pytest.mark.parametrize('providers', [
    [], [_archive_provider(client_id='other')], [_archive_provider(enabled=False)],
])
def test_restore_that_would_lock_out_an_admin_without_password_changes_nothing(monkeypatch, tmp_path, providers):
    _use_backup_dir(monkeypatch, tmp_path, 'sso-refused')
    path = tmp_path / 'sso-refused.weave-backup'
    _write_minimal_archive(path, 'pw', {'auth_providers': providers, 'users': [_archive_user()]})
    _, TargetSession = _new_engine(tmp_path, 'target_sso_refused.db')
    db, admin = _sso_only_admin(TargetSession)
    try:
        with pytest.raises(backup.BackupError, match='nicht mehr anmelden'):
            _import(db, path, 'pw', admin.id, force=True)
        db.expire_all()
        assert db.scalars(select(User.username)).all() == ['sso-admin']
        assert db.scalars(select(AuthProvider.slug)).all() == ['target-sso']
    finally:
        db.close()
