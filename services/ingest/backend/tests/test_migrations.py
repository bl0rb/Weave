"""Verifies the 0004_auth and 0005_import migrations' upgrade/downgrade round-trips.

0001_init / 0002_job_processing_info / 0002_add_password_protection use
postgres-only DDL (`DO $$ ... END $$` blocks, native ENUM) and cannot be
applied to a fresh sqlite database, so we can't just `alembic upgrade head`
from an empty db here. Instead we hand-build the pre-0004 schema (mirroring
exactly what those revisions produce) directly with sqlalchemy core, stamp
alembic to 0003, and drive 0004 itself through the real alembic machinery.
0004 was written to be sqlite-compatible (plain op.create_table/add_column,
no postgres-specific DDL) specifically so this works.
"""

import json
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import (
    Column,
    DateTime,
    ForeignKey,
    Integer,
    JSON,
    LargeBinary,
    MetaData,
    String,
    Table,
    Text,
    UniqueConstraint,
    create_engine,
    inspect,
    text,
)
from sqlalchemy.exc import IntegrityError

from app.core.config import settings

BACKEND_DIR = Path(__file__).resolve().parent.parent


def _build_legacy_metadata() -> MetaData:
    """The pre-0004 (i.e. post-0003) schema, built independently of the
    current ORM models (which already include the 0004 additions)."""
    metadata = MetaData()
    Table(
        'jobs', metadata,
        Column('id', String(36), primary_key=True),
        Column('original_filename', String(255), nullable=False),
        Column('upload_path', String(1024), nullable=False),
        Column('upload_content', LargeBinary, nullable=True),
        Column('upload_mime_type', String(128), nullable=True),
        Column('upload_size_bytes', Integer, nullable=True),
        Column('result_path', String(1024), nullable=True),
        Column('result_markdown', Text, nullable=True),
        Column('status', String(32), nullable=False),
        Column('error_message', Text, nullable=True),
        Column('processing_info', JSON, nullable=True),
        Column('password_hash', String(255), nullable=True),
        Column('created_at', DateTime(timezone=True), nullable=False),
        Column('updated_at', DateTime(timezone=True), nullable=False),
    )
    Table(
        'documents', metadata,
        Column('id', String(36), primary_key=True),
        Column('filename', String(255), nullable=False),
        Column('created_at', DateTime(timezone=True), nullable=False),
    )
    Table(
        'chunks', metadata,
        Column('id', String(36), primary_key=True),
        Column('document_id', String(36), ForeignKey('documents.id', ondelete='CASCADE'), nullable=False),
        Column('content', Text, nullable=False),
        Column('chunk_type', String(64), nullable=False),
        Column('metadata', JSON, nullable=False),
    )
    Table(
        'tags', metadata,
        Column('id', String(36), primary_key=True),
        Column('name', String(64), nullable=False, unique=True),
    )
    Table(
        'job_tags', metadata,
        Column('job_id', String(36), ForeignKey('jobs.id', ondelete='CASCADE'), primary_key=True),
        Column('tag_id', String(36), ForeignKey('tags.id', ondelete='CASCADE'), primary_key=True),
    )
    Table(
        'job_markdown_versions', metadata,
        Column('id', String(36), primary_key=True),
        Column('job_id', String(36), ForeignKey('jobs.id', ondelete='CASCADE'), nullable=False),
        Column('version', Integer, nullable=False),
        Column('content', Text, nullable=False),
        Column('created_at', DateTime(timezone=True), nullable=False),
        UniqueConstraint('job_id', 'version', name='uq_job_markdown_versions_job_id_version'),
    )
    return metadata


def _alembic_config() -> Config:
    # Built programmatically (not Config('alembic.ini')) so it doesn't
    # depend on the process cwd -- the ini's `script_location = alembic` is
    # only correct relative to the backend/ directory, and tests may be run
    # from the repo root.
    cfg = Config()
    cfg.set_main_option('script_location', str(BACKEND_DIR / 'alembic'))
    return cfg


def test_user_team_migration_preserves_primary_membership(tmp_path, monkeypatch) -> None:
    db_url = f'sqlite:///{tmp_path / "membership_migration.db"}'
    monkeypatch.setattr(settings, 'database_url', db_url)
    engine = create_engine(db_url, future=True)
    _build_legacy_metadata().create_all(bind=engine)
    cfg = _alembic_config()
    command.stamp(cfg, '0003_job_markdown_versions')
    command.upgrade(cfg, '0019_managed_bots')
    with engine.begin() as connection:
        connection.execute(text("INSERT INTO teams (id, name, created_at) VALUES ('team-a', 'A', '2026-01-01')"))
        connection.execute(text(
            "INSERT INTO users (id, username, email, role, is_active, team_id, created_at, updated_at) "
            "VALUES ('member', 'member', 'member@example.com', 'user', 1, 'team-a', '2026-01-01', '2026-01-01')"
        ))
    command.upgrade(cfg, 'head')
    with engine.connect() as connection:
        assert connection.execute(text('SELECT user_id, team_id FROM user_teams')).all() == [('member', 'team-a')]
    command.downgrade(cfg, '0019_managed_bots')
    with engine.connect() as connection:
        assert connection.execute(text("SELECT team_id FROM users WHERE id = 'member'")).scalar_one() == 'team-a'
    assert 'user_teams' not in inspect(engine).get_table_names()
    engine.dispose()


def test_0026_repairs_missing_memberships_without_promoting_readers(tmp_path, monkeypatch):
    db_url = f'sqlite:///{tmp_path / "legacy_memberships.db"}'
    monkeypatch.setattr(settings, 'database_url', db_url)
    engine = create_engine(db_url, future=True)
    _build_legacy_metadata().create_all(bind=engine)
    cfg = _alembic_config()
    command.stamp(cfg, '0003_job_markdown_versions')
    command.upgrade(cfg, '0025_retrieval_provider_config')
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO teams (id, name, created_at) VALUES ('t', 'Legacy', CURRENT_TIMESTAMP)"))
        for user_id, team_id in [('legacy', 't'), ('reader', 't'), ('unassigned', None)]:
            conn.execute(text(
                "INSERT INTO users (id, username, email, role, is_active, team_id, created_at, updated_at) "
                "VALUES (:id, :id, :email, 'user', 1, :team, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            ), {'id': user_id, 'email': f'{user_id}@example.com', 'team': team_id})
        conn.execute(text("INSERT INTO user_teams (user_id, team_id, role) VALUES ('reader', 't', 'reader')"))

    for _ in range(2):
        command.upgrade(cfg, 'head')
        with engine.connect() as conn:
            assert conn.execute(text('SELECT user_id, team_id, role FROM user_teams ORDER BY user_id')).all() == [
                ('legacy', 't', 'member'), ('reader', 't', 'reader'),
            ]
        command.downgrade(cfg, '0025_retrieval_provider_config')
    engine.dispose()


def test_0024_downgrade_refuses_to_promote_readers(tmp_path, monkeypatch):
    """Without user_teams.role every membership is a member again: the
    downgrade refuses while a reader exists."""
    db_url = f'sqlite:///{tmp_path / "team_roles.db"}'
    monkeypatch.setattr(settings, 'database_url', db_url)
    engine = create_engine(db_url, future=True)
    _build_legacy_metadata().create_all(bind=engine)
    cfg = _alembic_config()
    command.stamp(cfg, '0003_job_markdown_versions')
    command.upgrade(cfg, '0024_user_team_roles')
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO user_teams (user_id, team_id, role) VALUES ('u1', 't1', 'reader'), ('u2', 't1', 'member')"))

    with pytest.raises(RuntimeError, match='1 team memberships'):
        command.downgrade(cfg, '0023_managed_bot_kinds')

    with engine.begin() as conn:
        conn.execute(text("DELETE FROM user_teams WHERE role = 'reader'"))
    command.downgrade(cfg, '0023_managed_bot_kinds')
    assert 'role' not in {column['name'] for column in inspect(engine).get_columns('user_teams')}
    engine.dispose()


def test_0027_bot_tombstones_round_trip(tmp_path, monkeypatch):
    db_url = f'sqlite:///{tmp_path / "bot_tombstones.db"}'
    monkeypatch.setattr(settings, 'database_url', db_url)
    engine = create_engine(db_url, future=True)
    _build_legacy_metadata().create_all(bind=engine)
    cfg = _alembic_config()
    command.stamp(cfg, '0003_job_markdown_versions')
    command.upgrade(cfg, '0026_legacy_team_memberships')
    command.upgrade(cfg, 'head')
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO bot_tombstones (id) VALUES ('general-assistant')"))
        row = conn.execute(text('SELECT id, deleted_at FROM bot_tombstones')).one()
        assert row.id == 'general-assistant'
        assert row.deleted_at is not None
    command.downgrade(cfg, '0026_legacy_team_memberships')
    assert 'bot_tombstones' not in inspect(engine).get_table_names()
    assert 'managed_bots' in inspect(engine).get_table_names()
    command.upgrade(cfg, 'head')
    assert 'bot_tombstones' in inspect(engine).get_table_names()
    engine.dispose()


def test_0004_auth_migration_upgrade_downgrade_round_trip(tmp_path, monkeypatch) -> None:
    db_path = tmp_path / 'migration_scratch.db'
    db_url = f'sqlite:///{db_path}'
    monkeypatch.setattr(settings, 'database_url', db_url)

    engine = create_engine(db_url, future=True)
    _build_legacy_metadata().create_all(bind=engine)

    cfg = _alembic_config()
    command.stamp(cfg, '0003_job_markdown_versions')

    # --- upgrade: 0004 should add the auth tables + jobs.owner_id ---
    command.upgrade(cfg, 'head')

    insp = inspect(engine)
    tables = set(insp.get_table_names())
    for expected in ('teams', 'auth_providers', 'users', 'sessions', 'collections', 'chat_provider_config'):
        assert expected in tables, f'{expected} missing after upgrade'

    job_columns = {c['name'] for c in insp.get_columns('jobs')}
    assert 'owner_id' in job_columns
    job_fks = insp.get_foreign_keys('jobs')
    assert any(
        fk['referred_table'] == 'users' and fk['constrained_columns'] == ['owner_id'] for fk in job_fks
    ), job_fks

    sessions_indexes = {ix['name'] for ix in insp.get_indexes('sessions')}
    assert {'ix_sessions_user_id', 'ix_sessions_expires_at'} <= sessions_indexes

    # sqlite reflection can't describe expression-based indexes ("Skipped
    # unsupported reflection of expression-based index"), so confirm the
    # case-insensitive-unique-email index directly via sqlite_master and by
    # exercising the constraint.
    with engine.begin() as conn:
        ddl = conn.execute(
            text("SELECT sql FROM sqlite_master WHERE type='index' AND name='ix_users_email_lower'")
        ).scalar_one()
        assert 'UNIQUE' in ddl.upper()
        assert 'lower(email)' in ddl

        conn.execute(text(
            "INSERT INTO users (id, username, email, role, is_active, created_at, updated_at) "
            "VALUES ('u1', 'alice', 'Alice@Example.com', 'USER', 1, '2026-01-01', '2026-01-01')"
        ))
        try:
            conn.execute(text(
                "INSERT INTO users (id, username, email, role, is_active, created_at, updated_at) "
                "VALUES ('u2', 'bob', 'alice@example.com', 'USER', 1, '2026-01-01', '2026-01-01')"
            ))
        except Exception:
            pass
        else:
            raise AssertionError('case-insensitive duplicate email was not rejected')

    # --- downgrade: everything 0004 added should disappear ---
    command.downgrade(cfg, '0003_job_markdown_versions')

    insp = inspect(engine)
    tables = set(insp.get_table_names())
    for removed in ('teams', 'auth_providers', 'users', 'sessions', 'collections', 'chat_provider_config'):
        assert removed not in tables, f'{removed} still present after downgrade'
    job_columns = {c['name'] for c in insp.get_columns('jobs')}
    assert 'owner_id' not in job_columns

    # --- re-upgrade: should cleanly re-apply from the 0003 baseline ---
    command.upgrade(cfg, 'head')
    insp = inspect(engine)
    tables = set(insp.get_table_names())
    for expected in ('teams', 'auth_providers', 'users', 'sessions', 'collections', 'chat_provider_config'):
        assert expected in tables


def test_0005_import_migration_upgrade_downgrade_round_trip(tmp_path, monkeypatch) -> None:
    db_path = tmp_path / 'migration_scratch_0005.db'
    db_url = f'sqlite:///{db_path}'
    monkeypatch.setattr(settings, 'database_url', db_url)

    engine = create_engine(db_url, future=True)
    _build_legacy_metadata().create_all(bind=engine)

    cfg = _alembic_config()
    command.stamp(cfg, '0003_job_markdown_versions')

    # --- upgrade (through 0004 to 0005): import tables + jobs.import_run_id ---
    command.upgrade(cfg, 'head')

    insp = inspect(engine)
    tables = set(insp.get_table_names())
    for expected in ('import_sources', 'import_runs', 'job_artifacts'):
        assert expected in tables, f'{expected} missing after upgrade'

    source_columns = {c['name'] for c in insp.get_columns('import_sources')}
    assert {
        'id', 'owner_id', 'name', 'base_url', 'server_kind', 'api_base_path', 'auth_type',
        'auth_username', 'credential_encrypted', 'last_validated_at', 'last_test_at',
        'created_at', 'updated_at',
    } <= source_columns
    run_columns = {c['name'] for c in insp.get_columns('import_runs')}
    assert {
        'id', 'source_id', 'owner_id', 'kind', 'status', 'scope_type', 'scope_value',
        'root_page_title', 'options', 'error_message', 'cancel_requested', 'chunk_seq',
        'pages_discovered', 'pages_imported', 'pages_failed', 'attachments_saved',
        'artifact_bytes', 'content_bytes', 'current_page_title', 'state',
        'created_at', 'updated_at', 'started_at', 'finished_at',
    } <= run_columns
    artifact_columns = {c['name'] for c in insp.get_columns('job_artifacts')}
    assert {
        'id', 'job_id', 'kind', 'filename', 'content_type', 'object_id', 'size_bytes',
        'source_url', 'sha256', 'created_at',
    } <= artifact_columns

    source_fks = insp.get_foreign_keys('import_sources')
    assert any(
        fk['referred_table'] == 'users' and fk['constrained_columns'] == ['owner_id'] for fk in source_fks
    ), source_fks
    run_fks = insp.get_foreign_keys('import_runs')
    assert any(
        fk['referred_table'] == 'import_sources' and fk['constrained_columns'] == ['source_id'] for fk in run_fks
    ), run_fks
    assert any(
        fk['referred_table'] == 'users' and fk['constrained_columns'] == ['owner_id'] for fk in run_fks
    ), run_fks
    artifact_fks = insp.get_foreign_keys('job_artifacts')
    assert any(
        fk['referred_table'] == 'jobs' and fk['constrained_columns'] == ['job_id'] for fk in artifact_fks
    ), artifact_fks

    job_columns = {c['name'] for c in insp.get_columns('jobs')}
    assert 'import_run_id' in job_columns
    job_fks = insp.get_foreign_keys('jobs')
    assert any(
        fk['referred_table'] == 'import_runs' and fk['constrained_columns'] == ['import_run_id']
        for fk in job_fks
    ), job_fks
    # The batch_alter_table rebuild must not have dropped 0004's FK.
    assert any(
        fk['referred_table'] == 'users' and fk['constrained_columns'] == ['owner_id'] for fk in job_fks
    ), job_fks

    assert 'ix_import_sources_owner_id' in {ix['name'] for ix in insp.get_indexes('import_sources')}
    run_indexes = {ix['name'] for ix in insp.get_indexes('import_runs')}
    assert {'ix_import_runs_owner_id', 'ix_import_runs_source_id'} <= run_indexes
    assert 'ix_job_artifacts_job_id' in {ix['name'] for ix in insp.get_indexes('job_artifacts')}
    jobs_indexes = {ix['name'] for ix in insp.get_indexes('jobs')}
    assert {'ix_jobs_import_run_id', 'ix_jobs_owner_id'} <= jobs_indexes

    artifact_uniques = insp.get_unique_constraints('job_artifacts')
    assert any(
        uc['name'] == 'uq_job_artifacts_job_id_filename' and set(uc['column_names']) == {'job_id', 'filename'}
        for uc in artifact_uniques
    ), artifact_uniques

    # --- downgrade one revision: only the 0005 additions should disappear ---
    command.downgrade(cfg, '0004_auth')

    insp = inspect(engine)
    tables = set(insp.get_table_names())
    for removed in ('import_sources', 'import_runs', 'job_artifacts'):
        assert removed not in tables, f'{removed} still present after downgrade'
    job_columns = {c['name'] for c in insp.get_columns('jobs')}
    assert 'import_run_id' not in job_columns
    # 0004's schema must survive a 0005-only downgrade untouched.
    assert 'owner_id' in job_columns
    for kept in ('teams', 'auth_providers', 'users', 'sessions', 'collections'):
        assert kept in tables, f'{kept} unexpectedly dropped by 0005 downgrade'

    # --- re-upgrade: should cleanly re-apply from the 0004 baseline ---
    command.upgrade(cfg, 'head')
    insp = inspect(engine)
    tables = set(insp.get_table_names())
    for expected in ('import_sources', 'import_runs', 'job_artifacts'):
        assert expected in tables
    assert 'import_run_id' in {c['name'] for c in insp.get_columns('jobs')}


def test_0006_worker_logs_migration_upgrade_downgrade_round_trip(tmp_path, monkeypatch) -> None:
    db_path = tmp_path / 'migration_scratch_0006.db'
    db_url = f'sqlite:///{db_path}'
    monkeypatch.setattr(settings, 'database_url', db_url)

    engine = create_engine(db_url, future=True)
    _build_legacy_metadata().create_all(bind=engine)

    cfg = _alembic_config()
    command.stamp(cfg, '0003_job_markdown_versions')

    # --- upgrade (through 0004/0005 to 0006): worker_log_entries ---
    command.upgrade(cfg, 'head')

    insp = inspect(engine)
    assert 'worker_log_entries' in insp.get_table_names()

    columns = {c['name'] for c in insp.get_columns('worker_log_entries')}
    assert {
        'id', 'created_at', 'level', 'logger_name', 'worker_name',
        'task_id', 'task_name', 'message', 'exc_text',
    } <= columns

    indexes = {ix['name'] for ix in insp.get_indexes('worker_log_entries')}
    assert {
        'ix_worker_log_entries_created_at',
        'ix_worker_log_entries_level',
        'ix_worker_log_entries_worker_name',
    } <= indexes

    # --- downgrade one revision: only the 0006 addition should disappear ---
    command.downgrade(cfg, '0005_import')

    insp = inspect(engine)
    assert 'worker_log_entries' not in insp.get_table_names()
    # 0005's schema must survive a 0006-only downgrade untouched.
    assert 'import_sources' in insp.get_table_names()

    # --- re-upgrade: should cleanly re-apply from the 0005 baseline ---
    command.upgrade(cfg, 'head')
    insp = inspect(engine)
    assert 'worker_log_entries' in insp.get_table_names()


def test_0007_versioning_tokens_migration_upgrade_downgrade_round_trip(tmp_path, monkeypatch) -> None:
    db_path = tmp_path / 'migration_scratch_0007.db'
    db_url = f'sqlite:///{db_path}'
    monkeypatch.setattr(settings, 'database_url', db_url)

    engine = create_engine(db_url, future=True)
    _build_legacy_metadata().create_all(bind=engine)

    cfg = _alembic_config()
    command.stamp(cfg, '0003_job_markdown_versions')

    # --- upgrade to just before 0007, then insert a pre-existing job row the
    # "old" way (no content_sha256/document_version/previous_job_id columns
    # exist yet at this point) -- this is what actually proves 0007's
    # server_default backfills real legacy rows, rather than a row inserted
    # after the columns already exist. ---
    command.upgrade(cfg, '0006_worker_logs')
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO jobs (id, original_filename, upload_path, status, created_at, updated_at) "
            "VALUES ('legacy-job-1', 'legacy.pdf', '/tmp/legacy.pdf', 'PENDING', '2026-01-01', '2026-01-01')"
        ))

    # --- upgrade (0007): jobs columns + api_tokens ---
    command.upgrade(cfg, 'head')

    insp = inspect(engine)
    assert 'api_tokens' in insp.get_table_names()

    job_columns = {c['name'] for c in insp.get_columns('jobs')}
    assert {'content_sha256', 'document_version', 'previous_job_id'} <= job_columns

    job_fks = insp.get_foreign_keys('jobs')
    assert any(
        fk['referred_table'] == 'jobs' and fk['constrained_columns'] == ['previous_job_id'] for fk in job_fks
    ), job_fks
    # The batch_alter_table rebuild must not have dropped earlier FKs.
    assert any(fk['referred_table'] == 'users' and fk['constrained_columns'] == ['owner_id'] for fk in job_fks), job_fks
    assert any(
        fk['referred_table'] == 'import_runs' and fk['constrained_columns'] == ['import_run_id'] for fk in job_fks
    ), job_fks

    jobs_indexes = {ix['name'] for ix in insp.get_indexes('jobs')}
    assert {'ix_jobs_content_sha256', 'ix_jobs_previous_job_id'} <= jobs_indexes

    token_columns = {c['name'] for c in insp.get_columns('api_tokens')}
    assert {
        'id', 'user_id', 'name', 'token_hash', 'token_prefix',
        'created_at', 'last_used_at', 'expires_at',
    } <= token_columns

    token_fks = insp.get_foreign_keys('api_tokens')
    assert any(
        fk['referred_table'] == 'users' and fk['constrained_columns'] == ['user_id'] for fk in token_fks
    ), token_fks

    token_indexes = {ix['name'] for ix in insp.get_indexes('api_tokens')}
    assert {'ix_api_tokens_user_id', 'ix_api_tokens_token_hash'} <= token_indexes

    token_uniques = insp.get_unique_constraints('api_tokens')
    assert any(uc['name'] == 'uq_api_tokens_token_hash' for uc in token_uniques), token_uniques

    # The NOT-NULL document_version column (added with a server_default) must
    # have backfilled the row inserted before 0007 ran; content_sha256 and
    # previous_job_id are nullable additions, so the legacy row gets NULL for
    # both rather than any synthesized value.
    with engine.begin() as conn:
        row = conn.execute(text(
            "SELECT document_version, content_sha256, previous_job_id FROM jobs WHERE id = 'legacy-job-1'"
        )).one()
        assert row.document_version == 1
        assert row.content_sha256 is None
        assert row.previous_job_id is None

    # --- downgrade one revision: only the 0007 additions should disappear ---
    command.downgrade(cfg, '0006_worker_logs')

    insp = inspect(engine)
    assert 'api_tokens' not in insp.get_table_names()
    job_columns = {c['name'] for c in insp.get_columns('jobs')}
    assert not ({'content_sha256', 'document_version', 'previous_job_id'} & job_columns)
    # 0006's schema must survive a 0007-only downgrade untouched.
    assert 'worker_log_entries' in insp.get_table_names()

    # --- re-upgrade: should cleanly re-apply from the 0006 baseline ---
    command.upgrade(cfg, 'head')
    insp = inspect(engine)
    assert 'api_tokens' in insp.get_table_names()
    job_columns = {c['name'] for c in insp.get_columns('jobs')}
    assert {'content_sha256', 'document_version', 'previous_job_id'} <= job_columns


def test_0008_vl_benchmarks_migration_upgrade_downgrade_round_trip(tmp_path, monkeypatch) -> None:
    db_path = tmp_path / 'migration_scratch_0008.db'
    db_url = f'sqlite:///{db_path}'
    monkeypatch.setattr(settings, 'database_url', db_url)

    engine = create_engine(db_url, future=True)
    _build_legacy_metadata().create_all(bind=engine)

    cfg = _alembic_config()
    command.stamp(cfg, '0003_job_markdown_versions')

    # --- upgrade (through 0004-0007 to 0008): vl_connections + benchmark_runs
    # + jobs.benchmark_run_id ---
    command.upgrade(cfg, 'head')

    insp = inspect(engine)
    tables = set(insp.get_table_names())
    for expected in ('vl_connections', 'benchmark_runs'):
        assert expected in tables, f'{expected} missing after upgrade'

    vl_columns = {c['name'] for c in insp.get_columns('vl_connections')}
    assert {
        'id', 'name', 'base_url', 'model', 'api_key_encrypted', 'system_prompt',
        'enabled', 'created_at', 'updated_at',
    } <= vl_columns

    run_columns = {c['name'] for c in insp.get_columns('benchmark_runs')}
    assert {
        'id', 'owner_id', 'original_filename', 'content_sha256', 'created_at', 'updated_at',
    } <= run_columns

    run_fks = insp.get_foreign_keys('benchmark_runs')
    assert any(
        fk['referred_table'] == 'users' and fk['constrained_columns'] == ['owner_id'] for fk in run_fks
    ), run_fks
    assert 'ix_benchmark_runs_owner_id' in {ix['name'] for ix in insp.get_indexes('benchmark_runs')}
    assert 'ix_benchmark_runs_content_sha256' in {ix['name'] for ix in insp.get_indexes('benchmark_runs')}

    job_columns = {c['name'] for c in insp.get_columns('jobs')}
    assert 'benchmark_run_id' in job_columns
    job_fks = insp.get_foreign_keys('jobs')
    assert any(
        fk['referred_table'] == 'benchmark_runs' and fk['constrained_columns'] == ['benchmark_run_id']
        for fk in job_fks
    ), job_fks
    # The batch_alter_table rebuild must not have dropped earlier FKs.
    assert any(fk['referred_table'] == 'users' and fk['constrained_columns'] == ['owner_id'] for fk in job_fks), job_fks
    assert any(
        fk['referred_table'] == 'jobs' and fk['constrained_columns'] == ['previous_job_id'] for fk in job_fks
    ), job_fks

    jobs_indexes = {ix['name'] for ix in insp.get_indexes('jobs')}
    assert 'ix_jobs_benchmark_run_id' in jobs_indexes

    # --- downgrade one revision: only the 0008 additions should disappear ---
    command.downgrade(cfg, '0007_versioning_tokens')

    insp = inspect(engine)
    tables = set(insp.get_table_names())
    for removed in ('vl_connections', 'benchmark_runs'):
        assert removed not in tables, f'{removed} still present after downgrade'
    job_columns = {c['name'] for c in insp.get_columns('jobs')}
    assert 'benchmark_run_id' not in job_columns
    # 0007's schema must survive a 0008-only downgrade untouched.
    assert 'content_sha256' in job_columns
    assert 'api_tokens' in tables

    # --- re-upgrade: should cleanly re-apply from the 0007 baseline ---
    command.upgrade(cfg, 'head')
    insp = inspect(engine)
    tables = set(insp.get_table_names())
    for expected in ('vl_connections', 'benchmark_runs'):
        assert expected in tables
    assert 'benchmark_run_id' in {c['name'] for c in insp.get_columns('jobs')}


def test_0009_mail_ingestion_migration_upgrade_downgrade_round_trip(tmp_path, monkeypatch) -> None:
    db_path = tmp_path / 'migration_scratch_0009.db'
    db_url = f'sqlite:///{db_path}'
    monkeypatch.setattr(settings, 'database_url', db_url)

    engine = create_engine(db_url, future=True)
    _build_legacy_metadata().create_all(bind=engine)

    cfg = _alembic_config()
    command.stamp(cfg, '0003_job_markdown_versions')

    # --- upgrade (through 0004-0008 to 0009 for real, same as the 0008 test
    # -- stamping straight to 0008 would skip physically creating `users` /
    # `benchmark_runs` / etc., which the assertions below (and mail_messages'
    # own FK to users) depend on): mail_messages + jobs.mail_message_id ---
    command.upgrade(cfg, 'head')

    insp = inspect(engine)
    tables = set(insp.get_table_names())
    assert 'mail_messages' in tables, 'mail_messages missing after upgrade'

    mail_columns = {c['name'] for c in insp.get_columns('mail_messages')}
    assert {
        'id', 'owner_id', 'content_sha256', 'rfc_message_id', 'subject', 'from_address',
        'recipients', 'sent_at', 'source', 'raw_content', 'raw_size_bytes', 'body_format',
        'body_markdown', 'parts', 'parse_error', 'created_at', 'updated_at',
    } <= mail_columns

    mail_fks = insp.get_foreign_keys('mail_messages')
    assert any(
        fk['referred_table'] == 'users' and fk['constrained_columns'] == ['owner_id'] for fk in mail_fks
    ), mail_fks

    mail_uniques = {uc['name'] for uc in insp.get_unique_constraints('mail_messages')}
    assert 'uq_mail_messages_owner_id_content_sha256' in mail_uniques

    mail_indexes = {ix['name'] for ix in insp.get_indexes('mail_messages')}
    assert 'ix_mail_messages_owner_id' in mail_indexes
    assert 'ix_mail_messages_content_sha256' in mail_indexes
    assert 'ix_mail_messages_rfc_message_id' in mail_indexes

    job_columns = {c['name'] for c in insp.get_columns('jobs')}
    assert 'mail_message_id' in job_columns
    job_fks = insp.get_foreign_keys('jobs')
    assert any(
        fk['referred_table'] == 'mail_messages' and fk['constrained_columns'] == ['mail_message_id']
        for fk in job_fks
    ), job_fks
    # The batch_alter_table rebuild must not have dropped earlier FKs.
    assert any(fk['referred_table'] == 'users' and fk['constrained_columns'] == ['owner_id'] for fk in job_fks), job_fks
    assert any(
        fk['referred_table'] == 'jobs' and fk['constrained_columns'] == ['previous_job_id'] for fk in job_fks
    ), job_fks

    jobs_indexes = {ix['name'] for ix in insp.get_indexes('jobs')}
    assert 'ix_jobs_mail_message_id' in jobs_indexes

    # --- downgrade one revision: only the 0009 additions should disappear ---
    command.downgrade(cfg, '0008_vl_benchmarks')

    insp = inspect(engine)
    tables = set(insp.get_table_names())
    assert 'mail_messages' not in tables, 'mail_messages still present after downgrade'
    job_columns = {c['name'] for c in insp.get_columns('jobs')}
    assert 'mail_message_id' not in job_columns
    # 0008's schema must survive a 0009-only downgrade untouched.
    assert 'benchmark_run_id' in job_columns
    assert 'benchmark_runs' in tables

    # --- re-upgrade: should cleanly re-apply from the 0008 baseline ---
    command.upgrade(cfg, 'head')
    insp = inspect(engine)
    tables = set(insp.get_table_names())
    assert 'mail_messages' in tables
    assert 'mail_message_id' in {c['name'] for c in insp.get_columns('jobs')}


def test_0010_openwebui_migration_upgrade_downgrade_round_trip(tmp_path, monkeypatch) -> None:
    db_path = tmp_path / 'migration_scratch_0010.db'
    db_url = f'sqlite:///{db_path}'
    monkeypatch.setattr(settings, 'database_url', db_url)

    engine = create_engine(db_url, future=True)
    _build_legacy_metadata().create_all(bind=engine)

    cfg = _alembic_config()
    command.stamp(cfg, '0003_job_markdown_versions')

    # --- upgrade (through 0004-0009 to 0010 for real, same reasoning as the
    # 0009 test -- openwebui_pushes/import_page_states both FK onto `jobs`
    # and `users`, which only physically exist after the real chain runs):
    # openwebui_connections + openwebui_pushes + import_page_states +
    # import_sources refresh columns. 0067 drops the Open WebUI tables
    # again, so stop right before it ---
    command.upgrade(cfg, '0066_collection_chat_only')

    insp = inspect(engine)
    tables = set(insp.get_table_names())
    for expected in ('openwebui_connections', 'openwebui_pushes', 'import_page_states'):
        assert expected in tables, f'{expected} missing after upgrade'

    conn_columns = {c['name'] for c in insp.get_columns('openwebui_connections')}
    assert {'id', 'name', 'base_url', 'api_key_encrypted', 'owner_id', 'created_at', 'updated_at'} <= conn_columns

    push_columns = {c['name'] for c in insp.get_columns('openwebui_pushes')}
    assert {
        'id', 'connection_id', 'connection_name', 'job_id', 'knowledge_id', 'knowledge_name', 'status',
        'error_message', 'openwebui_file_id', 'replaced_file_id', 'pushed_content_sha256', 'owner_id',
        'created_at', 'updated_at',
    } <= push_columns

    page_state_columns = {c['name'] for c in insp.get_columns('import_page_states')}
    assert {'id', 'source_id', 'page_id', 'page_version', 'job_id', 'title', 'url', 'updated_at'} <= page_state_columns

    source_columns = {c['name'] for c in insp.get_columns('import_sources')}
    assert {'refresh_enabled', 'refresh_interval_seconds', 'last_refresh_at', 'last_refresh_error'} <= source_columns

    conn_fks = insp.get_foreign_keys('openwebui_connections')
    assert any(
        fk['referred_table'] == 'users' and fk['constrained_columns'] == ['owner_id'] for fk in conn_fks
    ), conn_fks

    push_fks = insp.get_foreign_keys('openwebui_pushes')
    assert any(
        fk['referred_table'] == 'openwebui_connections' and fk['constrained_columns'] == ['connection_id']
        for fk in push_fks
    ), push_fks
    assert any(fk['referred_table'] == 'jobs' and fk['constrained_columns'] == ['job_id'] for fk in push_fks), push_fks
    assert any(
        fk['referred_table'] == 'users' and fk['constrained_columns'] == ['owner_id'] for fk in push_fks
    ), push_fks

    page_state_fks = insp.get_foreign_keys('import_page_states')
    assert any(
        fk['referred_table'] == 'import_sources' and fk['constrained_columns'] == ['source_id']
        for fk in page_state_fks
    ), page_state_fks
    assert any(
        fk['referred_table'] == 'jobs' and fk['constrained_columns'] == ['job_id'] for fk in page_state_fks
    ), page_state_fks

    push_indexes = {ix['name'] for ix in insp.get_indexes('openwebui_pushes')}
    assert {
        'ix_openwebui_pushes_job_id', 'ix_openwebui_pushes_owner_id', 'ix_openwebui_pushes_job_id_created_at',
    } <= push_indexes
    assert 'ix_import_page_states_source_id' in {ix['name'] for ix in insp.get_indexes('import_page_states')}

    # 0040 keys the state per knowledge space; pages without a space keep
    # UNIQUE(source_id, page_id) through a partial index (exercised below).
    page_state_uniques = {uc['name'] for uc in insp.get_unique_constraints('import_page_states')}
    assert 'uq_import_page_states_source_collection_page' in page_state_uniques

    # The batch_alter_table rebuild of import_sources must not have dropped
    # earlier columns/FKs.
    source_fks = insp.get_foreign_keys('import_sources')
    assert any(
        fk['referred_table'] == 'users' and fk['constrained_columns'] == ['owner_id'] for fk in source_fks
    ), source_fks

    # --- exercise the new columns/tables with real rows: refresh_enabled's
    # server_default backfills to false, and UNIQUE(source_id, page_id)
    # rejects a duplicate (same discipline as the 0004 email-uniqueness and
    # 0009 owner_id/content_sha256 checks above) ---
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO users (id, username, email, role, is_active, created_at, updated_at) "
            "VALUES ('u-openwebui', 'owui', 'owui@example.com', 'user', 1, '2026-01-01', '2026-01-01')"
        ))
        conn.execute(text(
            "INSERT INTO jobs (id, original_filename, upload_path, status, created_at, updated_at, document_version) "
            "VALUES ('j-openwebui', 'doc.pdf', '/tmp/doc.pdf', 'FINISHED', '2026-01-01', '2026-01-01', 1)"
        ))
        conn.execute(text(
            "INSERT INTO openwebui_connections (id, name, base_url, api_key_encrypted, owner_id, created_at, updated_at) "
            "VALUES ('c-openwebui', 'OWUI', 'https://owui.example.com', 'enc', 'u-openwebui', '2026-01-01', '2026-01-01')"
        ))
        conn.execute(text(
            "INSERT INTO openwebui_pushes "
            "(id, connection_id, connection_name, job_id, knowledge_id, knowledge_name, status, owner_id, created_at, updated_at) "
            "VALUES ('p-openwebui', 'c-openwebui', 'OWUI', 'j-openwebui', 'kb1', 'Docs', 'pending', 'u-openwebui', '2026-01-01', '2026-01-01')"
        ))
        conn.execute(text(
            "INSERT INTO import_sources "
            "(id, owner_id, name, base_url, server_kind, api_base_path, auth_type, auth_username, credential_encrypted, created_at, updated_at) "
            "VALUES ('s-openwebui', 'u-openwebui', 'Confluence', 'https://conf.example.com', '', '', 'pat_bearer', '', 'enc', '2026-01-01', '2026-01-01')"
        ))
        refresh_enabled = conn.execute(
            text("SELECT refresh_enabled FROM import_sources WHERE id = 's-openwebui'")
        ).scalar_one()
        assert refresh_enabled in (0, False)

        conn.execute(text(
            "INSERT INTO import_page_states (id, source_id, page_id, page_version, job_id, title, url, updated_at) "
            "VALUES ('ps-openwebui', 's-openwebui', '123', 3, 'j-openwebui', 'A page', 'https://conf.example.com/x', '2026-01-01')"
        ))
        try:
            conn.execute(text(
                "INSERT INTO import_page_states (id, source_id, page_id, page_version, title, url, updated_at) "
                "VALUES ('ps-openwebui-dup', 's-openwebui', '123', 4, 'dup', '', '2026-01-01')"
            ))
        except Exception:
            pass
        else:
            raise AssertionError('duplicate (source_id, page_id) was not rejected')

    # --- downgrade one revision: only the 0010 additions should disappear ---
    command.downgrade(cfg, '0009_mail_ingestion')

    insp = inspect(engine)
    tables = set(insp.get_table_names())
    for removed in ('openwebui_connections', 'openwebui_pushes', 'import_page_states'):
        assert removed not in tables, f'{removed} still present after downgrade'
    source_columns = {c['name'] for c in insp.get_columns('import_sources')}
    assert not ({'refresh_enabled', 'refresh_interval_seconds', 'last_refresh_at', 'last_refresh_error'} & source_columns)
    # 0009's schema must survive a 0010-only downgrade untouched.
    assert 'mail_messages' in tables
    job_columns = {c['name'] for c in insp.get_columns('jobs')}
    assert 'mail_message_id' in job_columns

    # --- re-upgrade: should cleanly re-apply from the 0009 baseline ---
    command.upgrade(cfg, '0066_collection_chat_only')
    insp = inspect(engine)
    tables = set(insp.get_table_names())
    for expected in ('openwebui_connections', 'openwebui_pushes', 'import_page_states'):
        assert expected in tables
    source_columns = {c['name'] for c in insp.get_columns('import_sources')}
    assert {'refresh_enabled', 'refresh_interval_seconds', 'last_refresh_at', 'last_refresh_error'} <= source_columns


def test_migration_history_has_a_single_head():
    """Two migrations added on different branches easily end up with the same
    down_revision, which leaves alembic with two heads and makes every
    `upgrade head` fail. Merging feat/openwebui-upload into the security-audit
    work produced exactly that (two 0010_* revisions), so this guards the
    shape of the chain rather than any one migration's contents.
    """
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    # Built programmatically for the same reason the other tests here do it:
    # no dependency on the working directory alembic.ini is read from.
    cfg = Config()
    cfg.set_main_option('script_location', str(BACKEND_DIR / 'alembic'))
    heads = ScriptDirectory.from_config(cfg).get_heads()

    assert len(heads) == 1, f'alembic history has diverged into {len(heads)} heads: {heads}'


def test_0012_provider_email_username_round_trip(tmp_path, monkeypatch) -> None:
    db_path = tmp_path / 'migration_scratch_0012.db'
    db_url = f'sqlite:///{db_path}'
    monkeypatch.setattr(settings, 'database_url', db_url)

    engine = create_engine(db_url, future=True)
    _build_legacy_metadata().create_all(bind=engine)

    cfg = _alembic_config()
    command.stamp(cfg, '0003_job_markdown_versions')

    # --- upgrade through the real 0004..0012 chain (auth_providers itself
    # only physically exists once 0004 has run) ---
    command.upgrade(cfg, 'head')

    insp = inspect(engine)
    provider_columns = {c['name'] for c in insp.get_columns('auth_providers')}
    assert 'use_email_as_username' in provider_columns

    # The server_default must make the flag land as false for pre-existing
    # rows -- insert without the column and read it back.
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO auth_providers "
            "(id, slug, display_name, issuer_url, client_id, client_secret_encrypted, scopes, enabled, created_at, updated_at) "
            "VALUES ('p1', 'entra', 'Entra', 'https://issuer.example', 'cid', 'not-a-real-secret', 'openid profile email', 1, "
            "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        ))
        stored = conn.execute(
            text("SELECT use_email_as_username FROM auth_providers WHERE id = 'p1'")
        ).scalar_one()
    assert stored in (0, False)

    # --- downgrade one revision: only the 0012 column disappears ---
    command.downgrade(cfg, '0011_login_lockout')
    insp = inspect(engine)
    provider_columns = {c['name'] for c in insp.get_columns('auth_providers')}
    assert 'use_email_as_username' not in provider_columns
    # 0011's schema must survive a 0012-only downgrade untouched.
    user_columns = {c['name'] for c in insp.get_columns('users')}
    assert {'failed_login_count', 'last_failed_login_at', 'locked_until'} <= user_columns

    # --- re-upgrade: cleanly re-applies from the 0011 baseline ---
    command.upgrade(cfg, 'head')
    insp = inspect(engine)
    provider_columns = {c['name'] for c in insp.get_columns('auth_providers')}
    assert 'use_email_as_username' in provider_columns


def test_0013_webhooks_round_trip(tmp_path, monkeypatch) -> None:
    db_path = tmp_path / 'migration_scratch_0013.db'
    db_url = f'sqlite:///{db_path}'
    monkeypatch.setattr(settings, 'database_url', db_url)

    engine = create_engine(db_url, future=True)
    _build_legacy_metadata().create_all(bind=engine)

    cfg = _alembic_config()
    command.stamp(cfg, '0003_job_markdown_versions')

    # --- upgrade through the real 0004..0013 chain ---
    command.upgrade(cfg, 'head')

    insp = inspect(engine)
    tables = set(insp.get_table_names())
    assert {'webhook_connections', 'webhook_deliveries'} <= tables

    connection_columns = {c['name'] for c in insp.get_columns('webhook_connections')}
    assert {'id', 'name', 'url', 'secret_encrypted', 'enabled', 'events', 'owner_id', 'created_at', 'updated_at'} \
        <= connection_columns
    connection_fks = {(fk['referred_table'], tuple(fk['constrained_columns'])) for fk in insp.get_foreign_keys('webhook_connections')}
    assert ('users', ('owner_id',)) in connection_fks

    delivery_columns = {c['name'] for c in insp.get_columns('webhook_deliveries')}
    assert {
        'id', 'connection_id', 'connection_name', 'owner_id', 'event', 'job_id', 'import_run_id',
        'status', 'http_status', 'error_message', 'attempts', 'created_at', 'updated_at',
    } <= delivery_columns
    delivery_fks = {(fk['referred_table'], tuple(fk['constrained_columns'])) for fk in insp.get_foreign_keys('webhook_deliveries')}
    assert ('webhook_connections', ('connection_id',)) in delivery_fks
    assert ('jobs', ('job_id',)) in delivery_fks
    assert ('import_runs', ('import_run_id',)) in delivery_fks
    assert ('users', ('owner_id',)) in delivery_fks

    # server_default must make enabled/events/status/attempts land sanely for
    # a pre-existing raw-SQL insert (mirrors 0012's server_default check).
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO webhook_connections (id, name, url, created_at, updated_at) "
            "VALUES ('c1', 'Legacy', 'https://example.com/hook', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        ))
        enabled, events = conn.execute(
            text("SELECT enabled, events FROM webhook_connections WHERE id = 'c1'")
        ).one()
    assert enabled in (1, True)
    assert events == '[]'

    # --- downgrade one revision: only the 0013 tables disappear ---
    command.downgrade(cfg, '0012_provider_email_username')
    insp = inspect(engine)
    tables = set(insp.get_table_names())
    assert not ({'webhook_connections', 'webhook_deliveries'} & tables)
    # 0012's schema must survive a 0013-only downgrade untouched.
    provider_columns = {c['name'] for c in insp.get_columns('auth_providers')}
    assert 'use_email_as_username' in provider_columns

    # --- re-upgrade: should cleanly re-apply from the 0012 baseline ---
    command.upgrade(cfg, 'head')
    insp = inspect(engine)
    tables = set(insp.get_table_names())
    assert {'webhook_connections', 'webhook_deliveries'} <= tables


def test_0014_collection_registry_backfills_non_empty_table(tmp_path, monkeypatch) -> None:
    """The task requirement this exists for: the migration must run cleanly
    against a `collections` table that already has rows (0004_auth's schema
    made every new column here nullable-or-defaulted at first), backfilling
    a deterministic, unique, non-null slug and a non-null name for each --
    see 0014_collection_registry's own docstring for the backfill algorithm.
    """
    db_path = tmp_path / 'migration_scratch_0014.db'
    db_url = f'sqlite:///{db_path}'
    monkeypatch.setattr(settings, 'database_url', db_url)

    engine = create_engine(db_url, future=True)
    _build_legacy_metadata().create_all(bind=engine)

    cfg = _alembic_config()
    command.stamp(cfg, '0003_job_markdown_versions')
    command.upgrade(cfg, '0013_webhooks')

    # Two pre-existing rows: one with a `folder` to fall back to for `name`,
    # one with neither `name` nor `folder` (falls all the way back to the
    # derived slug itself).
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO collections (id, owner_id, email, department, folder, subfolder, created_at, updated_at) "
            "VALUES ('legacy-coll-with-folder', NULL, '', '', 'accounts', '', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        ))
        conn.execute(text(
            "INSERT INTO collections (id, owner_id, email, department, folder, subfolder, created_at, updated_at) "
            "VALUES ('legacy-coll-bare', NULL, '', '', '', '', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        ))

    # 0035 later drops read_teams/read_users/owner_id (see its own test).
    command.upgrade(cfg, '0034_visibility_fail_closed')

    insp = inspect(engine)
    columns = {c['name'] for c in insp.get_columns('collections')}
    assert {'slug', 'name', 'description', 'read_teams'} <= columns

    with engine.begin() as conn:
        rows = {
            row.id: row
            for row in conn.execute(text('SELECT id, slug, name, description, read_teams FROM collections'))
        }
    with_folder = rows['legacy-coll-with-folder']
    bare = rows['legacy-coll-bare']

    # Both ids happen to share their first 8 characters ('legacy-c...'), so
    # this also exercises the dedup suffix: non-null, distinct, and both
    # derived from the same 'collection-legacy-c' base.
    assert with_folder.slug and bare.slug
    assert with_folder.slug != bare.slug
    assert with_folder.slug.startswith('collection-legacy-c')
    assert bare.slug.startswith('collection-legacy-c')
    # `folder` wins as the backfilled name when present; falls back to the
    # slug itself when there's nothing else to use.
    assert with_folder.name == 'accounts'
    assert bare.name == bare.slug
    assert with_folder.description is None
    assert bare.read_teams == '[]'

    # A fresh raw-SQL insert omitting slug/name must fail NOT NULL now.
    with pytest.raises(Exception):
        with engine.begin() as conn:
            conn.execute(text(
                "INSERT INTO collections (id, owner_id, email, department, folder, subfolder, created_at, updated_at) "
                "VALUES ('post-migration-row', NULL, '', '', '', '', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            ))

    # --- downgrade one revision: only the 0014 columns disappear ---
    command.downgrade(cfg, '0013_webhooks')
    insp = inspect(engine)
    columns = {c['name'] for c in insp.get_columns('collections')}
    assert not ({'slug', 'description', 'read_teams'} & columns)
    # 0013's schema must survive a 0014-only downgrade untouched.
    assert {'webhook_connections', 'webhook_deliveries'} <= set(insp.get_table_names())

    # --- re-upgrade: cleanly re-backfills from the 0013 baseline ---
    command.upgrade(cfg, 'head')
    with engine.begin() as conn:
        slugs = {row[0] for row in conn.execute(text('SELECT slug FROM collections'))}
    assert len(slugs) == 2


def test_0015_webhook_collection_event_round_trip(tmp_path, monkeypatch) -> None:
    """webhook_deliveries.collection_id (the 'collection.updated' event --
    see contracts/events/collection.updated.md) is added the same
    two-step batch_alter_table way 0007_versioning_tokens's previous_job_id
    is: plain add_column, then a NAMED create_foreign_key (sqlite's batch/
    table-rebuild mode requires the constraint to have an explicit name,
    unlike the inline sa.Column(..., sa.ForeignKey(...)) shape 0013_webhooks
    used for job_id/import_run_id -- those never went through
    batch_alter_table since they were created fresh with the table)."""
    db_path = tmp_path / 'migration_scratch_0015.db'
    db_url = f'sqlite:///{db_path}'
    monkeypatch.setattr(settings, 'database_url', db_url)

    engine = create_engine(db_url, future=True)
    _build_legacy_metadata().create_all(bind=engine)

    cfg = _alembic_config()
    command.stamp(cfg, '0003_job_markdown_versions')
    command.upgrade(cfg, '0014_collection_registry')

    insp = inspect(engine)
    delivery_columns_before = {c['name'] for c in insp.get_columns('webhook_deliveries')}
    assert 'collection_id' not in delivery_columns_before

    # --- upgrade the one revision under test ---
    # 0035 later drops read_teams/read_users/owner_id (see its own test).
    command.upgrade(cfg, '0034_visibility_fail_closed')

    insp = inspect(engine)
    delivery_columns = {c['name'] for c in insp.get_columns('webhook_deliveries')}
    assert 'collection_id' in delivery_columns
    delivery_fks = {
        (fk['referred_table'], tuple(fk['constrained_columns'])) for fk in insp.get_foreign_keys('webhook_deliveries')
    }
    assert ('collections', ('collection_id',)) in delivery_fks
    # 0013's pre-existing FKs on this table must survive the rebuild intact.
    assert ('jobs', ('job_id',)) in delivery_fks
    assert ('import_runs', ('import_run_id',)) in delivery_fks

    # A real insert against a real collection row works end to end.
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO collections (id, owner_id, slug, name, email, department, folder, subfolder, "
            "created_at, updated_at) "
            "VALUES ('coll-1', NULL, 'coll-1-slug', 'Coll One', '', '', '', '', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        ))
        conn.execute(text(
            "INSERT INTO webhook_deliveries (id, connection_name, event, collection_id, status, attempts, "
            "created_at, updated_at) "
            "VALUES ('wd-1', 'Legacy', 'collection.updated', 'coll-1', 'pending', 0, "
            "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        ))
        collection_id = conn.execute(
            text("SELECT collection_id FROM webhook_deliveries WHERE id = 'wd-1'")
        ).scalar_one()
    assert collection_id == 'coll-1'

    # --- downgrade one revision: only the 0015 column disappears ---
    command.downgrade(cfg, '0014_collection_registry')
    insp = inspect(engine)
    delivery_columns = {c['name'] for c in insp.get_columns('webhook_deliveries')}
    assert 'collection_id' not in delivery_columns
    # 0014's schema must survive a 0015-only downgrade untouched.
    assert 'read_teams' in {c['name'] for c in insp.get_columns('collections')}

    # --- re-upgrade: should cleanly re-apply from the 0014 baseline ---
    command.upgrade(cfg, 'head')
    insp = inspect(engine)
    assert 'collection_id' in {c['name'] for c in insp.get_columns('webhook_deliveries')}


def test_0019_managed_bots_migration_round_trip(tmp_path, monkeypatch) -> None:
    db_path = tmp_path / 'migration_scratch_0019.db'
    db_url = f'sqlite:///{db_path}'
    monkeypatch.setattr(settings, 'database_url', db_url)

    engine = create_engine(db_url, future=True)
    _build_legacy_metadata().create_all(bind=engine)
    cfg = _alembic_config()
    command.stamp(cfg, '0003_job_markdown_versions')
    command.upgrade(cfg, '0018_chat_provider_config')
    assert 'managed_bots' not in set(inspect(engine).get_table_names())

    # 0036 later turns `teams` into bot_grants (see its own test).
    command.upgrade(cfg, '0035_collection_grants')
    inspector = inspect(engine)
    assert 'managed_bots' in set(inspector.get_table_names())
    assert {
        'id', 'name', 'description', 'enabled', 'webhook_url', 'streaming',
        'auth_token_encrypted', 'timeout_seconds', 'teams', 'collections',
        'require_sources', 'no_context_reply', 'updated_by_id', 'created_at',
        'updated_at',
    } <= {column['name'] for column in inspector.get_columns('managed_bots')}
    foreign_keys = inspector.get_foreign_keys('managed_bots')
    assert any(
        fk['referred_table'] == 'users' and fk['constrained_columns'] == ['updated_by_id']
        for fk in foreign_keys
    ), foreign_keys

    command.downgrade(cfg, '0018_chat_provider_config')
    assert 'managed_bots' not in set(inspect(engine).get_table_names())
    command.upgrade(cfg, 'head')
    assert 'managed_bots' in set(inspect(engine).get_table_names())


def test_0032_collection_visibility_backfills_from_read_teams(tmp_path, monkeypatch) -> None:
    """`visibility` must reproduce each pre-existing collection's ACTUAL
    current readability from 0014's own contract (empty `read_teams` =
    public) byte-for-byte -- see 0032_collection_visibility's own docstring
    for the backfill algorithm.
    """
    db_path = tmp_path / 'migration_scratch_0032.db'
    db_url = f'sqlite:///{db_path}'
    monkeypatch.setattr(settings, 'database_url', db_url)

    engine = create_engine(db_url, future=True)
    _build_legacy_metadata().create_all(bind=engine)
    cfg = _alembic_config()
    command.stamp(cfg, '0003_job_markdown_versions')
    command.upgrade(cfg, '0031_backup_runs')

    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO collections (id, owner_id, slug, name, read_teams, email, department, folder, subfolder, created_at, updated_at) "
            "VALUES ('coll-public', NULL, 'coll-public', 'Public Space', '[]', '', '', '', '', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        ))
        conn.execute(text(
            "INSERT INTO collections (id, owner_id, slug, name, read_teams, email, department, folder, subfolder, created_at, updated_at) "
            "VALUES ('coll-restricted', NULL, 'coll-restricted', 'Team Space', '[\"ops\"]', '', '', '', '', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        ))

    # 0035 later drops read_teams/read_users/owner_id (see its own test).
    command.upgrade(cfg, '0034_visibility_fail_closed')

    insp = inspect(engine)
    columns = {c['name'] for c in insp.get_columns('collections')}
    assert {'visibility', 'read_users'} <= columns

    with engine.begin() as conn:
        rows = {row.id: row for row in conn.execute(text('SELECT id, visibility, read_users FROM collections'))}
    assert rows['coll-public'].visibility == 'public'
    assert rows['coll-public'].read_users == '[]'
    assert rows['coll-restricted'].visibility == 'restricted'

    # A fresh raw-SQL insert omitting visibility/read_users falls back to
    # the columns' own NOT NULL defaults rather than failing -- unlike
    # 0014's slug/name, both new columns always have a usable default, and
    # 0034 makes the visibility default fail closed.
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO collections (id, owner_id, slug, name, read_teams, email, department, folder, subfolder, created_at, updated_at) "
            "VALUES ('coll-post-migration', NULL, 'coll-post-migration', 'Post', '[]', '', '', '', '', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        ))
        default_visibility = conn.execute(
            text("SELECT visibility FROM collections WHERE id = 'coll-post-migration'")
        ).scalar_one()
    assert default_visibility == 'restricted'

    # --- downgrade one revision: only the 0032 columns disappear ---
    command.downgrade(cfg, '0031_backup_runs')
    insp = inspect(engine)
    columns = {c['name'] for c in insp.get_columns('collections')}
    assert not ({'visibility', 'read_users'} & columns)
    assert 'read_teams' in columns  # 0014's own ACL column survives untouched

    # --- re-upgrade: cleanly re-backfills from the 0031 baseline ---
    command.upgrade(cfg, 'head')
    with engine.begin() as conn:
        visibilities = dict(conn.execute(text('SELECT id, visibility FROM collections')).fetchall())
    assert visibilities['coll-public'] == 'public'
    assert visibilities['coll-restricted'] == 'restricted'


def test_migration_revision_ids_fit_alembic_version_column():
    """Alembic stores the current revision in alembic_version.version_num,
    a VARCHAR(32). PostgreSQL enforces that limit; SQLite (this suite's
    database) silently doesn't -- so an over-long revision id passes every
    test here and then aborts the entire transactional-DDL upgrade on the
    final version UPDATE against a real deployment.
    0012_provider_use_email_as_username (35 chars) did exactly that: the
    backend went into CrashLoopBackOff on k8s. This guards the whole chain.
    """
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    cfg = Config()
    cfg.set_main_option('script_location', str(BACKEND_DIR / 'alembic'))
    too_long = [
        rev.revision
        for rev in ScriptDirectory.from_config(cfg).walk_revisions()
        if len(rev.revision) > 32
    ]
    assert not too_long, f'revision ids exceed alembic_version VARCHAR(32): {too_long}'


def test_0032_backfilled_visibility_reads_back_through_the_orm(tmp_path, monkeypatch) -> None:
    """The strings 0032 writes ('public'/'restricted') must be exactly what the
    ORM column reads and writes -- a names-vs-values mismatch here only shows
    up against a migrated database, never against metadata.create_all()."""
    from sqlalchemy.orm import Session as OrmSession

    from app.models.models import Collection, CollectionVisibility

    db_path = tmp_path / 'migration_scratch_0032_orm.db'
    db_url = f'sqlite:///{db_path}'
    monkeypatch.setattr(settings, 'database_url', db_url)
    cfg = _alembic_config()

    engine = create_engine(db_url, future=True)
    _build_legacy_metadata().create_all(bind=engine)
    command.stamp(cfg, '0003_job_markdown_versions')
    command.upgrade(cfg, '0031_backup_runs')
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO collections (id, owner_id, slug, name, read_teams, email, department, folder, subfolder, created_at, updated_at) "
            "VALUES ('c-public', NULL, 'public', 'Public', '[]', '', '', '', '', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        ))
        conn.execute(text(
            "INSERT INTO collections (id, owner_id, slug, name, read_teams, email, department, folder, subfolder, created_at, updated_at) "
            "VALUES ('c-team', NULL, 'team', 'Team', '[\"ops\"]', '', '', '', '', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        ))
    engine.dispose()

    command.upgrade(cfg, 'head')
    engine = create_engine(db_url, future=True)
    with OrmSession(engine) as db:
        assert db.get(Collection, 'c-public').visibility == CollectionVisibility.PUBLIC
        assert db.get(Collection, 'c-team').visibility == CollectionVisibility.RESTRICTED
        db.add(Collection(id='c-new', slug='new', name='New', description='', visibility=CollectionVisibility.PUBLIC))
        db.commit()
    with engine.connect() as conn:
        raw = conn.execute(text("SELECT visibility FROM collections WHERE id = 'c-new'")).scalar_one()
    assert raw == 'public'
    engine.dispose()


def test_0035_collection_grants_keep_every_existing_right(tmp_path, monkeypatch) -> None:
    """owner_id -> owner grant + created_by_id, read_users -> readers,
    read_teams -> member teams, the owner's primary team -> member team and
    responsible_team_id; the old columns are dropped. The downgrade maps
    the grants back."""
    db_url = f'sqlite:///{tmp_path / "collection_grants.db"}'
    monkeypatch.setattr(settings, 'database_url', db_url)
    engine = create_engine(db_url, future=True)
    _build_legacy_metadata().create_all(bind=engine)
    cfg = _alembic_config()
    command.stamp(cfg, '0003_job_markdown_versions')
    command.upgrade(cfg, '0034_visibility_fail_closed')
    with engine.begin() as conn:
        for team_id, name in [('t-owner', 'Owner Team'), ('t-ops', 'ops')]:
            conn.execute(text("INSERT INTO teams (id, name, created_at) VALUES (:id, :name, CURRENT_TIMESTAMP)"), {'id': team_id, 'name': name})
        for user_id, team_id in [('owner', 't-owner'), ('reader', None)]:
            conn.execute(text(
                "INSERT INTO users (id, username, email, role, is_active, team_id, created_at, updated_at) "
                "VALUES (:id, :id, :email, 'user', 1, :team, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            ), {'id': user_id, 'email': f'{user_id}@example.com', 'team': team_id})
        conn.execute(text(
            "INSERT INTO collections (id, owner_id, slug, name, read_teams, read_users, visibility, email, department, folder, subfolder, created_at, updated_at) "
            "VALUES ('c-shared', 'owner', 'shared', 'Shared', '[\"ops\", \"gone\"]', '[\"reader\", \"owner\", \"deleted\"]', 'restricted', '', '', '', '', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        ))
        conn.execute(text(
            "INSERT INTO collections (id, owner_id, slug, name, read_teams, read_users, visibility, email, department, folder, subfolder, created_at, updated_at) "
            "VALUES ('c-legacy', NULL, 'legacy', 'Legacy', '[]', '[]', 'public', '', '', '', '', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        ))

    command.upgrade(cfg, 'head')

    columns = {column['name'] for column in inspect(engine).get_columns('collections')}
    assert {'created_by_id', 'responsible_team_id'} <= columns
    assert not {'owner_id', 'read_teams', 'read_users'} & columns
    with engine.connect() as conn:
        grants = conn.execute(text(
            'SELECT collection_id, user_id, team_id, role FROM collection_grants ORDER BY collection_id, role, user_id, team_id'
        )).all()
        rows = {row.id: row for row in conn.execute(text('SELECT id, created_by_id, responsible_team_id FROM collections'))}
    assert grants == [
        ('c-shared', None, 't-ops', 'member'),
        ('c-shared', None, 't-owner', 'member'),
        ('c-shared', 'owner', None, 'owner'),
        ('c-shared', 'reader', None, 'reader'),
    ]
    assert (rows['c-shared'].created_by_id, rows['c-shared'].responsible_team_id) == ('owner', 't-owner')
    assert (rows['c-legacy'].created_by_id, rows['c-legacy'].responsible_team_id) == (None, None)

    command.downgrade(cfg, '0034_visibility_fail_closed')
    with engine.connect() as conn:
        row = conn.execute(text("SELECT owner_id, read_teams, read_users FROM collections WHERE id = 'c-shared'")).one()
    assert row.owner_id == 'owner'
    assert sorted(json.loads(row.read_teams)) == ['Owner Team', 'ops']
    assert json.loads(row.read_users) == ['reader']
    assert 'collection_grants' not in inspect(engine).get_table_names()
    engine.dispose()


def test_0036_bot_grants_keep_who_may_use_a_bot(tmp_path, monkeypatch) -> None:
    """An empty `teams` list stays usable by everyone (`public`), a named
    team becomes a user grant; the downgrade maps them back."""
    db_url = f'sqlite:///{tmp_path / "bot_grants.db"}'
    monkeypatch.setattr(settings, 'database_url', db_url)
    engine = create_engine(db_url, future=True)
    _build_legacy_metadata().create_all(bind=engine)
    cfg = _alembic_config()
    command.stamp(cfg, '0003_job_markdown_versions')
    command.upgrade(cfg, '0035_collection_grants')
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO teams (id, name, created_at) VALUES ('t-legal', 'legal', CURRENT_TIMESTAMP)"))
        for bot_id, teams in [('open-bot', '[]'), ('legal-bot', '["legal", "gone"]')]:
            conn.execute(text(
                "INSERT INTO managed_bots (id, name, webhook_url, teams, collections, kind, retrieval_enabled, "
                "retrieval_filters, rerank, include_uncollected) "
                "VALUES (:id, :id, 'https://n8n.example.com/webhook/x', :teams, '[]', 'n8n', 0, '{}', 1, 1)"
            ), {'id': bot_id, 'teams': teams})

    command.upgrade(cfg, 'head')

    assert 'teams' not in {column['name'] for column in inspect(engine).get_columns('managed_bots')}
    with engine.connect() as conn:
        public = dict(conn.execute(text('SELECT id, public FROM managed_bots')).all())
        grants = conn.execute(text('SELECT bot_id, user_id, team_id, role FROM bot_grants')).all()
    assert public == {'open-bot': 1, 'legal-bot': 0}
    assert grants == [('legal-bot', None, 't-legal', 'user')]

    # A restricted bot without a team grant would become "every team"
    # under the old model: the downgrade refuses.
    command.downgrade(cfg, '0036_bot_grants')
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO managed_bots (id, name, webhook_url, collections, public) "
            "VALUES ('person-bot', 'P', 'https://n8n.example.com/webhook/p', '[]', 0)"
        ))
    with pytest.raises(RuntimeError, match='person-bot'):
        command.downgrade(cfg, '0035_collection_grants')
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM managed_bots WHERE id = 'person-bot'"))

    command.downgrade(cfg, '0035_collection_grants')
    with engine.connect() as conn:
        teams = dict(conn.execute(text('SELECT id, teams FROM managed_bots')).all())
    assert json.loads(teams['open-bot']) == []
    assert json.loads(teams['legal-bot']) == ['legal']
    engine.dispose()


def test_0037_reset_runs_once_and_never_again_over_new_choices(tmp_path, monkeypatch) -> None:
    """A downgrade below 0037 refuses while accounts hold a
    choice made after the reset, so a re-upgrade cannot wipe it again."""
    db_url = f'sqlite:///{tmp_path / "locale_reset.db"}'
    monkeypatch.setattr(settings, 'database_url', db_url)
    engine = create_engine(db_url, future=True)
    _build_legacy_metadata().create_all(bind=engine)
    cfg = _alembic_config()
    command.stamp(cfg, '0003_job_markdown_versions')
    command.upgrade(cfg, '0036_bot_grants')
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO users (id, username, email, role, is_active, locale, created_at, updated_at) "
            "VALUES ('u1', 'alice', 'alice@example.com', 'user', 1, 'en', '2026-01-01', '2026-01-01')"
        ))
    command.upgrade(cfg, '0037_locale_auto')
    with engine.begin() as conn:
        assert conn.execute(text("SELECT locale FROM users WHERE id = 'u1'")).scalar_one() is None
        conn.execute(text("UPDATE users SET locale = 'de' WHERE id = 'u1'"))

    with pytest.raises(RuntimeError, match='1 accounts have a stored language choice'):
        command.downgrade(cfg, '0036_bot_grants')
    with engine.connect() as conn:
        assert conn.execute(text("SELECT locale FROM users WHERE id = 'u1'")).scalar_one() == 'de'

    with engine.begin() as conn:
        conn.execute(text("UPDATE users SET locale = NULL"))
    command.downgrade(cfg, '0036_bot_grants')
    engine.dispose()


def test_0038_collection_slug_tombstones_round_trip(tmp_path, monkeypatch) -> None:
    db_url = f'sqlite:///{tmp_path / "slug_tombstones.db"}'
    monkeypatch.setattr(settings, 'database_url', db_url)
    engine = create_engine(db_url, future=True)
    _build_legacy_metadata().create_all(bind=engine)
    cfg = _alembic_config()
    command.stamp(cfg, '0003_job_markdown_versions')
    command.upgrade(cfg, '0037_locale_auto')
    assert 'collection_slug_tombstones' not in inspect(engine).get_table_names()
    command.upgrade(cfg, '0038_collection_slug_tombstones')
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO collection_slug_tombstones (slug) VALUES ('hr-intern')"))
        row = conn.execute(text('SELECT slug, deleted_by_id, deleted_at FROM collection_slug_tombstones')).one()
    assert row.slug == 'hr-intern'
    assert row.deleted_by_id is None
    assert row.deleted_at is not None
    command.downgrade(cfg, '0037_locale_auto')
    assert 'collection_slug_tombstones' not in inspect(engine).get_table_names()
    engine.dispose()


def test_0039_cuts_version_chains_that_cross_spaces(tmp_path, monkeypatch) -> None:
    db_url = f'sqlite:///{tmp_path / "space_scoped_versions.db"}'
    monkeypatch.setattr(settings, 'database_url', db_url)
    engine = create_engine(db_url, future=True)
    _build_legacy_metadata().create_all(bind=engine)
    cfg = _alembic_config()
    command.stamp(cfg, '0003_job_markdown_versions')
    command.upgrade(cfg, '0038_collection_slug_tombstones')

    def space(collection_id):
        return json.dumps({'settings': {'collection_id': collection_id}} if collection_id else {})

    # (id, predecessor, space): alice-v2 stays in space A, bob and plain
    # chained across a space boundary, carol only has an info-less predecessor.
    rows = [
        ('alice-v1', None, 'space-a'), ('alice-v2', 'alice-v1', 'space-a'),
        ('bob-v2', 'alice-v1', 'space-b'), ('plain-v2', 'alice-v1', None),
        ('loose-v1', None, None), ('carol-v2', 'loose-v1', 'space-a'), ('loose-v2', 'loose-v1', None),
    ]
    with engine.begin() as conn:
        for job_id, previous_job_id, collection_id in rows:
            conn.execute(text(
                "INSERT INTO jobs (id, original_filename, upload_path, status, created_at, updated_at, "
                "document_version, previous_job_id, processing_info) "
                "VALUES (:id, 'doc.pdf', '/tmp/doc.pdf', 'FINISHED', '2026-01-01', '2026-01-01', 1, :prev, :info)"
            ), {'id': job_id, 'prev': previous_job_id, 'info': space(collection_id)})
    command.upgrade(cfg, '0039_space_scoped_versions')
    with engine.connect() as conn:
        chains = dict(conn.execute(text('SELECT id, previous_job_id FROM jobs')).all())
    assert chains == {
        'alice-v1': None, 'alice-v2': 'alice-v1', 'bob-v2': None, 'plain-v2': None,
        'loose-v1': None, 'carol-v2': None, 'loose-v2': 'loose-v1',
    }
    command.downgrade(cfg, '0038_collection_slug_tombstones')
    engine.dispose()


def test_0040_keeps_confluence_page_state_per_space(tmp_path, monkeypatch) -> None:
    db_url = f'sqlite:///{tmp_path / "space_scoped_page_states.db"}'
    monkeypatch.setattr(settings, 'database_url', db_url)
    engine = create_engine(db_url, future=True)
    _build_legacy_metadata().create_all(bind=engine)
    cfg = _alembic_config()
    command.stamp(cfg, '0003_job_markdown_versions')
    command.upgrade(cfg, '0039_space_scoped_versions')

    def page_job(page_id, collection_id, version=1):
        settings_info = {'mode': 'import', 'import': {'source_page_id': page_id, 'source_page_version': version, 'source_url': 'https://c/x'}}
        if collection_id:
            settings_info['collection_id'] = collection_id
        return json.dumps({'settings': settings_info})

    # Page P went into space A (job ja) and later into B (job jb): the one
    # state row points at B. Q's state points at a job of a deleted space;
    # R's state lost its job; W was imported into A but withdrawn there.
    jobs = [
        ('ja', 'P', 'space-a', '2026-01-01'), ('jb', 'P', 'space-b', '2026-01-02'),
        ('jq', 'Q', 'space-gone', '2026-01-03'), ('jw', 'W', 'space-a', '2026-01-04'),
    ]
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO users (id, username, email, created_at, updated_at) "
            "VALUES ('u1', 'u1', 'u1@example.com', '2026-01-01', '2026-01-01')"
        ))
        conn.execute(text(
            "INSERT INTO import_sources (id, owner_id, name, base_url, auth_type, credential_encrypted, created_at, updated_at) "
            "VALUES ('s1', 'u1', 'Confluence', 'https://c', 'pat_bearer', 'enc', '2026-01-01', '2026-01-01')"
        ))
        for collection_id in ('space-a', 'space-b'):
            conn.execute(text(
                "INSERT INTO collections (id, name, slug, created_at, updated_at) "
                "VALUES (:id, :id, :id, '2026-01-01', '2026-01-01')"
            ), {'id': collection_id})
        conn.execute(text(
            "INSERT INTO import_runs (id, source_id, owner_id, scope_type, scope_value, options, created_at, updated_at) "
            "VALUES ('r1', 's1', 'u1', 'page', 'P', '{}', '2026-01-01', '2026-01-01')"
        ))
        for job_id, page_id, collection_id, created_at in jobs:
            conn.execute(text(
                "INSERT INTO jobs (id, original_filename, upload_path, status, created_at, updated_at, import_run_id, processing_info) "
                "VALUES (:id, :name, '/tmp/x.html', 'FINISHED', :created, :created, 'r1', :info)"
            ), {'id': job_id, 'name': f'{job_id}.md', 'created': created_at, 'info': page_job(page_id, collection_id)})
        conn.execute(text(
            "INSERT INTO knowledge_withdrawals (job_id, status, attempts, created_at) VALUES ('jw', 'sent', 1, '2026-01-05')"
        ))
        for state_id, page_id, job_id in (('st-p', 'P', 'jb'), ('st-q', 'Q', 'jq'), ('st-r', 'R', None)):
            conn.execute(text(
                "INSERT INTO import_page_states (id, source_id, page_id, page_version, job_id) VALUES (:id, 's1', :page, 1, :job)"
            ), {'id': state_id, 'page': page_id, 'job': job_id})

    command.upgrade(cfg, '0040_space_scoped_page_states')
    with engine.connect() as conn:
        states = {
            (row.collection_id, row.page_id): row.job_id
            for row in conn.execute(text('SELECT collection_id, page_id, job_id FROM import_page_states'))
        }
    assert states == {('space-b', 'P'): 'jb', ('space-a', 'P'): 'ja', (None, 'R'): None}

    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO import_page_states (id, source_id, collection_id, page_id, page_version) "
            "VALUES ('st-a-new', 's1', 'space-a', 'NEW', 1)"
        ))
        conn.execute(text(
            "INSERT INTO import_page_states (id, source_id, collection_id, page_id, page_version) "
            "VALUES ('st-b-new', 's1', 'space-b', 'NEW', 1)"
        ))
    for collection_id in ('space-a', None):
        with pytest.raises(Exception):
            with engine.begin() as conn:
                conn.execute(text(
                    "INSERT INTO import_page_states (id, source_id, collection_id, page_id, page_version) "
                    "VALUES (:id, 's1', :collection, :page, 1)"
                ), {'id': f'dup-{collection_id}', 'collection': collection_id, 'page': 'NEW' if collection_id else 'R'})

    command.downgrade(cfg, '0039_space_scoped_versions')
    with engine.connect() as conn:
        pages = sorted(row.page_id for row in conn.execute(text('SELECT page_id FROM import_page_states')))
    assert pages == ['NEW', 'P', 'R']
    engine.dispose()


def test_bot_admin_group_sync_migration_widens_role_and_rolls_back():
    import importlib.util
    from pathlib import Path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import create_engine, inspect, text

    path = Path(__file__).resolve().parents[1] / 'alembic/versions/0046_bot_admin_group_sync.py'
    spec = importlib.util.spec_from_file_location('bot_admin_group_sync_migration', path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = create_engine('sqlite://')
    with engine.begin() as connection:
        connection.execute(text('CREATE TABLE auth_providers (id TEXT PRIMARY KEY)'))
        connection.execute(text('CREATE TABLE users (id TEXT PRIMARY KEY, email TEXT, role VARCHAR(5) NOT NULL)'))
        connection.execute(text('CREATE TABLE teams (id TEXT PRIMARY KEY, name TEXT)'))
        connection.execute(text('CREATE TABLE user_teams (user_id TEXT, team_id TEXT, role TEXT, PRIMARY KEY (user_id, team_id))'))
        connection.execute(text("INSERT INTO users VALUES ('u1', 'u1@example.org', 'user')"))
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
            connection.execute(text("UPDATE users SET role = 'bot_admin'"))
            assert {'sync_groups', 'groups_claim'} <= {c['name'] for c in inspect(connection).get_columns('auth_providers')}
            assert {'oidc_provider_id', 'oidc_group'} <= {c['name'] for c in inspect(connection).get_columns('teams')}
            assert 'oidc_provider_id' in {c['name'] for c in inspect(connection).get_columns('user_teams')}
            migration.downgrade()
            assert connection.execute(text('SELECT role FROM users')).scalar() == 'user'
            assert 'oidc_group' not in {c['name'] for c in inspect(connection).get_columns('teams')}


def test_oidc_role_groups_migration_round_trips():
    import importlib.util
    from pathlib import Path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import create_engine, inspect, text

    path = Path(__file__).resolve().parents[1] / 'alembic/versions/0048_oidc_role_groups.py'
    spec = importlib.util.spec_from_file_location('oidc_role_groups_migration', path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = create_engine('sqlite://')
    with engine.begin() as connection:
        connection.execute(text('CREATE TABLE auth_providers (id TEXT PRIMARY KEY)'))
        connection.execute(text('CREATE TABLE users (id TEXT PRIMARY KEY, email TEXT, role VARCHAR(16) NOT NULL)'))
        connection.execute(text("INSERT INTO users VALUES ('u1', 'u1@example.org', 'admin')"))
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
            assert connection.execute(text('SELECT role, role_from_oidc FROM users')).one() == ('admin', 0)
            assert {'admin_group', 'bot_admin_group'} <= {c['name'] for c in inspect(connection).get_columns('auth_providers')}
            migration.downgrade()
            assert 'role_from_oidc' not in {c['name'] for c in inspect(connection).get_columns('users')}
            assert connection.execute(text('SELECT role FROM users')).scalar() == 'admin'


def test_oidc_access_group_migration_round_trips():
    import importlib.util
    from pathlib import Path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import create_engine, inspect, text

    path = Path(__file__).resolve().parents[1] / 'alembic/versions/0049_oidc_access_group.py'
    spec = importlib.util.spec_from_file_location('oidc_access_group_migration', path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = create_engine('sqlite://')
    with engine.begin() as connection:
        connection.execute(text('CREATE TABLE auth_providers (id TEXT PRIMARY KEY)'))
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
            columns = {c['name'] for c in inspect(connection).get_columns('auth_providers')}
            assert {'access_group', 'access_denied_message'} <= columns
            migration.downgrade()
            columns = {c['name'] for c in inspect(connection).get_columns('auth_providers')}
            assert not ({'access_group', 'access_denied_message'} & columns)


def test_0050_turns_each_imported_scope_into_a_sync(tmp_path, monkeypatch) -> None:
    db_url = f'sqlite:///{tmp_path / "import_syncs.db"}'
    monkeypatch.setattr(settings, 'database_url', db_url)
    engine = create_engine(db_url, future=True)
    _build_legacy_metadata().create_all(bind=engine)
    cfg = _alembic_config()
    command.stamp(cfg, '0003_job_markdown_versions')
    command.upgrade(cfg, '0049_oidc_access_group')

    # Source s1 (auto-sync on, 6 h) imported space DOC into A twice, page 42
    # into A, DOC into B, and last DOC into a since-deleted space (r5: its
    # newest finished run, i.e. the old sync template, which the old
    # scheduler kept failing on). Source s2 never synced. Source s3 (auto-sync
    # on) last finished page 9 into A, which still exists.
    runs = [
        ('r1', 's1', 'space', 'DOC', 'space-a', 'FINISHED', '2026-01-01', 'Handbuch'),
        ('r2', 's1', 'page', '42', 'space-a', 'FINISHED', '2026-01-02', 'Seite'),
        ('r3', 's1', 'space', 'DOC', 'space-a', 'FAILED', '2026-01-03', ''),
        ('r4', 's1', 'space', 'DOC', 'space-b', 'FINISHED', '2026-01-04', 'Handbuch B'),
        ('r5', 's1', 'space', 'DOC', 'space-gone', 'FINISHED', '2026-01-05', ''),
        ('r6', 's2', 'page', '7', None, 'FINISHED', '2026-01-06', ''),
        ('r7', 's3', 'page', '9', 'space-a', 'FINISHED', '2026-01-07', ''),
    ]
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO users (id, username, email, created_at, updated_at) "
            "VALUES ('u1', 'u1', 'u1@example.com', '2026-01-01', '2026-01-01')"
        ))
        for source_id, enabled in (('s1', 1), ('s2', 0), ('s3', 1)):
            conn.execute(text(
                "INSERT INTO import_sources (id, owner_id, name, base_url, auth_type, credential_encrypted, "
                "refresh_enabled, refresh_interval_seconds, last_refresh_at, created_at, updated_at) "
                "VALUES (:id, 'u1', :id, 'https://c', 'pat_bearer', 'enc', :enabled, 21600, '2026-01-04', '2026-01-01', '2026-01-01')"
            ), {'id': source_id, 'enabled': enabled})
        for collection_id in ('space-a', 'space-b'):
            conn.execute(text(
                "INSERT INTO collections (id, name, slug, created_at, updated_at) "
                "VALUES (:id, :id, :id, '2026-01-01', '2026-01-01')"
            ), {'id': collection_id})
        for run_id, source_id, scope_type, scope_value, collection_id, status, created_at, title in runs:
            options = {'max_pages': 50, 'is_refresh': True, 'sync_template_run_id': 'x'}
            if collection_id:
                options.update(collection_id=collection_id, collection_name=collection_id)
            conn.execute(text(
                "INSERT INTO import_runs (id, source_id, owner_id, status, scope_type, scope_value, root_page_title, options, created_at, updated_at) "
                "VALUES (:id, :source, 'u1', :status, :type, :value, :title, :options, :created, :created)"
            ), {'id': run_id, 'source': source_id, 'status': status, 'type': scope_type, 'value': scope_value,
                'title': title, 'options': json.dumps(options), 'created': created_at})

    command.upgrade(cfg, '0050_import_syncs')
    with engine.connect() as conn:
        syncs = {
            (row.source_id, row.scope_type, row.scope_value, row.collection_id): row
            for row in conn.execute(text('SELECT * FROM import_syncs'))
        }
        run_sync = dict(conn.execute(text('SELECT id, sync_id FROM import_runs')).all())
    assert set(syncs) == {
        ('s1', 'space', 'DOC', 'space-a'), ('s1', 'page', '42', 'space-a'),
        ('s1', 'space', 'DOC', 'space-b'), ('s2', 'page', '7', None), ('s3', 'page', '9', 'space-a'),
    }
    doc_a, page_a = syncs[('s1', 'space', 'DOC', 'space-a')], syncs[('s1', 'page', '42', 'space-a')]
    doc_b, page_s2 = syncs[('s1', 'space', 'DOC', 'space-b')], syncs[('s2', 'page', '7', None)]
    page_s3 = syncs[('s3', 'page', '9', 'space-a')]
    # Only a surviving template inherits the schedule (s3). s1's template
    # (r5) is gone with its space: none of s1's syncs runs on its own, not
    # even the next-newest DOC -> B.
    assert (bool(page_s3.enabled), page_s3.interval_seconds) == (True, 21600)
    assert not doc_b.enabled and doc_b.interval_seconds is None and doc_b.last_success_at is None
    assert not doc_a.enabled and not page_a.enabled and not page_s2.enabled
    assert doc_a.root_page_title == 'Handbuch'
    assert json.loads(doc_a.options) == {'max_pages': 50}
    assert run_sync == {
        'r1': doc_a.id, 'r2': page_a.id, 'r3': doc_a.id, 'r4': doc_b.id, 'r5': None, 'r6': page_s2.id,
        'r7': page_s3.id,
    }

    with pytest.raises(Exception):
        with engine.begin() as conn:
            conn.execute(text(
                "INSERT INTO import_syncs (id, source_id, scope_type, scope_value, collection_id, options, enabled) "
                "VALUES ('dup', 's1', 'space', 'DOC', 'space-a', '{}', 0)"
            ))

    command.downgrade(cfg, '0049_oidc_access_group')
    with engine.connect() as conn:
        assert 'sync_id' not in {row[1] for row in conn.execute(text('PRAGMA table_info(import_runs)'))}
    engine.dispose()


def test_0052_markdown_objects_round_trip_and_guarded_downgrade(tmp_path, monkeypatch):
    db_url = f'sqlite:///{tmp_path / "markdown_objects.db"}'
    monkeypatch.setattr(settings, 'database_url', db_url)
    engine = create_engine(db_url, future=True)
    _build_legacy_metadata().create_all(bind=engine)
    cfg = _alembic_config()
    command.stamp(cfg, '0003_job_markdown_versions')
    command.upgrade(cfg, 'head')
    columns = {column['name']: column for column in inspect(engine).get_columns('job_markdown_versions')}
    assert columns['content']['nullable'] is True
    assert 'content_object_id' in columns
    checks = {check['name'] for check in inspect(engine).get_check_constraints('document_releases')}
    assert 'ck_document_releases_markdown_present' in checks
    assert 'result_markdown_object_id' in {column['name'] for column in inspect(engine).get_columns('jobs')}

    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO stored_objects (id, sha256, size_bytes, backend, storage_key, chunk_bytes, created_at) "
            "VALUES ('obj-1', 'x', 1, 's3', 'k', 65536, '2026-01-01')"
        ))
        conn.execute(text(
            "INSERT INTO jobs (id, original_filename, upload_path, status, created_at, updated_at, "
            "result_markdown_object_id, lineage_id) VALUES ('job-1', 'a.pdf', 'inbox/a.pdf', 'FINISHED', "
            "'2026-01-01', '2026-01-01', 'obj-1', 'job-1')"
        ))
    with pytest.raises(RuntimeError, match='storage migrate --to db'):
        command.downgrade(cfg, '0051_knowledge_memory_config')

    with engine.begin() as conn:
        conn.execute(text("UPDATE jobs SET result_markdown = '# x', result_markdown_object_id = NULL"))
    command.downgrade(cfg, '0051_knowledge_memory_config')
    assert 'result_markdown_object_id' not in {column['name'] for column in inspect(engine).get_columns('jobs')}
    command.upgrade(cfg, 'head')
    engine.dispose()



def test_bot_hit_counts_are_nullable_without_server_default(tmp_path, monkeypatch):
    """Empty bot top_k/final_k (NULL) = Weave-Retrieval's central default.
    0023 added both columns nullable without a server default (the 20/5 only
    ever came from the ORM), so the migrated schema needs no change for that
    and existing bots keep their stored values."""
    db_url = f'sqlite:///{tmp_path / "bot_hit_counts.db"}'
    monkeypatch.setattr(settings, 'database_url', db_url)
    engine = create_engine(db_url, future=True)
    _build_legacy_metadata().create_all(bind=engine)
    cfg = _alembic_config()
    command.stamp(cfg, '0003_job_markdown_versions')
    command.upgrade(cfg, 'head')
    columns = {column['name']: column for column in inspect(engine).get_columns('managed_bots')}
    for name in ('top_k', 'final_k'):
        assert columns[name]['nullable'] is True and columns[name]['default'] is None
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO managed_bots (id, name, collections) VALUES ('new-bot', 'New', '[]')"))
        assert conn.execute(text("SELECT top_k, final_k FROM managed_bots WHERE id = 'new-bot'")).one() == (None, None)
    engine.dispose()


def test_0061_branding_round_trip(tmp_path, monkeypatch):
    db_url = f'sqlite:///{tmp_path / "branding.db"}'
    monkeypatch.setattr(settings, 'database_url', db_url)
    engine = create_engine(db_url, future=True)
    _build_legacy_metadata().create_all(bind=engine)
    cfg = _alembic_config()
    command.stamp(cfg, '0003_job_markdown_versions')
    command.upgrade(cfg, 'head')
    config_columns = {column['name']: column for column in inspect(engine).get_columns('branding_config')}
    assert config_columns['primary_color']['nullable'] is True
    assert config_columns['updated_at']['nullable'] is False
    foreign_keys = inspect(engine).get_foreign_keys('branding_assets')
    assert [(fk['referred_table'], fk['options'].get('ondelete')) for fk in foreign_keys] == [('users', 'SET NULL')]
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO branding_config (id, primary_color) VALUES ('default', '#1d6a53')"))
        conn.execute(
            text("INSERT INTO branding_assets (kind, content_type, data, sha256, size_bytes) VALUES ('logo', 'image/gif', :data, :sha, 6)"),
            {'data': b'GIF89a', 'sha': 'a' * 64},
        )
        row = conn.execute(text('SELECT primary_color, accent_color, updated_at FROM branding_config')).one()
        assert (row.primary_color, row.accent_color) == ('#1d6a53', None)
        assert row.updated_at is not None
        asset = conn.execute(text('SELECT data, updated_at, updated_by_id FROM branding_assets')).one()
        assert (bytes(asset.data), asset.updated_by_id) == (b'GIF89a', None)
        assert asset.updated_at is not None
    command.downgrade(cfg, '0060_reingest_runs')
    tables = inspect(engine).get_table_names()
    assert 'branding_config' not in tables and 'branding_assets' not in tables
    assert 'reingest_runs' in tables
    command.upgrade(cfg, 'head')
    assert {'branding_config', 'branding_assets'} <= set(inspect(engine).get_table_names())
    engine.dispose()


def test_0062_quality_review_tasks_round_trip(tmp_path, monkeypatch):
    db_url = f'sqlite:///{tmp_path / "quality.db"}'
    monkeypatch.setattr(settings, 'database_url', db_url)
    engine = create_engine(db_url, future=True)
    _build_legacy_metadata().create_all(bind=engine)
    cfg = _alembic_config()
    command.stamp(cfg, '0003_job_markdown_versions')
    command.upgrade(cfg, 'head')
    inspector = inspect(engine)
    task_columns = {column['name']: column for column in inspector.get_columns('review_tasks')}
    assert task_columns['collection_id']['nullable'] is False
    assert task_columns['job_id']['nullable'] is True and task_columns['resolution_note']['nullable'] is True
    task_fks = {(fk['constrained_columns'][0], fk['referred_table'], fk['options'].get('ondelete')) for fk in inspector.get_foreign_keys('review_tasks')}
    assert task_fks == {
        ('collection_id', 'collections', 'CASCADE'),
        ('job_id', 'jobs', 'SET NULL'),
        ('related_job_id', 'jobs', 'SET NULL'),
        ('assignee_id', 'users', 'SET NULL'),
        ('resolved_by_id', 'users', 'SET NULL'),
    }
    assert {'ix_review_tasks_collection_status', 'ix_review_tasks_kind'} <= {
        index['name'] for index in inspector.get_indexes('review_tasks')
    }
    signal_fks = {(fk['constrained_columns'][0], fk['referred_table'], fk['options'].get('ondelete')) for fk in inspector.get_foreign_keys('quality_signals')}
    assert signal_fks == {
        ('collection_id', 'collections', 'CASCADE'),
        ('job_id', 'jobs', 'SET NULL'),
        ('task_id', 'review_tasks', 'SET NULL'),
    }
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO collections (id, slug, name, email, department, folder, subfolder, visibility, created_at, updated_at) VALUES ('c1', 'space', 'Space', '', '', '', '', 'restricted', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"))
        conn.execute(text("INSERT INTO review_tasks (id, collection_id, kind, title, cluster_key) VALUES ('t1', 'c1', 'knowledge_gap', 'Frage', 'gap:x')"))
        conn.execute(text("INSERT INTO quality_signals (id, signal_key, kind, collection_id, task_id, payload) VALUES ('s1', 'unanswered:1|c1', 'unanswered', 'c1', 't1', '{}')"))
        task = conn.execute(text('SELECT status, occurrence_count, details, first_seen_at, created_at FROM review_tasks')).one()
        assert (task.status, task.occurrence_count, json.loads(task.details)) == ('open', 1, {})
        assert task.first_seen_at is not None and task.created_at is not None
        assert conn.execute(text('SELECT retracted FROM quality_signals')).scalar_one() == 0
        with pytest.raises(IntegrityError):
            conn.execute(text("INSERT INTO quality_signals (id, signal_key, kind, payload) VALUES ('s2', 'unanswered:1|c1', 'unanswered', '{}')"))
    command.downgrade(cfg, '0061_branding')
    tables = inspect(engine).get_table_names()
    assert 'review_tasks' not in tables and 'quality_signals' not in tables
    assert 'branding_config' in tables
    command.upgrade(cfg, 'head')
    assert {'review_tasks', 'quality_signals'} <= set(inspect(engine).get_table_names())
    engine.dispose()


def test_0063_document_freshness_round_trip(tmp_path, monkeypatch):
    db_url = f'sqlite:///{tmp_path / "freshness.db"}'
    monkeypatch.setattr(settings, 'database_url', db_url)
    engine = create_engine(db_url, future=True)
    _build_legacy_metadata().create_all(bind=engine)
    cfg = _alembic_config()
    command.stamp(cfg, '0003_job_markdown_versions')
    command.upgrade(cfg, '0062_quality_review_tasks')
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO users (id, username, email, role, is_active, created_at, updated_at) VALUES ('u1', 'u1', 'u1@example.com', 'user', 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"))
        conn.execute(text("INSERT INTO collections (id, slug, name, email, department, folder, subfolder, visibility, created_at, updated_at) VALUES ('c1', 'space', 'Space', '', '', '', '', 'restricted', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"))
        conn.execute(text("INSERT INTO jobs (id, original_filename, upload_path, status, document_version, created_at, updated_at) VALUES ('j1', 'a.pdf', '/tmp/a.pdf', 'FINISHED', 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"))
        conn.execute(text("INSERT INTO document_releases (id, job_id, created_at, markdown_snapshot, markdown_sha256, payload, status, attempts, updated_at) VALUES ('r1', 'j1', '2026-01-02 03:04:05', '---\na: 1\n---\n# A\n', 'x', '{}', 'sent', 0, CURRENT_TIMESTAMP)"))
    command.upgrade(cfg, 'head')
    inspector = inspect(engine)
    assert 'review_interval_days' in {column['name'] for column in inspector.get_columns('collections')}
    job_columns = {column['name']: column for column in inspector.get_columns('jobs')}
    assert all(job_columns[name]['nullable'] for name in ('review_due_at', 'last_reviewed_at', 'last_reviewed_by_id'))
    assert ('last_reviewed_by_id', 'users', 'SET NULL') in {
        (fk['constrained_columns'][0], fk['referred_table'], fk['options'].get('ondelete')) for fk in inspector.get_foreign_keys('jobs')
    }
    assert 'ix_jobs_review_due_at' in {index['name'] for index in inspector.get_indexes('jobs')}
    subscription_fks = {(fk['constrained_columns'][0], fk['referred_table'], fk['options'].get('ondelete')) for fk in inspector.get_foreign_keys('topic_subscriptions')}
    assert subscription_fks == {('user_id', 'users', 'CASCADE'), ('collection_id', 'collections', 'CASCADE')}
    notification_fks = {(fk['constrained_columns'][0], fk['referred_table'], fk['options'].get('ondelete')) for fk in inspector.get_foreign_keys('change_notifications')}
    assert notification_fks == {
        ('user_id', 'users', 'CASCADE'),
        ('subscription_id', 'topic_subscriptions', 'CASCADE'),
        ('job_id', 'jobs', 'CASCADE'),
        ('previous_job_id', 'jobs', 'SET NULL'),
        ('collection_id', 'collections', 'CASCADE'),
    }
    with engine.begin() as conn:
        # Existing releases are backfilled as notified: no notification flood.
        assert conn.execute(text("SELECT subscribers_notified_at FROM document_releases WHERE id = 'r1'")).scalar_one() is not None
        conn.execute(text("INSERT INTO topic_subscriptions (id, user_id, collection_id, query, label) VALUES ('s1', 'u1', 'c1', 'reise', 'Reise')"))
        conn.execute(text("INSERT INTO change_notifications (id, user_id, subscription_id, job_id, collection_id, change_type, title, summary, matched_terms) VALUES ('n1', 'u1', 's1', 'j1', 'c1', 'new', 'A', '{}', '[]')"))
        assert conn.execute(text('SELECT created_at FROM change_notifications')).scalar_one() is not None
        with pytest.raises(IntegrityError):
            conn.execute(text("INSERT INTO change_notifications (id, user_id, subscription_id, job_id, collection_id, change_type, title, summary, matched_terms) VALUES ('n2', 'u1', 's1', 'j1', 'c1', 'new', 'A', '{}', '[]')"))
    command.downgrade(cfg, '0062_quality_review_tasks')
    inspector = inspect(engine)
    tables = inspector.get_table_names()
    assert 'topic_subscriptions' not in tables and 'change_notifications' not in tables
    assert 'review_due_at' not in {column['name'] for column in inspector.get_columns('jobs')}
    assert 'subscribers_notified_at' not in {column['name'] for column in inspector.get_columns('document_releases')}
    assert 'review_interval_days' not in {column['name'] for column in inspector.get_columns('collections')}
    assert 'review_tasks' in tables
    with engine.begin() as conn:
        assert conn.execute(text("SELECT id FROM jobs")).scalar_one() == 'j1'
    command.upgrade(cfg, 'head')
    assert {'topic_subscriptions', 'change_notifications'} <= set(inspect(engine).get_table_names())
    engine.dispose()


def test_0064_memory_cards_round_trip(tmp_path, monkeypatch):
    db_url = f'sqlite:///{tmp_path / "memory_cards.db"}'
    monkeypatch.setattr(settings, 'database_url', db_url)
    engine = create_engine(db_url, future=True)
    _build_legacy_metadata().create_all(bind=engine)
    cfg = _alembic_config()
    command.stamp(cfg, '0003_job_markdown_versions')
    command.upgrade(cfg, '0063_document_freshness')
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO collections (id, slug, name, email, department, folder, subfolder, visibility, created_at, updated_at) VALUES ('c1', 'space', 'Space', '', '', '', '', 'restricted', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"))
    command.upgrade(cfg, '0064_memory_cards')
    column = {column['name']: column for column in inspect(engine).get_columns('collections')}['memory_cards_enabled']
    assert column['nullable'] is False
    with engine.begin() as conn:
        # Existing spaces default to off (server_default false).
        assert conn.execute(text("SELECT memory_cards_enabled FROM collections WHERE id = 'c1'")).scalar_one() == 0
    command.downgrade(cfg, '0063_document_freshness')
    columns = {column['name'] for column in inspect(engine).get_columns('collections')}
    assert 'memory_cards_enabled' not in columns and 'review_interval_days' in columns
    with engine.begin() as conn:
        assert conn.execute(text("SELECT slug FROM collections WHERE id = 'c1'")).scalar_one() == 'space'
    command.upgrade(cfg, 'head')
    assert 'memory_cards_enabled' in {column['name'] for column in inspect(engine).get_columns('collections')}
    engine.dispose()


def test_0065_api_sources_round_trip(tmp_path, monkeypatch):
    db_url = f'sqlite:///{tmp_path / "api_sources.db"}'
    monkeypatch.setattr(settings, 'database_url', db_url)
    engine = create_engine(db_url, future=True)
    _build_legacy_metadata().create_all(bind=engine)
    cfg = _alembic_config()
    command.stamp(cfg, '0003_job_markdown_versions')
    command.upgrade(cfg, '0064_memory_cards')
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO users (id, username, email, role, is_active, created_at, updated_at) VALUES ('u1', 'owner', 'o@example.com', 'user', 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"))
        conn.execute(text(
            "INSERT INTO import_sources (id, owner_id, name, base_url, server_kind, api_base_path, auth_type, auth_username, credential_encrypted, created_at, updated_at) "
            "VALUES ('s1', 'u1', 'Wiki', 'https://wiki.example.com', 'cloud', '/wiki/api/v2', 'cloud_basic', 'a@example.com', 'enc', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        ))
    command.upgrade(cfg, '0065_api_sources')
    columns = {column['name']: column for column in inspect(engine).get_columns('import_sources')}
    assert columns['api_config']['nullable'] is True
    assert getattr(columns['auth_type']['type'], 'length', None) == 32
    with engine.begin() as conn:
        # Existing connections keep their values and get no API config.
        assert conn.execute(text("SELECT auth_type, api_config FROM import_sources WHERE id = 's1'")).one() == ('cloud_basic', None)
        conn.execute(text(
            "INSERT INTO import_sources (id, owner_id, name, kind, base_url, server_kind, api_base_path, auth_type, auth_username, credential_encrypted, api_config, created_at, updated_at) "
            "VALUES ('s2', 'u1', 'API', 'api', 'https://api.example.com', '', '', 'oauth2_client', 'client', 'enc', '{\"preset\": null}', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        ))
    # The downgrade refuses while any API connection is left: 'oauth2_client'
    # would be truncated ...
    with pytest.raises(RuntimeError, match='delete all API connections'):
        command.downgrade(cfg, '0064_memory_cards')
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM import_sources WHERE id = 's2'"))
        conn.execute(text(
            "INSERT INTO import_sources (id, owner_id, name, kind, base_url, server_kind, api_base_path, auth_type, auth_username, credential_encrypted, api_config, created_at, updated_at) "
            "VALUES ('s3', 'u1', 'API key', 'api', 'https://api.example.com', '', '', 'api_key', '', 'enc', '{\"preset\": null}', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        ))
    # ... and an 'api_key' (or 'token_login') connection fits 11 characters
    # but is unknown to the previous release.
    with pytest.raises(RuntimeError, match='delete all API connections'):
        command.downgrade(cfg, '0064_memory_cards')
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM import_sources WHERE id = 's3'"))
    # ... and reverses cleanly once no such connection is left.
    command.downgrade(cfg, '0064_memory_cards')
    columns = {column['name']: column for column in inspect(engine).get_columns('import_sources')}
    assert 'api_config' not in columns
    assert getattr(columns['auth_type']['type'], 'length', None) == 11
    with engine.begin() as conn:
        assert conn.execute(text("SELECT auth_type FROM import_sources WHERE id = 's1'")).scalar_one() == 'cloud_basic'
    command.upgrade(cfg, 'head')
    assert 'api_config' in {column['name'] for column in inspect(engine).get_columns('import_sources')}
    engine.dispose()


def test_0072_user_advanced_options_round_trips():
    import importlib.util

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    path = Path(__file__).resolve().parents[1] / 'alembic/versions/0072_user_advanced_options.py'
    spec = importlib.util.spec_from_file_location('user_advanced_options_migration', path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = create_engine('sqlite://')
    with engine.begin() as connection:
        connection.execute(text('CREATE TABLE users (id TEXT PRIMARY KEY, email TEXT)'))
        connection.execute(text("INSERT INTO users VALUES ('u1', 'u1@example.org')"))
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
            # Existing accounts keep the regular profile selection.
            assert connection.execute(text('SELECT advanced_options_enabled FROM users')).scalar() == 0
            column = {c['name']: c for c in inspect(connection).get_columns('users')}['advanced_options_enabled']
            assert column['nullable'] is False
            # A row written without the column (e.g. restored from an older
            # backup archive) still gets the default.
            connection.execute(text("INSERT INTO users (id, email) VALUES ('u2', 'u2@example.org')"))
            assert connection.execute(text("SELECT advanced_options_enabled FROM users WHERE id = 'u2'")).scalar() == 0
            migration.downgrade()
            assert 'advanced_options_enabled' not in {c['name'] for c in inspect(connection).get_columns('users')}


def _foreign_keys(inspector, table: str) -> set[tuple[str, str, str | None]]:
    return {
        (fk['constrained_columns'][0], fk['referred_table'], fk['options'].get('ondelete'))
        for fk in inspector.get_foreign_keys(table)
    }


def test_0073_source_catalog_glossary_round_trip(tmp_path, monkeypatch):
    db_url = f'sqlite:///{tmp_path / "glossary.db"}'
    monkeypatch.setattr(settings, 'database_url', db_url)
    engine = create_engine(db_url, future=True)
    _build_legacy_metadata().create_all(bind=engine)
    cfg = _alembic_config()
    command.stamp(cfg, '0003_job_markdown_versions')
    command.upgrade(cfg, 'head')
    inspector = inspect(engine)
    entry_columns = {column['name']: column for column in inspector.get_columns('glossary_entries')}
    assert entry_columns['term']['nullable'] is False and entry_columns['meaning']['nullable'] is False
    assert entry_columns['reviewed_at']['nullable'] is True
    assert _foreign_keys(inspector, 'glossary_entries') == {
        ('proposed_by_id', 'users', 'SET NULL'),
        ('reviewed_by_id', 'users', 'SET NULL'),
    }
    assert _foreign_keys(inspector, 'collection_glossary_selections') == {
        ('collection_id', 'collections', 'CASCADE'),
        ('entry_id', 'glossary_entries', 'CASCADE'),
        ('updated_by_id', 'users', 'SET NULL'),
    }
    assert {'ix_glossary_entries_status', 'ix_glossary_entries_proposed_by_id'} <= {
        index['name'] for index in inspector.get_indexes('glossary_entries')
    }
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO collections (id, slug, name, email, department, folder, subfolder, visibility, created_at, updated_at) VALUES ('c1', 'space', 'Space', '', '', '', '', 'restricted', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"))
        conn.execute(text("INSERT INTO glossary_entries (id, term, meaning) VALUES ('g1', 'KV', 'Kostenvoranschlag')"))
        entry = conn.execute(text('SELECT status, note, created_at, updated_at FROM glossary_entries')).one()
        assert (entry.status, entry.note) == ('proposed', '')
        assert entry.created_at is not None and entry.updated_at is not None
        conn.execute(text("INSERT INTO collection_glossary_selections (id, collection_id, entry_id) VALUES ('s1', 'c1', 'g1')"))
        with pytest.raises(IntegrityError):
            conn.execute(text("INSERT INTO collection_glossary_selections (id, collection_id, entry_id) VALUES ('s2', 'c1', 'g1')"))
    with engine.begin() as conn, pytest.raises(IntegrityError):
        conn.execute(text("INSERT INTO glossary_entries (id, term, meaning, status) VALUES ('g2', 'KV', 'x', 'draft')"))
    command.downgrade(cfg, '0072_user_advanced_options')
    tables = inspect(engine).get_table_names()
    assert 'glossary_entries' not in tables and 'collection_glossary_selections' not in tables
    command.upgrade(cfg, 'head')
    assert {'glossary_entries', 'collection_glossary_selections'} <= set(inspect(engine).get_table_names())
    engine.dispose()


def test_0074_benchmark_document_source_round_trip(tmp_path, monkeypatch):
    db_url = f'sqlite:///{tmp_path / "benchmark_source.db"}'
    monkeypatch.setattr(settings, 'database_url', db_url)
    engine = create_engine(db_url, future=True)
    _build_legacy_metadata().create_all(bind=engine)
    cfg = _alembic_config()
    command.stamp(cfg, '0003_job_markdown_versions')
    command.upgrade(cfg, '0073_source_catalog_glossary')
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO benchmark_runs (id, original_filename, content_sha256) VALUES ('r1', 'a.pdf', 'abc')"))
    command.upgrade(cfg, '0074_benchmark_document_source')
    inspector = inspect(engine)
    columns = {column['name']: column for column in inspector.get_columns('benchmark_runs')}
    assert {'source_job_id', 'source_markdown_sha256', 'adopted_job_id', 'adopted_at', 'adopted_by_id'} <= set(columns)
    assert all(columns[name]['nullable'] for name in ('source_job_id', 'adopted_job_id', 'adopted_at', 'adopted_by_id'))
    # No FK from the run to its document: jobs.benchmark_run_id already
    # references benchmark_runs, a reverse FK would be a cycle.
    assert _foreign_keys(inspector, 'benchmark_runs') == {
        ('owner_id', 'users', 'SET NULL'),
        ('adopted_by_id', 'users', 'SET NULL'),
    }
    assert 'ix_benchmark_runs_source_job_id' in {index['name'] for index in inspector.get_indexes('benchmark_runs')}
    with engine.begin() as conn:
        assert conn.execute(text("SELECT source_job_id FROM benchmark_runs WHERE id = 'r1'")).scalar_one() is None
    command.downgrade(cfg, '0073_source_catalog_glossary')
    columns = {column['name'] for column in inspect(engine).get_columns('benchmark_runs')}
    assert 'source_job_id' not in columns and 'adopted_by_id' not in columns
    with engine.begin() as conn:
        assert conn.execute(text("SELECT original_filename FROM benchmark_runs WHERE id = 'r1'")).scalar_one() == 'a.pdf'
    command.upgrade(cfg, 'head')
    assert 'source_job_id' in {column['name'] for column in inspect(engine).get_columns('benchmark_runs')}
    engine.dispose()


def test_0075_mcp_client_certificates_round_trip(tmp_path, monkeypatch):
    db_url = f'sqlite:///{tmp_path / "client_certificates.db"}'
    monkeypatch.setattr(settings, 'database_url', db_url)
    engine = create_engine(db_url, future=True)
    _build_legacy_metadata().create_all(bind=engine)
    cfg = _alembic_config()
    command.stamp(cfg, '0003_job_markdown_versions')
    command.upgrade(cfg, '0074_benchmark_document_source')
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO technical_identities (id, name, token_hash, token_prefix) VALUES ('t1', 'Agent', 'hash-1', 'wti_abcde')"
        ))
    command.upgrade(cfg, '0075_mcp_client_certificates')
    inspector = inspect(engine)
    columns = {column['name']: column for column in inspector.get_columns('technical_identities')}
    assert columns['auth_mode']['nullable'] is False
    assert columns['client_certificate_id']['nullable'] is True
    assert ('client_certificate_id', 'client_certificates', 'RESTRICT') in _foreign_keys(inspector, 'technical_identities')
    indexes = {index['name']: index for index in inspector.get_indexes('technical_identities')}
    # The batch rebuild keeps the token lookup index.
    assert indexes['ix_technical_identities_token_hash']['unique']
    assert 'ix_technical_identities_client_certificate_id' in indexes
    assert {index['name'] for index in inspector.get_indexes('client_certificates')} >= {
        'ix_client_certificates_fingerprint_sha256', 'ix_client_certificates_created_by',
    }
    with engine.begin() as conn:
        # Existing connections stay bearer and keep working unchanged.
        assert conn.execute(text(
            "SELECT auth_mode, client_certificate_id FROM technical_identities WHERE id = 't1'"
        )).one() == ('bearer', None)
        conn.execute(text(
            "INSERT INTO client_certificates (id, name, certificate_pem, fingerprint_sha256, subject, issuer, serial_number, not_before, not_after) "
            "VALUES ('c1', 'Agent', 'pem', :fp, 'CN=a', 'CN=a', '01', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        ), {'fp': 'a' * 64})
    for statement in (
        # mTLS without a certificate
        "INSERT INTO technical_identities (id, name, token_hash, token_prefix, auth_mode) VALUES ('t2', 'x', 'hash-2', 'wti_x', 'mtls')",
        # unknown mode
        "INSERT INTO technical_identities (id, name, token_hash, token_prefix, auth_mode, client_certificate_id) "
        "VALUES ('t3', 'x', 'hash-3', 'wti_x', 'tls', 'c1')",
        # duplicate fingerprint
        "INSERT INTO client_certificates (id, name, certificate_pem, fingerprint_sha256, subject, issuer, serial_number, not_before, not_after) "
        f"VALUES ('c2', 'Dup', 'pem', '{'a' * 64}', 'CN=a', 'CN=a', '01', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
    ):
        with engine.begin() as conn, pytest.raises(IntegrityError):
            conn.execute(text(statement))
    with engine.begin() as conn:
        conn.execute(text(
            "UPDATE technical_identities SET auth_mode = 'bearer_mtls', client_certificate_id = 'c1' WHERE id = 't1'"
        ))
    # A downgrade would silently turn the mTLS connection into a bearer one.
    with pytest.raises(RuntimeError, match='mTLS'):
        command.downgrade(cfg, '0074_benchmark_document_source')
    with engine.begin() as conn:
        conn.execute(text("UPDATE technical_identities SET auth_mode = 'bearer', client_certificate_id = NULL"))
        conn.execute(text(
            "INSERT INTO technical_identities (id, name, token_hash, token_prefix, auth_mode, client_certificate_id, revoked_at) "
            "VALUES ('t4', 'Revoked', 'hash-4', 'wti_r', 'mtls', 'c1', CURRENT_TIMESTAMP)"
        ))
    command.downgrade(cfg, '0074_benchmark_document_source')
    with engine.connect() as conn:
        assert conn.execute(text("SELECT id FROM technical_identities WHERE revoked_at IS NOT NULL")).scalars().all() == ['t4']
    inspector = inspect(engine)
    assert 'client_certificates' not in inspector.get_table_names()
    assert {'auth_mode', 'client_certificate_id'}.isdisjoint(
        column['name'] for column in inspector.get_columns('technical_identities')
    )
    assert 'ix_technical_identities_token_hash' in {
        index['name'] for index in inspector.get_indexes('technical_identities')
    }
    command.upgrade(cfg, 'head')
    assert 'client_certificates' in inspect(engine).get_table_names()
    engine.dispose()


def test_0077_webhook_delivery_lease_round_trip(tmp_path, monkeypatch):
    db_url = f'sqlite:///{tmp_path / "webhook_lease.db"}'
    monkeypatch.setattr(settings, 'database_url', db_url)
    engine = create_engine(db_url, future=True)
    _build_legacy_metadata().create_all(bind=engine)
    cfg = _alembic_config()
    command.stamp(cfg, '0003_job_markdown_versions')
    command.upgrade(cfg, '0076_collection_invites')
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO webhook_deliveries (id, connection_name, event, status, attempts, created_at, updated_at) "
            "VALUES ('d1', 'n8n', 'job.finished', 'pending', 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        ))
    command.upgrade(cfg, '0077_webhook_delivery_lease')
    inspector = inspect(engine)
    columns = {column['name']: column for column in inspector.get_columns('webhook_deliveries')}
    for name in ('next_attempt_at', 'lease_token', 'lease_until'):
        assert columns[name]['nullable'] is True
    assert 'ix_webhook_deliveries_status_next_attempt_at' in {
        index['name'] for index in inspector.get_indexes('webhook_deliveries')
    }
    with engine.begin() as conn:
        # Existing rows stay pending with no lease, so the reconciler picks
        # them up after the deployment.
        assert conn.execute(text(
            "SELECT status, next_attempt_at, lease_token, lease_until FROM webhook_deliveries WHERE id = 'd1'"
        )).one() == ('pending', None, None, None)
    command.downgrade(cfg, '0076_collection_invites')
    assert {'next_attempt_at', 'lease_token', 'lease_until'}.isdisjoint(
        column['name'] for column in inspect(engine).get_columns('webhook_deliveries')
    )
    command.upgrade(cfg, 'head')
    assert 'lease_until' in {column['name'] for column in inspect(engine).get_columns('webhook_deliveries')}
    engine.dispose()



def test_0078_job_drained_at_round_trip(tmp_path, monkeypatch):
    db_url = f'sqlite:///{tmp_path / "drained_at.db"}'
    monkeypatch.setattr(settings, 'database_url', db_url)
    engine = create_engine(db_url, future=True)
    _build_legacy_metadata().create_all(bind=engine)
    cfg = _alembic_config()
    command.stamp(cfg, '0003_job_markdown_versions')
    command.upgrade(cfg, '0077_webhook_delivery_lease')
    command.upgrade(cfg, '0078_job_drained_at')
    columns = {column['name']: column for column in inspect(engine).get_columns('jobs')}
    assert columns['drained_at']['nullable'] is True
    command.downgrade(cfg, '0077_webhook_delivery_lease')
    assert 'drained_at' not in {column['name'] for column in inspect(engine).get_columns('jobs')}
    command.upgrade(cfg, 'head')
    assert 'drained_at' in {column['name'] for column in inspect(engine).get_columns('jobs')}
    engine.dispose()


def test_0079_worker_log_job_id_round_trip(tmp_path, monkeypatch):
    db_url = f'sqlite:///{tmp_path / "worker_log_job_id.db"}'
    monkeypatch.setattr(settings, 'database_url', db_url)
    engine = create_engine(db_url, future=True)
    _build_legacy_metadata().create_all(bind=engine)
    cfg = _alembic_config()
    command.stamp(cfg, '0003_job_markdown_versions')
    command.upgrade(cfg, '0078_job_drained_at')
    with engine.begin() as connection:
        connection.execute(text(
            "INSERT INTO worker_log_entries (id, created_at, level, service, logger_name, worker_name, message) "
            "VALUES ('old', '2026-01-01', 'INFO', 'ingest-worker', 'x', 'w', 'before 0079')"
        ))
    command.upgrade(cfg, '0079_worker_log_job_id')
    insp = inspect(engine)
    columns = {column['name']: column for column in insp.get_columns('worker_log_entries')}
    assert columns['job_id']['nullable'] is True
    assert 'ix_worker_log_entries_job_id' in {index['name'] for index in insp.get_indexes('worker_log_entries')}
    with engine.connect() as connection:
        assert connection.execute(text("SELECT job_id FROM worker_log_entries WHERE id = 'old'")).scalar_one() is None
    command.downgrade(cfg, '0078_job_drained_at')
    insp = inspect(engine)
    assert 'job_id' not in {column['name'] for column in insp.get_columns('worker_log_entries')}
    assert 'ix_worker_log_entries_job_id' not in {index['name'] for index in insp.get_indexes('worker_log_entries')}
    with engine.connect() as connection:
        assert connection.execute(text("SELECT message FROM worker_log_entries WHERE id = 'old'")).scalar_one() == 'before 0079'
    command.upgrade(cfg, 'head')
    assert 'job_id' in {column['name'] for column in inspect(engine).get_columns('worker_log_entries')}
    engine.dispose()


def test_0080_collection_llm_access_starts_without_any_approval(tmp_path, monkeypatch):
    db_url = f'sqlite:///{tmp_path / "collection_llm_access.db"}'
    monkeypatch.setattr(settings, 'database_url', db_url)
    engine = create_engine(db_url, future=True)
    _build_legacy_metadata().create_all(bind=engine)
    cfg = _alembic_config()
    command.stamp(cfg, '0003_job_markdown_versions')
    command.upgrade(cfg, '0080_collection_llm_access')
    columns = {column['name'] for column in inspect(engine).get_columns('collection_llm_access')}
    assert {'base_url', 'api_key_encrypted', 'global_status', 'decided_by_id'} <= columns
    with engine.connect() as connection:
        assert connection.execute(text('SELECT count(*) FROM collection_llm_access')).scalar_one() == 0
    command.downgrade(cfg, '0079_worker_log_job_id')
    assert 'collection_llm_access' not in inspect(engine).get_table_names()
    engine.dispose()


def test_0081_technical_identity_scopes_round_trip(tmp_path, monkeypatch):
    db_url = f'sqlite:///{tmp_path / "technical_identity_scopes.db"}'
    monkeypatch.setattr(settings, 'database_url', db_url)
    engine = create_engine(db_url, future=True)
    _build_legacy_metadata().create_all(bind=engine)
    cfg = _alembic_config()
    command.stamp(cfg, '0003_job_markdown_versions')
    command.upgrade(cfg, '0080_collection_llm_access')
    job_indexes = {index['name'] for index in inspect(engine).get_indexes('jobs')}
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO technical_identities (id, name, token_hash, token_prefix) VALUES ('t1', 'Agent', 'hash-1', 'wti_abcde')"
        ))
    command.upgrade(cfg, '0081_technical_identity_scopes')
    inspector = inspect(engine)
    columns = {column['name']: column for column in inspector.get_columns('technical_identities')}
    assert columns['allowed_bots']['nullable'] is False and columns['scopes']['nullable'] is False
    assert ('technical_identity_id', 'technical_identities', 'SET NULL') in _foreign_keys(inspector, 'jobs')
    # The batch rebuild keeps every index of the jobs table.
    assert {index['name'] for index in inspector.get_indexes('jobs')} == job_indexes | {'ix_jobs_technical_identity_id'}
    with engine.begin() as conn:
        # An existing identity keeps search and gains nothing.
        assert conn.execute(text("SELECT allowed_bots, scopes FROM technical_identities")).one() == ('[]', '["search"]')
        conn.execute(text("UPDATE technical_identities SET scopes = '[\"chat\"]'"))
    # The previous release would let it search.
    with pytest.raises(RuntimeError, match='search'):
        command.downgrade(cfg, '0080_collection_llm_access')
    with engine.begin() as conn:
        conn.execute(text("UPDATE technical_identities SET scopes = '[\"chat\", \"search\"]'"))
    command.downgrade(cfg, '0080_collection_llm_access')
    inspector = inspect(engine)
    assert {'allowed_bots', 'scopes'}.isdisjoint(c['name'] for c in inspector.get_columns('technical_identities'))
    assert 'technical_identity_id' not in {c['name'] for c in inspector.get_columns('jobs')}
    assert {index['name'] for index in inspector.get_indexes('jobs')} == job_indexes
    command.upgrade(cfg, 'head')
    assert 'scopes' in {c['name'] for c in inspect(engine).get_columns('technical_identities')}
    engine.dispose()


def test_0082_classification_round_trip(tmp_path, monkeypatch):
    db_url = f'sqlite:///{tmp_path / "classification.db"}'
    monkeypatch.setattr(settings, 'database_url', db_url)
    engine = create_engine(db_url, future=True)
    _build_legacy_metadata().create_all(bind=engine)
    cfg = _alembic_config()
    command.stamp(cfg, '0003_job_markdown_versions')
    command.upgrade(cfg, '0081_technical_identity_scopes')
    job_indexes = {index['name'] for index in inspect(engine).get_indexes('jobs')}
    now = '2026-12-01 00:00:00'
    with engine.begin() as conn:
        conn.execute(text(
            'INSERT INTO collections (id, slug, name, email, department, folder, subfolder, visibility, created_at, updated_at)'
            f" VALUES ('c1', 'space', 'Space', '', '', '', '', 'public', '{now}', '{now}')"
        ))
        for job_id, lineage, version in (
            ('a1', 'a1', 1), ('a2', 'a1', 2), ('a3', 'a1', 3), ('gone', 'gone', 1), ('draft', 'draft', 1)
        ):
            conn.execute(text(
                'INSERT INTO jobs (id, original_filename, upload_path, status, lineage_id, document_version, created_at, updated_at)'
                f" VALUES ('{job_id}', 'a.pdf', 'a.pdf', 'FINISHED', '{lineage}', {version}, '{now}', '{now}')"
            ))
        for job_id in ('a1', 'a2', 'gone'):
            conn.execute(text(
                'INSERT INTO document_releases (id, job_id, created_at, updated_at, markdown_snapshot, markdown_sha256, payload, status)'
                f" VALUES ('r-{job_id}', '{job_id}', '{now}', '{now}', '#', 'x', '{{}}', 'sent')"
            ))
        conn.execute(text(
            f"INSERT INTO knowledge_withdrawals (job_id, status, attempts, created_at) VALUES ('gone', 'sent', 1, '{now}')"
        ))
    command.upgrade(cfg, '0082_classification')
    assert {index['name'] for index in inspect(engine).get_indexes('jobs')} == job_indexes
    with engine.begin() as conn:
        # Never derived from the visibility.
        assert conn.execute(text('SELECT classification FROM collections')).scalar_one() == 'internal'
        assert conn.execute(text('SELECT DISTINCT classification FROM jobs')).scalars().all() == [None]
        # The current release of each document that is not withdrawn; a3 is
        # only a draft and does not replace a2.
        assert conn.execute(text('SELECT job_id, attempts FROM knowledge_metadata_updates')).all() == [('a2', 0)]
        conn.execute(text("UPDATE jobs SET classification = 'public' WHERE id = 'a2'"))
    for statement in (
        "UPDATE jobs SET classification = 'secret'", "UPDATE collections SET classification = 'secret'",
        'UPDATE collections SET classification = NULL',
    ):
        with pytest.raises(IntegrityError), engine.begin() as conn:
            conn.execute(text(statement))
    command.downgrade(cfg, '0081_technical_identity_scopes')
    inspector = inspect(engine)
    for table in ('jobs', 'collections'):
        assert 'classification' not in {c['name'] for c in inspector.get_columns(table)}
    assert 'knowledge_metadata_updates' not in inspector.get_table_names()
    assert {index['name'] for index in inspector.get_indexes('jobs')} == job_indexes
    command.upgrade(cfg, 'head')
    assert 'classification' in {c['name'] for c in inspect(engine).get_columns('jobs')}
    engine.dispose()


def test_0083_identity_search_settings_round_trip(tmp_path, monkeypatch):
    db_url = f'sqlite:///{tmp_path / "identity_search_settings.db"}'
    monkeypatch.setattr(settings, 'database_url', db_url)
    engine = create_engine(db_url, future=True)
    _build_legacy_metadata().create_all(bind=engine)
    cfg = _alembic_config()
    command.stamp(cfg, '0003_job_markdown_versions')
    command.upgrade(cfg, '0082_classification')
    # The connection opened above would still see the schema from before.
    engine.dispose()
    indexes = {index['name'] for index in inspect(engine).get_indexes('technical_identities')}
    assert 'ix_technical_identities_token_hash' in indexes
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO technical_identities (id, name, token_hash, token_prefix) VALUES ('t1', 'Agent', 'hash-1', 'wti_abcde')"
        ))
    command.upgrade(cfg, '0083_identity_search_settings')
    assert {index['name'] for index in inspect(engine).get_indexes('technical_identities')} == indexes
    with engine.begin() as conn:
        # An existing identity searches as before, and nothing of it is stored.
        assert conn.execute(text(
            'SELECT search_defaults, rate_limit_per_minute, log_search_questions, scopes FROM technical_identities'
        )).one() == ('{}', None, 0, '["search"]')
        conn.execute(text('UPDATE technical_identities SET rate_limit_per_minute = 6000'))
    for value in (0, 6001):
        with pytest.raises(IntegrityError), engine.begin() as conn:
            conn.execute(text(f'UPDATE technical_identities SET rate_limit_per_minute = {value}'))

    def limit(classification):
        with engine.begin() as conn:
            conn.execute(
                text('UPDATE technical_identities SET search_defaults = :value'),
                {'value': json.dumps({'filters': {'max_classification': classification}})},
            )

    # The previous release would let it find internal documents again.
    limit('public')
    with pytest.raises(RuntimeError, match='max_classification'):
        command.downgrade(cfg, '0082_classification')
    limit('confidential')
    command.downgrade(cfg, '0082_classification')
    inspector = inspect(engine)
    assert {'search_defaults', 'rate_limit_per_minute', 'log_search_questions'}.isdisjoint(
        column['name'] for column in inspector.get_columns('technical_identities')
    )
    assert {index['name'] for index in inspector.get_indexes('technical_identities')} == indexes
    command.upgrade(cfg, 'head')
    assert 'search_defaults' in {c['name'] for c in inspect(engine).get_columns('technical_identities')}
    engine.dispose()


def test_0084_document_tags_round_trip(tmp_path, monkeypatch):
    db_url = f'sqlite:///{tmp_path / "document_tags.db"}'
    monkeypatch.setattr(settings, 'database_url', db_url)
    engine = create_engine(db_url, future=True)
    _build_legacy_metadata().create_all(bind=engine)
    cfg = _alembic_config()
    command.stamp(cfg, '0003_job_markdown_versions')
    command.upgrade(cfg, '0083_identity_search_settings')
    engine.dispose()
    now = '2026-12-01 00:00:00'
    long_tag = 'Lang' + 'x' * 70
    markdowns = {
        # Spelling kept, cut to the column width, duplicates once.
        'a1': f'---\ntitle: A\ntags:\n- Vertrag\n- {long_tag}\n- Vertrag\n- 7\n---\n\nText\n',
        'a2': '---\ntags: vorhanden, Neu\n---\n\nText\n',
        'gone': '---\ntags:\n- weg\n---\n\nText\n',
        # Only the frontmatter counts.
        'draft': '---\ntitle: B\n---\n\ntags: im Text\n',
        'broken': '---\ntags: [unclosed\n---\n\nText\n',
        'bad-date': '---\ntags: [a]\nvalid_from: 2024-13-45\n---\n\nText\n',
        'nested': f"---\ntags: [a]\nx: {'[' * 3000}{']' * 3000}\n---\n\nText\n",
        'a3': None,
        'nul': '---\ntags: ["a\\0b", "c\\uD800d"]\n---\n\nText\n',
        'yaml-tag': '---\ntags: [a]\nx: !!timestamp foo\n---\n\nText\n',
        'renamed': '---\ntags: [vertrag]\n---\n\nText\n',
        'cleared': '---\ntitle: C\n---\n\nText\n',
        'page': '---\ntags: [vertrag]\n---\n\nText\n',
        'stored': None,
    }
    edited = {
        'renamed': {'settings': {'mode': 'accurate'}, 'portal_edit': {'by': 'anna'}},
        'cleared': {'settings': {'mode': 'accurate'}, 'editor': {'version': 1}},
        'page': {'settings': {'mode': 'import'}, 'portal_edit': {'by': 'anna'}},
        'stored': {'settings': {'mode': 'accurate'}, 'portal_edit': {'by': 'anna'}},
    }
    with engine.begin() as conn:
        for job_id, lineage, version in (
            *((job_id, job_id, 1) for job_id in ('nul', 'yaml-tag', *edited)),
            ('a1', 'a1', 1), ('a2', 'a1', 2), ('a3', 'a3', 1), ('gone', 'gone', 1), ('draft', 'draft', 1),
            ('broken', 'broken', 1), ('bad-date', 'bad-date', 1), ('nested', 'nested', 1),
        ):
            conn.execute(
                text(
                    'INSERT INTO jobs (id, original_filename, upload_path, status, lineage_id, document_version,'
                    ' result_markdown, processing_info, created_at, updated_at)'
                    f" VALUES ('{job_id}', 'a.pdf', 'a.pdf', 'FINISHED', '{lineage}', {version}, :markdown, :info, '{now}', '{now}')"
                ),
                {'markdown': markdowns[job_id], 'info': json.dumps(edited.get(job_id))},
            )
        conn.execute(text("INSERT INTO tags (id, name) VALUES ('t-old', 'vorhanden'), ('t-draft', 'entwurf')"))
        for job_id in edited:
            conn.execute(text(f"INSERT INTO job_tags (job_id, tag_id) VALUES ('{job_id}', 't-draft')"))
        conn.execute(text(
            'INSERT INTO document_releases (id, job_id, created_at, updated_at, markdown_snapshot, markdown_sha256, payload, status)'
            f" VALUES ('r-stored', 'stored', '{now}', '{now}', '#', 'x', :payload, 'sent')"
        ), {'payload': json.dumps({'frontmatter': {'tags': ['frist']}})})
        conn.execute(text("INSERT INTO job_tags (job_id, tag_id) VALUES ('a2', 't-old')"))
        for job_id, status in (('a1', 'sent'), ('a2', 'pending'), ('a3', 'sent'), ('gone', 'sent')):
            conn.execute(text(
                'INSERT INTO document_releases (id, job_id, created_at, updated_at, markdown_snapshot, markdown_sha256, payload, status)'
                f" VALUES ('r-{job_id}', '{job_id}', '{now}', '{now}', '#', 'x', '{{}}', '{status}')"
            ))
        conn.execute(text(
            f"INSERT INTO knowledge_withdrawals (job_id, status, attempts, created_at) VALUES ('gone', 'sent', 1, '{now}')"
        ))
        # A delivery already waiting is kept as it is.
        conn.execute(text(
            f"INSERT INTO knowledge_metadata_updates (job_id, requested_at, attempts) VALUES ('a2', '{now}', 3)"
        ))
    command.upgrade(cfg, '0084_document_tags')

    def job_tags() -> dict[str, list[str]]:
        with engine.begin() as conn:
            rows = conn.execute(text(
                'SELECT job_tags.job_id, tags.name FROM job_tags JOIN tags ON tags.id = job_tags.tag_id'
            )).all()
        result: dict[str, list[str]] = {}
        for job_id, name in rows:
            result.setdefault(job_id, []).append(name)
        return {job_id: sorted(names) for job_id, names in result.items()}

    assert job_tags() == {
        'a1': sorted(['Vertrag', long_tag[:64]]),
        'a2': ['Neu', 'vorhanden'],
        'gone': ['weg'],
        'nul': ['ab', 'cd'],
        'renamed': ['vertrag'],
        'page': ['entwurf', 'vertrag'],
        'stored': ['frist'],
    }
    with engine.begin() as conn:
        assert conn.execute(text("SELECT count(*) FROM tags WHERE name = 'vorhanden'")).scalar_one() == 1
        # The current release of each document that is not withdrawn: a2,
        # whose waiting delivery stays as it was; also a3, released, but
        # neither the draft nor a1, replaced by a2.
        assert sorted(conn.execute(text('SELECT job_id, attempts FROM knowledge_metadata_updates')).all()) == [
            ('a2', 3), ('a3', 0), ('stored', 0),
        ]
        assert sorted(conn.execute(text(
            'SELECT job_id FROM knowledge_metadata_updates WHERE next_attempt_at > requested_at'
        )).scalars()) == ['a3', 'stored']
    command.downgrade(cfg, '0083_identity_search_settings')
    assert job_tags()['a1'] == sorted(['Vertrag', long_tag[:64]])
    command.upgrade(cfg, 'head')
    # Running it again adds nothing twice.
    assert job_tags()['a2'] == ['Neu', 'vorhanden']
    engine.dispose()


@pytest.mark.parametrize('columns,managed', [
    ({}, False),
    ({'updated_by_id': 'u1'}, True),
    ({'embedding_provider': 'openai', 'embedding_model': 'e5'}, True),
    ({'rerank_api_key_encrypted': 'x'}, True),
])
def test_0085_retrieval_provider_managed_round_trip(tmp_path, monkeypatch, columns, managed):
    db_url = f'sqlite:///{tmp_path / "retrieval_managed.db"}'
    monkeypatch.setattr(settings, 'database_url', db_url)
    engine = create_engine(db_url, future=True)
    _build_legacy_metadata().create_all(bind=engine)
    cfg = _alembic_config()
    command.stamp(cfg, '0003_job_markdown_versions')
    command.upgrade(cfg, '0084_document_tags')
    engine.dispose()
    values = {'id': 'default', **columns}
    with engine.begin() as conn:
        conn.execute(
            text(f"INSERT INTO retrieval_provider_config ({', '.join(values)}) VALUES ({', '.join(f':{name}' for name in values)})"),
            values,
        )
        conn.execute(text(
            'INSERT INTO users (id, username, email, role, is_active, created_at, updated_at)'
            " VALUES ('u1', 'u1', 'u1@example.com', 'USER', 1, '2026-12-01', '2026-12-01')"
        ))

    command.upgrade(cfg, '0085_retrieval_provider_managed')
    with engine.connect() as conn:
        assert bool(conn.execute(text('SELECT managed FROM retrieval_provider_config')).scalar_one()) is managed
        assert conn.execute(text('SELECT oidc_assignment_pending FROM users')).scalar_one() == 0

    command.downgrade(cfg, '0084_document_tags')
    engine.dispose()
    assert 'managed' not in {c['name'] for c in inspect(engine).get_columns('retrieval_provider_config')}
    assert 'oidc_assignment_pending' not in {c['name'] for c in inspect(engine).get_columns('users')}
    engine.dispose()


def test_0086_removes_answer_excerpts_shared_between_spaces(tmp_path, monkeypatch):
    db_url = f'sqlite:///{tmp_path / "shared_excerpts.db"}'
    monkeypatch.setattr(settings, 'database_url', db_url)
    engine = create_engine(db_url, future=True)
    _build_legacy_metadata().create_all(bind=engine)
    cfg = _alembic_config()
    command.stamp(cfg, '0003_job_markdown_versions')
    command.upgrade(cfg, '0085_retrieval_provider_managed')
    engine.dispose()
    signals = {
        'f1|a': ('col-a', 't-a', {'answer_excerpt': 'geteilt', 'question': 'Q', 'comment': 'C', 'collections': []}),
        'f1|b': ('col-b', None, {'answer_excerpt': 'geteilt', 'collections': []}),
        'f2|a': ('col-a', 't-a', {'answer_excerpt': 'nur A', 'collections': ['a'], 'sources': [{'collection': 'a'}]}),
        'f3|a': ('col-a', 't-a', {'answer_excerpt': 'gesucht', 'collections': ['a', 'gone']}),
        'f4|a': ('col-a', None, {'answer_excerpt': 'zitiert', 'collections': ['a'], 'sources': [{'collection': 'b'}, {}]}),
        'f5|a': ('col-a', 't-a', {'answer_excerpt': 'ohne Bereich', 'collections': ['a'], 'sources': [
            {'source_job_id': 'job-a', 'collection': None}, {'source_job_id': 'job-none', 'collection': None},
        ]}),
        'f6|a': ('col-a', 't-a', {'answer_excerpt': 'auch nur A', 'collections': ['a'], 'sources': [
            {'source_job_id': 'job-a', 'collection': None},
        ]}),
    }
    samples = [
        {'question': 'Q', 'answer_excerpt': excerpt} for excerpt in ('geteilt', 'nur A', 'gesucht', 'verwaist', None, 'ohne Bereich', 'auch nur A')
    ]
    now = '2026-12-01 00:00:00'
    with engine.begin() as conn:
        for slug in ('a', 'b'):
            conn.execute(text(
                'INSERT INTO collections (id, slug, name, description, visibility, folder, subfolder, email, department, created_at, updated_at)'
                f" VALUES ('col-{slug}', '{slug}', '{slug}', '', 'restricted', '', '', '', '', '{now}', '{now}')"
            ))
        for task_id, kind, details in (
            ('t-a', 'answer_feedback', {'counts': {'wrong': 3}, 'samples': samples}), ('t-gap', 'knowledge_gap', {'questions': ['Q']}),
        ):
            conn.execute(text(
                'INSERT INTO review_tasks (id, collection_id, kind, status, title, cluster_key, details, first_seen_at, last_seen_at)'
                f" VALUES ('{task_id}', 'col-a', '{kind}', 'done', 'T', 'k', :details, '{now}', '{now}')"
            ), {'details': json.dumps(details)})
        for key, (collection_id, task_id, payload) in signals.items():
            conn.execute(text(
                'INSERT INTO quality_signals (id, signal_key, kind, collection_id, job_id, task_id, payload)'
                f" VALUES (:key, :key, 'feedback', '{collection_id}', :job_id, :task_id, :payload)"
            ), {'key': key, 'job_id': 'job-a' if payload.get('sources') else None, 'task_id': task_id, 'payload': json.dumps(payload)})
    command.upgrade(cfg, '0086_shared_answer_excerpts')

    def excerpts() -> tuple[dict, list, dict]:
        with engine.begin() as conn:
            payloads = {key: json.loads(payload) for key, payload in conn.execute(text('SELECT id, payload FROM quality_signals'))}
            details = {task_id: json.loads(value) for task_id, value in conn.execute(text('SELECT id, details FROM review_tasks'))}
        assert (payloads['f1|a']['question'], payloads['f1|a']['comment']) == ('Q', 'C')
        assert details['t-a']['counts'] == {'wrong': 3}
        return (
            {key: payload['answer_excerpt'] for key, payload in payloads.items()},
            [sample['answer_excerpt'] for sample in details['t-a']['samples']],
            details['t-gap'],
        )

    expected = (
        {'f1|a': None, 'f1|b': None, 'f2|a': 'nur A', 'f3|a': None, 'f4|a': None, 'f5|a': None, 'f6|a': 'auch nur A'},
        [None, 'nur A', None, None, None, None, 'auch nur A'],
        {'questions': ['Q']},
    )
    assert excerpts() == expected
    command.downgrade(cfg, '0085_retrieval_provider_managed')
    command.upgrade(cfg, 'head')
    assert excerpts() == expected
    engine.dispose()
