"""Verifies the 0001_init migration's upgrade/downgrade round-trip on
SQLite. Only one migration exists so far, so `alembic upgrade head` from
empty just works with no pre-existing-schema scaffolding needed (same
reasoning as Weave-Knowledge's own tests/test_migrations.py).
"""

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect

from app.core.config import settings

BACKEND_DIR = Path(__file__).resolve().parent.parent


def _alembic_config() -> Config:
    # Built programmatically (not Config('alembic.ini')) so it doesn't
    # depend on the process cwd -- alembic.ini's `script_location = alembic`
    # is only correct relative to the backend/ directory, and tests may run
    # from the repo root.
    cfg = Config()
    cfg.set_main_option('script_location', str(BACKEND_DIR / 'alembic'))
    return cfg


def test_0001_init_migration_upgrade_downgrade_round_trip(tmp_path, monkeypatch):
    db_path = tmp_path / 'migration_scratch.db'
    db_url = f'sqlite:///{db_path}'
    monkeypatch.setattr(settings, 'database_url', db_url)

    cfg = _alembic_config()

    command.upgrade(cfg, 'head')

    engine = create_engine(db_url, future=True)
    insp = inspect(engine)
    tables = set(insp.get_table_names())
    for expected in ('users', 'api_tokens', 'conversations', 'messages'):
        assert expected in tables, f'{expected} missing after upgrade'

    user_columns = {c['name'] for c in insp.get_columns('users')}
    assert {'id', 'username', 'team', 'disabled', 'is_admin', 'created_at'} <= user_columns

    token_columns = {c['name'] for c in insp.get_columns('api_tokens')}
    assert {'id', 'user_id', 'token_sha256', 'label', 'created_at', 'expires_at', 'last_used_at'} <= token_columns

    conversation_columns = {c['name'] for c in insp.get_columns('conversations')}
    assert {'id', 'user_id', 'bot_id', 'title', 'created_at', 'updated_at'} <= conversation_columns

    message_columns = {c['name'] for c in insp.get_columns('messages')}
    assert {'id', 'conversation_id', 'role', 'content', 'sources', 'trace', 'created_at'} <= message_columns

    token_fks = insp.get_foreign_keys('api_tokens')
    assert any(
        fk['referred_table'] == 'users' and fk['constrained_columns'] == ['user_id'] for fk in token_fks
    ), token_fks

    message_fks = insp.get_foreign_keys('messages')
    assert any(
        fk['referred_table'] == 'conversations' and fk['constrained_columns'] == ['conversation_id']
        for fk in message_fks
    ), message_fks

    # --- downgrade: everything should disappear ---
    command.downgrade(cfg, 'base')
    insp = inspect(engine)
    tables = set(insp.get_table_names())
    for removed in ('users', 'api_tokens', 'conversations', 'messages'):
        assert removed not in tables, f'{removed} still present after downgrade'

    # --- re-upgrade: should cleanly re-apply from empty ---
    command.upgrade(cfg, 'head')
    insp = inspect(engine)
    tables = set(insp.get_table_names())
    for expected in ('users', 'api_tokens', 'conversations', 'messages'):
        assert expected in tables


def test_0003_oidc_sessions_migration_upgrade_downgrade_round_trip(tmp_path, monkeypatch):
    """Verifies 0003_oidc_sessions (users.oidc_subject + the new `sessions`
    table, app/api/auth.py's OIDC login) on top of an already-upgraded
    0001/0002 schema -- same round-trip discipline as
    test_0001_init_migration_upgrade_downgrade_round_trip above, just
    starting from `0002_add_users_is_admin` instead of empty."""
    db_path = tmp_path / 'migration_scratch_oidc.db'
    db_url = f'sqlite:///{db_path}'
    monkeypatch.setattr(settings, 'database_url', db_url)

    cfg = _alembic_config()
    command.upgrade(cfg, '0002_add_users_is_admin')

    command.upgrade(cfg, 'head')

    engine = create_engine(db_url, future=True)
    insp = inspect(engine)
    assert 'sessions' in insp.get_table_names()

    user_columns = {c['name'] for c in insp.get_columns('users')}
    assert 'oidc_subject' in user_columns

    session_columns = {c['name'] for c in insp.get_columns('sessions')}
    assert {'id', 'user_id', 'token_hash', 'created_at', 'expires_at'} <= session_columns

    session_fks = insp.get_foreign_keys('sessions')
    assert any(
        fk['referred_table'] == 'users' and fk['constrained_columns'] == ['user_id'] for fk in session_fks
    ), session_fks

    unique_constraints = {c['column_names'][0] for c in insp.get_unique_constraints('sessions')}
    unique_indexes = {idx['column_names'][0] for idx in insp.get_indexes('sessions') if idx['unique']}
    assert 'token_hash' in unique_constraints or 'token_hash' in unique_indexes

    # --- downgrade back to 0002: the OIDC additions disappear, the
    # original schema survives untouched ---
    command.downgrade(cfg, '0002_add_users_is_admin')
    insp = inspect(engine)
    assert 'sessions' not in insp.get_table_names()
    user_columns = {c['name'] for c in insp.get_columns('users')}
    assert 'oidc_subject' not in user_columns
    assert 'is_admin' in user_columns  # 0002's own column survives the downgrade

    # --- re-upgrade: should cleanly re-apply from 0002 ---
    command.upgrade(cfg, 'head')
    insp = inspect(engine)
    assert 'sessions' in insp.get_table_names()


def test_0004_session_exchange_codes_migration_upgrade_downgrade_round_trip(tmp_path, monkeypatch):
    """Verifies 0004_session_exchange_codes (the cross-origin OIDC
    post-login handoff's one-time-code table, app/api/auth.py's
    `SessionExchangeCode`) on top of an already-upgraded 0003 schema --
    same round-trip discipline as the 0001/0003 tests above."""
    db_path = tmp_path / 'migration_scratch_session_exchange.db'
    db_url = f'sqlite:///{db_path}'
    monkeypatch.setattr(settings, 'database_url', db_url)

    cfg = _alembic_config()
    command.upgrade(cfg, '0003_oidc_sessions')

    command.upgrade(cfg, 'head')

    engine = create_engine(db_url, future=True)
    insp = inspect(engine)
    assert 'session_exchange_codes' in insp.get_table_names()

    columns = {c['name'] for c in insp.get_columns('session_exchange_codes')}
    assert {'id', 'user_id', 'code_hash', 'created_at', 'expires_at', 'used_at'} <= columns

    fks = insp.get_foreign_keys('session_exchange_codes')
    assert any(
        fk['referred_table'] == 'users' and fk['constrained_columns'] == ['user_id'] for fk in fks
    ), fks

    unique_constraints = {c['column_names'][0] for c in insp.get_unique_constraints('session_exchange_codes')}
    unique_indexes = {
        idx['column_names'][0] for idx in insp.get_indexes('session_exchange_codes') if idx['unique']
    }
    assert 'code_hash' in unique_constraints or 'code_hash' in unique_indexes

    # --- downgrade back to 0003: only this migration's own table
    # disappears, the rest of the schema survives untouched ---
    command.downgrade(cfg, '0003_oidc_sessions')
    insp = inspect(engine)
    assert 'session_exchange_codes' not in insp.get_table_names()
    assert 'sessions' in insp.get_table_names()  # 0003's own table survives the downgrade

    # --- re-upgrade: should cleanly re-apply from 0003 ---
    command.upgrade(cfg, 'head')
    insp = inspect(engine)
    assert 'session_exchange_codes' in insp.get_table_names()


def test_0006_user_locale_migration_upgrade_downgrade_round_trip(tmp_path, monkeypatch):
    """Verifies 0006_user_locale (users.locale, the per-user UI language
    preference) on top of an already-upgraded 0005 schema -- same
    round-trip discipline as the 0003/0004 tests above."""
    db_path = tmp_path / 'migration_scratch_user_locale.db'
    db_url = f'sqlite:///{db_path}'
    monkeypatch.setattr(settings, 'database_url', db_url)

    cfg = _alembic_config()
    command.upgrade(cfg, '0005_user_teams')

    command.upgrade(cfg, 'head')

    engine = create_engine(db_url, future=True)
    insp = inspect(engine)
    user_columns = {c['name']: c for c in insp.get_columns('users')}
    assert 'locale' in user_columns
    assert user_columns['locale']['nullable'] is True

    # --- downgrade back to 0005: only this migration's own column
    # disappears, the rest of the schema survives untouched ---
    command.downgrade(cfg, '0005_user_teams')
    insp = inspect(engine)
    user_columns = {c['name'] for c in insp.get_columns('users')}
    assert 'locale' not in user_columns
    assert 'teams' in user_columns  # 0005's own column survives the downgrade

    # --- re-upgrade: should cleanly re-apply from 0005 ---
    command.upgrade(cfg, 'head')
    insp = inspect(engine)
    user_columns = {c['name'] for c in insp.get_columns('users')}
    assert 'locale' in user_columns


def test_0009_message_feedback_migration_upgrade_downgrade_round_trip(tmp_path, monkeypatch):
    """Verifies 0009_message_feedback (`message_feedback` + the
    `quality_signal_outbox`, app/api/feedback.py and
    app/services/quality_signals.py) on top of an already-upgraded 0008
    schema -- same round-trip discipline as the tests above."""
    db_path = tmp_path / 'migration_scratch_message_feedback.db'
    db_url = f'sqlite:///{db_path}'
    monkeypatch.setattr(settings, 'database_url', db_url)

    cfg = _alembic_config()
    command.upgrade(cfg, '0008_exchange_code_challenge')

    command.upgrade(cfg, 'head')

    engine = create_engine(db_url, future=True)
    insp = inspect(engine)
    tables = set(insp.get_table_names())
    assert {'message_feedback', 'quality_signal_outbox'} <= tables

    feedback_columns = {c['name']: c for c in insp.get_columns('message_feedback')}
    assert {'id', 'message_id', 'user_id', 'rating', 'comment', 'created_at', 'updated_at'} <= set(feedback_columns)
    assert feedback_columns['comment']['nullable'] is True
    assert feedback_columns['rating']['nullable'] is False

    feedback_fks = insp.get_foreign_keys('message_feedback')
    assert any(
        fk['referred_table'] == 'messages'
        and fk['constrained_columns'] == ['message_id']
        and fk['options'].get('ondelete') == 'CASCADE'
        for fk in feedback_fks
    ), feedback_fks
    assert any(
        fk['referred_table'] == 'users'
        and fk['constrained_columns'] == ['user_id']
        and fk['options'].get('ondelete') == 'CASCADE'
        for fk in feedback_fks
    ), feedback_fks
    unique_sets = [set(c['column_names']) for c in insp.get_unique_constraints('message_feedback')]
    assert {'message_id', 'user_id'} in unique_sets

    outbox_columns = {c['name']: c for c in insp.get_columns('quality_signal_outbox')}
    assert {
        'id', 'signal_key', 'payload', 'created_at', 'forwarded_at', 'attempts', 'last_error'
    } <= set(outbox_columns)
    assert outbox_columns['forwarded_at']['nullable'] is True
    assert outbox_columns['attempts']['nullable'] is False
    unique_indexes = {
        idx['column_names'][0] for idx in insp.get_indexes('quality_signal_outbox') if idx['unique']
    }
    assert 'signal_key' in unique_indexes

    # --- downgrade back to 0008: only this migration's own tables
    # disappear, the rest of the schema survives untouched ---
    command.downgrade(cfg, '0008_exchange_code_challenge')
    insp = inspect(engine)
    tables = set(insp.get_table_names())
    assert 'message_feedback' not in tables
    assert 'quality_signal_outbox' not in tables
    assert {'messages', 'users', 'rate_limit_windows'} <= tables
    assert 'code_challenge' in {c['name'] for c in insp.get_columns('session_exchange_codes')}

    # --- re-upgrade: should cleanly re-apply from 0008 ---
    command.upgrade(cfg, 'head')
    insp = inspect(engine)
    assert {'message_feedback', 'quality_signal_outbox'} <= set(insp.get_table_names())


def test_migration_history_has_a_single_head():
    from alembic.script import ScriptDirectory

    cfg = _alembic_config()
    heads = ScriptDirectory.from_config(cfg).get_heads()
    assert len(heads) == 1, f'alembic history has diverged into {len(heads)} heads: {heads}'


def test_migration_revision_ids_fit_alembic_version_column():
    """alembic_version.version_num is a VARCHAR(32) in Postgres; sqlite
    doesn't enforce that, so an over-long revision id would pass every test
    here and only blow up against a real Postgres deployment."""
    from alembic.script import ScriptDirectory

    cfg = _alembic_config()
    too_long = [rev.revision for rev in ScriptDirectory.from_config(cfg).walk_revisions() if len(rev.revision) > 32]
    assert not too_long, f'revision ids exceed alembic_version VARCHAR(32): {too_long}'


def test_0011_technical_principals_migration_upgrade_downgrade_round_trip(tmp_path, monkeypatch):
    """Verifies 0011_technical_principals (users.kind): every existing row is
    a person, and a technical identity's row survives a downgrade and a new
    upgrade as one."""
    import uuid

    from sqlalchemy import text

    db_url = f'sqlite:///{tmp_path / "migration_scratch_technical.db"}'
    monkeypatch.setattr(settings, 'database_url', db_url)
    cfg = _alembic_config()
    engine = create_engine(db_url, future=True)
    person, impostor, identity = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()

    def insert(user_id, username, **extra):
        values = {'id': user_id.hex, 'username': username, **extra}
        columns = ', '.join(values)
        with engine.begin() as connection:
            connection.execute(
                text(
                    f'INSERT INTO users ({columns}, disabled, is_admin, created_at) '
                    f"VALUES ({', '.join(':' + c for c in values)}, 0, 0, '2026-01-01')"
                ),
                values,
            )

    def kinds():
        with engine.connect() as connection:
            return dict(connection.execute(text('SELECT id, kind FROM users')).all())

    command.upgrade(cfg, '0010_chat_channel_identity')
    insert(person, 'alice')
    insert(impostor, 'technical:nobody')

    command.upgrade(cfg, 'head')
    column = {c['name']: c for c in inspect(engine).get_columns('users')}['kind']
    assert column['nullable'] is False
    assert kinds() == {person.hex: 'user', impostor.hex: 'user'}
    insert(identity, f'technical:{identity}', kind='technical')

    command.downgrade(cfg, '0010_chat_channel_identity')
    assert 'kind' not in {c['name'] for c in inspect(engine).get_columns('users')}

    command.upgrade(cfg, 'head')
    assert kinds() == {person.hex: 'user', impostor.hex: 'user', identity.hex: 'technical'}


def test_chain_can_be_exported_as_sql(monkeypatch, capsys):
    """`alembic upgrade head --sql`, for operators who hand the SQL to a DBA:
    no migration may depend on reading rows."""
    monkeypatch.setattr(settings, 'database_url', 'postgresql+psycopg://weave:weave@localhost/weave_api')
    command.upgrade(_alembic_config(), 'head', sql=True)
    assert 'ALTER TABLE users ADD COLUMN kind' in capsys.readouterr().out


def test_0013_quality_event_export_migration_upgrade_downgrade_round_trip(tmp_path, monkeypatch):
    import uuid

    from sqlalchemy import text
    from sqlalchemy.exc import IntegrityError

    db_url = f'sqlite:///{tmp_path / "migration_scratch_quality_export.db"}'
    monkeypatch.setattr(settings, 'database_url', db_url)
    cfg = _alembic_config()
    engine = create_engine(db_url, future=True)
    user_id, conversation_id = uuid.uuid4(), uuid.uuid4()

    command.upgrade(cfg, '0012_search_statistics')
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO users (id, username, disabled, is_admin, created_at, kind) "
                "VALUES (:id, 'alice', 0, 0, '2026-01-01', 'user')"
            ),
            {'id': user_id.hex},
        )
        connection.execute(
            text(
                "INSERT INTO conversations (id, user_id, bot_id, created_at, updated_at, chat_channel) "
                "VALUES (:id, :user_id, 'hr-bot', '2026-01-01', '2026-01-01', 1)"
            ),
            {'id': conversation_id.hex, 'user_id': user_id.hex},
        )
        connection.execute(
            text(
                "INSERT INTO messages (conversation_id, role, content, created_at) "
                "VALUES (:conversation_id, 'ASSISTANT', 'Alt', '2026-01-01')"
            ),
            {'conversation_id': conversation_id.hex},
        )

    command.upgrade(cfg, 'head')
    insp = inspect(engine)
    message_columns = {c['name']: c for c in insp.get_columns('messages')}
    assert message_columns['answer_id']['nullable'] is True
    assert message_columns['feedback_revision']['nullable'] is False
    assert message_columns['quality_exported_at']['nullable'] is True
    assert any(
        idx['column_names'] == ['answer_id'] and idx['unique'] for idx in insp.get_indexes('messages')
    ), insp.get_indexes('messages')
    with engine.connect() as connection:
        assert connection.execute(
            text('SELECT answer_id, feedback_revision, quality_exported_at FROM messages')
        ).all() == [(None, 0, None)]

    outbox_columns = {c['name']: c for c in insp.get_columns('quality_event_outbox')}
    assert {
        'event_id', 'answer_id', 'event_name', 'payload', 'status', 'attempts', 'next_attempt_at', 'last_error',
        'created_at', 'delivered_at',
    } == set(outbox_columns)
    assert outbox_columns['delivered_at']['nullable'] is True
    assert outbox_columns['next_attempt_at']['nullable'] is False
    assert insp.get_pk_constraint('quality_event_outbox')['constrained_columns'] == ['event_id']
    assert insp.get_foreign_keys('quality_event_outbox') == []
    assert {
        tuple(idx['column_names']) for idx in insp.get_indexes('quality_event_outbox')
    } >= {('answer_id',), ('status', 'next_attempt_at')}

    answer_id = uuid.uuid4().hex
    with engine.begin() as connection:
        connection.execute(text('UPDATE messages SET answer_id = :answer_id'), {'answer_id': answer_id})
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO messages (conversation_id, role, content, created_at, answer_id) "
                "VALUES (:conversation_id, 'ASSISTANT', 'Neu', '2026-01-02', :answer_id)"
            ),
            {'conversation_id': conversation_id.hex, 'answer_id': uuid.uuid4().hex},
        )
    try:
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO messages (conversation_id, role, content, created_at, answer_id) "
                    "VALUES (:conversation_id, 'ASSISTANT', 'Doppelt', '2026-01-03', :answer_id)"
                ),
                {'conversation_id': conversation_id.hex, 'answer_id': answer_id},
            )
    except IntegrityError:
        pass
    else:
        raise AssertionError('messages.answer_id must be unique')

    command.downgrade(cfg, '0012_search_statistics')
    insp = inspect(engine)
    assert 'quality_event_outbox' not in insp.get_table_names()
    assert not {'answer_id', 'feedback_revision', 'quality_exported_at'} & {
        c['name'] for c in insp.get_columns('messages')
    }
    with engine.connect() as connection:
        assert connection.execute(text('SELECT count(*) FROM messages')).scalar() == 2

    command.upgrade(cfg, 'head')
    assert 'quality_event_outbox' in inspect(engine).get_table_names()


def test_0014_benchmark_markers_migration_upgrade_downgrade_round_trip(tmp_path, monkeypatch):
    import uuid

    from sqlalchemy import text

    db_url = f'sqlite:///{tmp_path / "migration_scratch_benchmark.db"}'
    monkeypatch.setattr(settings, 'database_url', db_url)
    cfg = _alembic_config()
    engine = create_engine(db_url, future=True)
    user_id, conversation_id, answer_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()

    command.upgrade(cfg, '0013_quality_event_export')
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO users (id, username, disabled, is_admin, created_at, kind) "
                "VALUES (:id, 'alice', 0, 0, '2026-01-01', 'user')"
            ),
            {'id': user_id.hex},
        )
        connection.execute(
            text(
                "INSERT INTO conversations (id, user_id, bot_id, created_at, updated_at, chat_channel) "
                "VALUES (:id, :user_id, 'hr-bot', '2026-01-01', '2026-01-01', 1)"
            ),
            {'id': conversation_id.hex, 'user_id': user_id.hex},
        )
        connection.execute(
            text(
                "INSERT INTO messages (conversation_id, role, content, created_at, answer_id, feedback_revision) "
                "VALUES (:conversation_id, 'ASSISTANT', 'Alt', '2026-01-01', :answer_id, 2)"
            ),
            {'conversation_id': conversation_id.hex, 'answer_id': answer_id.hex},
        )

    command.upgrade(cfg, '0014_benchmark_markers')
    columns = {c['name']: c for c in inspect(engine).get_columns('messages')}
    for name in ('benchmark_run_id', 'benchmark_query_id'):
        assert columns[name]['nullable'] is True
        assert columns[name]['type'].length == 200
    with engine.begin() as connection:
        assert connection.execute(
            text('SELECT answer_id, feedback_revision, benchmark_run_id, benchmark_query_id FROM messages')
        ).all() == [(answer_id.hex, 2, None, None)]
        connection.execute(text("UPDATE messages SET benchmark_run_id = 'run-1', benchmark_query_id = 'q:1'"))

    command.downgrade(cfg, '0013_quality_event_export')
    columns = {c['name'] for c in inspect(engine).get_columns('messages')}
    assert not {'benchmark_run_id', 'benchmark_query_id'} & columns
    assert {'answer_id', 'feedback_revision', 'quality_exported_at'} <= columns
    with engine.connect() as connection:
        assert connection.execute(text('SELECT answer_id, feedback_revision FROM messages')).all() == [
            (answer_id.hex, 2)
        ]
    assert any(idx['column_names'] == ['answer_id'] and idx['unique'] for idx in inspect(engine).get_indexes('messages'))

    command.upgrade(cfg, 'head')
    with engine.connect() as connection:
        assert connection.execute(text('SELECT benchmark_run_id, benchmark_query_id FROM messages')).all() == [
            (None, None)
        ]


def test_0015_quality_export_identity_migration_upgrade_downgrade_round_trip(tmp_path, monkeypatch):
    db_url = f'sqlite:///{tmp_path / "migration_scratch_identity.db"}'
    monkeypatch.setattr(settings, 'database_url', db_url)
    cfg = _alembic_config()
    engine = create_engine(db_url, future=True)
    added = {'quality_export_tenant_id', 'quality_export_installation_id'}

    command.upgrade(cfg, '0014_benchmark_markers')
    before = {c['name'] for c in inspect(engine).get_columns('messages')}
    command.upgrade(cfg, '0015_quality_export_identity')
    columns = {c['name']: c for c in inspect(engine).get_columns('messages')}
    assert set(columns) == before | added
    for name in added:
        assert columns[name]['nullable'] is True
        assert columns[name]['type'].length == 200

    command.downgrade(cfg, '0014_benchmark_markers')
    assert {c['name'] for c in inspect(engine).get_columns('messages')} == before
    command.upgrade(cfg, 'head')
    assert added <= {c['name'] for c in inspect(engine).get_columns('messages')}
