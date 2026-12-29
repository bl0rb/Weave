"""Tags of a lineage on real PostgreSQL (SQLite ignores FOR UPDATE and has
no concurrent writers): a new version added at the same moment as a change
of the lineage's tags gets the new tags, and two changes creating the same
tag name at once neither fail nor create it twice."""

import importlib.util
import json
import threading
from datetime import datetime, timezone
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import sessionmaker

from app.models.models import Job, JobStatus, KnowledgeMetadataUpdate, Tag, inherited_tags
from app.services import document_freshness

pytestmark = pytest.mark.postgres

BACKEND_DIR = Path(__file__).resolve().parent.parent


@pytest.fixture
def sessions(postgres_url):
    cfg = Config()
    cfg.set_main_option('script_location', str(BACKEND_DIR / 'alembic'))
    command.upgrade(cfg, 'head')
    engine = create_engine(postgres_url, future=True)
    with engine.begin() as conn:
        for job_id, lineage, version in (('v1', 'v1', 1), ('v2', 'v1', 2), ('other', 'other', 1)):
            conn.execute(text(
                'INSERT INTO jobs (id, original_filename, upload_path, status, lineage_id, document_version, created_at, updated_at)'
                " VALUES (:id, 'a', 'a', 'FINISHED', :lineage, :version, now(), now())"
            ), {'id': job_id, 'lineage': lineage, 'version': version})
            conn.execute(text(
                'INSERT INTO document_releases'
                ' (id, job_id, created_at, updated_at, markdown_snapshot, markdown_sha256, payload, status)'
                " VALUES (:id, :id, now(), now(), '#', 'x', '{}', 'sent')"
            ), {'id': job_id})
    yield sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    engine.dispose()


def _tags(sessions, job_id: str) -> list[str]:
    with sessions() as db:
        return sorted(tag.name for tag in db.get(Job, job_id).tags)


def _new_version(db, tags_from: str = 'v2') -> Job:
    job = Job(
        id='v3', original_filename='a', upload_path='a', status=JobStatus.FINISHED, previous_job_id=tags_from,
        document_version=3, created_at=datetime.now(timezone.utc), tags=inherited_tags(db, tags_from),
    )
    db.add(job)
    db.flush()
    return job


def test_set_tags_statements(sessions):
    with sessions() as db:
        updated_at = db.get(Job, 'v1').updated_at
        document_freshness.set_tags(db, db.get(Job, 'v2'), ['vertrag', 'arbeitsrecht'])
        db.commit()
        # Both released versions of the lineage (v1 was delivered), not the other document.
        assert set(db.scalars(select(KnowledgeMetadataUpdate.job_id))) == {'v1', 'v2'}
        assert db.get(Job, 'v1').updated_at == updated_at
        assert document_freshness.metadata_payload(db.get(Job, 'v1'))['tags'] == ['arbeitsrecht', 'vertrag']
    assert _tags(sessions, 'v1') == _tags(sessions, 'v2') == ['arbeitsrecht', 'vertrag']
    assert _tags(sessions, 'other') == []
    with sessions() as db:
        document_freshness.set_tags(db, db.get(Job, 'v1'), ['vertrag'])
        db.commit()
    assert _tags(sessions, 'v2') == ['vertrag']


def _migration_0084():
    path = BACKEND_DIR / 'alembic' / 'versions' / '0084_document_tags.py'
    spec = importlib.util.spec_from_file_location('migration_0084', path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    return migration


def test_backfill_takes_edited_tags_and_keeps_imported_ones(sessions):
    migration = _migration_0084()
    with sessions() as db:
        for job_id in ('v2', 'other'):
            document_freshness.set_tags(db, db.get(Job, job_id), ['entwurf'])
        for job_id, mode, markdown in (
            ('v1', 'accurate', '---\ntags: ["a\\0b", vertrag]\n---\n'),
            ('v2', 'accurate', None),
            ('other', 'import', '---\ntags: [vertrag]\n---\n'),
        ):
            db.execute(text('UPDATE jobs SET result_markdown = :markdown, processing_info = :info WHERE id = :id'), {
                'id': job_id, 'markdown': markdown,
                'info': json.dumps({'settings': {'mode': mode}, 'portal_edit': {'by': 'anna'}}),
            })
        db.execute(text("UPDATE document_releases SET payload = :payload WHERE job_id = 'v2'"),
                   {'payload': json.dumps({'frontmatter': {'tags': ['frist']}})})
        db.execute(text('DELETE FROM knowledge_metadata_updates'))
        migration._backfill_job_tags(db.connection())
        migration._queue_metadata_updates(db.connection())
        db.commit()
        queued = db.scalars(select(KnowledgeMetadataUpdate)).all()
        assert {row.job_id for row in queued} == {'v2', 'other'}
        assert all(row.next_attempt_at > row.requested_at for row in queued)
    assert _tags(sessions, 'v1') == ['ab', 'vertrag']
    assert _tags(sessions, 'v2') == ['frist']
    assert _tags(sessions, 'other') == ['entwurf', 'vertrag']


def test_backfill_accepts_a_tag_an_upload_creates_at_the_same_time(sessions):
    migration = _migration_0084()
    with sessions() as db:
        db.execute(text("UPDATE jobs SET result_markdown = :markdown WHERE id = 'v1'"),
                   {'markdown': '---\ntags: [frist, vertrag]\n---\n'})
        db.commit()
    failures = []
    done = threading.Event()

    def backfill():
        try:
            with sessions() as db:
                migration._backfill_job_tags(db.connection())
                db.commit()
        except Exception as exc:
            failures.append(exc)
        done.set()

    with sessions() as uploading:
        uploading.add(Tag(id='upload', name='vertrag', jobs=[uploading.get(Job, 'v1')]))
        uploading.flush()
        thread = threading.Thread(target=backfill)
        thread.start()
        assert not done.wait(0.5)
        uploading.commit()
        thread.join(10)
    assert done.is_set() and failures == []
    assert _tags(sessions, 'v1') == ['frist', 'vertrag']
    with sessions() as db:
        assert db.scalar(select(Tag.id).where(Tag.name == 'vertrag')) == 'upload'


@pytest.mark.parametrize('change', ['upload', 'set_tags'])
def test_migration_does_not_deadlock_with_tags_written_meanwhile(sessions, change):
    cfg = Config()
    cfg.set_main_option('script_location', str(BACKEND_DIR / 'alembic'))
    command.downgrade(cfg, '0083_identity_search_settings')
    with sessions() as db:
        for job_id, tags in (('other', 'aaa, ccc'), ('v1', 'bbb')):
            db.execute(text('UPDATE jobs SET result_markdown = :markdown WHERE id = :id'),
                       {'id': job_id, 'markdown': f'---\ntags: [{tags}]\n---\n'})
        db.commit()
    failures = []

    def migrate():
        try:
            command.upgrade(cfg, '0084_document_tags')
        except Exception as exc:
            failures.append(exc)

    with sessions() as writing:
        if change == 'upload':
            writing.add(Tag(id='upload', name='bbb'))
            writing.flush()
        else:
            writing.execute(select(Job.id).where(Job.id == 'v1').with_for_update())
        thread = threading.Thread(target=migrate)
        thread.start()
        thread.join(1)
        assert thread.is_alive()
        document_freshness._tag_ids(writing, ['aaa'])
        writing.commit()
        thread.join(10)
    assert not thread.is_alive() and failures == []
    assert _tags(sessions, 'other') == ['aaa', 'ccc']
    assert _tags(sessions, 'v1') == ['bbb']


def test_a_version_added_at_the_same_time_gets_the_tags(sessions):
    """The new version read the old tags of its predecessor but is not
    committed yet: the change of the lineage waits for it and then finds it."""
    with sessions() as adding:
        _new_version(adding)
        done = threading.Event()

        def change():
            with sessions() as db:
                document_freshness.set_tags(db, db.get(Job, 'v2'), ['neu'])
                db.commit()
            done.set()

        thread = threading.Thread(target=change)
        thread.start()
        assert not done.wait(0.5)
        adding.commit()
        thread.join(10)
        assert done.is_set()
    assert _tags(sessions, 'v1') == _tags(sessions, 'v2') == _tags(sessions, 'v3') == ['neu']


def test_a_version_added_during_a_change_reads_the_new_tags(sessions):
    """The other way round: the change holds the lineage, the new version
    waits for it before it reads its predecessor's tags."""
    with sessions() as changing:
        document_freshness.set_tags(changing, changing.get(Job, 'v2'), ['neu'])
        done = threading.Event()

        def add():
            with sessions() as db:
                _new_version(db)
                db.commit()
            done.set()

        thread = threading.Thread(target=add)
        thread.start()
        assert not done.wait(0.5)
        changing.commit()
        thread.join(10)
        assert done.is_set()
    assert _tags(sessions, 'v3') == ['neu']


def test_two_changes_create_the_same_tag_once(sessions):
    errors: list[Exception] = []
    with sessions() as first:
        document_freshness.set_tags(first, first.get(Job, 'v2'), ['gemeinsam', 'eins'])
        done = threading.Event()

        def second():
            try:
                with sessions() as db:
                    document_freshness.set_tags(db, db.get(Job, 'other'), ['gemeinsam'])
                    db.commit()
            except Exception as exc:  # reported by the assert below
                errors.append(exc)
            done.set()

        thread = threading.Thread(target=second)
        thread.start()
        # Its insert of the same name waits for the first transaction.
        assert not done.wait(0.5)
        first.commit()
        thread.join(10)
        assert done.is_set() and errors == []
    with sessions() as db:
        assert db.scalar(select(func.count(Tag.id)).where(Tag.name == 'gemeinsam')) == 1
    assert _tags(sessions, 'other') == ['gemeinsam']
    assert _tags(sessions, 'v1') == ['eins', 'gemeinsam']


def test_two_changes_creating_the_same_tags_in_another_order_do_not_deadlock(sessions):
    """Tag rows are created in name order: a change typed 'b, a' waits for
    'a' before it holds 'b', so a change creating 'a' and then 'b' (one
    insert, the rows one after another) cannot deadlock with it."""
    errors: list[Exception] = []
    with sessions() as first:
        document_freshness._tag_ids(first, ['a'])
        done = threading.Event()

        def second():
            try:
                with sessions() as db:
                    document_freshness.set_tags(db, db.get(Job, 'other'), ['b', 'a'])
                    db.commit()
            except Exception as exc:  # reported by the assert below
                errors.append(exc)
            done.set()

        thread = threading.Thread(target=second)
        thread.start()
        assert not done.wait(0.5)
        document_freshness._tag_ids(first, ['b'])
        first.commit()
        thread.join(15)
        assert done.is_set() and errors == []
    assert _tags(sessions, 'other') == ['a', 'b']
