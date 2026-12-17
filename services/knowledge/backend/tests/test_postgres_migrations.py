"""The whole Alembic chain on real PostgreSQL.

test_migrations.py runs on SQLite, where 0001_init skips its PostgreSQL
branch (pgvector extension, generated tsvector column). This applies the
chain as production does and checks that branch exists. Migration tests of
later fixes start from here: `upgrade` to the revision before theirs,
insert synthetic rows, `upgrade head`, assert.

Schema drift: `compare_metadata` with the options alembic/env.py uses
(compare_type) finds exactly the documented PostgreSQL-only objects that
0001_init/0008/0016 create by hand and the models leave out on purpose (pgvector
HNSW indexes, the generated `chunks.tsv` column and the GIN indexes).
"""

import uuid
from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError

from app.core.db import Base
from app.models import models  # noqa: F401 -- registers the tables on Base

pytestmark = pytest.mark.postgres

BACKEND_DIR = Path(__file__).resolve().parent.parent
BEFORE = '0010_collection_chat_only'
STATUS_CHECK = '0011_document_status_check'

# Intended: created by migrations only, see the module docstring.
DOCUMENTED_DRIFT = {
    ('remove_index', 'ix_chunks_embedding_hnsw'),
    ('remove_index', 'ix_knowledge_cards_embedding_hnsw'),
    ('remove_index', 'ix_chunks_tsv'),
    ('remove_index', 'ix_chunks_fts_german'),
    ('remove_index', 'ix_chunks_fts_english'),
    ('remove_column', 'tsv'),
}


def _config() -> Config:
    cfg = Config()
    cfg.set_main_option('script_location', str(BACKEND_DIR / 'alembic'))
    return cfg


def _drift(engine) -> set[tuple[str, str]]:
    with engine.connect() as connection:
        context = MigrationContext.configure(connection, opts={'compare_type': True})
        diff = compare_metadata(context, Base.metadata)
    # Every other kind of difference (type, nullability, ...) keeps its
    # full tuple and can never match the documented set.
    return {(entry[0], entry[1].name) if entry[0] == 'remove_index'
            else (entry[0], entry[3].name) if entry[0] == 'remove_column'
            else (str(entry), '') for entry in diff}


def test_upgrade_head_from_empty_database(postgres_url):
    cfg = _config()

    command.upgrade(cfg, 'head')

    engine = create_engine(postgres_url, future=True)
    try:
        with engine.connect() as connection:
            applied = connection.execute(text('SELECT version_num FROM alembic_version')).scalars().all()
            has_vector = connection.execute(
                text("SELECT count(*) FROM pg_extension WHERE extname = 'vector'")
            ).scalar_one()
            tsv_generated = connection.execute(
                text(
                    "SELECT is_generated FROM information_schema.columns "
                    "WHERE table_name = 'chunks' AND column_name = 'tsv'"
                )
            ).scalar_one_or_none()
        assert applied == [ScriptDirectory.from_config(cfg).get_current_head()]
        assert has_vector == 1
        assert tsv_generated == 'ALWAYS'
        assert _drift(engine) == DOCUMENTED_DRIFT
        checks = {check['name'] for check in inspect(engine).get_check_constraints('documents')}
        assert 'ck_documents_status' in checks

        command.downgrade(cfg, BEFORE)
        assert 'ck_documents_status' not in {c['name'] for c in inspect(engine).get_check_constraints('documents')}
        command.upgrade(cfg, 'head')
        assert _drift(engine) == DOCUMENTED_DRIFT
    finally:
        engine.dispose()


def _add_document(conn, status: str | None) -> str:
    document_id = str(uuid.uuid4())
    values = {'id': document_id, 'job': document_id[:36], 'status': status}
    conn.execute(text(
        'INSERT INTO documents (id, source_job_id, content_sha256, engine, frontmatter, tags, processed_at, '
        'created_at, updated_at' + (', status' if status else '') + ') '
        "VALUES (:id, :job, 'x', 'docling', '{}', '[]', now(), now(), now()" + (', :status' if status else '') + ')'
    ), values)
    return document_id


def test_document_status_check_keeps_rows_and_rejects_unknown(postgres_url):
    cfg = _config()
    engine = create_engine(postgres_url, future=True)
    try:
        command.upgrade(cfg, BEFORE)
        with engine.begin() as conn:
            indexed = _add_document(conn, 'INDEXED')        # as the ORM writes it
            legacy = _add_document(conn, None)              # old server default 'pending'
            archived = _add_document(conn, 'archived')      # no such status

        with pytest.raises(RuntimeError, match="'archived'"):
            command.upgrade(cfg, STATUS_CHECK)
        with engine.connect() as conn:
            assert conn.execute(text('SELECT version_num FROM alembic_version')).scalar_one() == BEFORE
            assert conn.execute(text('SELECT status FROM documents WHERE id = :id'), {'id': legacy}).scalar_one() == 'pending'

        with engine.begin() as conn:
            conn.execute(text("UPDATE documents SET status = 'FAILED' WHERE id = :id"), {'id': archived})
        command.upgrade(cfg, STATUS_CHECK)

        with engine.connect() as conn:
            statuses = dict(conn.execute(text('SELECT id::text, status FROM documents')).all())
        assert statuses == {indexed: 'INDEXED', legacy: 'PENDING', archived: 'FAILED'}

        with pytest.raises(IntegrityError):
            with engine.begin() as conn:
                conn.execute(text("UPDATE documents SET status = 'indexed' WHERE id = :id"), {'id': indexed})
        with engine.begin() as conn:
            fresh = _add_document(conn, None)
            assert conn.execute(text('SELECT status FROM documents WHERE id = :id'), {'id': fresh}).scalar_one() == 'PENDING'
    finally:
        engine.dispose()


# --- 0012_document_lineage ----------------------------------------------


def _add_version(conn, job_id: str, *, previous: str | None = None, version: int = 1,
                 status: str = 'INDEXED', collection: str | None = 'hr', chunks: int = 0) -> str:
    document_id = str(uuid.uuid4())
    conn.execute(text(
        'INSERT INTO documents (id, source_job_id, previous_job_id, document_version, collection_slug, status, '
        'chunk_count, content_sha256, engine, frontmatter, tags, processed_at, created_at, updated_at) '
        "VALUES (:id, :job, :previous, :version, :collection, :status, :chunks, 'x', 'docling', "
        "'{\"title\": \"keep\"}', '[]', now(), now(), now())"
    ), {'id': document_id, 'job': job_id, 'previous': previous, 'version': version,
        'collection': collection, 'status': status, 'chunks': chunks})
    for index in range(chunks):
        conn.execute(text(
            "INSERT INTO chunks (document_id, chunk_index, text, heading_path, char_count, meta) "
            "VALUES (:id, :index, 'alt', '[]', 3, '{}')"
        ), {'id': document_id, 'index': index})
    return document_id


def test_document_lineage_backfill_keeps_rows_and_leaves_one_live_version(postgres_url):
    cfg = _config()
    engine = create_engine(postgres_url, future=True)
    j1, j2, j3, other, moved = (str(uuid.uuid4()) for _ in range(5))
    try:
        command.upgrade(cfg, STATUS_CHECK)
        with engine.begin() as conn:
            v1 = _add_version(conn, j1.upper(), chunks=2)                       # old, still live: the defect
            v2 = _add_version(conn, j2, previous=j1, version=2, chunks=1)
            v3 = _add_version(conn, j3, previous=j2.upper(), version=3, status='PENDING')
            single = _add_version(conn, other, status='FAILED', collection=None)
            ops = _add_version(conn, moved, previous=j1, version=2, collection='ops', chunks=1)

        command.upgrade(cfg, 'head')

        with engine.connect() as conn:
            rows = {row.id: row for row in conn.execute(text(
                'SELECT id::text AS id, source_job_id, previous_job_id, lineage_id, status, chunk_count, '
                "frontmatter->>'title' AS title, (SELECT count(*) FROM chunks c WHERE c.document_id = d.id) AS stored "
                'FROM documents d'
            ))}
        assert len(rows) == 5 and {row.title for row in rows.values()} == {'keep'}
        assert {rows[i].lineage_id for i in (v1, v2, v3)} == {j1}
        assert (rows[v1].source_job_id, rows[v3].previous_job_id) == (j1, j2)          # canonical spelling
        assert (rows[v1].status, rows[v1].chunk_count, rows[v1].stored) == ('SUPERSEDED', 0, 0)
        assert (rows[v2].status, rows[v2].stored) == ('INDEXED', 1)
        assert rows[v3].status == 'PENDING'
        assert (rows[single].lineage_id, rows[single].status) == (other, 'FAILED')
        # A predecessor in another space ends the chain: the 'ops' copy stays live on its own.
        assert (rows[ops].lineage_id, rows[ops].status, rows[ops].stored) == (moved, 'INDEXED', 1)

        with pytest.raises(IntegrityError):
            with engine.begin() as conn:
                conn.execute(text("UPDATE documents SET status = 'INDEXED' WHERE id = :id"), {'id': v1})
    finally:
        engine.dispose()


@pytest.mark.parametrize('case', ['dangling', 'fork', 'not-a-uuid'])
def test_document_lineage_aborts_on_ambiguous_rows_without_change(postgres_url, case):
    cfg = _config()
    engine = create_engine(postgres_url, future=True)
    first = str(uuid.uuid4())
    try:
        command.upgrade(cfg, STATUS_CHECK)
        with engine.begin() as conn:
            _add_version(conn, first)
            if case == 'dangling':        # v2 never reached this service
                _add_version(conn, str(uuid.uuid4()), previous=str(uuid.uuid4()), version=3)
            elif case == 'fork':
                _add_version(conn, str(uuid.uuid4()), previous=first, version=2)
                _add_version(conn, str(uuid.uuid4()), previous=first, version=2, status='PENDING')
            else:
                _add_version(conn, 'job-legacy', collection='ops')
        with pytest.raises(RuntimeError, match='lineage is ambiguous.*Nothing was changed.*section 6.3'):
            command.upgrade(cfg, 'head')
        with engine.connect() as conn:
            assert conn.execute(text('SELECT version_num FROM alembic_version')).scalar_one() == STATUS_CHECK
            assert conn.execute(text("SELECT count(*) FROM documents WHERE status = 'SUPERSEDED'")).scalar_one() == 0
        assert 'lineage_id' not in {column['name'] for column in inspect(engine).get_columns('documents')}
    finally:
        engine.dispose()


def test_retrieval_role_reads_exactly_the_contract_tables(postgres_url):
    """weave_retrieval_ro gets SELECT on the
    read models of contracts/chunk-store.md and on nothing else -- no
    internal table, no write privilege."""
    engine = create_engine(postgres_url, future=True)
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'weave_retrieval_ro') "
            "THEN CREATE ROLE weave_retrieval_ro NOLOGIN; END IF; END $$"
        )
    command.upgrade(_config(), 'head')
    with engine.connect() as connection:
        rows = connection.execute(text(
            "SELECT tablename, has_table_privilege('weave_retrieval_ro', format('public.%I', tablename), 'SELECT'),"
            " has_table_privilege('weave_retrieval_ro', format('public.%I', tablename), "
            "'INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER')"
            " FROM pg_tables WHERE schemaname = 'public'"
        )).all()
    engine.dispose()
    readable = {name for name, can_select, _ in rows if can_select}
    assert readable == {'collections', 'documents', 'chunks', 'knowledge_memory', 'knowledge_cards'}
    assert not any(can_write for _, _, can_write in rows)


def _fts_indexes(conn) -> dict[str, tuple[int, bool]]:
    return {name: (oid, valid) for name, oid, valid in conn.execute(text(
        "SELECT relname, oid, indisvalid FROM pg_class JOIN pg_index ON indexrelid = oid "
        "WHERE relname LIKE 'ix_chunks_fts_%'"
    ))}


@pytest.mark.parametrize('config', ['german', 'english'])
def test_language_index_serves_the_search_expression(postgres_url, config):
    """Weave-Retrieval's fulltext_search() writes exactly this condition."""
    command.upgrade(_config(), 'head')
    engine = create_engine(postgres_url, future=True)
    try:
        with engine.connect() as conn:
            conn.execute(text('SET enable_seqscan = off'))
            plan = '\n'.join(conn.execute(text(
                "EXPLAIN SELECT id FROM chunks WHERE chunks.tsv @@ websearch_to_tsquery('simple', 'Katzen') "
                f"OR to_tsvector('{config}'::regconfig, chunks.text) @@ websearch_to_tsquery('{config}', 'Katzen')"
            )).scalars())
        assert f'Bitmap Index Scan on ix_chunks_fts_{config}' in plan and 'ix_chunks_tsv' in plan, plan
    finally:
        engine.dispose()


def test_language_indexes_keep_a_prebuilt_one_and_replace_an_unfinished_one(postgres_url):
    """Built CONCURRENTLY by an operator before the upgrade; the second one was
    interrupted."""
    cfg = _config()
    command.upgrade(cfg, '0015_document_metadata')
    engine = create_engine(postgres_url, future=True)
    try:
        with engine.begin() as conn:
            for config in ('german', 'english'):
                conn.execute(text(
                    f"CREATE INDEX ix_chunks_fts_{config} ON chunks USING GIN (to_tsvector('{config}', text))"
                ))
            conn.execute(text(
                "UPDATE pg_index SET indisvalid = false WHERE indexrelid = 'ix_chunks_fts_english'::regclass"
            ))
            before = _fts_indexes(conn)
        assert [valid for _, valid in (before['ix_chunks_fts_german'], before['ix_chunks_fts_english'])] == [True, False]
        command.upgrade(cfg, 'head')
        with engine.connect() as conn:
            after = _fts_indexes(conn)
        assert after['ix_chunks_fts_german'] == before['ix_chunks_fts_german']
        assert after['ix_chunks_fts_english'][1] and after['ix_chunks_fts_english'] != before['ix_chunks_fts_english']
    finally:
        engine.dispose()


def test_language_indexes_are_built_without_the_locks_of_earlier_migrations(postgres_url):
    """One `upgrade head` runs every revision in one transaction. 0015's locks on
    `documents`/`collections` must be gone before the long index build starts."""
    cfg = _config()
    command.upgrade(cfg, '0014_retrieval_read_grants')
    engine = create_engine(postgres_url, future=True)
    held = []

    @event.listens_for(Engine, 'before_cursor_execute')
    def _look(conn, cursor, statement, parameters, context, executemany):
        if 'CREATE INDEX IF NOT EXISTS ix_chunks_fts_' in statement:
            with engine.connect() as other:
                held.append(other.execute(text(
                    "SELECT count(*) FROM pg_locks WHERE pid <> pg_backend_pid() "
                    "AND relation IN ('documents'::regclass, 'collections'::regclass)"
                )).scalar_one())

    try:
        command.upgrade(cfg, 'head')
    finally:
        event.remove(Engine, 'before_cursor_execute', _look)
        engine.dispose()
    assert held == [0, 0]
