"""`tags.name` is VARCHAR(64). SQLite ignores the length, PostgreSQL rejects
a longer value with a DataError that aborts the whole transaction -- the
upload's job row, or the imported page's. So only this file can show that
both write paths cut a tag to the column width before the INSERT.
"""

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.api import routes
from app.models.models import TAG_NAME_MAX_CHARS, Job, JobStatus, User, UserRole
from app.workers import import_tasks

pytestmark = pytest.mark.postgres

BACKEND_DIR = Path(__file__).resolve().parent.parent


def test_overlong_upload_and_import_tags_are_stored_cut_to_the_column(postgres_url):
    cfg = Config()
    cfg.set_main_option('script_location', str(BACKEND_DIR / 'alembic'))
    command.upgrade(cfg, 'head')
    engine = create_engine(postgres_url, future=True)
    Session = sessionmaker(bind=engine, future=True, autoflush=False, expire_on_commit=False)
    long_upload_tag = 'Ü' + 'u' * 99
    long_path_title = 'Abteilung ' + 'Ä' * 90
    try:
        with Session() as db:
            user = User(username='owner', email='owner@example.com', password_hash='x', role=UserRole.USER, is_active=True)
            db.add(user)
            db.flush()
            upload = Job(
                original_filename='a.pdf', upload_path='/tmp/a.pdf', status=JobStatus.PENDING, owner_id=user.id,
                processing_info={}, content_sha256='0' * 64,
            )
            page = Job(
                original_filename='page.md', upload_path='/tmp/page.md', status=JobStatus.PENDING, owner_id=user.id,
                processing_info={}, content_sha256='1' * 64,
            )
            db.add_all([upload, page])
            # The upload route's path: form field -> _parse_tags -> _attach_tags.
            routes._attach_tags(db, upload, routes._parse_tags(long_upload_tag))
            # The import worker's path, including a run tag stored before
            # run tags were cut (a sync's saved options).
            import_tasks._attach_tags(
                db, page, import_tasks._job_tags({'tags': ['r' * 80], 'path_tags': True}, [long_path_title]),
            )
            db.commit()
            upload_id, page_id = upload.id, page.id

        with Session() as db:
            assert [tag.name for tag in db.get(Job, upload_id).tags] == [long_upload_tag.lower()[:TAG_NAME_MAX_CHARS]]
            assert sorted(tag.name for tag in db.get(Job, page_id).tags) == sorted(
                [long_path_title.lower()[:TAG_NAME_MAX_CHARS], 'r' * TAG_NAME_MAX_CHARS]
            )
    finally:
        engine.dispose()
