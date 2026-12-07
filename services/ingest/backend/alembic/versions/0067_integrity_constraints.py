"""Data integrity: enum/role CHECK constraints, NOT NULL as modelled, schema
drift with the models closed, Open WebUI leftovers dropped

Revision ID: 0067_integrity_constraints
Revises: 0066_collection_chat_only

- CHECK allow-lists for every stored enum/role column (ck_<table>_<column>),
  in the form the ORM persists: member names (users.role 'USER', ...) unless
  the Enum stores values (collections.visibility, *_grants.role).
  user_teams.role is read fail-closed in the app as well.
- Existing rows are checked first. The only corrections are unambiguous and
  lossless: the other spelling of the same Enum member (the old server
  defaults wrote 'user'/'pending'/'queued'/'running', the ORM writes
  'USER'/...) and managed_bots.retrieval_filters NULL -> '{}' (the app reads
  NULL as {}). Anything else -- unknown values, NULL where the model demands
  a value -- aborts the upgrade before any change, listing the rows.
- NOT NULL and server defaults as the models declare them; the four enum
  server defaults move to the persisted form.
- PostgreSQL only: unique constraints that duplicate the models' unique
  indexes (api_tokens, collections, sessions, tags) become those indexes.
- openwebui_connections / openwebui_pushes: no model, no code, not in
  backups since the integration was removed; dropped together with the
  encrypted API keys they still held.
"""

from alembic import op
import sqlalchemy as sa


revision = '0067_integrity_constraints'
down_revision = '0066_collection_chat_only'
branch_labels = None
depends_on = None

# (table, column) -> stored values, and whether the column stores Enum
# member names (alias: the lower-case value) or values (alias: the name).
# Frozen copy of app/models/models.py at this revision.
_ALLOWED = {
    ('users', 'role'): ('ADMIN', 'BOT_ADMIN', 'USER'),
    ('import_sources', 'auth_type'): (
        'CLOUD_BASIC', 'PAT_BEARER', 'NONE', 'HTTP_BASIC', 'BEARER', 'API_KEY', 'TOKEN_LOGIN', 'OAUTH2_CLIENT',
    ),
    ('import_runs', 'status'): ('PENDING', 'RUNNING', 'FINISHED', 'FAILED', 'CANCELLED'),
    ('backup_runs', 'kind'): ('EXPORT', 'IMPORT'),
    ('backup_runs', 'status'): ('QUEUED', 'RUNNING', 'FINISHED', 'FAILED'),
    ('reingest_runs', 'status'): ('RUNNING', 'CANCELLING', 'FINISHED', 'FAILED', 'CANCELLED'),
    ('collections', 'visibility'): ('public', 'restricted'),
    ('collection_grants', 'role'): ('owner', 'member', 'reader'),
    ('bot_grants', 'role'): ('owner', 'user'),
    ('user_teams', 'role'): ('member', 'reader'),
}
# user_teams.role is a plain string column, never an Enum: no alias.
_NO_ALIAS = {('user_teams', 'role')}

# Enum server defaults: (table, column) -> (old, new).
_ENUM_DEFAULTS = {
    ('users', 'role'): ('user', 'USER'),
    ('import_runs', 'status'): ('pending', 'PENDING'),
    ('backup_runs', 'status'): ('queued', 'QUEUED'),
    ('reingest_runs', 'status'): ('running', 'RUNNING'),
}

# NOT NULL in the models, nullable in the database: (table, column) ->
# server default the model declares (None: none).
_NOT_NULL = {
    ('managed_bots', 'kind'): sa.text("'n8n'"),
    ('managed_bots', 'retrieval_enabled'): sa.false(),
    ('managed_bots', 'retrieval_filters'): sa.text("'{}'"),
    ('managed_bots', 'rerank'): sa.true(),
    ('managed_bots', 'include_uncollected'): sa.true(),
    ('import_syncs', 'created_at'): None,
    ('import_syncs', 'updated_at'): None,
    ('login_handoff_codes', 'created_at'): None,
}

# PostgreSQL: unique constraint -> the model's unique index on the same column.
# (table, column, constraint, existing plain index or None, model index)
_UNIQUE_AS_INDEX = (
    ('api_tokens', 'token_hash', 'uq_api_tokens_token_hash', 'ix_api_tokens_token_hash', 'ix_api_tokens_token_hash'),
    ('collections', 'slug', 'uq_collections_slug', 'ix_collections_slug', 'ix_collections_slug'),
    ('sessions', 'token_hash', 'uq_sessions_token_hash', None, 'ix_sessions_token_hash'),
    # ix_tags_name is unique already (0001_init); tags_name_key only doubles it.
    ('tags', 'name', 'tags_name_key', None, None),
)


def _aliases(key: tuple[str, str]) -> dict[str, str]:
    if key in _NO_ALIAS:
        return {}
    return {(value.lower() if value.isupper() else value.upper()): value for value in _ALLOWED[key]}


def _condition(column: str, values) -> str:
    return f"{column} IN ({', '.join(repr(value) for value in values)})"


def _check_existing_rows(conn) -> None:
    problems = []
    for (table, column), allowed in _ALLOWED.items():
        accepted = (*allowed, *_aliases((table, column)))
        where = f'{column} IS NULL OR NOT ({_condition(column, accepted)})'
        count = conn.execute(sa.text(f'SELECT COUNT(*) FROM {table} WHERE {where}')).scalar()
        if count:
            values = conn.execute(
                sa.text(f'SELECT DISTINCT {column} FROM {table} WHERE {where} LIMIT 5')
            ).scalars().all()
            problems.append(f'{table}.{column}: {count} rows with values outside {list(allowed)}: {values!r}')
    for (table, column) in _NOT_NULL:
        if (table, column) == ('managed_bots', 'retrieval_filters'):
            continue  # NULL reads as {}: corrected below
        count = conn.execute(sa.text(f'SELECT COUNT(*) FROM {table} WHERE {column} IS NULL')).scalar()
        if count:
            problems.append(f'{table}.{column}: {count} rows are NULL; no value can be derived for them')
    if problems:
        raise RuntimeError(
            '0067_integrity_constraints: existing rows violate the new constraints; nothing was changed. '
            'Correct or remove these rows, then run the upgrade again:\n  ' + '\n  '.join(problems)
        )


def _correct_existing_rows(conn) -> None:
    for key, aliases in ((key, _aliases(key)) for key in _ALLOWED):
        table, column = key
        for alias, value in aliases.items():
            conn.execute(sa.text(f'UPDATE {table} SET {column} = :value WHERE {column} = :alias'),
                         {'value': value, 'alias': alias})
    conn.execute(sa.text("UPDATE managed_bots SET retrieval_filters = '{}' WHERE retrieval_filters IS NULL"))


def _tables() -> list[str]:
    return sorted({table for table, _ in (*_ALLOWED, *_NOT_NULL)})


def _restore_email_index() -> None:
    # On sqlite the batch rebuild of users drops the expression index from
    # 0004_auth (SQLAlchemy cannot reflect lower(email)), see 0046.
    op.create_index('ix_users_email_lower', 'users', [sa.text('lower(email)')], unique=True, if_not_exists=True)


def upgrade() -> None:
    conn = op.get_bind()
    _check_existing_rows(conn)
    _correct_existing_rows(conn)

    for table in _tables():
        with op.batch_alter_table(table) as batch:
            for (t, column), (_, new) in _ENUM_DEFAULTS.items():
                if t == table:
                    batch.alter_column(column, server_default=new)
            for (t, column), default in _NOT_NULL.items():
                if t == table:
                    batch.alter_column(column, nullable=False, server_default=default)
            for (t, column), allowed in _ALLOWED.items():
                if t == table:
                    batch.create_check_constraint(f'ck_{table}_{column}', _condition(column, allowed))
    _restore_email_index()

    if conn.dialect.name == 'postgresql':
        for table, column, constraint, plain_index, model_index in _UNIQUE_AS_INDEX:
            if plain_index:
                op.drop_index(plain_index, table_name=table)
            if model_index:
                op.create_index(model_index, table, [column], unique=True)
            op.drop_constraint(constraint, table, type_='unique')

    op.drop_table('openwebui_pushes')
    op.drop_table('openwebui_connections')


def downgrade() -> None:
    # The Open WebUI tables come back empty, as 0010_openwebui created them.
    op.create_table(
        'openwebui_connections',
        sa.Column('id', sa.String(length=36), primary_key=True),
        sa.Column('name', sa.String(length=255), nullable=False),
        sa.Column('base_url', sa.String(length=1024), nullable=False),
        sa.Column('api_key_encrypted', sa.Text(), nullable=False),
        sa.Column('owner_id', sa.String(length=36), sa.ForeignKey('users.id', ondelete='SET NULL'), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index('ix_openwebui_connections_owner_id', 'openwebui_connections', ['owner_id'])
    op.create_table(
        'openwebui_pushes',
        sa.Column('id', sa.String(length=36), primary_key=True),
        sa.Column(
            'connection_id', sa.String(length=36),
            sa.ForeignKey('openwebui_connections.id', ondelete='SET NULL'), nullable=True,
        ),
        sa.Column('connection_name', sa.String(length=255), nullable=False),
        sa.Column('job_id', sa.String(length=36), sa.ForeignKey('jobs.id', ondelete='CASCADE'), nullable=False),
        sa.Column('knowledge_id', sa.String(length=255), nullable=False),
        sa.Column('knowledge_name', sa.String(length=255), nullable=False),
        sa.Column('status', sa.String(length=16), nullable=False, server_default='pending'),
        sa.Column('error_message', sa.Text(), nullable=True),
        sa.Column('openwebui_file_id', sa.String(length=255), nullable=True),
        sa.Column('replaced_file_id', sa.String(length=255), nullable=True),
        sa.Column('pushed_content_sha256', sa.String(length=64), nullable=True),
        sa.Column('owner_id', sa.String(length=36), sa.ForeignKey('users.id', ondelete='SET NULL'), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index('ix_openwebui_pushes_job_id', 'openwebui_pushes', ['job_id'])
    op.create_index('ix_openwebui_pushes_owner_id', 'openwebui_pushes', ['owner_id'])
    op.create_index('ix_openwebui_pushes_job_id_created_at', 'openwebui_pushes', ['job_id', 'created_at'])

    if op.get_bind().dialect.name == 'postgresql':
        for table, column, constraint, plain_index, model_index in reversed(_UNIQUE_AS_INDEX):
            op.create_unique_constraint(constraint, table, [column])
            if model_index:
                op.drop_index(model_index, table_name=table)
            if plain_index:
                op.create_index(plain_index, table, [column])

    for table in _tables():
        with op.batch_alter_table(table) as batch:
            for (t, column) in _ALLOWED:
                if t == table:
                    batch.drop_constraint(f'ck_{table}_{column}', type_='check')
            for (t, column) in _NOT_NULL:
                if t == table:
                    batch.alter_column(column, nullable=True, server_default=None)
            for (t, column), (old, _) in _ENUM_DEFAULTS.items():
                if t == table:
                    batch.alter_column(column, server_default=old)
    _restore_email_index()
