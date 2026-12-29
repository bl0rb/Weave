"""PR C1 worker tests: the chunked `import_confluence` task.

Drives the task function directly (no broker) against the shared sqlite test
DB: SessionLocal is monkeypatched to conftest's TestingSessionLocal, the
Confluence client is a fake PageSource, and celery_app.send_task is captured
so chunk continuations and child OCR enqueues can be asserted (and replayed
manually to simulate the queue).
"""

import logging
import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
import yaml
from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import select, update

from app.core.config import settings
from app.models.models import (
    Collection,
    CollectionGrant,
    CollectionRole,
    ImportAuthType,
    ImportRun,
    ImportRunStatus,
    ImportSource,
    Job,
    JobArtifact,
    JobStatus,
    VlConnection,
    WebhookConnection,
    WebhookDelivery,
)
from app.services import document_freshness, security
from app.services.confluence import AttachmentMeta, ConfluenceError, Page, PageContext
from app.workers import import_tasks
from app.workers import tasks as worker_tasks
from app.workers.celery_app import celery_app
from app.workers.import_tasks import import_confluence
from conftest import TestingSessionLocal, create_test_user, stored_bytes, stored_upload

BASE_URL = 'https://acme.example.com'

PNG_BYTES = b'\x89PNG\r\n\x1a\n' + b'fake-png-payload'
PDF_BYTES = b'%PDF-1.4 fake-pdf-payload'
SVG_BYTES = b'<svg xmlns="http://www.w3.org/2000/svg"></svg>'


def _page(page_id: str, title: str, html: str) -> Page:
    return Page(
        id=page_id,
        title=title,
        version=3,
        html=html,
        url=f'{BASE_URL}/wiki/spaces/KEY/pages/{page_id}/{title.replace(" ", "-")}',
    )


def _attachment(page_id: str, filename: str, data: bytes, *, size_bytes: int | None = None) -> AttachmentMeta:
    return AttachmentMeta(
        id=f'att-{filename}',
        filename=filename,
        media_type='application/octet-stream',
        size_bytes=len(data) if size_bytes is None else size_bytes,
        download_url=f'{BASE_URL}/wiki/download/attachments/{page_id}/{filename}',
        page_id=page_id,
        _fetch=lambda: data,
    )


_EMPTY_CONTEXT = PageContext(space_key=None, ancestor_titles=[])


class FakeClient:
    """In-memory PageSource over a small page tree."""

    def __init__(
        self,
        pages: dict[str, Page],
        children: dict[str, list[str]],
        attachments=None,
        root_id: str = '100',
        contexts: dict[str, PageContext] | None = None,
    ):
        self.pages = pages
        self.children = children
        self.attachments = attachments or {}
        self.root_id = root_id
        self.contexts = contexts or {}
        self.fetched: list[str] = []
        self.context_fetched: list[str] = []
        self.on_fetch = None  # optional hook(page_id), for mid-run side effects
        self.fetch_context_error: ConfluenceError | None = None

    def fetch_page(self, page_id: str) -> Page:
        self.fetched.append(page_id)
        if self.on_fetch is not None:
            self.on_fetch(page_id)
        if page_id not in self.pages:
            raise ConfluenceError(f'Confluence API request returned HTTP 404 for page {page_id}', status_code=404)
        return self.pages[page_id]

    def fetch_context(self, page_id: str) -> PageContext:
        self.context_fetched.append(page_id)
        if self.fetch_context_error is not None:
            raise self.fetch_context_error
        return self.contexts.get(page_id, _EMPTY_CONTEXT)

    def iter_children(self, page_id: str):
        return iter(self.children.get(page_id, []))

    def iter_attachments(self, page_id: str):
        return iter(self.attachments.get(page_id, []))

    def resolve_space_root(self, space_key: str) -> str:
        return self.root_id


def _three_page_tree() -> FakeClient:
    pages = {
        '100': _page(
            '100',
            'Root Page',
            '<h1>Welcome</h1>'
            f'<p><a href="{BASE_URL}/wiki/spaces/KEY/pages/101/Child-One">Child One</a></p>'
            '<p><img src="/wiki/download/attachments/100/diagram.png" /></p>',
        ),
        '101': _page('101', 'Child One', '<p>First child body</p>'),
        '102': _page('102', 'Child Two', '<p>Second child body</p>'),
    }
    children = {'100': ['101', '102']}
    attachments = {
        '100': [_attachment('100', 'diagram.png', PNG_BYTES)],
        '101': [_attachment('101', 'report.pdf', PDF_BYTES)],
    }
    return FakeClient(pages, children, attachments)


@pytest.fixture()
def sent(monkeypatch):
    """Route the worker DB at the test DB, capture every send_task, and make
    the fake client injectable via `client_holder`."""
    monkeypatch.setattr(import_tasks, 'SessionLocal', TestingSessionLocal)
    monkeypatch.setattr(worker_tasks, 'SessionLocal', TestingSessionLocal)
    captured: list[tuple[str, list]] = []
    monkeypatch.setattr(celery_app, 'send_task', lambda name, args=None, **kw: captured.append((name, list(args or []))))
    return captured


@pytest.fixture()
def client_holder(monkeypatch):
    holder: dict[str, FakeClient] = {}
    monkeypatch.setattr(import_tasks, 'create_client', lambda **kwargs: holder['client'])
    return holder


def _db():
    return TestingSessionLocal()


def _make_owner():
    suffix = uuid.uuid4().hex[:8]
    return create_test_user(username=f'importer-{suffix}', email=f'importer-{suffix}@example.com')


def _make_source(owner_id: str, *, credential_encrypted: str | None = None) -> str:
    db = _db()
    try:
        source = ImportSource(
            owner_id=owner_id,
            name='Worker Test Confluence',
            base_url=BASE_URL,
            server_kind='cloud',
            api_base_path='/wiki/api/v2',
            auth_type=ImportAuthType.CLOUD_BASIC,
            auth_username='importer@example.com',
            credential_encrypted=credential_encrypted or security.encrypt_import_credential('api-token'),
        )
        db.add(source)
        db.commit()
        return source.id
    finally:
        db.close()


def _make_run(
    owner_id: str,
    source_id: str | None,
    *,
    scope_type: str = 'page',
    scope_value: str = '100',
    options: dict | None = None,
    **overrides,
) -> str:
    base_options = {
        'max_pages': 50,
        'max_depth': 10,
        'include_attachments': True,
        'ocr_attachments': False,
        'ocr_profile_id': None,
        'folder': '',
        'subfolder': '',
        'tags': [],
        'email': '',
    }
    base_options.update(options or {})
    frontier = [[scope_value, 0]] if scope_type == 'page' else []
    db = _db()
    try:
        run = ImportRun(
            source_id=source_id,
            owner_id=owner_id,
            kind='confluence',
            scope_type=scope_type,
            scope_value=scope_value,
            options=base_options,
            state={'frontier': frontier, 'visited': {}, 'errors': []},
            **overrides,
        )
        db.add(run)
        db.commit()
        return run.id
    finally:
        db.close()


def _get_run(run_id: str) -> ImportRun:
    db = _db()
    try:
        run = db.get(ImportRun, run_id)
        db.refresh(run)
        db.expunge(run)
        return run
    finally:
        db.close()


def _frontmatter(markdown: str) -> dict:
    end = markdown.find('\n---\n', 4)
    return yaml.safe_load(markdown[4:end + 1])


def _job_tag_names(job_id: str) -> set[str]:
    db = _db()
    try:
        job = db.get(Job, job_id)
        return {tag.name for tag in job.tags}
    finally:
        db.close()


def _run_jobs(run_id: str) -> list[Job]:
    db = _db()
    try:
        jobs = db.scalars(select(Job).where(Job.import_run_id == run_id).order_by(Job.created_at.asc())).all()
        for job in jobs:
            db.refresh(job)
            db.expunge(job)
        return jobs
    finally:
        db.close()


def _drain_continuations(sent: list[tuple[str, list]], max_rounds: int = 20) -> list[tuple[str, list]]:
    """Replay captured import_confluence continuations (simulating the
    queue); returns the non-continuation sends (e.g. process_job)."""
    others: list[tuple[str, list]] = []
    rounds = 0
    while sent:
        name, args = sent.pop(0)
        if name == 'import_confluence':
            rounds += 1
            assert rounds <= max_rounds, 'continuation loop did not terminate'
            import_confluence(*args)
        else:
            others.append((name, args))
    return others


# --- Registration -------------------------------------------------------------

def test_import_confluence_registered_in_celery_app() -> None:
    # tasks.py must import the module for `celery -A app.workers.tasks` to
    # see it; importing worker_tasks (done at module top) is the trigger.
    assert 'import_confluence' in celery_app.tasks
    assert worker_tasks is not None


# --- Happy path ----------------------------------------------------------------

def test_happy_path_page_tree_imports_all_pages(sent, client_holder) -> None:
    client = _three_page_tree()
    client_holder['client'] = client
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id))

    import_confluence(run_id, 0)
    others = _drain_continuations(sent)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FINISHED
    assert run.finished_at is not None
    assert run.started_at is not None
    assert run.pages_imported == 3
    assert run.pages_discovered == 3
    assert run.pages_failed == 0
    assert run.attachments_saved == 2
    assert run.artifact_bytes == len(PNG_BYTES) + len(PDF_BYTES)
    expected_content = sum(len(p.html.encode('utf-8')) for p in client.pages.values())
    assert run.content_bytes == expected_content
    assert run.root_page_title == 'Root Page'
    assert run.current_page_title == ''
    assert others == []  # ocr_attachments off: no child OCR enqueues

    jobs = _run_jobs(run_id)
    assert len(jobs) == 3
    by_title = {}
    for job in jobs:
        assert job.status == JobStatus.FINISHED
        assert job.owner_id == owner.id
        assert job.upload_path.endswith(f'/{job.id}.html')
        assert job.upload_mime_type == 'text/html'
        assert stored_bytes(job.upload_object_id)  # original export_view HTML retained
        assert job.result_markdown.startswith('---\n')
        settings_info = job.processing_info['settings']
        assert settings_info['mode'] == 'import'
        # Default folder groups the run for the folder browser.
        assert settings_info['folder'] == 'imports/root-page'
        assert settings_info['import']['source_page_id'] in client.pages
        assert job.processing_info['execution'] == {'status': 'finished', 'engine': 'confluence-import'}
        by_title[settings_info['import']['source_page_id']] = job

    root_job = by_title['100']
    assert root_job.original_filename == 'root-page.md'
    assert 'title: Root Page' in root_job.result_markdown
    # Inline image rewritten to the stored artifact reference.
    assert 'artifacts/diagram.png' in root_job.result_markdown
    # Cross-page link rewritten to the internal job link by the finalize pass.
    assert f'/jobs/{by_title["101"].id}' in root_job.result_markdown
    assert '/pages/101/' not in root_job.result_markdown

    db = _db()
    try:
        artifacts = db.scalars(select(JobArtifact).where(JobArtifact.job_id == root_job.id)).all()
        assert [(a.filename, a.kind, a.content_type) for a in artifacts] == [('diagram.png', 'image', 'image/png')]
        pdf_artifacts = db.scalars(select(JobArtifact).where(JobArtifact.job_id == by_title['101'].id)).all()
        assert [(a.filename, a.kind, a.content_type) for a in pdf_artifacts] == [
            ('report.pdf', 'attachment', 'application/pdf')
        ]
    finally:
        db.close()


def test_space_scope_resolves_root_on_first_chunk(sent, client_holder) -> None:
    client = _three_page_tree()
    client_holder['client'] = client
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id), scope_type='space', scope_value='KEY')

    import_confluence(run_id, 0)
    _drain_continuations(sent)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FINISHED
    assert run.pages_imported == 3
    jobs = _run_jobs(run_id)
    # Space runs default the folder to the space-key slug.
    assert all(j.processing_info['settings']['folder'] == 'imports/key' for j in jobs)


# --- Lease claim / reclaim / duplicate delivery --------------------------------

def test_stale_lease_reclaim_resumes_partially_progressed_run(sent, client_holder) -> None:
    # The spec-3 resume contract against a run with REAL partial progress:
    # page 100 was already imported and committed by the dead execution, the
    # persisted frontier holds the remaining children. The reclaim must
    # import exactly the remaining pages -- no duplicate Job for a visited
    # page, no re-fetch of it, counters advancing from the persisted values.
    client = _three_page_tree()
    client_holder['client'] = client
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id))

    imported_job_id = str(uuid.uuid4())
    db = _db()
    try:
        db.add(
            Job(
                id=imported_job_id,
                original_filename='root-page.md',
                upload_path=f'imports/root-page/{imported_job_id}/{imported_job_id}.html',
                status=JobStatus.FINISHED,
                owner_id=owner.id,
                import_run_id=run_id,
                result_markdown='---\ntitle: Root Page\n---\n\nbody\n',
                processing_info={'settings': {'mode': 'import', 'import': {'source_page_id': '100'}}},
            )
        )
        db.commit()
    finally:
        db.close()

    # Simulate a worker that claimed chunk 0 (chunk_seq now 1), imported page
    # 100 + discovered its children, then died: the redelivered message still
    # carries chunk_seq=0, and the heartbeat is old.
    stale = datetime.now(timezone.utc) - timedelta(seconds=settings.import_stale_run_seconds * 2)
    db = _db()
    try:
        db.execute(
            update(ImportRun)
            .where(ImportRun.id == run_id)
            .values(
                status=ImportRunStatus.RUNNING,
                chunk_seq=1,
                started_at=stale,
                updated_at=stale,
                pages_imported=1,
                pages_discovered=3,
                root_page_title='Root Page',
                state={'frontier': [['101', 1], ['102', 1]], 'visited': {'100': imported_job_id}, 'errors': []},
            )
        )
        db.commit()
    finally:
        db.close()

    import_confluence(run_id, 0)
    _drain_continuations(sent)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FINISHED
    assert run.pages_imported == 3
    assert run.pages_failed == 0
    assert run.chunk_seq >= 2  # reclaim re-incremented the lease
    # The already-imported page was neither re-fetched nor re-imported.
    assert client.fetched == ['101', '102']
    jobs = _run_jobs(run_id)
    assert len(jobs) == 3
    page_100_jobs = [
        j for j in jobs if j.processing_info['settings']['import']['source_page_id'] == '100'
    ]
    assert [j.id for j in page_100_jobs] == [imported_job_id]


def test_duplicate_delivery_with_live_owner_is_a_noop(sent, client_holder) -> None:
    client = _three_page_tree()
    client_holder['client'] = client
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id))

    db = _db()
    try:
        db.execute(
            update(ImportRun)
            .where(ImportRun.id == run_id)
            .values(status=ImportRunStatus.RUNNING, chunk_seq=1, updated_at=datetime.now(timezone.utc))
        )
        db.commit()
    finally:
        db.close()

    import_confluence(run_id, 0)  # stale message while the owner is healthy

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.RUNNING
    assert run.chunk_seq == 1
    assert client.fetched == []  # no page was touched
    assert sent == []
    assert _run_jobs(run_id) == []


def test_run_flipped_terminal_mid_chunk_stops_execution_without_resurrection(sent, client_holder) -> None:
    # The API cap-reaper can flip a stale-looking run to FAILED while its
    # worker is actually alive. The next lease-guarded commit must observe
    # that (status no longer 'running'), abandon all pending writes, and
    # never resurrect the run to FINISHED.
    client = _three_page_tree()
    client_holder['client'] = client
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id))

    def reap(page_id: str) -> None:
        if page_id == '101':
            db = _db()
            try:
                db.execute(
                    update(ImportRun)
                    .where(ImportRun.id == run_id)
                    .values(status=ImportRunStatus.FAILED, error_message='worker lost; run stalled')
                )
                db.commit()
            finally:
                db.close()

    client.on_fetch = reap

    import_confluence(run_id, 0)
    _drain_continuations(sent)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FAILED  # not resurrected
    assert run.error_message == 'worker lost; run stalled'
    # Page 100 was committed before the flip; page 101's partial work was
    # rolled back by the lease guard.
    jobs = _run_jobs(run_id)
    assert [j.processing_info['settings']['import']['source_page_id'] for j in jobs] == ['100']


# --- Soft time limit ------------------------------------------------------------

def test_soft_time_limit_requeues_and_reimports_in_flight_page(sent, client_holder) -> None:
    # Spec 3 resume contract: the page that was in flight when the soft limit
    # fired must be re-imported by the continuation, not silently dropped
    # (it was already popped from the in-memory frontier).
    client = _three_page_tree()
    client_holder['client'] = client
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id))

    armed = {'fire': True}

    def explode(page_id: str) -> None:
        if page_id == '101' and armed['fire']:
            armed['fire'] = False
            raise SoftTimeLimitExceeded()

    client.on_fetch = explode

    import_confluence(run_id, 0)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.RUNNING
    assert run.pages_imported == 1
    # The in-flight page is back at the head of the persisted frontier and
    # not falsely marked visited -- with its discovered path/parent context
    # intact (spec AUFGABE 1), not silently dropped by the re-insert.
    assert run.state['frontier'][0] == ['101', 1, ['Root Page'], '100']
    assert '101' not in run.state['visited']
    assert sent == [('import_confluence', [run_id, 1])]

    _drain_continuations(sent)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FINISHED
    assert run.pages_imported == 3
    assert run.pages_failed == 0
    assert client.fetched.count('101') == 2  # aborted attempt + re-import
    jobs = _run_jobs(run_id)
    page_ids = [j.processing_info['settings']['import']['source_page_id'] for j in jobs]
    assert sorted(page_ids) == ['100', '101', '102']  # exactly once each


# --- Cancel --------------------------------------------------------------------

def test_cancel_before_first_chunk_cancels_without_fetching(sent, client_holder) -> None:
    client = _three_page_tree()
    client_holder['client'] = client
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id), cancel_requested=True)

    import_confluence(run_id, 0)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.CANCELLED
    assert run.finished_at is not None
    assert client.fetched == []


def test_cancel_mid_run_stops_between_pages_and_keeps_jobs(sent, client_holder) -> None:
    client = _three_page_tree()
    client_holder['client'] = client
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id))

    def flip_cancel(page_id: str) -> None:
        if page_id == '100':
            db = _db()
            try:
                db.execute(update(ImportRun).where(ImportRun.id == run_id).values(cancel_requested=True))
                db.commit()
            finally:
                db.close()

    client.on_fetch = flip_cancel

    import_confluence(run_id, 0)
    _drain_continuations(sent)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.CANCELLED
    assert run.finished_at is not None
    assert run.pages_imported == 1  # root imported, children never fetched
    assert client.fetched == ['100']
    assert len(_run_jobs(run_id)) == 1  # created jobs are kept


# --- Caps ----------------------------------------------------------------------

def test_page_cap_stops_discovery_and_finishes(sent, client_holder) -> None:
    client = _three_page_tree()
    client_holder['client'] = client
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id), options={'max_pages': 2})

    import_confluence(run_id, 0)
    _drain_continuations(sent)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FINISHED
    assert run.pages_imported == 2
    assert run.pages_discovered == 2
    assert len(_run_jobs(run_id)) == 2


def test_byte_cap_finishes_partially_with_note(sent, client_holder, monkeypatch) -> None:
    client = _three_page_tree()
    client_holder['client'] = client
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id))
    monkeypatch.setattr(settings, 'import_run_max_total_bytes', 10)

    import_confluence(run_id, 0)
    _drain_continuations(sent)

    run = _get_run(run_id)
    # Terminal state per spec 5.4: the cap ends discovery gracefully -- the
    # run FINISHES (not fails) with a note in state.errors.
    assert run.status == ImportRunStatus.FINISHED
    assert run.pages_imported == 0
    assert run.state['frontier'] == []
    assert any('byte cap' in e['error'] for e in run.state['errors'])


def test_max_depth_zero_imports_only_the_root(sent, client_holder) -> None:
    client = _three_page_tree()
    client_holder['client'] = client
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id), options={'max_depth': 0})

    import_confluence(run_id, 0)
    _drain_continuations(sent)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FINISHED
    assert run.pages_imported == 1


# --- Chunking ------------------------------------------------------------------

def test_chunk_continuation_re_enqueues_with_new_seq(sent, client_holder, monkeypatch) -> None:
    client = _three_page_tree()
    client_holder['client'] = client
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id))
    monkeypatch.setattr(settings, 'import_chunk_pages', 1)

    import_confluence(run_id, 0)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.RUNNING
    assert run.pages_imported == 1
    assert run.chunk_seq == 1
    assert sent == [('import_confluence', [run_id, 1])]

    _drain_continuations(sent)
    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FINISHED
    assert run.pages_imported == 3
    # 3 pages at 1 page/chunk: seq incremented once per chunk execution.
    assert run.chunk_seq >= 3


def test_chunk_time_budget_ends_chunk_with_continuation(sent, client_holder, monkeypatch, caplog) -> None:
    # Far below import_chunk_pages (25): the time budget, not the page
    # count, ends the chunk, and the continuation picks up the rest. A flat
    # tree without body links: every page is queued exactly once, so a page
    # the budget check dropped would stay missing.
    pages = {pid: _page(pid, f'Page {pid}', f'<p>Body {pid}</p>') for pid in ('100', '101', '102', '103')}
    client = FakeClient(pages, {'100': ['101', '102', '103']}, {})
    client_holder['client'] = client
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id))
    monkeypatch.setattr(import_tasks, '_import_chunk_budget_seconds', lambda: 0.0)

    with caplog.at_level(logging.INFO, logger='app.workers.import_tasks'):
        import_confluence(run_id, 0)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.RUNNING
    assert run.pages_imported == 1
    assert sent == [('import_confluence', [run_id, 1])]
    assert any('chunk time budget reached' in r.getMessage() for r in caplog.records)

    _drain_continuations(sent)
    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FINISHED
    assert run.pages_imported == 4
    page_ids = [j.processing_info['settings']['import']['source_page_id'] for j in _run_jobs(run_id)]
    assert sorted(page_ids) == ['100', '101', '102', '103']  # exactly once each


def test_chunk_time_budget_always_imports_at_least_one_page(sent, client_holder, monkeypatch) -> None:
    # An exhausted budget still lets every chunk import one page: the run
    # finishes instead of re-enqueueing empty chunks forever.
    client = _three_page_tree()
    client_holder['client'] = client
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id))
    monkeypatch.setattr(import_tasks, '_import_chunk_budget_seconds', lambda: -1.0)

    import_confluence(run_id, 0)
    assert _get_run(run_id).pages_imported == 1
    rounds = 0
    while sent:
        name, args = sent.pop(0)
        assert name == 'import_confluence'
        before = _get_run(run_id).pages_imported
        import_confluence(*args)
        rounds += 1
        assert rounds <= 5
        assert _get_run(run_id).pages_imported == before + 1
    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FINISHED
    assert run.pages_imported == 3
    assert rounds == 2


def test_chunk_time_budget_counts_from_the_chunk_start(sent, client_holder, monkeypatch) -> None:
    # Each page takes 6 s on a fake clock, the budget is 10 s: the chunk
    # imports two pages (6 s < 10 s after the first, 12 s >= 10 s after the
    # second), not one page per budget.
    from types import SimpleNamespace

    clock = {'now': 0.0}
    monkeypatch.setattr(import_tasks, 'time', SimpleNamespace(monotonic=lambda: clock['now']))
    monkeypatch.setattr(import_tasks, '_import_chunk_budget_seconds', lambda: 10.0)
    client = _three_page_tree()
    client.on_fetch = lambda page_id: clock.__setitem__('now', clock['now'] + 6.0)
    client_holder['client'] = client
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id))

    import_confluence(run_id, 0)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.RUNNING
    assert run.pages_imported == 2
    assert sent == [('import_confluence', [run_id, 1])]

def test_chunk_time_budget_is_capped_by_the_soft_time_limit(monkeypatch) -> None:
    monkeypatch.setattr(settings, 'import_chunk_budget_seconds', 300)
    monkeypatch.setattr(settings, 'celery_task_soft_time_limit_seconds', 1500)
    assert import_tasks._import_chunk_budget_seconds() == 300
    # A short soft limit leaves room for the commit and the continuation.
    monkeypatch.setattr(settings, 'celery_task_soft_time_limit_seconds', 500)
    assert import_tasks._import_chunk_budget_seconds() == 200


# --- Attachments ---------------------------------------------------------------

def test_ocr_attachment_spawns_child_job(sent, client_holder) -> None:
    client = _three_page_tree()
    client_holder['client'] = client
    owner = _make_owner()
    run_id = _make_run(
        owner.id,
        _make_source(owner.id),
        options={'ocr_attachments': True, 'ocr_profile_id': 'ppocrv6_small'},
    )

    import_confluence(run_id, 0)
    others = _drain_continuations(sent)

    jobs = _run_jobs(run_id)
    children = [j for j in jobs if j.processing_info['settings']['mode'] == 'import_attachment']
    assert len(children) == 1
    child = children[0]
    assert child.status == JobStatus.PENDING
    assert child.processing_info['execution'] == {'status': 'queued'}  # The PENDING sweep may re-send it
    assert child.original_filename == 'report.pdf'
    assert child.upload_path.endswith(f'/{child.id}.pdf')  # real extension: the worker needs the suffix
    assert stored_bytes(child.upload_object_id) == PDF_BYTES
    assert child.upload_mime_type == 'application/pdf'
    parent_id = child.processing_info['settings']['import']['parent_job_id']
    parent = next(j for j in jobs if j.id == parent_id)
    assert parent.processing_info['settings']['import']['source_page_id'] == '101'
    # Enqueued through the existing OCR pipeline once at the page commit and
    # once more by the finalize backstop sweep for still-PENDING children
    # (idempotent: process_job's PENDING->RUNNING claim absorbs duplicates).
    assert others == [('process_job', [child.id, 'ppocrv6_small', 'import_attachment', '', None])] * 2
    # The png inline image is stored as kind='image' and does NOT spawn a child.
    db = _db()
    try:
        image_kinds = db.scalars(select(JobArtifact.kind).where(JobArtifact.filename == 'diagram.png')).all()
        assert 'image' in image_kinds
    finally:
        db.close()


def _make_vl_connection(*, name: str = 'Attach VL', enabled: bool = True) -> VlConnection:
    db = _db()
    try:
        connection = VlConnection(
            name=name,
            base_url='https://vl.example.com',
            model='vl-model',
            api_key_encrypted=security.encrypt_vl_api_key('secret-key'),
            system_prompt='',
            enabled=enabled,
        )
        db.add(connection)
        db.commit()
        db.refresh(connection)
        db.expunge(connection)
        return connection
    finally:
        db.close()


def test_ocr_attachment_with_vl_profile_gets_vl_settings_and_dispatches_openai_vision(sent, client_holder) -> None:
    client = _three_page_tree()
    client_holder['client'] = client
    owner = _make_owner()
    connection = _make_vl_connection(name='Attach Vision')
    run_id = _make_run(
        owner.id,
        _make_source(owner.id),
        options={'ocr_attachments': True, 'ocr_profile_id': f'vl:{connection.id}'},
    )

    import_confluence(run_id, 0)
    others = _drain_continuations(sent)

    jobs = _run_jobs(run_id)
    children = [j for j in jobs if j.processing_info['settings']['mode'] == 'import_attachment']
    assert len(children) == 1
    child = children[0]
    child_settings = child.processing_info['settings']
    # Display value stays 'vl:<connection_id>' -- see resolve_profile_selection.
    assert child_settings['profile_id'] == f'vl:{connection.id}'
    assert child_settings['vl_connection_id'] == connection.id
    assert child_settings['variant_label'] == 'Attach Vision'
    # Dispatched with the real pipeline id (both the page-commit send and the
    # finalize backstop sweep), never the raw 'vl:<connection_id>' display
    # value -- see effective_pipeline_profile_id.
    assert others == [('process_job', [child.id, 'openai_vision', 'import_attachment', '', None])] * 2


def test_finalize_backstop_send_failure_does_not_abort_other_children_or_run(monkeypatch, client_holder) -> None:
    """SH-04: a broker error re-sending one PENDING child at finalize must
    not abort the backstop loop for the rest, and the run must still commit
    FINISHED (the crash used to happen in the middle of the bare send loop,
    with no try/except)."""
    monkeypatch.setattr(import_tasks, 'SessionLocal', TestingSessionLocal)
    monkeypatch.setattr(worker_tasks, 'SessionLocal', TestingSessionLocal)
    pages = {'300': _page('300', 'Two Attachments', '<p>body</p>')}
    attachments = {'300': [_attachment('300', 'a.pdf', PDF_BYTES), _attachment('300', 'b.pdf', PDF_BYTES)]}
    client_holder['client'] = FakeClient(pages, {}, attachments, root_id='300')

    owner = _make_owner()
    run_id = _make_run(
        owner.id, _make_source(owner.id),
        scope_value='300',
        options={'ocr_attachments': True, 'ocr_profile_id': 'ppocrv6_small'},
    )

    calls: list[tuple[str, list]] = []
    process_job_call_count = 0

    def flaky_send(name, args=None, **kw):
        nonlocal process_job_call_count
        args = list(args or [])
        calls.append((name, args))
        if name == 'process_job':
            process_job_call_count += 1
            # Fail the finalize backstop's first re-send (calls 1-2 are the
            # per-page-commit sends, made before the run ever finalizes).
            if process_job_call_count == 3:
                raise ConnectionError('broker unavailable')

    monkeypatch.setattr(celery_app, 'send_task', flaky_send)

    import_confluence(run_id, 0)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FINISHED

    process_job_sends = [args for name, args in calls if name == 'process_job']
    # 2 page-commit sends + 2 backstop sends: one backstop send raised, but
    # the other child's backstop send still went out.
    assert len(process_job_sends) == 4
    jobs = _run_jobs(run_id)
    children = [j for j in jobs if j.processing_info['settings']['mode'] == 'import_attachment']
    assert len(children) == 2
    backstop_child_ids = {args[0] for args in process_job_sends[2:]}
    assert backstop_child_ids == {child.id for child in children}


def test_a_sync_keeps_the_classification_of_an_attachment(sent, client_holder) -> None:
    """A changed page brings its changed attachments as new documents. Without the
    owner's exception a confidential one would take the value of its space,
    which here allows telling it to customers."""
    client = _three_page_tree()
    client_holder['client'] = client
    owner = _make_owner()
    source_id = _make_source(owner.id)
    with _db() as db:
        slug = f'space-{uuid.uuid4().hex[:8]}'
        space = Collection(slug=slug, name=slug, classification='public')
        space.grants.append(CollectionGrant(user_id=owner.id, role=CollectionRole.OWNER))
        db.add(space)
        db.commit()
        space_id = space.id

    def sync(version: int, *, files: bool = True) -> dict[str, Job]:
        client.attachments['101'] = [
            _attachment('101', name, PDF_BYTES + str(version).encode()) for name in ('report.pdf', 'plain.pdf')
        ] if files else []
        client.pages['101'] = replace(client.pages['101'], version=version, html=f'<p>version {version}</p>')
        run_id = _make_run(owner.id, source_id, options={
            'ocr_attachments': True, 'ocr_profile_id': 'ppocrv6_small', 'collection_id': space_id,
            'is_refresh': version > 1,
        })
        import_confluence(run_id, 0)
        _drain_continuations(sent)
        return {job.original_filename: job for job in _run_jobs(run_id)}

    def classify(job: Job, value: str | None) -> None:
        with _db() as db:
            document_freshness.set_classification(db, db.get(Job, job.id), value)
            db.commit()

    classify(sync(1)['report.pdf'], 'confidential')
    second = sync(2)
    assert second['report.pdf'].document_version == 1  # a new document, as before
    assert second['report.pdf'].classification == 'confidential'
    assert second['plain.pdf'].classification is None

    # Also after a sync that could not fetch the file.
    assert 'report.pdf' not in sync(3, files=False)
    fourth = sync(4)
    assert fourth['report.pdf'].classification == 'confidential'

    # Two documents of the same name: the strictest, also that of the space.
    with _db() as db:
        twin = db.get(Job, fourth['plain.pdf'].id)
        twin.original_filename = 'report.pdf'
        db.commit()
    assert sync(5)['report.pdf'].classification == 'confidential'

    # An exception taken back stays taken back.
    classify(sync(6)['report.pdf'], None)
    assert sync(7)['report.pdf'].classification is None


def test_an_unchanged_attachment_is_not_imported_again_with_a_changed_page(sent, client_holder) -> None:
    client = client_holder['client'] = _three_page_tree()
    owner = _make_owner()
    source_id = _make_source(owner.id)

    def sync(version: int, data: bytes = PDF_BYTES) -> tuple[Job, list[Job]]:
        client.pages['101'] = replace(client.pages['101'], version=version, html=f'<p>version {version}</p>')
        client.attachments['101'] = [_attachment('101', 'report.pdf', data)]
        run_id = _make_run(owner.id, source_id, options={
            'ocr_attachments': True, 'ocr_profile_id': 'ppocrv6_small', 'is_refresh': version > 1,
        })
        import_confluence(run_id, 0)
        _drain_continuations(sent)
        jobs = _run_jobs(run_id)
        [page] = [job for job in jobs if job.processing_info['settings']['import']['source_page_id'] == '101'
                  and job.processing_info['settings']['mode'] == 'import']
        return page, [job for job in jobs if job.processing_info['settings']['mode'] == 'import_attachment']

    def artifacts(job: Job) -> list[str]:
        with _db() as db:
            return list(db.scalars(select(JobArtifact.filename).where(JobArtifact.job_id == job.id)))

    _, [first] = sync(1)
    for version in (2, 3):
        page, children = sync(version)
        assert page.document_version == version
        assert artifacts(page) == ['report.pdf']
        assert children == []

    changed = PDF_BYTES + b' changed'
    _, [second] = sync(4, changed)
    assert (second.document_version, second.previous_job_id) == (1, None)
    assert sync(5, changed)[1] == []

    with _db() as db:
        db.get(Job, second.id).status = JobStatus.FAILED
        db.commit()
    assert len(sync(6, changed)[1]) == 1


def test_a_forced_reimport_chains_an_attachment_that_later_page_versions_skipped(sent, client_holder) -> None:
    client = client_holder['client'] = _three_page_tree()
    owner = _make_owner()
    source_id = _make_source(owner.id)
    options = {'ocr_attachments': True, 'ocr_profile_id': 'ppocrv6_small'}

    def run(**extra) -> list[Job]:
        run_id = _make_run(owner.id, source_id, options={**options, **extra})
        import_confluence(run_id, 0)
        _drain_continuations(sent)
        return [job for job in _run_jobs(run_id) if job.processing_info['settings']['mode'] == 'import_attachment']

    [first] = run()
    client.pages['101'] = replace(client.pages['101'], version=4, html='<p>new</p>')
    assert run(is_refresh=True) == []
    [forced] = run(is_refresh=True, force_reimport=True)
    assert (forced.document_version, forced.previous_job_id) == (2, first.id)


def test_attachment_rules_svg_never_image_and_magic_bytes_enforced(sent, client_holder) -> None:
    pages = {'200': _page('200', 'Attachment Rules', '<p>body</p>')}
    attachments = {
        '200': [
            _attachment('200', 'vector.svg', SVG_BYTES),
            _attachment('200', 'fake.png', b'not-a-real-png'),
            _attachment('200', 'notes.txt', b'plain text notes'),
        ]
    }
    client = FakeClient(pages, {}, attachments)
    client_holder['client'] = client
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id), scope_value='200')

    import_confluence(run_id, 0)
    _drain_continuations(sent)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FINISHED
    job = _run_jobs(run_id)[0]
    db = _db()
    try:
        artifacts = db.scalars(select(JobArtifact).where(JobArtifact.job_id == job.id)).all()
        stored = {a.filename: (a.kind, a.content_type) for a in artifacts}
    finally:
        db.close()
    # SVG stored, but never as kind='image' (inline-SVG XSS vector).
    assert stored['vector.svg'] == ('attachment', 'image/svg+xml')
    # .png whose bytes are not a PNG is skipped entirely.
    assert 'fake.png' not in stored
    assert stored['notes.txt'] == ('attachment', 'text/plain')
    assert run.attachments_saved == 2


def test_include_attachments_false_skips_storage_and_keeps_absolute_image_urls(sent, client_holder) -> None:
    client = _three_page_tree()
    client_holder['client'] = client
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id), options={'include_attachments': False})

    import_confluence(run_id, 0)
    _drain_continuations(sent)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FINISHED
    assert run.attachments_saved == 0
    assert run.artifact_bytes == 0
    jobs = _run_jobs(run_id)
    root = next(j for j in jobs if j.processing_info['settings']['import']['source_page_id'] == '100')
    # No artifacts will ever exist for this run, so the inline image keeps
    # its absolute source URL instead of a dangling artifacts/ reference.
    assert 'artifacts/' not in root.result_markdown
    assert f'{BASE_URL}/wiki/download/attachments/100/diagram.png' in root.result_markdown
    db = _db()
    try:
        assert db.scalars(select(JobArtifact).where(JobArtifact.job_id.in_([j.id for j in jobs]))).all() == []
    finally:
        db.close()


def test_colliding_sanitized_filenames_deduped_with_visible_note(sent, client_holder) -> None:
    # 'a b.png' and 'a_b.png' both sanitize to 'a_b.png'; the second is
    # stored under a '-2' suffix which the converted markdown cannot know
    # about, so the rename must at least be surfaced in state.errors.
    pages = {'400': _page('400', 'Dupes', '<p>body</p>')}
    attachments = {
        '400': [
            _attachment('400', 'a b.png', PNG_BYTES),
            _attachment('400', 'a_b.png', PNG_BYTES),
        ]
    }
    client = FakeClient(pages, {}, attachments)
    client_holder['client'] = client
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id), scope_value='400')

    import_confluence(run_id, 0)
    _drain_continuations(sent)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FINISHED
    job = _run_jobs(run_id)[0]
    db = _db()
    try:
        stored = sorted(db.scalars(select(JobArtifact.filename).where(JobArtifact.job_id == job.id)).all())
    finally:
        db.close()
    assert stored == ['a_b-2.png', 'a_b.png']
    assert any("'a_b-2.png'" in e['error'] for e in run.state['errors'])


def test_oversized_attachment_skipped_with_error_note(sent, client_holder, monkeypatch) -> None:
    pages = {'300': _page('300', 'Big Attachment', '<p>body</p>')}
    attachments = {'300': [_attachment('300', 'big.pdf', PDF_BYTES, size_bytes=10_000_000)]}
    client = FakeClient(pages, {}, attachments)
    client_holder['client'] = client
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id), scope_value='300')
    monkeypatch.setattr(settings, 'import_attachment_max_bytes', 1_000_000)

    import_confluence(run_id, 0)
    _drain_continuations(sent)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FINISHED  # skips never fail the page
    assert run.attachments_saved == 0
    assert any('per-attachment limit' in e['error'] for e in run.state['errors'])


# --- Per-page failure ----------------------------------------------------------

def test_missing_page_fails_that_page_only(sent, client_holder) -> None:
    client = _three_page_tree()
    del client.pages['102']  # 404s when fetched
    client_holder['client'] = client
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id))

    import_confluence(run_id, 0)
    _drain_continuations(sent)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FINISHED
    assert run.pages_imported == 2
    assert run.pages_failed == 1
    assert any(e['page_id'] == '102' for e in run.state['errors'])
    assert run.state['visited']['102'] is None  # not retried on resume


# --- Confluence path/space context (spec AUFGABE 1/2/3) ------------------------

def test_path_context_threaded_from_root_through_children(sent, client_holder) -> None:
    # Root context (fetch_context on the run root) supplies the part of the
    # path ABOVE the crawled subtree; each child's own path is threaded
    # purely from the crawl itself (parent path + parent title) -- no
    # further fetch_context calls needed.
    client = _three_page_tree()
    client.contexts = {'100': PageContext(space_key='DOCS', ancestor_titles=['Space Home'])}
    client_holder['client'] = client
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id))

    import_confluence(run_id, 0)
    _drain_continuations(sent)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FINISHED
    # fetch_context is called exactly once, for the root -- never per child.
    assert client.context_fetched == ['100']

    jobs = _run_jobs(run_id)
    by_page = {j.processing_info['settings']['import']['source_page_id']: j for j in jobs}

    root_meta = _frontmatter(by_page['100'].result_markdown)
    assert root_meta['space'] == 'DOCS'
    assert root_meta['confluence_path'] == ['Space Home']
    assert root_meta['parent_title'] == 'Space Home'
    assert root_meta['depth'] == 1
    # Breadcrumb line directly after the frontmatter fence, then a blank
    # line before the converted body.
    assert '---\n\n> Confluence: Space Home\n\n' in by_page['100'].result_markdown

    child_meta = _frontmatter(by_page['101'].result_markdown)
    assert child_meta['space'] == 'DOCS'
    assert child_meta['confluence_path'] == ['Space Home', 'Root Page']
    assert child_meta['parent_title'] == 'Root Page'
    assert child_meta['depth'] == 2
    assert '> Confluence: Space Home › Root Page' in by_page['101'].result_markdown


def test_resume_tolerates_legacy_two_element_frontier_entries(sent, client_holder) -> None:
    # A frontier persisted by a pre-path-tracking version of this worker:
    # entries are plain [page_id, depth] pairs. Resuming from it must not
    # crash; pages popped from it simply carry an empty path (no
    # confluence_path/space frontmatter, no breadcrumb) and the root-context
    # fetch (gated on pages_discovered == 0) is not re-run for an
    # already-in-progress run.
    client = _three_page_tree()
    client.contexts = {'100': PageContext(space_key='DOCS', ancestor_titles=['Space Home'])}
    client_holder['client'] = client
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id))

    db = _db()
    try:
        db.execute(
            update(ImportRun)
            .where(ImportRun.id == run_id)
            .values(
                pages_discovered=3,
                pages_imported=1,
                root_page_title='Root Page',
                state={'frontier': [['101', 1], ['102', 1]], 'visited': {'100': str(uuid.uuid4())}, 'errors': []},
            )
        )
        db.commit()
    finally:
        db.close()

    import_confluence(run_id, 0)
    _drain_continuations(sent)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FINISHED
    assert run.pages_imported == 3
    assert client.context_fetched == []  # never re-fetched for an already-started run

    jobs = _run_jobs(run_id)
    by_page = {j.processing_info['settings']['import']['source_page_id']: j for j in jobs}
    for page_id in ('101', '102'):
        meta = _frontmatter(by_page[page_id].result_markdown)
        assert 'confluence_path' not in meta
        assert 'space' not in meta
        assert 'children_titles' not in meta


def test_path_tags_option_adds_ancestor_titles_to_job_tags(sent, client_holder) -> None:
    client = _three_page_tree()
    client.contexts = {'100': PageContext(space_key='DOCS', ancestor_titles=['Space Home'])}
    client_holder['client'] = client
    owner = _make_owner()
    run_id = _make_run(
        owner.id, _make_source(owner.id), options={'tags': ['imported'], 'path_tags': True}
    )

    import_confluence(run_id, 0)
    _drain_continuations(sent)

    jobs = _run_jobs(run_id)
    by_page = {j.processing_info['settings']['import']['source_page_id']: j for j in jobs}
    # Lowercased like run and upload tags (routes._parse_tags).
    assert _job_tag_names(by_page['100'].id) == {'imported', 'space home'}
    assert _job_tag_names(by_page['101'].id) == {'imported', 'space home', 'root page'}


def test_path_tags_are_cut_to_the_column_width_and_deduplicated(sent, client_holder) -> None:
    # tags.name is VARCHAR(64): on PostgreSQL a longer ancestor title would
    # abort the page's transaction (tests/test_postgres_tag_length.py).
    long_title = 'Abteilung Personal und Organisation ' + 'Ü' * 60
    client = _three_page_tree()
    client.contexts = {'100': PageContext(space_key='DOCS', ancestor_titles=[long_title, 'IMPORTED'])}
    client_holder['client'] = client
    owner = _make_owner()
    # A run tag saved before run tags were cut (a sync's stored options).
    legacy_run_tag = 'r' * 80
    run_id = _make_run(
        owner.id, _make_source(owner.id), options={'tags': ['imported', legacy_run_tag], 'path_tags': True}
    )

    import_confluence(run_id, 0)
    _drain_continuations(sent)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FINISHED
    jobs = _run_jobs(run_id)
    by_page = {j.processing_info['settings']['import']['source_page_id']: j for j in jobs}
    assert _job_tag_names(by_page['100'].id) == {'imported', 'r' * 64, long_title.lower()[:64]}


def test_path_tags_default_off_leaves_only_run_tags(sent, client_holder) -> None:
    client = _three_page_tree()
    client.contexts = {'100': PageContext(space_key='DOCS', ancestor_titles=['Space Home'])}
    client_holder['client'] = client
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id), options={'tags': ['imported']})

    import_confluence(run_id, 0)
    _drain_continuations(sent)

    jobs = _run_jobs(run_id)
    by_page = {j.processing_info['settings']['import']['source_page_id']: j for j in jobs}
    assert _job_tag_names(by_page['100'].id) == {'imported'}
    assert _job_tag_names(by_page['101'].id) == {'imported'}


def _run_hook(owner_id: str) -> str:
    db = _db()
    try:
        connection = WebhookConnection(
            owner_id=owner_id, name='n8n', url='https://n8n.example.com/webhook/run',
            events=['import_run.finished'], enabled=True,
        )
        db.add(connection)
        db.commit()
        return connection.id
    finally:
        db.close()


def _run_deliveries(run_id: str) -> list[tuple[str, str]]:
    db = _db()
    try:
        return [
            (d.event, d.status)
            for d in db.scalars(select(WebhookDelivery).where(WebhookDelivery.import_run_id == run_id)).all()
        ]
    finally:
        db.close()


def test_finalize_run_commits_import_run_finished_delivery_with_the_run(monkeypatch, client_holder) -> None:
    """The delivery row is part of the run's FINISHED commit, so a
    refused message (or a worker that dies right after that commit) can no
    longer leave a finished run without its webhook."""
    from sqlalchemy import event as sa_event

    monkeypatch.setattr(worker_tasks, 'SessionLocal', TestingSessionLocal)
    client_holder['client'] = FakeClient({'310': _page('310', 'Hooked', '<p>body</p>')}, {}, {}, root_id='310')
    owner = _make_owner()
    run_id = _make_run(
        owner.id, _make_source(owner.id), scope_value='310', options={'webhook_connection_id': _run_hook(owner.id)},
    )
    snapshots: list[tuple] = []

    def _factory():
        session = TestingSessionLocal()

        @sa_event.listens_for(session, 'after_commit')
        def _after_commit(_session) -> None:
            with TestingSessionLocal() as probe:
                status = probe.scalar(select(ImportRun.status).where(ImportRun.id == run_id))
                events = list(probe.scalars(select(WebhookDelivery.event).where(WebhookDelivery.import_run_id == run_id)))
            snapshots.append((status, events))

        return session

    monkeypatch.setattr(import_tasks, 'SessionLocal', _factory)

    def _send(name, args=None, **kw):
        if name == 'deliver_webhook':
            raise ConnectionError('broker unreachable')

    monkeypatch.setattr(celery_app, 'send_task', _send)

    import_confluence(run_id, 0)

    assert _get_run(run_id).status == ImportRunStatus.FINISHED
    first_finished = next(events for status, events in snapshots if status == ImportRunStatus.FINISHED)
    assert first_finished == ['import_run.finished']
    assert _run_deliveries(run_id) == [('import_run.finished', 'pending')]


def test_finalize_run_lease_lost_rolls_back_staged_delivery(monkeypatch) -> None:
    owner = _make_owner()
    run_id = _make_run(
        owner.id, _make_source(owner.id), scope_value='311', options={'webhook_connection_id': _run_hook(owner.id)},
    )
    db = _db()
    try:
        # Another execution took the run over: the DB holds chunk_seq 2.
        db.execute(update(ImportRun).where(ImportRun.id == run_id).values(status=ImportRunStatus.RUNNING, chunk_seq=2))
        db.commit()
        run = db.get(ImportRun, run_id)
        sent: list[str] = []
        monkeypatch.setattr(celery_app, 'send_task', lambda name, args=None, **kw: sent.append(name))

        with pytest.raises(import_tasks._LeaseLost):
            import_tasks._finalize_run(db, run, import_tasks._RunState(run), 1)
    finally:
        db.close()

    assert _run_deliveries(run_id) == []
    assert 'deliver_webhook' not in sent
    assert _get_run(run_id).status == ImportRunStatus.RUNNING


def test_finalize_stamps_children_titles_onto_parent_markdown(sent, client_holder) -> None:
    client = _three_page_tree()
    client_holder['client'] = client
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id))

    import_confluence(run_id, 0)
    _drain_continuations(sent)

    jobs = _run_jobs(run_id)
    by_page = {j.processing_info['settings']['import']['source_page_id']: j for j in jobs}
    root_meta = _frontmatter(by_page['100'].result_markdown)
    assert root_meta['children_titles'] == ['Child One', 'Child Two']
    # Leaf pages have no children of their own: no key added.
    assert 'children_titles' not in _frontmatter(by_page['101'].result_markdown)


def test_root_context_fetch_failure_is_best_effort(sent, client_holder) -> None:
    client = _three_page_tree()
    client.fetch_context_error = ConfluenceError('root context unreachable', status_code=500)
    client_holder['client'] = client
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id))

    import_confluence(run_id, 0)
    _drain_continuations(sent)

    run = _get_run(run_id)
    # A failed root-context fetch degrades to an empty context; it must
    # never fail the run.
    assert run.status == ImportRunStatus.FINISHED
    assert run.pages_imported == 3
    assert any('root context' in e['error'] for e in run.state['errors'])

    jobs = _run_jobs(run_id)
    by_page = {j.processing_info['settings']['import']['source_page_id']: j for j in jobs}
    root_meta = _frontmatter(by_page['100'].result_markdown)
    assert 'space' not in root_meta
    assert 'confluence_path' not in root_meta


# --- Setup failures ------------------------------------------------------------

def test_deleted_source_fails_run_cleanly(sent, client_holder) -> None:
    client_holder['client'] = _three_page_tree()
    owner = _make_owner()
    run_id = _make_run(owner.id, None)

    import_confluence(run_id, 0)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FAILED
    assert 'source was deleted' in run.error_message
    assert run.finished_at is not None
    assert sent == []


def test_undecryptable_credential_fails_run_with_actionable_message(sent, client_holder) -> None:
    client_holder['client'] = _three_page_tree()
    owner = _make_owner()
    source_id = _make_source(owner.id, credential_encrypted='not-a-fernet-token')
    run_id = _make_run(owner.id, source_id)

    import_confluence(run_id, 0)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FAILED
    assert 're-enter' in run.error_message
    # The credential ciphertext never leaks into the error surface.
    assert 'not-a-fernet-token' not in run.error_message


# --- Worker-ready backstop ------------------------------------------------------

def test_worker_restart_requeues_stale_import_runs(sent, client_holder, monkeypatch) -> None:
    owner = _make_owner()
    stale_run_id = _make_run(owner.id, _make_source(owner.id))
    fresh_run_id = _make_run(owner.id, _make_source(owner.id))
    # A PENDING run whose creation message was lost (send_task failed):
    # updated_at is still its creation time, chunk_seq still 0.
    lost_pending_run_id = _make_run(owner.id, _make_source(owner.id))
    stale = datetime.now(timezone.utc) - timedelta(seconds=settings.import_stale_run_seconds * 2)
    db = _db()
    try:
        db.execute(
            update(ImportRun)
            .where(ImportRun.id == stale_run_id)
            .values(status=ImportRunStatus.RUNNING, chunk_seq=3, updated_at=stale)
        )
        db.execute(
            update(ImportRun)
            .where(ImportRun.id == fresh_run_id)
            .values(status=ImportRunStatus.RUNNING, chunk_seq=1, updated_at=datetime.now(timezone.utc))
        )
        db.execute(
            update(ImportRun).where(ImportRun.id == lost_pending_run_id).values(updated_at=stale)
        )
        db.commit()
    finally:
        db.close()
    # Keep the pre-existing RUNNING-job recovery from touching the broker.
    monkeypatch.setattr(worker_tasks.process_job, 'delay', lambda *args, **kwargs: None)

    worker_tasks.requeue_running_jobs_after_restart()

    # Stale RUNNING: replayed with the PREVIOUS seq so the stale-lease
    # reclaim path claims it. Stale PENDING: replayed with the CURRENT seq
    # (the normal claim path accepts pending directly). The healthy run is
    # left alone.
    assert ('import_confluence', [stale_run_id, 2]) in sent
    assert ('import_confluence', [lost_pending_run_id, 0]) in sent
    assert all(args[0] != fresh_run_id for name, args in sent if name == 'import_confluence')


def test_worker_restart_redispatches_stranded_pending_children_of_terminal_run(monkeypatch, tmp_path) -> None:
    """SH-04: a PENDING attachment-OCR child of a run that already finished
    (its _finalize_run backstop send failed or never ran) must be re-sent by
    startup recovery. A child that was just committed a moment ago is left
    alone -- it may still be the run's own in-flight backstop send."""
    monkeypatch.setattr(worker_tasks, 'SessionLocal', TestingSessionLocal)
    owner = _make_owner()
    finished_run_id = _make_run(owner.id, _make_source(owner.id))
    stale = datetime.now(timezone.utc) - timedelta(seconds=settings.import_stale_run_seconds * 2)
    fresh = datetime.now(timezone.utc)

    def _pending_child(job_id: str, run_id: str, updated_at: datetime) -> None:
        db = _db()
        try:
            db.add(
                Job(
                    id=job_id,
                    original_filename=f'{job_id}.pdf',
                    upload_path=str(tmp_path / f'{job_id}.pdf'),
                    upload_object_id=stored_upload(b'x'),
                    upload_mime_type='application/pdf',
                    upload_size_bytes=1,
                    status=JobStatus.PENDING,
                    import_run_id=run_id,
                    updated_at=updated_at,
                    processing_info={
                        'settings': {
                            'mode': 'import_attachment',
                            'email': 'ops@example.com',
                            'department': None,
                            'profile_id': 'ppocrv6_small',
                        },
                    },
                )
            )
            db.commit()
        finally:
            db.close()

    _pending_child('stranded-child', finished_run_id, stale)
    _pending_child('fresh-child', finished_run_id, fresh)

    db = _db()
    try:
        db.execute(update(ImportRun).where(ImportRun.id == finished_run_id).values(status=ImportRunStatus.FINISHED))
        db.commit()
    finally:
        db.close()

    delayed: list[tuple] = []
    monkeypatch.setattr(worker_tasks.process_job, 'delay', lambda *args, **kwargs: delayed.append(tuple(args)))
    # Keep the pre-existing RUNNING-job/import-run recovery from touching the broker.
    monkeypatch.setattr(celery_app, 'send_task', lambda *args, **kwargs: None)

    worker_tasks.requeue_running_jobs_after_restart()

    queued_map = {entry[0]: entry for entry in delayed}
    assert queued_map['stranded-child'] == ('stranded-child', 'ppocrv6_small', 'import_attachment', 'ops@example.com', None)
    assert 'fresh-child' not in queued_map


def test_worker_restart_redispatches_stranded_pending_vl_child_with_openai_vision(monkeypatch, tmp_path) -> None:
    """Same recovery path for a child whose run chose a 'vl:<connection_id>'
    profile: it is re-sent with the real pipeline id 'openai_vision', never
    the raw vl: form (which the worker would treat as an unknown profile)."""
    monkeypatch.setattr(worker_tasks, 'SessionLocal', TestingSessionLocal)
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id))
    stale = datetime.now(timezone.utc) - timedelta(seconds=settings.import_stale_run_seconds * 2)

    db = _db()
    try:
        db.add(
            Job(
                id='stranded-vl-child',
                original_filename='stranded-vl-child.pdf',
                upload_path=str(tmp_path / 'stranded-vl-child.pdf'),
                upload_object_id=stored_upload(b'x'),
                upload_mime_type='application/pdf',
                upload_size_bytes=1,
                status=JobStatus.PENDING,
                import_run_id=run_id,
                updated_at=stale,
                processing_info={
                    'settings': {
                        'mode': 'import_attachment',
                        'email': 'ops@example.com',
                        'department': None,
                        'profile_id': 'vl:conn-1',
                        'vl_connection_id': 'conn-1',
                    },
                },
            )
        )
        db.execute(update(ImportRun).where(ImportRun.id == run_id).values(status=ImportRunStatus.FINISHED))
        db.commit()
    finally:
        db.close()

    delayed: list[tuple] = []
    monkeypatch.setattr(worker_tasks.process_job, 'delay', lambda *args, **kwargs: delayed.append(tuple(args)))
    monkeypatch.setattr(celery_app, 'send_task', lambda *args, **kwargs: None)

    worker_tasks.requeue_running_jobs_after_restart()

    queued_map = {entry[0]: entry for entry in delayed}
    assert queued_map['stranded-vl-child'] == (
        'stranded-vl-child', 'openai_vision', 'import_attachment', 'ops@example.com', None,
    )


# --- Diagnostic logging ---------------------------------------------------------
#
# The user-reported symptom is silent data loss: whole spaces/sub-pages fail
# to import on their Server/DC instance with no trace of why. These tests
# lock in that every such failure now leaves a WARNING in the worker log
# (captured into worker_log_entries -> the Admin Logs tab) with enough
# context to diagnose it, that routine cap/frontier events are logged at
# INFO instead (so a truncated-by-design tree does not read as broken), that
# every run logs an INFO start/end line, and that nothing sensitive ever
# reaches a log message.

def test_run_start_and_finish_log_info_lines(sent, client_holder, caplog) -> None:
    client = _three_page_tree()
    client_holder['client'] = client
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id))

    with caplog.at_level(logging.INFO, logger='app.workers.import_tasks'):
        import_confluence(run_id, 0)
        _drain_continuations(sent)

    info_lines = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    start_lines = [line for line in info_lines if run_id in line and 'starting' in line]
    assert len(start_lines) == 1
    assert 'scope=page' in start_lines[0]
    assert 'server_kind=cloud' in start_lines[0]

    finish_lines = [line for line in info_lines if run_id in line and 'finished' in line]
    assert len(finish_lines) == 1
    assert 'imported=3' in finish_lines[0]
    assert 'failed=0' in finish_lines[0]
    assert 'attachments=2' in finish_lines[0]
    assert 'duration=' in finish_lines[0]


def test_missing_page_failure_logs_warning_with_page_context(sent, client_holder, caplog) -> None:
    client = _three_page_tree()
    del client.pages['102']  # the fake client 404s for this page id
    client_holder['client'] = client
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id))

    with caplog.at_level(logging.WARNING, logger='app.workers.import_tasks'):
        import_confluence(run_id, 0)
        _drain_continuations(sent)

    run = _get_run(run_id)
    assert run.pages_failed == 1
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    matching = [line for line in warnings if '102' in line]
    assert matching, f'no WARNING mentioning the failed page id 102 among: {warnings}'
    assert any('404' in line for line in matching)


def test_discover_children_failure_logs_warning_with_parent_context(sent, client_holder, caplog) -> None:
    # A page whose child listing fails is exactly where sub-pages disappear
    # silently -- the log must name the PARENT (id + title), not just the
    # generic failure.
    client = _three_page_tree()
    real_iter_children = client.iter_children

    def failing_iter_children(page_id: str):
        if page_id == '100':
            raise ConfluenceError(
                "Confluence API request to '/rest/api/content/100/child/page' returned HTTP 403 "
                '(Forbidden -- the account has no permission for this space/page '
                '(Data Center: often a per-page restriction))',
                status_code=403,
            )
        return real_iter_children(page_id)

    client.iter_children = failing_iter_children
    client_holder['client'] = client
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id))

    with caplog.at_level(logging.WARNING, logger='app.workers.import_tasks'):
        import_confluence(run_id, 0)
        _drain_continuations(sent)

    run = _get_run(run_id)
    # A children-listing failure never fails the page itself -- only its
    # (undiscovered) sub-tree is missing.
    assert run.status == ImportRunStatus.FINISHED
    assert run.pages_imported == 1
    assert any('listing children' in e['error'] for e in run.state['errors'])

    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    matching = [line for line in warnings if '100' in line and 'Root Page' in line]
    assert matching, f'no WARNING naming parent page 100/"Root Page" among: {warnings}'
    assert any('403' in line for line in matching)


def test_max_pages_cap_logs_info_not_warning(sent, client_holder, caplog) -> None:
    client = _three_page_tree()
    client_holder['client'] = client
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id), options={'max_pages': 2})

    with caplog.at_level(logging.DEBUG, logger='app.workers.import_tasks'):
        import_confluence(run_id, 0)
        _drain_continuations(sent)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FINISHED
    assert run.pages_imported == 2
    # A cap hit on a run with no real failures must produce no WARNING at all
    # -- a truncated (by design) tree must not read as broken.
    assert not any(r.levelno >= logging.WARNING for r in caplog.records)
    info_lines = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    assert any('max_pages' in line for line in info_lines)


def test_byte_cap_logs_info_not_warning(sent, client_holder, caplog, monkeypatch) -> None:
    client = _three_page_tree()
    client_holder['client'] = client
    owner = _make_owner()
    run_id = _make_run(owner.id, _make_source(owner.id))
    monkeypatch.setattr(settings, 'import_run_max_total_bytes', 10)

    with caplog.at_level(logging.DEBUG, logger='app.workers.import_tasks'):
        import_confluence(run_id, 0)
        _drain_continuations(sent)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FINISHED
    assert not any(r.levelno >= logging.WARNING for r in caplog.records)
    info_lines = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    assert any('byte cap' in line for line in info_lines)


def test_no_credential_or_query_string_leaks_into_worker_log(sent, client_holder, caplog) -> None:
    client = _three_page_tree()
    del client.pages['102']  # triggers a per-page failure, guaranteeing a WARNING is logged
    client_holder['client'] = client
    owner = _make_owner()
    token = 'SECRET-TOKEN-9f3ac21'
    source_id = _make_source(owner.id, credential_encrypted=security.encrypt_import_credential(token))
    run_id = _make_run(owner.id, source_id)

    with caplog.at_level(logging.DEBUG, logger='app.workers.import_tasks'):
        import_confluence(run_id, 0)
        _drain_continuations(sent)

    assert any(r.levelno == logging.WARNING for r in caplog.records)  # sanity: the failure was actually logged
    assert all(token not in r.getMessage() for r in caplog.records)
    assert all('Authorization' not in r.getMessage() for r in caplog.records)
    assert all('Bearer' not in r.getMessage() and 'Basic ' not in r.getMessage() for r in caplog.records)
