"""Verifies the 0001_init migration's upgrade/downgrade round-trip on
SQLite. Unlike Weave-Ingest's own test_migrations.py, there is only one
migration so far -- no pre-existing-schema scaffolding or chained
stamp/upgrade sequence is needed, `alembic upgrade head` from empty just
works, on both dialects the migration itself branches on.
"""

import uuid
from datetime import datetime, timezone
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import MetaData, Table, create_engine, inspect, insert, select

from app.core.config import settings

BACKEND_DIR = Path(__file__).resolve().parent.parent


def _alembic_config() -> Config:
    # Built programmatically (not Config('alembic.ini')) so it doesn't
    # depend on the process cwd -- alembic.ini's `script_location = alembic`
    # is only correct relative to the backend/ directory, and tests may run
    # from the repo root. Mirrors Weave-Ingest's own test_migrations.py.
    cfg = Config()
    cfg.set_main_option('script_location', str(BACKEND_DIR / 'alembic'))
    return cfg


def test_0001_init_migration_upgrade_downgrade_round_trip(tmp_path, monkeypatch):
    db_path = tmp_path / 'migration_scratch.db'
    db_url = f'sqlite:///{db_path}'
    monkeypatch.setattr(settings, 'database_url', db_url)

    cfg = _alembic_config()

    # --- upgrade from empty: all three tables should exist ---
    command.upgrade(cfg, 'head')

    engine = create_engine(db_url, future=True)
    insp = inspect(engine)
    tables = set(insp.get_table_names())
    for expected in ('documents', 'chunks', 'ingest_events'):
        assert expected in tables, f'{expected} missing after upgrade'

    document_columns = {c['name'] for c in insp.get_columns('documents')}
    assert {
        'id', 'source_job_id', 'content_sha256', 'document_version', 'previous_job_id',
        'original_filename', 'engine', 'quality_grade', 'quality_recommendation', 'frontmatter',
        'markdown_body', 'team', 'department', 'tags', 'processed_at', 'indexed_at',
        'chunk_count', 'embedding_model', 'status', 'error', 'created_at', 'updated_at', 'live_tags',
    } <= document_columns

    chunk_columns = {c['name'] for c in insp.get_columns('chunks')}
    assert {
        'id', 'document_id', 'chunk_index', 'text', 'heading_path', 'page_start', 'page_end',
        'char_count', 'meta', 'embedding', 'embedding_model',
    } <= chunk_columns
    # SQLite has no tsvector/GENERATED-column support -- the migration must
    # skip that whole block on this dialect rather than fail.
    assert 'tsv' not in chunk_columns

    event_columns = {c['name'] for c in insp.get_columns('ingest_events')}
    assert {'id', 'event_key', 'event_type', 'received_at', 'payload_sha256'} <= event_columns

    chunk_fks = insp.get_foreign_keys('chunks')
    assert any(
        fk['referred_table'] == 'documents' and fk['constrained_columns'] == ['document_id']
        for fk in chunk_fks
    ), chunk_fks

    chunk_uniques = insp.get_unique_constraints('chunks')
    assert any(
        uc['name'] == 'uq_chunks_document_id_chunk_index'
        and set(uc['column_names']) == {'document_id', 'chunk_index'}
        for uc in chunk_uniques
    ), chunk_uniques

    document_indexes = {ix['name'] for ix in insp.get_indexes('documents')}
    assert {
        'ix_documents_content_sha256', 'ix_documents_previous_job_id', 'ix_documents_team',
        'ix_documents_department', 'ix_documents_status',
    } <= document_indexes

    event_uniques = insp.get_unique_constraints('ingest_events')
    assert any('event_key' in uc['column_names'] for uc in event_uniques) or any(
        ix['unique'] and ix['column_names'] == ['event_key'] for ix in insp.get_indexes('ingest_events')
    )

    # --- downgrade: everything should disappear ---
    command.downgrade(cfg, 'base')
    insp = inspect(engine)
    tables = set(insp.get_table_names())
    for removed in ('documents', 'chunks', 'ingest_events'):
        assert removed not in tables, f'{removed} still present after downgrade'

    # --- re-upgrade: should cleanly re-apply from empty ---
    command.upgrade(cfg, 'head')
    insp = inspect(engine)
    tables = set(insp.get_table_names())
    for expected in ('documents', 'chunks', 'ingest_events'):
        assert expected in tables


def test_0003_collections_migration_upgrade_downgrade_round_trip(tmp_path, monkeypatch):
    """Roundtrip for 0003_collections, same shape as the 0001 test above:
    upgrade from empty -> collections table + documents.collection_slug
    exist -> downgrade removes exactly those (not the 0001/0002 schema) ->
    a clean re-upgrade still works.
    """
    db_path = tmp_path / 'migration_scratch_0003.db'
    db_url = f'sqlite:///{db_path}'
    monkeypatch.setattr(settings, 'database_url', db_url)

    cfg = _alembic_config()

    command.upgrade(cfg, 'head')
    engine = create_engine(db_url, future=True)
    insp = inspect(engine)

    assert 'collections' in insp.get_table_names()
    collection_columns = {c['name'] for c in insp.get_columns('collections')}
    assert {'slug', 'name', 'description', 'read_teams', 'synced_at'} <= collection_columns

    document_columns = {c['name'] for c in insp.get_columns('documents')}
    assert 'collection_slug' in document_columns

    document_indexes = {ix['name'] for ix in insp.get_indexes('documents')}
    assert 'ix_documents_collection_slug' in document_indexes

    # slug is the primary key -- no separate surrogate id column.
    pk = insp.get_pk_constraint('collections')
    assert pk['constrained_columns'] == ['slug']

    # --- downgrade to just before 0003: collections gone, documents.collection_slug gone,
    # but the 0001/0002 schema (documents.markdown_url etc.) must still be intact.
    command.downgrade(cfg, '0002_document_index_fields')
    insp = inspect(engine)
    assert 'collections' not in insp.get_table_names()
    document_columns = {c['name'] for c in insp.get_columns('documents')}
    assert 'collection_slug' not in document_columns
    assert 'markdown_url' in document_columns  # 0002's own column survives

    # --- re-upgrade: should cleanly re-apply from the 0002 state.
    command.upgrade(cfg, 'head')
    insp = inspect(engine)
    assert 'collections' in insp.get_table_names()
    assert 'collection_slug' in {c['name'] for c in insp.get_columns('documents')}


def test_0003_collections_migration_preserves_existing_document_rows(tmp_path, monkeypatch):
    """0003_collections only ADDS a nullable `documents.collection_slug`
    column and a new `collections` table -- it must never touch existing
    `documents` rows. Regression test for a migration that, in practice,
    only ever gets exercised against an empty test database: this seeds a
    real row at the pre-0003 (0002) schema, upgrades, and asserts the row
    is untouched (collection_slug NULL, every other 0002 field intact) and
    survives the downgrade round-trip too.
    """
    db_path = tmp_path / 'migration_scratch_0003_data.db'
    db_url = f'sqlite:///{db_path}'
    monkeypatch.setattr(settings, 'database_url', db_url)

    cfg = _alembic_config()

    # --- seed a row at the pre-0003 schema (0002: no collection_slug yet) ---
    command.upgrade(cfg, '0002_document_index_fields')
    engine = create_engine(db_url, future=True)
    documents = Table('documents', MetaData(), autoload_with=engine)

    doc_id = uuid.uuid4().hex
    now = datetime.now(timezone.utc)
    with engine.begin() as conn:
        conn.execute(insert(documents).values(
            id=doc_id, source_job_id='0b6f1e2c-3d4a-4e5f-8a9b-0c1d2e3f4a5b', content_sha256='b' * 64, engine='paddleocr',
            frontmatter={'team': 'Kundenservice'}, tags=['pre-existing'],
            processed_at=now, created_at=now, updated_at=now,
        ))
    engine.dispose()

    # --- upgrade to head (applies 0003): the row must survive, untouched ---
    command.upgrade(cfg, 'head')
    engine = create_engine(db_url, future=True)
    documents = Table('documents', MetaData(), autoload_with=engine)
    with engine.begin() as conn:
        row = conn.execute(select(documents).where(documents.c.id == doc_id)).mappings().one()

    assert row['source_job_id'] == '0b6f1e2c-3d4a-4e5f-8a9b-0c1d2e3f4a5b'
    assert row['content_sha256'] == 'b' * 64
    assert row['frontmatter'] == {'team': 'Kundenservice'}
    assert row['tags'] == ['pre-existing']
    assert row['collection_slug'] is None  # new column, backfilled to NULL, not dropped/errored on
    engine.dispose()

    # --- downgrade past 0003: the row (minus collection_slug) is still there ---
    command.downgrade(cfg, '0002_document_index_fields')
    engine = create_engine(db_url, future=True)
    documents = Table('documents', MetaData(), autoload_with=engine)
    assert 'collection_slug' not in documents.c
    with engine.begin() as conn:
        row = conn.execute(select(documents).where(documents.c.id == doc_id)).mappings().one()

    assert row['source_job_id'] == '0b6f1e2c-3d4a-4e5f-8a9b-0c1d2e3f4a5b'
    assert row['content_sha256'] == 'b' * 64
    assert row['frontmatter'] == {'team': 'Kundenservice'}
    assert row['tags'] == ['pre-existing']
    engine.dispose()


def test_0005_collection_visibility_migration_upgrade_downgrade_round_trip(tmp_path, monkeypatch):
    """Roundtrip for 0005_collection_visibility, same shape as the 0003 test
    above: upgrade to just before 0005 -> insert a raw collections row (the
    pre-0005 schema, no visibility/read_users) -> upgrade to head -> the new
    columns exist with their server defaults applied to that pre-existing
    row -> downgrade removes exactly those two columns -> a clean
    re-upgrade still works.
    """
    db_path = tmp_path / 'migration_scratch_0005.db'
    db_url = f'sqlite:///{db_path}'
    monkeypatch.setattr(settings, 'database_url', db_url)

    cfg = _alembic_config()

    command.upgrade(cfg, '0004_embedding_attempts')
    engine = create_engine(db_url, future=True)
    collections = Table('collections', MetaData(), autoload_with=engine)
    now = datetime.now(timezone.utc)
    with engine.begin() as conn:
        conn.execute(insert(collections).values(
            slug='pre-existing', name='Pre Existing', read_teams=[], synced_at=now,
        ))
        conn.execute(insert(collections).values(
            slug='team-only', name='Team Only', read_teams=['Kundenservice'], synced_at=now,
        ))
    engine.dispose()

    command.upgrade(cfg, 'head')
    engine = create_engine(db_url, future=True)
    insp = inspect(engine)
    collection_columns = {c['name'] for c in insp.get_columns('collections')}
    assert {'visibility', 'read_users'} <= collection_columns

    collections = Table('collections', MetaData(), autoload_with=engine)
    with engine.begin() as conn:
        row = conn.execute(select(collections).where(collections.c.slug == 'pre-existing')).mappings().one()
    assert row['visibility'] == 'public'
    assert row['read_users'] == []
    # Fail closed: a team-restricted row must never become public just because
    # the mirror has not been re-synced from Weave-Ingest yet.
    with engine.begin() as conn:
        team_row = conn.execute(select(collections).where(collections.c.slug == 'team-only')).mappings().one()
    assert team_row['visibility'] == 'restricted'
    # 0006: an insert that bypasses the ORM default mirrors fail closed.
    with engine.begin() as conn:
        conn.execute(insert(collections).values(slug='post-migration', name='Post', read_teams=[], synced_at=now))
        post_row = conn.execute(select(collections).where(collections.c.slug == 'post-migration')).mappings().one()
    assert post_row['visibility'] == 'restricted'
    engine.dispose()

    # --- downgrade to just before 0005: the two new columns are gone,
    # but the 0003/0004 schema is still intact.
    command.downgrade(cfg, '0004_embedding_attempts')
    insp = inspect(engine)
    collection_columns = {c['name'] for c in insp.get_columns('collections')}
    assert 'visibility' not in collection_columns
    assert 'read_users' not in collection_columns
    assert {'slug', 'name', 'read_teams', 'synced_at'} <= collection_columns

    # --- re-upgrade: should cleanly re-apply from the 0004 state.
    command.upgrade(cfg, 'head')
    insp = inspect(engine)
    collection_columns = {c['name'] for c in insp.get_columns('collections')}
    assert {'visibility', 'read_users'} <= collection_columns


def test_migration_history_has_a_single_head():
    """Guards the shape of the migration chain: two heads makes every
    `upgrade head` fail. Only one migration exists today, but this keeps
    holding as more are added (same guard Weave-Ingest's own
    test_migrations.py has)."""
    from alembic.script import ScriptDirectory

    cfg = _alembic_config()
    heads = ScriptDirectory.from_config(cfg).get_heads()
    assert len(heads) == 1, f'alembic history has diverged into {len(heads)} heads: {heads}'


def test_migration_creates_hnsw_index_and_reads_embedding_dimension_from_settings():
    """Static source check (no Postgres available in this test environment):
    the migration must create the pgvector HNSW ANN index
    app/models/models.py's VectorType docstring already claims exists, and
    must read the vector column width from settings.embedding_dimension
    rather than a hardcoded literal -- so a future change to
    app/core/config.py's embedding_dimension can't silently desync from
    what this migration actually creates."""
    source = (BACKEND_DIR / 'alembic' / 'versions' / '0001_init.py').read_text()
    assert 'ix_chunks_embedding_hnsw' in source
    assert 'hnsw' in source.lower()
    assert 'vector_cosine_ops' in source
    assert 'from app.core.config import settings' in source
    assert 'settings.embedding_dimension' in source
    assert 'Vector(1536)' not in source


def test_migration_revision_ids_fit_alembic_version_column():
    """alembic_version.version_num is a VARCHAR(32) in Postgres; SQLite
    doesn't enforce that, so an over-long revision id would pass every test
    here and only blow up against a real Postgres deployment."""
    from alembic.script import ScriptDirectory

    cfg = _alembic_config()
    too_long = [
        rev.revision
        for rev in ScriptDirectory.from_config(cfg).walk_revisions()
        if len(rev.revision) > 32
    ]
    assert not too_long, f'revision ids exceed alembic_version VARCHAR(32): {too_long}'


def test_0007_knowledge_memory_migration_round_trip(tmp_path, monkeypatch):
    db_url = f'sqlite:///{tmp_path / "migration_scratch_0007.db"}'
    monkeypatch.setattr(settings, 'database_url', db_url)
    cfg = _alembic_config()

    command.upgrade(cfg, 'head')
    engine = create_engine(db_url, future=True)
    insp = inspect(engine)
    columns = {c['name'] for c in insp.get_columns('knowledge_memory')}
    assert {
        'kind', 'collection_slug', 'document_id', 'title', 'document_type', 'summary', 'key_points', 'topics',
        'source_document_ids', 'source_sha256', 'generator', 'model', 'built_at', 'dirty_since', 'building_since',
    } <= columns
    assert any(fk['referred_table'] == 'documents' for fk in insp.get_foreign_keys('knowledge_memory'))
    assert 'uq_knowledge_memory_collection' in {ix['name'] for ix in insp.get_indexes('knowledge_memory')}

    command.downgrade(cfg, '0006_visibility_fail_closed')
    assert 'knowledge_memory' not in inspect(engine).get_table_names()
    command.upgrade(cfg, 'head')
    assert 'knowledge_memory' in inspect(engine).get_table_names()


def test_0008_knowledge_cards_migration_round_trip(tmp_path, monkeypatch):
    db_url = f'sqlite:///{tmp_path / "migration_scratch_0008.db"}'
    monkeypatch.setattr(settings, 'database_url', db_url)
    cfg = _alembic_config()

    command.upgrade(cfg, 'head')
    engine = create_engine(db_url, future=True)
    insp = inspect(engine)
    assert {
        'id', 'collection_slug', 'document_id', 'source_document_ids', 'source_sha256', 'card_sha256', 'question',
        'answer', 'keywords', 'embedding', 'embedding_model', 'generator', 'model', 'built_at',
    } <= {c['name'] for c in insp.get_columns('knowledge_cards')}
    assert any(fk['referred_table'] == 'documents' for fk in insp.get_foreign_keys('knowledge_cards'))
    assert any(
        set(uq['column_names']) == {'collection_slug', 'card_sha256'} for uq in insp.get_unique_constraints('knowledge_cards')
    )
    assert 'memory_cards_enabled' in {c['name'] for c in insp.get_columns('collections')}
    assert 'cards_sha256' in {c['name'] for c in insp.get_columns('knowledge_memory')}
    collections = Table('collections', MetaData(), autoload_with=engine)
    with engine.begin() as conn:
        conn.execute(insert(collections).values(slug='s', name='S', read_teams=[], synced_at=datetime.now(timezone.utc)))
        assert conn.execute(select(collections.c.memory_cards_enabled)).scalar_one() is False  # default OFF

    command.downgrade(cfg, '0007_knowledge_memory')
    insp = inspect(engine)
    assert 'knowledge_cards' not in insp.get_table_names()
    assert 'memory_cards_enabled' not in {c['name'] for c in insp.get_columns('collections')}
    assert 'cards_sha256' not in {c['name'] for c in insp.get_columns('knowledge_memory')}
    command.upgrade(cfg, 'head')
    assert 'knowledge_cards' in inspect(engine).get_table_names()


def test_0008_creates_hnsw_index_on_card_embeddings():
    source = (BACKEND_DIR / 'alembic' / 'versions' / '0008_knowledge_cards.py').read_text()
    assert 'ix_knowledge_cards_embedding_hnsw' in source and 'vector_cosine_ops' in source
    assert 'settings.embedding_dimension' in source


def test_0015_document_metadata_round_trip_and_validity_backfill(tmp_path, monkeypatch):
    """No stored value may stop the upgrade, whatever an API source or the
    Markdown editor put into the frontmatter."""
    db_url = f'sqlite:///{tmp_path / "migration_scratch_0015.db"}'
    monkeypatch.setattr(settings, 'database_url', db_url)
    cfg = _alembic_config()
    command.upgrade(cfg, '0014_retrieval_read_grants')

    cases = {
        'both': {'valid_from': '2026-01-01', 'valid_until': '2026-12-31'},
        'sabio': {'valid_from': None, 'valid_to': '2026-12-31T22:59:59Z'},
        'broken': {'valid_from': 'sofort', 'valid_until': 20261231, 'valid_to': ['2026-12-31']},
        'none': {'title': 'valid_from'},
        'not-a-mapping': ['valid_from'],
        'null': None,
    }
    engine = create_engine(db_url, future=True)
    documents = Table('documents', MetaData(), autoload_with=engine)
    now = datetime(2026, 12, 1)
    with engine.begin() as conn:
        for name, frontmatter in cases.items():
            conn.execute(insert(documents).values(
                id=uuid.uuid4().hex, source_job_id=name, lineage_id=name, content_sha256='b' * 64,
                engine='paddleocr', frontmatter=frontmatter, tags=[], processed_at=now, created_at=now, updated_at=now,
            ))
        collections = Table('collections', MetaData(), autoload_with=engine)
        conn.execute(insert(collections).values(slug='s', name='S', visibility='public', read_teams=[], synced_at=now))

    command.upgrade(cfg, 'head')
    documents = Table('documents', MetaData(), autoload_with=engine)
    collections = Table('collections', MetaData(), autoload_with=engine)
    with engine.connect() as conn:
        rows = {row.source_job_id: row for row in conn.execute(select(documents))}
        # A space everybody may read is not thereby one for customers.
        assert conn.execute(select(collections.c.classification)).scalar_one() == 'internal'
    assert {name: (row.valid_from, row.valid_until) for name, row in rows.items()} == {
        'both': (datetime(2026, 1, 1), datetime(2026, 12, 31, 23, 59, 59, 999999)),
        'sabio': (None, datetime(2026, 12, 31, 22, 59, 59)),
        'broken': (None, None), 'none': (None, None), 'not-a-mapping': (None, None), 'null': (None, None),
    }
    assert {name: row.frontmatter for name, row in rows.items()} == cases
    assert {row.updated_at for row in rows.values()} == {now}
    assert {(row.classification, row.last_reviewed_at, row.review_due_at) for row in rows.values()} == {(None, None, None)}

    command.downgrade(cfg, '0014_retrieval_read_grants')
    insp = inspect(engine)
    assert 'classification' not in {c['name'] for c in insp.get_columns('collections')}
    assert not {'classification', 'last_reviewed_at', 'review_due_at', 'valid_from', 'valid_until'} & {
        c['name'] for c in insp.get_columns('documents')
    }
    command.upgrade(cfg, 'head')
    assert 'valid_until' in {c['name'] for c in inspect(engine).get_columns('documents')}


def test_0017_document_live_tags_round_trip(tmp_path, monkeypatch):
    """Existing rows get no live value (NULL): their snapshot tags stay
    until Weave-Ingest's migration 0084 sends document.metadata."""
    db_url = f'sqlite:///{tmp_path / "migration_scratch_0017.db"}'
    monkeypatch.setattr(settings, 'database_url', db_url)
    cfg = _alembic_config()
    command.upgrade(cfg, '0016_chunks_fts_languages')

    engine = create_engine(db_url, future=True)
    documents = Table('documents', MetaData(), autoload_with=engine)
    now = datetime(2026, 12, 1)
    with engine.begin() as conn:
        conn.execute(insert(documents).values(
            id=uuid.uuid4().hex, source_job_id='job', lineage_id='job', content_sha256='b' * 64,
            engine='paddleocr', frontmatter={'tags': ['alt']}, tags=['alt'], processed_at=now,
            created_at=now, updated_at=now,
        ))

    command.upgrade(cfg, 'head')
    documents = Table('documents', MetaData(), autoload_with=engine)
    with engine.connect() as conn:
        row = conn.execute(select(documents)).one()
    assert (row.tags, row.live_tags, row.updated_at) == (['alt'], None, now)

    command.downgrade(cfg, '0016_chunks_fts_languages')
    assert 'live_tags' not in {c['name'] for c in inspect(engine).get_columns('documents')}
    with engine.connect() as conn:
        assert conn.execute(select(documents.c.tags)).scalar_one() == ['alt']
    command.upgrade(cfg, 'head')
    assert 'live_tags' in {c['name'] for c in inspect(engine).get_columns('documents')}


def test_upgrade_accepts_a_percent_sign_in_the_database_url(tmp_path, monkeypatch):
    # A URL-encoded password character (%40, %23, ...) must not abort the
    # migration in Alembic's ini interpolation.
    db_url = f'sqlite:///{tmp_path / "pass%40word.db"}'
    monkeypatch.setattr(settings, 'database_url', db_url)

    command.upgrade(_alembic_config(), 'head')

    assert 'documents' in inspect(create_engine(db_url, future=True)).get_table_names()
