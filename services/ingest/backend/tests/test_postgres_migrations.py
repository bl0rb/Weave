"""The whole Alembic chain on real PostgreSQL.

test_migrations.py can only replay the SQLite-compatible revisions:
0001/0002 use PostgreSQL-only DDL. This is the one place the full chain,
as production runs it, is applied from an empty database. Migration tests
of later fixes start from here: `upgrade` to the revision before theirs,
insert synthetic rows, `upgrade head`, assert.

Schema drift: `compare_metadata` with the options alembic/env.py uses
(compare_type) must find nothing -- no documented exception in this
service. Server defaults are not compared (env.py does not either; the
database keeps a few defaults the models leave to the ORM).
"""

import hashlib
import json
import os
import re
from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import CheckConstraint, create_engine, inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import models

pytestmark = pytest.mark.postgres

BACKEND_DIR = Path(__file__).resolve().parent.parent
BEFORE = '0066_collection_chat_only'


def _config() -> Config:
    cfg = Config()
    cfg.set_main_option('script_location', str(BACKEND_DIR / 'alembic'))
    return cfg


def _drift(engine) -> list:
    with engine.connect() as connection:
        context = MigrationContext.configure(connection, opts={'compare_type': True})
        return compare_metadata(context, models.Base.metadata)


def _literals(sql: str) -> set[str]:
    return set(re.findall(r"'([^']*)'", sql))


def _model_checks() -> dict[tuple[str, str], str]:
    return {
        (table.name, constraint.name): str(constraint.sqltext)
        for table in models.Base.metadata.tables.values()
        for constraint in table.constraints
        if isinstance(constraint, CheckConstraint)
    }


def test_upgrade_head_from_empty_database(postgres_url):
    cfg = _config()
    command.upgrade(cfg, 'head')

    engine = create_engine(postgres_url, future=True)
    try:
        with engine.connect() as connection:
            applied = connection.execute(text('SELECT version_num FROM alembic_version')).scalars().all()
        assert applied == [ScriptDirectory.from_config(cfg).get_current_head()]
        assert _drift(engine) == []

        # Alembic does not compare CHECK constraints: every model CHECK must
        # exist under its name with the same allow-list.
        inspector = inspect(engine)
        tables = set(inspector.get_table_names())
        assert not {'openwebui_connections', 'openwebui_pushes'} & tables
        for (table, name), sql in _model_checks().items():
            database = {check['name']: check['sqltext'] for check in inspector.get_check_constraints(table)}
            assert name in database, f'{table}.{name} missing in the database'
            assert _literals(database[name]) == _literals(sql), (table, name)

        # 0067 downgrades and re-applies cleanly.
        command.downgrade(cfg, BEFORE)
        inspector = inspect(engine)
        assert {'openwebui_connections', 'openwebui_pushes'} <= set(inspector.get_table_names())
        assert 'ck_users_role' not in {check['name'] for check in inspector.get_check_constraints('users')}
        assert 'uq_sessions_token_hash' in {uc['name'] for uc in inspector.get_unique_constraints('sessions')}
        command.upgrade(cfg, 'head')
        assert _drift(engine) == []
    finally:
        engine.dispose()


def _scalar(conn, sql: str, **params):
    return conn.execute(text(sql), params).scalar_one()


def _insert(conn, table: str, **values) -> None:
    columns = ', '.join(values)
    conn.execute(text(f'INSERT INTO {table} ({columns}) VALUES ({", ".join(":" + c for c in values)})'), values)


def _seed_before_0043(conn, original: bytes, artifact: bytes) -> None:
    """Rows as an installation below 0043 holds them (DB originals)."""
    now = '2026-01-01T00:00:00+00:00'
    _insert(conn, 'teams', id='t1', name='Legal', created_at=now)
    _insert(conn, 'users', id='u-admin', username='admin', email='a@example.com', role='ADMIN', created_at=now, updated_at=now)
    _insert(conn, 'users', id='u-reader', username='reader', email='r@example.com', role='USER', created_at=now, updated_at=now)
    # role from the old server default 'user' (lower case, unreadable by the ORM)
    _insert(conn, 'users', id='u-legacy', username='legacy', email='l@example.com', created_at=now, updated_at=now)
    _insert(conn, 'user_teams', user_id='u-reader', team_id='t1', role='reader')
    _insert(conn, 'user_teams', user_id='u-admin', team_id='t1', role='member')
    _insert(conn, 'collections', id='c-pub', name='Pub', slug='pub', visibility='public', created_at=now, updated_at=now)
    _insert(conn, 'collections', id='c-res', name='Res', slug='res', visibility='restricted', created_at=now, updated_at=now)
    _insert(conn, 'collection_grants', id='g1', collection_id='c-res', team_id='t1', role='member', created_at=now)
    _insert(conn, 'collection_grants', id='g2', collection_id='c-res', user_id='u-admin', role='owner', created_at=now)
    conn.execute(text(
        "INSERT INTO jobs (id, original_filename, upload_path, upload_content, upload_mime_type, result_markdown, "
        "result_path, status, created_at, updated_at) VALUES "
        "('j1', 'a.pdf', 'inbox/a.pdf', :content, 'application/pdf', '# A', '/data/a.md', 'FINISHED', :now, :now), "
        "('j2', 'b.pdf', 'inbox/b.pdf', NULL, NULL, '# B', NULL, 'FINISHED', :now, :now)"
    ), {'content': original, 'now': now})
    _insert(conn, 'job_artifacts', id='art1', job_id='j1', kind='image', filename='p.png', content_type='image/png',
            content=artifact, size_bytes=len(artifact), sha256=hashlib.sha256(artifact).hexdigest(), created_at=now)
    for bot_id, public in (('b-open', True), ('b-res', False)):
        _insert(conn, 'managed_bots', id=bot_id, name=bot_id, collections='[]', public=public, kind='n8n',
                retrieval_enabled=False, rerank=True, include_uncollected=False)  # retrieval_filters NULL
    _insert(conn, 'bot_grants', id='bg1', bot_id='b-res', team_id='t1', role='user', created_at=now)
    _insert(conn, 'backup_runs', id='br1', kind='EXPORT')  # status: old server default 'queued'
    _insert(conn, 'openwebui_connections', id='ow1', name='OWUI', base_url='https://owui', api_key_encrypted='enc')
    _insert(conn, 'openwebui_pushes', id='op1', connection_id='ow1', connection_name='OWUI', job_id='j1',
            knowledge_id='k', knowledge_name='K')


def _seed_before_0050(conn) -> None:
    """Confluence sources whose old auto-sync template went into a since-
    deleted space (s1) or still exists (s2)."""
    for source_id, auth_type in (('s1', 'PAT_BEARER'), ('s2', 'cloud_basic')):
        conn.execute(text(
            "INSERT INTO import_sources (id, owner_id, name, base_url, auth_type, credential_encrypted, "
            "refresh_enabled, refresh_interval_seconds, created_at, updated_at) "
            "VALUES (:id, 'u-admin', :id, 'https://c', :auth, 'enc', true, 21600, :now, :now)"
        ), {'id': source_id, 'auth': auth_type, 'now': '2026-01-01T00:00:00+00:00'})
    runs = (
        ('r1', 's1', 'DOC', 'c-pub', 'FINISHED', '2026-01-02'),
        ('r2', 's1', 'DOC', 'c-gone', 'FINISHED', '2026-01-03'),  # newest finished, space deleted
        ('r3', 's2', 'OPS', 'c-pub', 'FINISHED', '2026-01-04'),
        ('r4', 's2', 'OPS', 'c-pub', None, '2026-01-05'),  # status: old server default 'pending'
    )
    for run_id, source_id, space, collection_id, status, created in runs:
        values = {'id': run_id, 'source_id': source_id, 'owner_id': 'u-admin', 'scope_type': 'space',
                  'scope_value': space, 'options': json.dumps({'collection_id': collection_id}),
                  'created_at': created, 'updated_at': created}
        if status:
            values['status'] = status
        _insert(conn, 'import_runs', **values)


def _object_bytes(conn, object_id: str) -> bytes:
    chunks = conn.execute(
        text('SELECT data FROM stored_object_chunks WHERE object_id = :id ORDER BY seq'), {'id': object_id}
    ).scalars().all()
    return b''.join(bytes(chunk) for chunk in chunks)


def test_upgrade_keeps_existing_data_and_enforces_constraints(postgres_url):
    cfg = _config()
    engine = create_engine(postgres_url, future=True)
    original = os.urandom(4 * 1024 * 1024 + 123)  # two 4 MiB chunks
    artifact = b'\x89PNG\r\n' + os.urandom(1000)
    tables = ('users', 'teams', 'user_teams', 'collections', 'collection_grants', 'jobs', 'job_artifacts',
              'managed_bots', 'bot_grants', 'backup_runs', 'import_sources', 'import_runs')
    try:
        command.upgrade(cfg, '0042_job_claims')
        with engine.begin() as conn:
            _seed_before_0043(conn, original, artifact)
        command.upgrade(cfg, '0049_oidc_access_group')
        with engine.begin() as conn:
            _seed_before_0050(conn)
            counts = {table: _scalar(conn, f'SELECT COUNT(*) FROM {table}') for table in tables}

        command.upgrade(cfg, 'head')

        with engine.connect() as conn:
            # No row lost, nothing silently rewritten beyond the documented corrections.
            assert {table: _scalar(conn, f'SELECT COUNT(*) FROM {table}') for table in tables} == counts
            # 0043: the DB original and the artifact survive as stored objects.
            job = conn.execute(text("SELECT upload_object_id, result_markdown FROM jobs WHERE id = 'j1'")).one()
            assert job.result_markdown == '# A'
            assert _object_bytes(conn, job.upload_object_id) == original
            meta = conn.execute(text('SELECT sha256, size_bytes, content_type, backend FROM stored_objects WHERE id = :id'),
                                {'id': job.upload_object_id}).one()
            assert tuple(meta) == (hashlib.sha256(original).hexdigest(), len(original), 'application/pdf', 'db')
            assert _scalar(conn, "SELECT upload_object_id FROM jobs WHERE id = 'j2'") is None
            art_object = _scalar(conn, "SELECT object_id FROM job_artifacts WHERE id = 'art1'")
            assert _object_bytes(conn, art_object) == artifact
            # 0067: only the other spelling of the same Enum member is rewritten.
            assert dict(conn.execute(text('SELECT id, role FROM users')).all()) == {
                'u-admin': 'ADMIN', 'u-reader': 'USER', 'u-legacy': 'USER'}
            assert dict(conn.execute(text('SELECT id, auth_type FROM import_sources')).all()) == {
                's1': 'PAT_BEARER', 's2': 'CLOUD_BASIC'}
            assert _scalar(conn, "SELECT status FROM import_runs WHERE id = 'r4'") == 'PENDING'
            assert _scalar(conn, "SELECT status FROM backup_runs WHERE id = 'br1'") == 'QUEUED'
            assert sorted(conn.execute(text('SELECT user_id, role FROM user_teams')).all()) == [
                ('u-admin', 'member'), ('u-reader', 'reader')]
            assert sorted(conn.execute(text('SELECT id, role FROM collection_grants')).all()) == [
                ('g1', 'member'), ('g2', 'owner')]
            assert dict(conn.execute(text('SELECT id, visibility FROM collections')).all()) == {
                'c-pub': 'public', 'c-res': 'restricted'}
            bots = {row.id: row for row in conn.execute(text('SELECT * FROM managed_bots'))}
            assert bots['b-res'].retrieval_filters == {} and bots['b-res'].include_uncollected is False
            assert (bots['b-open'].public, bots['b-res'].public) == (True, False)
            # 0050: s1's schedule belonged to the deleted space -- nothing inherits it.
            syncs = {(row.source_id, row.collection_id): row for row in conn.execute(text('SELECT * FROM import_syncs'))}
            assert set(syncs) == {('s1', 'c-pub'), ('s2', 'c-pub')}
            assert not syncs[('s1', 'c-pub')].enabled and syncs[('s1', 'c-pub')].interval_seconds is None
            assert syncs[('s2', 'c-pub')].enabled and syncs[('s2', 'c-pub')].interval_seconds == 21600
            assert not {'openwebui_connections', 'openwebui_pushes'} & set(inspect(conn).get_table_names())

        # The ORM reads every migrated row (an unreadable enum spelling raises LookupError).
        with Session(engine) as session:
            assert {user.role for user in session.scalars(select(models.User))} == {
                models.UserRole.ADMIN, models.UserRole.USER}
            assert len(session.scalars(select(models.ImportRun)).all()) == 4
            assert session.get(models.BackupRun, 'br1').status == models.BackupRunStatus.QUEUED
            assert session.get(models.ImportSource, 's2').auth_type == models.ImportAuthType.CLOUD_BASIC

        # The database itself now rejects what the models forbid.
        violations = [
            "UPDATE users SET role = 'admin' WHERE id = 'u-admin'",
            "UPDATE user_teams SET role = 'Reader' WHERE user_id = 'u-reader'",
            "UPDATE collection_grants SET role = 'admin' WHERE id = 'g1'",
            "UPDATE bot_grants SET role = 'admin' WHERE id = 'bg1'",
            "UPDATE collections SET visibility = 'internal' WHERE id = 'c-pub'",
            "UPDATE import_sources SET auth_type = 'pat_bearer' WHERE id = 's1'",
            "UPDATE import_runs SET status = 'done' WHERE id = 'r1'",
            "UPDATE backup_runs SET kind = 'export' WHERE id = 'br1'",
            "UPDATE backup_runs SET status = 'queued' WHERE id = 'br1'",
            "INSERT INTO reingest_runs (id, status) VALUES ('rr1', 'running')",
            "UPDATE managed_bots SET kind = NULL WHERE id = 'b-open'",
            "UPDATE managed_bots SET retrieval_filters = NULL WHERE id = 'b-open'",
            "UPDATE import_syncs SET created_at = NULL",
        ]
        for statement in violations:
            with pytest.raises(IntegrityError):
                with engine.begin() as conn:
                    conn.execute(text(statement))
        # Server defaults now satisfy the allow-lists.
        with engine.begin() as conn:
            _insert(conn, 'reingest_runs', id='rr2')
            _insert(conn, 'backup_runs', id='br2', kind='IMPORT')
            assert _scalar(conn, "SELECT status FROM reingest_runs WHERE id = 'rr2'") == 'RUNNING'
            assert _scalar(conn, "SELECT status FROM backup_runs WHERE id = 'br2'") == 'QUEUED'
            _insert(conn, 'managed_bots', id='b-new', name='new', collections='[]')
            bot = conn.execute(text("SELECT kind, retrieval_filters, rerank FROM managed_bots WHERE id = 'b-new'")).one()
            assert tuple(bot) == ('n8n', {}, True)
    finally:
        engine.dispose()


def test_upgrade_aborts_on_rows_it_cannot_correct(postgres_url):
    cfg = _config()
    engine = create_engine(postgres_url, future=True)
    now = '2026-01-01T00:00:00+00:00'
    try:
        command.upgrade(cfg, BEFORE)
        with engine.begin() as conn:
            _insert(conn, 'teams', id='t1', name='Legal', created_at=now)
            _insert(conn, 'users', id='u1', username='a', email='a@example.com', role='superuser', created_at=now, updated_at=now)
            _insert(conn, 'users', id='u2', username='b', email='b@example.com', role='admin', created_at=now, updated_at=now)
            _insert(conn, 'user_teams', user_id='u2', team_id='t1', role='Reader')
            _insert(conn, 'managed_bots', id='b1', name='b1', collections='[]')  # kind & co. NULL

        with pytest.raises(RuntimeError) as excinfo:
            command.upgrade(cfg, 'head')
        message = str(excinfo.value)
        for column in ('users.role', 'user_teams.role', 'managed_bots.kind', 'managed_bots.rerank'):
            assert column in message
        assert "'superuser'" in message and "'Reader'" in message

        # Nothing changed: same revision, rows untouched (not even the
        # correctable 'admin'), the dropped tables still there.
        with engine.connect() as conn:
            assert _scalar(conn, 'SELECT version_num FROM alembic_version') == BEFORE
            assert dict(conn.execute(text('SELECT id, role FROM users')).all()) == {'u1': 'superuser', 'u2': 'admin'}
            assert _scalar(conn, 'SELECT role FROM user_teams') == 'Reader'
            assert 'openwebui_connections' in inspect(conn).get_table_names()

        with engine.begin() as conn:
            conn.execute(text("UPDATE users SET role = 'USER' WHERE id = 'u1'"))
            conn.execute(text("UPDATE user_teams SET role = 'reader'"))
            conn.execute(text(
                "UPDATE managed_bots SET kind = 'n8n', retrieval_enabled = false, rerank = true, include_uncollected = false"
            ))
        command.upgrade(cfg, 'head')
        with engine.connect() as conn:
            assert dict(conn.execute(text('SELECT id, role FROM users')).all()) == {'u1': 'USER', 'u2': 'ADMIN'}
    finally:
        engine.dispose()


# --- 0068_job_lineage ----------------------------------------------------

LINEAGE_BEFORE = '0067_integrity_constraints'


def _job_row(conn, job_id: str, previous: str | None = None, version: int = 1) -> None:
    now = '2026-01-01T00:00:00+00:00'
    _insert(conn, 'jobs', id=job_id, original_filename=f'{job_id}.pdf', upload_path=f'in/{job_id}.pdf',
            status='FINISHED', previous_job_id=previous, document_version=version, created_at=now, updated_at=now)


def test_job_lineage_backfill_keeps_rows_and_enforces_one_head(postgres_url):
    cfg = _config()
    engine = create_engine(postgres_url, future=True)
    try:
        command.upgrade(cfg, LINEAGE_BEFORE)
        with engine.begin() as conn:
            _job_row(conn, 'a1')
            _job_row(conn, 'a2', 'a1', 2)
            _job_row(conn, 'a3', 'a2', 3)
            _job_row(conn, 'solo')
        command.upgrade(cfg, 'head')
        with engine.connect() as conn:
            rows = dict(conn.execute(text('SELECT id, lineage_id FROM jobs')).all())
            files = set(conn.execute(text('SELECT original_filename FROM jobs')).scalars())
        assert rows == {'a1': 'a1', 'a2': 'a1', 'a3': 'a1', 'solo': 'solo'}
        assert files == {'a1.pdf', 'a2.pdf', 'a3.pdf', 'solo.pdf'}

        # A second version 3 of lineage a1 would be a second head.
        with pytest.raises(IntegrityError):
            with engine.begin() as conn:
                _insert(conn, 'jobs', id='a3b', original_filename='x', upload_path='x', status='FINISHED',
                        previous_job_id='a2', document_version=3, lineage_id='a1',
                        created_at='2026-01-01', updated_at='2026-01-01')
        # Deleting an old version (previous_job_id SET NULL) keeps the identity.
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM jobs WHERE id = 'a1'"))
            assert _scalar(conn, "SELECT lineage_id FROM jobs WHERE id = 'a2'") == 'a1'
    finally:
        engine.dispose()


@pytest.mark.parametrize('case', ['fork', 'cycle'])
def test_job_lineage_aborts_on_ambiguous_chains_without_change(postgres_url, case):
    cfg = _config()
    engine = create_engine(postgres_url, future=True)
    try:
        command.upgrade(cfg, LINEAGE_BEFORE)
        with engine.begin() as conn:
            if case == 'fork':
                _job_row(conn, 'f1')
                _job_row(conn, 'f2', 'f1', 2)
                _job_row(conn, 'f2b', 'f1', 2)
            else:
                _job_row(conn, 'c1', version=1)
                _job_row(conn, 'c2', 'c1', 2)
                conn.execute(text("UPDATE jobs SET previous_job_id = 'c2' WHERE id = 'c1'"))
        with pytest.raises(RuntimeError, match='lineage is ambiguous.*Nothing was changed.*section 6.3'):
            command.upgrade(cfg, 'head')
        with engine.connect() as conn:
            assert _scalar(conn, 'SELECT version_num FROM alembic_version') == LINEAGE_BEFORE
        assert 'lineage_id' not in {column['name'] for column in inspect(engine).get_columns('jobs')}
    finally:
        engine.dispose()


# --- 0070_keda_status_grant ----------------------------------------------------

def test_keda_role_reads_only_the_job_status_column(postgres_url):
    """The KEDA scaler role may run its count query and
    read nothing else -- no other column of jobs, no other table, no write."""
    engine = create_engine(postgres_url, future=True)
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql(
                "DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'weave_keda_ro') "
                "THEN CREATE ROLE weave_keda_ro NOLOGIN; END IF; END $$"
            )
        command.upgrade(_config(), 'head')
        with engine.connect() as conn:
            # By oid: the planner may evaluate the privilege function before
            # the schema filter, and a name lookup fails on catalog tables.
            tables = conn.execute(text(
                "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace"
                " WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p', 'v', 'm')"
                " AND has_table_privilege('weave_keda_ro', c.oid,"
                " 'SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER')"
            )).scalars().all()
            columns = conn.execute(text(
                "SELECT c.relname || '.' || a.attname FROM pg_attribute a"
                " JOIN pg_class c ON c.oid = a.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace"
                " WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p') AND a.attnum > 0 AND NOT a.attisdropped"
                " AND has_column_privilege('weave_keda_ro', c.oid, a.attnum, 'SELECT, INSERT, UPDATE, REFERENCES')"
            )).scalars().all()
        assert tables == []
        assert columns == ['jobs.status']
        # The query of templates/keda-scaledobject.yaml runs as that role.
        with engine.begin() as conn:
            conn.exec_driver_sql('SET LOCAL ROLE weave_keda_ro')
            assert _scalar(conn, "SELECT count(*) FROM jobs WHERE status = 'RUNNING'") == 0
    finally:
        engine.dispose()
