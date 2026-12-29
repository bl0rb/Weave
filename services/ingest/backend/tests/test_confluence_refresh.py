"""Confluence-refresh tests: the due-source selection + double-start guard
in app/workers/refresh_tasks.py (_dispatch_due_refreshes), and the per-page
version-compare/seed logic inside app/workers/import_tasks.py's
import_confluence task that only activates when a run's options carry
is_refresh=True (see refresh_tasks.py's module docstring for why the diff
logic lives there and not here).

Drives real DB rows against the shared sqlite test DB (SessionLocal
monkeypatched to conftest's TestingSessionLocal), same pattern as
test_import_tasks.py; celery_app.send_task is captured, never actually
dispatched -- no real Redis/broker needed. _dispatch_due_refreshes is called
directly rather than going through confluence_refresh_tick, so the tick's
Redis leadership lock is deliberately not exercised here (consistent with
the existing risk note that the lock path itself has no pytest coverage
yet -- see the implementers' handover notes).
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
import yaml
from sqlalchemy import select

from app.models.models import (
    ImportAuthType,
    ImportPageState,
    ImportRun,
    ImportRunStatus,
    ImportSource,
    ImportSync,
    Job,
    JobArtifact,
    JobStatus,
)
from app.services import security
from app.services.confluence import AttachmentMeta, ConfluenceError, Page, PageContext
from app.workers import import_tasks
from app.workers import refresh_tasks
from app.workers.celery_app import celery_app
from app.workers.import_tasks import import_confluence
from app.workers.refresh_tasks import _dispatch_due_refreshes, confluence_refresh_tick
from tests.conftest import TestingSessionLocal, create_test_user

BASE_URL = 'https://acme.example.com'


def _page(page_id: str, title: str, html: str, *, version: int) -> Page:
    return Page(
        id=page_id, title=title, version=version, html=html,
        url=f'{BASE_URL}/wiki/spaces/KEY/pages/{page_id}/{title.replace(" ", "-")}',
    )


_EMPTY_CONTEXT = PageContext(space_key=None, ancestor_titles=[])


class FakeClient:
    """Single-page PageSource -- these tests only exercise the per-page
    diff, never discovery, so children/attachments are always empty.

    Every fresh run's first chunk calls fetch_context once on the frontier
    root (spec AUFGABE 1, in app/workers/import_tasks.py) -- a refresh run's
    frontier root is exactly the tracked page here, so `context` (default:
    empty) is what the re-imported/unchanged page's own path ends up
    carrying, same as a manually started run."""

    def __init__(self, page: Page, *, context: PageContext | None = None) -> None:
        self.page = page
        self.context = context or _EMPTY_CONTEXT
        self.fetched: list[str] = []
        self.context_fetched: list[str] = []
        self.fetch_context_error: ConfluenceError | None = None

    def fetch_page(self, page_id: str) -> Page:
        self.fetched.append(page_id)
        assert page_id == self.page.id
        return self.page

    def fetch_context(self, page_id: str) -> PageContext:
        self.context_fetched.append(page_id)
        if self.fetch_context_error is not None:
            raise self.fetch_context_error
        return self.context

    def iter_children(self, page_id: str):
        return iter(())

    def iter_attachments(self, page_id: str):
        return iter(())

    def resolve_space_root(self, space_key: str) -> str:  # pragma: no cover - not exercised (scope_type='page')
        raise NotImplementedError


def _db():
    return TestingSessionLocal()


def _make_owner():
    # Unique per call (the sqlite test DB persists across every test in the
    # session, not just this file), mirroring test_import_tasks._make_owner.
    suffix = uuid.uuid4().hex[:8]
    return create_test_user(username=f'refresher-{suffix}', email=f'refresher-{suffix}@example.com')


def _make_source(
    owner_id: str,
    *,
    refresh_enabled: bool = True,
    refresh_interval_seconds: int | None = 900,
    last_refresh_at: datetime | None = None,
) -> str:
    db = _db()
    try:
        source = ImportSource(
            owner_id=owner_id,
            name='Refresh Test Confluence',
            base_url=BASE_URL,
            server_kind='cloud',
            api_base_path='/wiki/api/v2',
            auth_type=ImportAuthType.CLOUD_BASIC,
            auth_username='refresher@example.com',
            credential_encrypted=security.encrypt_import_credential('api-token'),
            refresh_enabled=refresh_enabled,
            refresh_interval_seconds=refresh_interval_seconds,
            last_refresh_at=last_refresh_at,
        )
        db.add(source)
        db.commit()
        return source.id
    finally:
        db.close()


def _ensure_sync(db, source_id: str, scope_value: str, collection_id: str | None) -> ImportSync:
    """The import configuration of a page scope. Its schedule defaults to
    the source's legacy refresh_* columns, so the scenarios below read as
    before: "a source with auto-sync on and a finished run" = an enabled
    sync with that scope."""
    sync = db.scalar(select(ImportSync).where(
        ImportSync.source_id == source_id, ImportSync.scope_type == 'page', ImportSync.scope_value == scope_value,
        ImportSync.collection_id.is_(None) if collection_id is None else ImportSync.collection_id == collection_id,
    ))
    if sync is None:
        source = db.get(ImportSource, source_id)
        sync = ImportSync(
            source_id=source_id, owner_id=source.owner_id, scope_type='page', scope_value=scope_value,
            collection_id=collection_id,
            options={'max_pages': 50, 'max_depth': 10, 'include_attachments': True, 'ocr_attachments': False,
                     'ocr_profile_id': None, 'folder': '', 'subfolder': '', 'tags': [], 'email': ''},
            enabled=source.refresh_enabled, interval_seconds=source.refresh_interval_seconds,
            last_success_at=source.last_refresh_at,
        )
        db.add(sync)
        db.flush()
    return sync


def _make_finished_run(owner_id: str, source_id: str, *, scope_value: str = 'P1', collection_id: str | None = None) -> str:
    """A finished run of the page scope's sync (created on first use)."""
    db = _db()
    try:
        run = ImportRun(
            sync_id=_ensure_sync(db, source_id, scope_value, collection_id).id,
            source_id=source_id,
            owner_id=owner_id,
            kind='confluence',
            status=ImportRunStatus.FINISHED,
            scope_type='page',
            scope_value=scope_value,
            options={
                'max_pages': 50, 'max_depth': 10, 'include_attachments': True, 'ocr_attachments': False,
                'ocr_profile_id': None, 'folder': '', 'subfolder': '', 'tags': [], 'email': '',
                'collection_id': collection_id,
            },
            state={'frontier': [], 'visited': {}, 'errors': []},
            finished_at=datetime.now(timezone.utc),
        )
        db.add(run)
        db.commit()
        return run.id
    finally:
        db.close()


def _make_refresh_run(owner_id: str, source_id: str, *, scope_value: str, collection_id: str | None = None) -> str:
    """A refresh-flagged run already dispatched (mirrors what
    refresh_tasks._start_refresh_run would have created), ready to drive
    import_confluence directly."""
    db = _db()
    try:
        run = ImportRun(
            sync_id=_ensure_sync(db, source_id, scope_value, collection_id).id,
            source_id=source_id,
            owner_id=owner_id,
            kind='confluence',
            scope_type='page',
            scope_value=scope_value,
            options={
                'max_pages': 50, 'max_depth': 10, 'include_attachments': True, 'ocr_attachments': False,
                'ocr_profile_id': None, 'folder': '', 'subfolder': '', 'tags': [], 'email': '',
                'is_refresh': True, 'collection_id': collection_id,
            },
            state={'frontier': [[scope_value, 0]], 'visited': {}, 'errors': []},
        )
        db.add(run)
        db.commit()
        return run.id
    finally:
        db.close()


def _make_normal_run(owner_id: str, source_id: str, *, scope_value: str) -> str:
    """A plain (non-refresh) run, i.e. what POST /import/runs creates."""
    db = _db()
    try:
        run = ImportRun(
            source_id=source_id,
            owner_id=owner_id,
            kind='confluence',
            scope_type='page',
            scope_value=scope_value,
            options={
                'max_pages': 50, 'max_depth': 10, 'include_attachments': True, 'ocr_attachments': False,
                'ocr_profile_id': None, 'folder': '', 'subfolder': '', 'tags': [], 'email': '',
                'is_refresh': False,
            },
            state={'frontier': [[scope_value, 0]], 'visited': {}, 'errors': []},
        )
        db.add(run)
        db.commit()
        return run.id
    finally:
        db.close()


def _make_prior_job(
    owner_id: str, page_id: str, *, version: int, document_version: int = 1, import_run_id: str | None = None,
    collection_id: str | None = None,
) -> str:
    db = _db()
    try:
        job = Job(
            original_filename=f'{page_id}.md',
            upload_path=f'imports/{page_id}/prior.html',
            status=JobStatus.FINISHED,
            owner_id=owner_id,
            import_run_id=import_run_id,
            document_version=document_version,
            result_markdown=f'---\ntitle: Old {page_id}\n---\n\nold body v{version}',
            processing_info={
                'settings': {
                    'mode': 'import',
                    'collection_id': collection_id,
                    'import': {'source_page_id': page_id, 'source_page_version': version, 'source_url': f'{BASE_URL}/wiki/x'},
                },
            },
        )
        db.add(job)
        db.commit()
        db.refresh(job)
        return job.id
    finally:
        db.close()


def _make_page_state(source_id: str, page_id: str, *, version: int, job_id: str, collection_id: str | None = None) -> None:
    db = _db()
    try:
        db.add(
            ImportPageState(
                source_id=source_id, collection_id=collection_id, page_id=page_id, page_version=version, job_id=job_id,
                title='Old Title', url=f'{BASE_URL}/wiki/x',
            )
        )
        db.commit()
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


def _get_page_state(source_id: str, page_id: str) -> ImportPageState | None:
    db = _db()
    try:
        row = db.scalar(
            select(ImportPageState).where(ImportPageState.source_id == source_id, ImportPageState.page_id == page_id)
        )
        if row is not None:
            db.refresh(row)
            db.expunge(row)
        return row
    finally:
        db.close()


@pytest.mark.parametrize('incomplete', [False, True])
def test_missing_pages_are_scoped_and_require_complete_discovery(incomplete):
    owner = _make_owner()
    source_id = _make_source(owner.id, refresh_enabled=False)
    previous_id = _make_finished_run(owner.id, source_id)
    missing_job = _make_prior_job(owner.id, 'gone', version=1, import_run_id=previous_id)
    _make_page_state(source_id, 'gone', version=1, job_id=missing_job)
    other_id = _make_finished_run(owner.id, source_id, scope_value='elsewhere')
    other_job = _make_prior_job(owner.id, 'unrelated', version=1, import_run_id=other_id)
    _make_page_state(source_id, 'unrelated', version=1, job_id=other_job)
    current_id = _make_refresh_run(owner.id, source_id, scope_value='P1')
    with _db() as db:
        run = db.get(ImportRun, current_id)
        state = import_tasks._RunState(run)
        state.frontier = []
        state.visited = {'P1': 'existing'}
        state.discovery_complete = not incomplete
        import_tasks._detect_missing_pages(db, run, state)
        assert [item['page_id'] for item in state.missing_pages] == ([] if incomplete else ['gone'])


@pytest.mark.parametrize('status_code,expected', [(401, []), (403, []), (404, ['gone']), (410, ['gone']), (500, [])])
def test_incomplete_sync_only_reports_explicitly_unavailable_pages(status_code, expected):
    owner = _make_owner()
    source_id = _make_source(owner.id, refresh_enabled=False)
    previous_id = _make_finished_run(owner.id, source_id)
    job_id = _make_prior_job(owner.id, 'gone', version=1, import_run_id=previous_id)
    _make_page_state(source_id, 'gone', version=1, job_id=job_id)
    run_id = _make_refresh_run(owner.id, source_id, scope_value='P1')
    with _db() as db:
        run = db.get(ImportRun, run_id)
        run.pages_failed = 1
        state = import_tasks._RunState(run)
        state.add_error('gone', '', f'HTTP {status_code}')
        state.visited = {'gone': None}
        if status_code in (404, 410):
            state.unavailable_pages.add('gone')
        import_tasks._detect_missing_pages(db, run, state)
        assert [item['page_id'] for item in state.missing_pages] == expected


def test_manual_sync_reuses_selected_historical_scope_and_rejects_overlap(monkeypatch):
    from tests.conftest import login_as
    owner = _make_owner()
    source_id = _make_source(owner.id, refresh_enabled=False)
    original = _make_finished_run(owner.id, source_id, scope_value='selected')
    _make_finished_run(owner.id, source_id, scope_value='other')
    sent = []
    monkeypatch.setattr(celery_app, 'send_task', lambda name, args=None, **kwargs: sent.append((name, args)))
    authed = login_as(owner.username)
    response = authed.post(f'/api/v1/import/runs/{original}/sync')
    assert response.status_code == 202, response.text
    run = _get_run(response.json()['id'])
    assert run.scope_value == 'selected'
    assert run.options['is_refresh'] is True
    assert sent == [('import_confluence', [run.id, 0])]
    assert authed.post(f'/api/v1/import/runs/{original}/sync').status_code == 409


def test_missing_page_withdrawal_is_durable_and_retries(monkeypatch):
    from app.core.config import settings
    from app.models.models import KnowledgeWithdrawal
    from app.workers import publication_tasks
    from tests.conftest import login_as

    monkeypatch.setattr(settings, 'portal_knowledge_base_url', 'http://knowledge')
    monkeypatch.setattr(settings, 'portal_knowledge_webhook_secret', 'test-secret')
    monkeypatch.setattr(celery_app, 'send_task', lambda *args, **kwargs: None)
    monkeypatch.setattr(publication_tasks, 'SessionLocal', TestingSessionLocal)
    owner = _make_owner()
    source_id = _make_source(owner.id, refresh_enabled=False)
    prior_id = _make_finished_run(owner.id, source_id)
    job_id = _make_prior_job(owner.id, 'gone', version=1, import_run_id=prior_id)
    _make_page_state(source_id, 'gone', version=1, job_id=job_id)
    run_id = _make_refresh_run(owner.id, source_id, scope_value='P1')
    with _db() as db:
        run = db.get(ImportRun, run_id)
        state = import_tasks._RunState(run)
        state.frontier = []
        import_tasks._detect_missing_pages(db, run, state)
        state.persist(run)
        run.status = ImportRunStatus.FINISHED
        db.commit()
    authed = login_as(owner.username)
    url = f'/api/v1/import/runs/{run_id}/missing/gone/withdraw'
    assert authed.post(url, json={'confirm': False}).status_code == 422
    with _db() as db:
        newer = ImportRun(source_id=source_id, owner_id=owner.id, kind='confluence', scope_type='page', scope_value='P1', status=ImportRunStatus.FINISHED, options={}, state={'visited': {'gone': job_id}})
        db.add(newer)
        db.commit()
        newer_id = newer.id
    assert authed.post(url, json={'confirm': True}).status_code == 409
    with _db() as db:
        db.delete(db.get(ImportRun, newer_id))
        db.commit()
    assert authed.post(url, json={'confirm': True}).status_code == 202
    assert authed.post(url, json={'confirm': True}).status_code == 202
    monkeypatch.setattr(publication_tasks, 'send_knowledge_event', lambda *args: (503, 'Unavailable'))
    publication_tasks.deliver_knowledge_withdrawal(job_id)
    with _db() as db:
        entry = db.get(KnowledgeWithdrawal, job_id)
        assert entry.status == 'pending'
        assert entry.error_message == 'Unavailable'
    monkeypatch.setattr(publication_tasks, 'send_knowledge_event', lambda *args: (200, None))
    publication_tasks.deliver_knowledge_withdrawal(job_id)
    detail = authed.get(f'/api/v1/import/runs/{run_id}').json()
    assert detail['missing_pages'][0]['withdrawal_status'] == 'sent'
    assert _get_page_state(source_id, 'gone').job_id is None


def _frontmatter(markdown: str) -> dict:
    end = markdown.find('\n---\n', 4)
    return yaml.safe_load(markdown[4:end + 1])


def _get_job(job_id: str) -> Job:
    db = _db()
    try:
        job = db.get(Job, job_id)
        db.refresh(job)
        db.expunge(job)
        return job
    finally:
        db.close()


@pytest.fixture(autouse=True)
def handed(monkeypatch):
    """The lock hand-over to the next tick's token (app/workers/tick_lock.py);
    records (held token, next token) instead of talking to Redis."""
    calls: list[tuple[str, str]] = []

    def hand_over(token, next_token):
        calls.append((token, next_token))
        return True

    monkeypatch.setattr(refresh_tasks, '_hand_over', hand_over)
    return calls


@pytest.fixture()
def sent(monkeypatch):
    monkeypatch.setattr(import_tasks, 'SessionLocal', TestingSessionLocal)
    monkeypatch.setattr(refresh_tasks, 'SessionLocal', TestingSessionLocal)
    captured: list[tuple[str, list]] = []
    monkeypatch.setattr(celery_app, 'send_task', lambda name, args=None, **kw: captured.append((name, list(args or []))))
    return captured


@pytest.fixture()
def client_holder(monkeypatch):
    holder: dict[str, FakeClient] = {}
    monkeypatch.setattr(import_tasks, 'create_client', lambda **kwargs: holder['client'])
    return holder


# --- Tick / dispatch -------------------------------------------------------

def test_dispatch_starts_a_run_only_for_the_due_source(sent) -> None:
    owner = _make_owner()
    now = datetime.now(timezone.utc)

    due_source_id = _make_source(owner.id, last_refresh_at=now - timedelta(seconds=1000))
    _make_finished_run(owner.id, due_source_id)

    not_due_source_id = _make_source(owner.id, last_refresh_at=now)
    _make_finished_run(owner.id, not_due_source_id)

    disabled_source_id = _make_source(owner.id, refresh_enabled=False, last_refresh_at=now - timedelta(seconds=1000))
    _make_finished_run(owner.id, disabled_source_id)

    # Due (never refreshed before) but nothing to repeat yet -- must no-op,
    # not crash, per _start_refresh_run's docstring.
    _make_source(owner.id, last_refresh_at=None)

    _dispatch_due_refreshes()

    assert len(sent) == 1
    name, args = sent[0]
    assert name == 'import_confluence'
    run = _get_run(args[0])
    assert run.source_id == due_source_id
    assert run.options['is_refresh'] is True


def test_tick_still_reenqueues_next_tick_when_lock_acquire_raises(sent, monkeypatch) -> None:
    """A Redis error out of _acquire_or_renew (e.g. a connection blip) must
    not kill the self-re-enqueuing chain: the next tick is still sent, with
    the SAME token this execution was called with -- a transient failure is
    not the same as another chain legitimately taking over leadership."""

    def _boom(_lock_token, _prev_token=None):
        raise Exception('redis blip')

    monkeypatch.setattr(refresh_tasks, '_acquire_or_renew', _boom)

    confluence_refresh_tick('token-abc')

    assert len(sent) == 1
    name, args = sent[0]
    assert name == 'confluence_refresh_tick'
    assert args == ['token-abc']


def test_tick_reclaims_a_lost_lock_and_reenqueues_with_a_new_token(sent, handed, monkeypatch) -> None:
    """SH-01: the carried token is no longer the current holder (expired,
    Redis restart/eviction) but nobody else has taken it -- the tick must
    reclaim the lock with a fresh token, run the dispatch, re-enqueue and
    hand that token over to the next tick's, instead of silently ending the
    chain."""
    monkeypatch.setattr(refresh_tasks, '_renew_refresh_lock', lambda token, prev_token=None: False)
    monkeypatch.setattr(refresh_tasks, '_try_acquire_refresh_lock', lambda: 'new-token')
    dispatched: list[bool] = []
    monkeypatch.setattr(refresh_tasks, '_dispatch_due_refreshes', lambda: dispatched.append(True))

    confluence_refresh_tick('stale-token')

    assert dispatched == [True]
    assert len(sent) == 1
    name, args = sent[0]
    assert name == 'confluence_refresh_tick'
    assert handed == [('new-token', args[0])]


def test_tick_stands_down_when_lock_is_lost_to_another_holder(sent, monkeypatch) -> None:
    """SH-01: the carried token is lost AND another replica's chain already
    holds the lock live -- this execution must not dispatch and must not
    re-enqueue, so exactly one chain survives."""
    monkeypatch.setattr(refresh_tasks, '_renew_refresh_lock', lambda token, prev_token=None: False)
    monkeypatch.setattr(refresh_tasks, '_try_acquire_refresh_lock', lambda: None)
    dispatched: list[bool] = []
    monkeypatch.setattr(refresh_tasks, '_dispatch_due_refreshes', lambda: dispatched.append(True))

    confluence_refresh_tick('stale-token')

    assert dispatched == []
    assert sent == []


def test_tick_reenqueue_retries_a_transient_send_task_failure_and_succeeds(monkeypatch) -> None:
    """SH-01: the self-re-enqueue must survive a transient broker error
    instead of ending the chain on the first failure."""
    monkeypatch.setattr(refresh_tasks, '_acquire_or_renew', lambda lock_token, prev_token=None: 'token-xyz')
    monkeypatch.setattr(refresh_tasks, '_dispatch_due_refreshes', lambda: None)
    monkeypatch.setattr(refresh_tasks.time, 'sleep', lambda seconds: None)

    attempts: list[int] = []

    def _flaky_send_task(name, args=None, **kw):
        attempts.append(1)
        if len(attempts) < 3:
            raise Exception('transient broker error')

    monkeypatch.setattr(celery_app, 'send_task', _flaky_send_task)

    confluence_refresh_tick(None)

    assert len(attempts) == 3


def test_dispatch_skips_source_with_an_already_active_run(sent) -> None:
    owner = _make_owner()
    source_id = _make_source(owner.id, last_refresh_at=datetime.now(timezone.utc) - timedelta(seconds=1000))
    _make_finished_run(owner.id, source_id)

    # An in-flight run for this exact source blocks a new dispatch --
    # Doppelstart-Schutz.
    db = _db()
    try:
        db.add(
            ImportRun(
                source_id=source_id, owner_id=owner.id, kind='confluence', status=ImportRunStatus.RUNNING,
                scope_type='page', scope_value='P1', options={}, state={'frontier': [], 'visited': {}, 'errors': []},
            )
        )
        db.commit()
    finally:
        db.close()

    _dispatch_due_refreshes()

    assert sent == []


def test_dispatch_reaps_a_stale_run_and_starts_the_refresh(sent) -> None:
    owner = _make_owner()
    now = datetime.now(timezone.utc)
    source_id = _make_source(owner.id, last_refresh_at=now - timedelta(seconds=1000))
    _make_finished_run(owner.id, source_id)

    # A 'running' run whose heartbeat died hours ago (worker lost) must not
    # block the scheduler forever -- it is reaped exactly like the API's
    # create-run path does, and the due refresh is started.
    db = _db()
    try:
        stale = ImportRun(
            sync_id=_ensure_sync(db, source_id, 'P1', None).id,
            source_id=source_id, owner_id=owner.id, kind='confluence', status=ImportRunStatus.RUNNING,
            scope_type='page', scope_value='P1', options={}, state={'frontier': [], 'visited': {}, 'errors': []},
            updated_at=now - timedelta(hours=2),
        )
        db.add(stale)
        db.commit()
        stale_id = stale.id
    finally:
        db.close()

    _dispatch_due_refreshes()

    assert len(sent) == 1
    assert _get_run(sent[0][1][0]).source_id == source_id
    reaped = _get_run(stale_id)
    assert reaped.status == ImportRunStatus.FAILED
    assert reaped.error_message == 'worker lost; run stalled'
    db = _db()
    try:
        sync = db.scalar(select(ImportSync).where(ImportSync.source_id == source_id))
        assert sync.last_error and 'stalled' in sync.last_error
    finally:
        db.close()


# --- Per-page diff (import_confluence with options['is_refresh']=True) -----

def test_refresh_run_unchanged_page_creates_no_new_job(sent, client_holder) -> None:
    owner = _make_owner()
    source_id = _make_source(owner.id)
    page_id = 'P1'
    prior_job_id = _make_prior_job(owner.id, page_id, version=3)
    _make_page_state(source_id, page_id, version=3, job_id=prior_job_id)

    client_holder['client'] = FakeClient(_page(page_id, 'Root Page', '<p>same body</p>', version=3))

    run_id = _make_refresh_run(owner.id, source_id, scope_value=page_id)
    import_confluence(run_id, 0)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FINISHED
    # No job created for an unchanged page: pages_imported deliberately does
    # not count it (see _import_one_page's case-b comment).
    assert run.pages_imported == 0
    assert run.state['visited'][page_id] == prior_job_id

    state_row = _get_page_state(source_id, page_id)
    assert state_row.page_version == 3
    assert state_row.job_id == prior_job_id


def test_refresh_unchanged_pages_do_not_consume_max_pages(sent, client_holder) -> None:
    owner = _make_owner()
    source_id = _make_source(owner.id)
    prior_job_id = _make_prior_job(owner.id, 'P1', version=3)
    _make_page_state(source_id, 'P1', version=3, job_id=prior_job_id)

    class TreeClient(FakeClient):
        pages = {'P1': _page('P1', 'Root', '<p>same</p>', version=3), 'C1': _page('C1', 'Child', '<p>new</p>', version=1)}

        def fetch_page(self, page_id: str) -> Page:
            return self.pages[page_id]

        def iter_children(self, page_id: str):
            return iter(['C1'] if page_id == 'P1' else [])

    client_holder['client'] = TreeClient(TreeClient.pages['P1'])
    run_id = _make_refresh_run(owner.id, source_id, scope_value='P1')
    db = _db()
    try:
        run = db.get(ImportRun, run_id)
        run.options = {**run.options, 'max_pages': 1}
        db.commit()
    finally:
        db.close()

    import_confluence(run_id, 0)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FINISHED
    assert run.pages_imported == 1
    assert 'C1' in run.state['visited']


def _force(run_id: str) -> None:
    db = _db()
    try:
        run = db.get(ImportRun, run_id)
        run.options = {**run.options, 'force_reimport': True, 'reingest_run_id': 'reingest-1', 'reingest_rerelease': True}
        db.commit()
    finally:
        db.close()


def _set_review(job_id: str, decision: str) -> None:
    db = _db()
    try:
        job = db.get(Job, job_id)
        job.processing_info = {**job.processing_info, 'portal_review': {'decision': decision}}
        db.commit()
    finally:
        db.close()


def test_forced_run_converts_an_unchanged_page_again_keeping_the_review_decision(sent, client_holder) -> None:
    owner = _make_owner()
    source_id = _make_source(owner.id)
    prior_job_id = _make_prior_job(owner.id, 'P1', version=3)
    _set_review(prior_job_id, 'parked')
    _make_page_state(source_id, 'P1', version=3, job_id=prior_job_id)
    client_holder['client'] = FakeClient(_page('P1', 'Root Page', '<p>same body</p>', version=3))

    run_id = _make_refresh_run(owner.id, source_id, scope_value='P1')
    _force(run_id)
    import_confluence(run_id, 0)

    run = _get_run(run_id)
    new_job = _get_job(run.state['visited']['P1'])
    assert new_job.id != prior_job_id and new_job.previous_job_id == prior_job_id
    assert new_job.processing_info['settings']['import']['forced_reimport'] is True
    assert new_job.processing_info['portal_review'] == {'decision': 'parked'}
    assert run.state['forced_reimports'] == 1
    assert _get_page_state(source_id, 'P1').job_id == new_job.id


def test_forced_run_takes_the_normal_path_for_a_changed_page(sent, client_holder) -> None:
    owner = _make_owner()
    source_id = _make_source(owner.id)
    prior_job_id = _make_prior_job(owner.id, 'P1', version=3)
    _set_review(prior_job_id, 'skipped')
    _make_page_state(source_id, 'P1', version=3, job_id=prior_job_id)
    client_holder['client'] = FakeClient(_page('P1', 'Root Page', '<p>rewritten</p>', version=4))

    run_id = _make_refresh_run(owner.id, source_id, scope_value='P1')
    _force(run_id)
    import_confluence(run_id, 0)

    run = _get_run(run_id)
    new_job = _get_job(run.state['visited']['P1'])
    assert new_job.previous_job_id == prior_job_id
    # Real upstream changes go to review: no forced marker, no carried decision.
    assert 'forced_reimport' not in new_job.processing_info['settings']['import']
    assert 'portal_review' not in new_job.processing_info
    assert run.state['forced_reimports'] == 0


def test_discovery_cap_ignores_children_that_are_already_known(sent, client_holder) -> None:
    class LoopClient(FakeClient):
        def iter_children(self, page_id: str):
            return iter(['P1'])  # links back to the visited root only

    owner = _make_owner()
    source_id = _make_source(owner.id)
    client_holder['client'] = LoopClient(_page('P1', 'Root', '<p>x</p>', version=1))
    run_id = _make_refresh_run(owner.id, source_id, scope_value='P1')
    db = _db()
    try:
        run = db.get(ImportRun, run_id)
        run.options = {**run.options, 'max_pages': 1}
        db.commit()
    finally:
        db.close()
    import_confluence(run_id, 0)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FINISHED
    # Every page was visited: the crawl is complete, so missing pages are detected.
    assert run.state['discovery_complete'] is True


def test_refresh_run_changed_page_creates_chained_job_and_updates_state(sent, client_holder) -> None:
    owner = _make_owner()
    source_id = _make_source(owner.id)
    page_id = 'P1'
    prior_job_id = _make_prior_job(owner.id, page_id, version=3, document_version=2)
    _make_page_state(source_id, page_id, version=3, job_id=prior_job_id)

    client_holder['client'] = FakeClient(_page(page_id, 'Root Page', '<p>updated body</p>', version=4))

    run_id = _make_refresh_run(owner.id, source_id, scope_value=page_id)
    import_confluence(run_id, 0)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FINISHED
    assert run.pages_imported == 1

    new_job_id = run.state['visited'][page_id]
    assert new_job_id != prior_job_id
    new_job = _get_job(new_job_id)
    # Chained onto the predecessor exactly like a manual re-upload.
    assert new_job.previous_job_id == prior_job_id
    assert new_job.document_version == 3

    state_row = _get_page_state(source_id, page_id)
    assert state_row.page_version == 4
    assert state_row.job_id == new_job_id


def test_refresh_run_changed_page_keeps_the_tags_of_the_lineage(sent, client_holder) -> None:
    """A synced new version takes over its predecessor's tags (set by hand,
    spelling kept) and adds the run's."""
    owner = _make_owner()
    source_id = _make_source(owner.id)
    prior_job_id = _make_prior_job(owner.id, 'P1', version=3)
    _make_page_state(source_id, 'P1', version=3, job_id=prior_job_id)
    hand = f'Handarbeit-{uuid.uuid4().hex[:6]}'
    db = _db()
    try:
        import_tasks._attach_tags(db, db.get(Job, prior_job_id), [hand, 'sync'])
        db.commit()
    finally:
        db.close()
    client_holder['client'] = FakeClient(_page('P1', 'Root Page', '<p>updated body</p>', version=4))

    run_id = _make_refresh_run(owner.id, source_id, scope_value='P1')
    db = _db()
    try:
        run = db.get(ImportRun, run_id)
        run.options = {**run.options, 'tags': ['sync', 'neu']}
        db.commit()
    finally:
        db.close()
    import_confluence(run_id, 0)

    new_job_id = _get_run(run_id).state['visited']['P1']
    assert _get_job(new_job_id).previous_job_id == prior_job_id
    db = _db()
    try:
        assert sorted(tag.name for tag in db.get(Job, new_job_id).tags) == sorted([hand, 'neu', 'sync'])
        assert sorted(tag.name for tag in db.get(Job, prior_job_id).tags) == sorted([hand, 'sync'])
    finally:
        db.close()


def test_a_source_tag_removed_by_hand_stays_removed(sent, client_holder) -> None:
    owner = _make_owner()
    source_id = _make_source(owner.id)

    def run(version: int, tags: list[str]) -> str:
        client_holder['client'] = FakeClient(_page('P1', 'Root Page', f'<p>v{version}</p>', version=version))
        run_id = (_make_normal_run if version == 1 else _make_refresh_run)(owner.id, source_id, scope_value='P1')
        with _db() as db:
            row = db.get(ImportRun, run_id)
            row.options = {**row.options, 'tags': tags}
            db.commit()
        import_confluence(run_id, 0)
        return _get_run(run_id).state['visited']['P1']

    def names(job_id: str) -> list[str]:
        with _db() as db:
            return sorted(tag.name for tag in db.get(Job, job_id).tags)

    first = run(1, ['archiv', 'ok'])
    assert names(first) == ['archiv', 'ok']
    with _db() as db:
        job = db.get(Job, first)
        job.tags = [tag for tag in job.tags if tag.name != 'archiv']
        db.commit()

    assert names(run(2, ['Archiv', 'ok'])) == ['ok']
    assert names(run(3, ['archiv', 'ok', 'neu'])) == ['neu', 'ok']
    assert names(run(4, ['ok', 'neu'])) == ['neu', 'ok']
    assert names(run(5, ['archiv', 'ok', 'neu'])) == ['archiv', 'neu', 'ok']


def test_refresh_run_does_not_add_a_case_variant_of_an_inherited_tag(sent, client_holder) -> None:
    """A tag lowercased by hand (PUT .../tags) does not come back in the
    source's spelling on the next sync: the search filter compares exactly."""
    owner = _make_owner()
    source_id = _make_source(owner.id)
    prior_job_id = _make_prior_job(owner.id, 'P1', version=3)
    _make_page_state(source_id, 'P1', version=3, job_id=prior_job_id)
    suffix = uuid.uuid4().hex[:6]
    db = _db()
    try:
        import_tasks._attach_tags(db, db.get(Job, prior_job_id), [f'vertrag-{suffix}'])
        db.commit()
    finally:
        db.close()
    client_holder['client'] = FakeClient(_page('P1', 'Root Page', '<p>updated body</p>', version=4))

    run_id = _make_refresh_run(owner.id, source_id, scope_value='P1')
    db = _db()
    try:
        run = db.get(ImportRun, run_id)
        run.options = {**run.options, 'tags': [f'Vertrag-{suffix}', f'VERTRAG-{suffix}', f'Neu-{suffix}']}
        db.commit()
    finally:
        db.close()
    import_confluence(run_id, 0)

    new_job_id = _get_run(run_id).state['visited']['P1']
    db = _db()
    try:
        assert sorted(tag.name for tag in db.get(Job, new_job_id).tags) == sorted([f'vertrag-{suffix}', f'Neu-{suffix}'])
    finally:
        db.close()


def test_refresh_reimport_carries_confluence_path_context(sent, client_holder) -> None:
    # Spec AUFGABE 4: a changed page's refresh re-import must carry the same
    # space/confluence_path context a manually started run would -- inherited
    # here from the shared import_confluence crawl's root fetch_context (the
    # refresh run's frontier root IS this page, in this single-page test
    # setup), not from any refresh-specific per-page call.
    owner = _make_owner()
    source_id = _make_source(owner.id)
    page_id = 'P1'
    prior_job_id = _make_prior_job(owner.id, page_id, version=3, document_version=2)
    _make_page_state(source_id, page_id, version=3, job_id=prior_job_id)

    client = FakeClient(
        _page(page_id, 'Root Page', '<p>updated body</p>', version=4),
        context=PageContext(space_key='DOCS', ancestor_titles=['Space Home']),
    )
    client_holder['client'] = client

    run_id = _make_refresh_run(owner.id, source_id, scope_value=page_id)
    import_confluence(run_id, 0)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FINISHED
    assert run.pages_imported == 1
    assert client.context_fetched == [page_id]

    new_job_id = run.state['visited'][page_id]
    new_job = _get_job(new_job_id)
    meta = _frontmatter(new_job.result_markdown)
    assert meta['space'] == 'DOCS'
    assert meta['confluence_path'] == ['Space Home']
    assert meta['parent_title'] == 'Space Home'
    assert '> Confluence: Space Home' in new_job.result_markdown


def test_refresh_run_unchanged_page_with_deleted_job_reimports_instead_of_skipping(sent, client_holder) -> None:
    owner = _make_owner()
    source_id = _make_source(owner.id)
    page_id = 'P1'
    prior_job_id = _make_prior_job(owner.id, page_id, version=3)
    _make_page_state(source_id, page_id, version=3, job_id=prior_job_id)

    # The page's predecessor job was deleted independently of its state row
    # (e.g. a manual document delete) -- the state row still points at it.
    db = _db()
    try:
        job = db.get(Job, prior_job_id)
        db.delete(job)
        db.commit()
    finally:
        db.close()

    # Remote version is UNCHANGED from what the (now-deleted) predecessor
    # last saw. The naive unchanged-fast-path would skip this page forever,
    # meaning a manually-deleted document is never restored by a refresh.
    client_holder['client'] = FakeClient(_page(page_id, 'Root Page', '<p>same body</p>', version=3))

    run_id = _make_refresh_run(owner.id, source_id, scope_value=page_id)
    import_confluence(run_id, 0)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FINISHED
    # Re-imported, not skipped: pages_imported counts it.
    assert run.pages_imported == 1

    new_job_id = run.state['visited'][page_id]
    assert new_job_id != prior_job_id
    new_job = _get_job(new_job_id)
    # Fresh version-1 chain start: nothing to chain onto since the
    # predecessor is gone.
    assert new_job.document_version == 1
    assert new_job.previous_job_id is None

    state_row = _get_page_state(source_id, page_id)
    assert state_row.page_version == 3
    assert state_row.job_id == new_job_id


def test_first_refresh_seeds_page_states_from_historical_jobs(sent, client_holder) -> None:
    owner = _make_owner()
    source_id = _make_source(owner.id)
    page_id = 'P1'

    # A page job from a PAST (normal, non-refresh) run against this source --
    # no ImportPageState exists for it yet.
    old_run_id = _make_finished_run(owner.id, source_id, scope_value=page_id)
    historical_job_id = _make_prior_job(owner.id, page_id, version=2, import_run_id=old_run_id)
    assert _get_page_state(source_id, page_id) is None  # nothing seeded yet

    # The remote page hasn't changed since that historical import.
    client_holder['client'] = FakeClient(_page(page_id, 'Root Page', '<p>same body</p>', version=2))

    run_id = _make_refresh_run(owner.id, source_id, scope_value=page_id)
    import_confluence(run_id, 0)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FINISHED
    # Seeding must have run BEFORE the compare: had it not, existing_state
    # would be None and this page would import as brand new (pages_imported
    # == 1). Seeding correctly making it read as unchanged is what this
    # asserts.
    assert run.pages_imported == 0
    assert run.state['visited'][page_id] == historical_job_id

    state_row = _get_page_state(source_id, page_id)
    assert state_row is not None
    assert state_row.page_version == 2
    assert state_row.job_id == historical_job_id


def test_normal_run_writes_page_state_referencing_its_own_new_job(sent, client_holder) -> None:
    """A first-time import must INSERT the page-state row pointing at the job
    it just created -- in the same transaction as that job's own INSERT.

    ImportPageState has the raw jobs.id FK but no relationship() to Job, so
    SQLAlchemy's unit of work does not know the two are ordered and writes
    import_page_states first unless _import_one_page flushes the job. That
    made every page of every import fail on PostgreSQL with
    ForeignKeyViolation on import_page_states_job_id_fkey, while SQLite --
    which ignores foreign keys unless conftest pins PRAGMA foreign_keys=ON --
    happily stored the dangling reference.
    """
    owner = _make_owner()
    source_id = _make_source(owner.id)
    page_id = 'P1'
    assert _get_page_state(source_id, page_id) is None

    client_holder['client'] = FakeClient(_page(page_id, 'Root Page', '<p>body</p>', version=7))

    run_id = _make_normal_run(owner.id, source_id, scope_value=page_id)
    import_confluence(run_id, 0)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FINISHED
    assert run.state['errors'] == []
    assert run.pages_failed == 0
    assert run.pages_imported == 1

    new_job_id = run.state['visited'][page_id]
    state_row = _get_page_state(source_id, page_id)
    assert state_row is not None
    assert state_row.page_version == 7
    # The FK actually resolves -- the referenced job row is really there.
    assert state_row.job_id == new_job_id
    assert _get_job(new_job_id) is not None


# --- Knowledge spaces (ADR 0008) -----------------------------------------------

def _space(owner_id: str, *, member_id: str | None = None) -> str:
    from app.models.models import CollectionGrant, CollectionRole
    from tests.conftest import add_legacy_collection

    with _db() as db:
        collection = add_legacy_collection(db, owner_id=owner_id, slug=f'sync-{uuid.uuid4().hex[:8]}', name='Sync space')
        if member_id is not None:
            db.add(CollectionGrant(collection_id=collection.id, user_id=member_id, role=CollectionRole.MEMBER))
        db.commit()
        return collection.id


def _finished_sync(owner_id: str, source_id: str, collection_id: str, missing_job_id: str) -> str:
    """A finished sync of `collection_id` that reported page 'gone' missing."""
    with _db() as db:
        run = ImportRun(
            source_id=source_id, owner_id=owner_id, kind='confluence', scope_type='page', scope_value='P1',
            status=ImportRunStatus.FINISHED, options={'is_refresh': True, 'collection_id': collection_id},
            state={'frontier': [], 'visited': {}, 'errors': [], 'missing_pages': [
                {'page_id': 'gone', 'title': 'gone.md', 'job_id': missing_job_id, 'url': f'{BASE_URL}/wiki/x'},
            ]},
        )
        db.add(run)
        db.commit()
        return run.id


def _same_page_in_two_spaces(owner_id: str, source_id: str, space_a: str, space_b: str) -> tuple[str, str]:
    jobs = []
    for collection_id in (space_a, space_b):
        prior = _make_finished_run(owner_id, source_id, collection_id=collection_id)
        job_id = _make_prior_job(owner_id, 'gone', version=1, import_run_id=prior, collection_id=collection_id)
        _make_page_state(source_id, 'gone', version=1, job_id=job_id, collection_id=collection_id)
        jobs.append(job_id)
    return jobs[0], jobs[1]


@pytest.fixture()
def knowledge_channel(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, 'portal_knowledge_base_url', 'http://knowledge')
    monkeypatch.setattr(settings, 'portal_knowledge_webhook_secret', 'test-secret')
    monkeypatch.setattr(celery_app, 'send_task', lambda *args, **kwargs: None)


def test_missing_pages_of_another_space_are_not_reported():
    owner = _make_owner()
    source_id = _make_source(owner.id, refresh_enabled=False)
    space_a, space_b = _space(owner.id), _space(owner.id)
    _make_finished_run(owner.id, source_id, collection_id=space_a)
    other_prior = _make_finished_run(owner.id, source_id, collection_id=space_b)
    other_job = _make_prior_job(owner.id, 'only-in-b', version=1, import_run_id=other_prior, collection_id=space_b)
    _make_page_state(source_id, 'only-in-b', version=1, job_id=other_job, collection_id=space_b)
    current_id = _make_refresh_run(owner.id, source_id, scope_value='P1', collection_id=space_a)
    with _db() as db:
        run = db.get(ImportRun, current_id)
        state = import_tasks._RunState(run)
        state.frontier = []
        state.visited = {'P1': 'existing'}
        state.discovery_complete = True
        import_tasks._detect_missing_pages(db, run, state)
        assert state.missing_pages == []


def test_missing_page_withdrawal_only_withdraws_the_synced_space(knowledge_channel):
    from app.models.models import KnowledgeWithdrawal
    from tests.conftest import login_as

    owner = _make_owner()
    source_id = _make_source(owner.id, refresh_enabled=False)
    space_a, space_b = _space(owner.id), _space(owner.id)
    job_a, job_b = _same_page_in_two_spaces(owner.id, source_id, space_a, space_b)
    sync_a = _finished_sync(owner.id, source_id, space_a, job_a)

    response = login_as(owner.username).post(f'/api/v1/import/runs/{sync_a}/missing/gone/withdraw', json={'confirm': True})
    assert response.status_code == 202, response.text
    assert response.json()['job_ids'] == [job_a]
    with _db() as db:
        assert db.get(KnowledgeWithdrawal, job_b) is None
        state_b = db.scalar(select(ImportPageState).where(
            ImportPageState.source_id == source_id, ImportPageState.collection_id == space_b,
        ))
        assert state_b.job_id == job_b


def _visited_run(owner_id: str, source_id: str, scope_value: str, visited: dict, *, minutes_ago: int, sync: bool = True, gone=()) -> str:
    run_id = _make_finished_run(owner_id, source_id, scope_value=scope_value)
    with _db() as db:
        run = db.get(ImportRun, run_id)
        run.state = {**run.state, 'visited': visited, 'unavailable_pages': list(gone)}
        run.created_at = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
        if not sync:
            configuration = db.get(ImportSync, run.sync_id)
            run.sync_id = None
            db.flush()
            db.delete(configuration)
        db.commit()
    return run_id


@pytest.mark.parametrize('scheduled, other_sync, other_minutes_ago, gone, reported', [
    (True, True, 90, (), False),
    (False, True, 10, (), False),
    (False, False, 10, (), False),
    (False, True, 90, (), True),
    (True, True, 10, ('moved',), True),
])
def test_a_page_another_import_still_delivers_is_not_missing(
    knowledge_channel, scheduled, other_sync, other_minutes_ago, gone, reported,
):
    from tests.conftest import login_as

    owner = _make_owner()
    source_id = _make_source(owner.id, refresh_enabled=scheduled)
    job_id = _make_prior_job(owner.id, 'moved', version=1)
    _make_page_state(source_id, 'moved', version=1, job_id=job_id)
    previous_id = _visited_run(owner.id, source_id, 'A', {'A': None, 'moved': job_id}, minutes_ago=60)
    with _db() as db:
        db.get(Job, job_id).import_run_id = previous_id
        db.commit()
    _visited_run(owner.id, source_id, 'B', {'B': None, 'moved': job_id}, minutes_ago=other_minutes_ago, sync=other_sync, gone=gone)

    run_id = _make_refresh_run(owner.id, source_id, scope_value='A')
    with _db() as db:
        run = db.get(ImportRun, run_id)
        state = import_tasks._RunState(run)
        state.frontier, state.visited = [], {'A': None}
        import_tasks._detect_missing_pages(db, run, state)
        assert [entry['page_id'] for entry in state.missing_pages] == (['moved'] if reported else [])
        state.missing_pages = [{'page_id': 'moved', 'title': 'moved', 'job_id': job_id, 'url': ''}]
        state.persist(run)
        run.status = ImportRunStatus.FINISHED
        db.commit()

    response = login_as(owner.username).post(f'/api/v1/import/runs/{run_id}/missing/moved/withdraw', json={'confirm': True})
    assert response.status_code == (202 if reported else 409), response.text


def test_missing_page_withdrawal_needs_member_rights_at_request_time(knowledge_channel):
    from app.models.models import CollectionGrant, KnowledgeWithdrawal, UserRole
    from sqlalchemy import delete
    from tests.conftest import login_as

    importer, space_owner = _make_owner(), _make_owner()
    suffix = uuid.uuid4().hex[:8]
    admin = create_test_user(username=f'sync-admin-{suffix}', email=f'sync-admin-{suffix}@example.com', role=UserRole.ADMIN)
    source_id = _make_source(importer.id, refresh_enabled=False)
    space_a = _space(space_owner.id, member_id=importer.id)
    space_b = _space(space_owner.id, member_id=importer.id)
    job_a, job_b = _same_page_in_two_spaces(importer.id, source_id, space_a, space_b)
    sync_a = _finished_sync(importer.id, source_id, space_a, job_a)
    url = f'/api/v1/import/runs/{sync_a}/missing/gone/withdraw'
    with _db() as db:
        db.execute(delete(CollectionGrant).where(CollectionGrant.collection_id == space_a, CollectionGrant.user_id == importer.id))
        db.commit()

    # The grant is gone: the stale finding no longer lets the importer withdraw.
    assert login_as(importer.username).post(url, json={'confirm': True}).status_code == 404
    with _db() as db:
        assert db.get(KnowledgeWithdrawal, job_a) is None
    # An admin may, and only for the synced space.
    response = login_as(admin.username).post(url, json={'confirm': True})
    assert response.status_code == 202, response.text
    assert response.json()['job_ids'] == [job_a]
    with _db() as db:
        assert db.get(KnowledgeWithdrawal, job_b) is None


def test_space_members_may_withdraw_a_sync_finding_readers_may_not(knowledge_channel):
    from app.models.models import CollectionGrant, CollectionRole, KnowledgeWithdrawal
    from tests.conftest import login_as

    importer, space_owner, member, reader = (_make_owner() for _ in range(4))
    source_id = _make_source(importer.id, refresh_enabled=False)
    space_a = _space(space_owner.id, member_id=importer.id)
    space_b = _space(space_owner.id, member_id=importer.id)
    with _db() as db:
        db.add(CollectionGrant(collection_id=space_a, user_id=member.id, role=CollectionRole.MEMBER))
        db.add(CollectionGrant(collection_id=space_a, user_id=reader.id, role=CollectionRole.READER))
        db.commit()
    job_a, job_b = _same_page_in_two_spaces(importer.id, source_id, space_a, space_b)
    sync_a = _finished_sync(importer.id, source_id, space_a, job_a)
    url = f'/api/v1/import/runs/{sync_a}/missing/gone/withdraw'

    # A reader sees neither the run nor its findings.
    assert login_as(reader.username).post(url, json={'confirm': True}).status_code == 404
    # Withdrawing documents is a member right (ADR 0008), whoever started the sync.
    member_client = login_as(member.username)
    assert member_client.get(f'/api/v1/import/runs/{sync_a}').json()['can_remove_missing'] is True
    response = member_client.post(url, json={'confirm': True})
    assert response.status_code == 202, response.text
    assert response.json()['job_ids'] == [job_a]
    with _db() as db:
        assert db.get(KnowledgeWithdrawal, job_b) is None


def _deactivate(user_id: str) -> None:
    from app.models.models import User

    with _db() as db:
        db.get(User, user_id).is_active = False
        db.commit()


def test_deactivated_owner_gets_no_scheduled_or_manual_refresh(sent) -> None:
    owner = _make_owner()
    source_id = _make_source(owner.id, last_refresh_at=datetime.now(timezone.utc) - timedelta(seconds=1000))
    _make_finished_run(owner.id, source_id)
    _deactivate(owner.id)

    _dispatch_due_refreshes()

    with _db() as db:
        runs = db.scalars(select(ImportRun).where(ImportRun.source_id == source_id)).all()
        assert [run.status for run in runs] == [ImportRunStatus.FINISHED]
        # Skipped, not failed on every tick: reactivation resumes it as it was.
        sync = db.scalar(select(ImportSync).where(ImportSync.source_id == source_id))
        assert sync.last_error is None
        with pytest.raises(ValueError, match='deactivated'):
            refresh_tasks.start_sync_run(db, sync)


def test_deactivated_owner_stops_an_already_queued_refresh(sent, client_holder) -> None:
    owner = _make_owner()
    source_id = _make_source(owner.id)
    client = FakeClient(_page('P1', 'Root Page', '<p>body</p>', version=2))
    client_holder['client'] = client
    run_id = _make_refresh_run(owner.id, source_id, scope_value='P1')
    _deactivate(owner.id)

    import_confluence(run_id, 0)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FAILED
    assert 'deactivated' in run.error_message
    assert client.fetched == []
    with _db() as db:
        assert db.scalars(select(Job).where(Job.import_run_id == run_id)).all() == []


class _TreeClient(FakeClient):
    """FakeClient plus a static child tree, for the one refresh test that
    exercises discovery: a NEW child page appearing under an UNCHANGED
    parent must still be imported."""

    def __init__(self, pages: dict[str, Page], children: dict[str, list[str]]) -> None:
        super().__init__(next(iter(pages.values())))
        self.pages = pages
        self.children = children

    def fetch_page(self, page_id: str) -> Page:
        self.fetched.append(page_id)
        return self.pages[page_id]

    def iter_children(self, page_id: str):
        return iter(self.children.get(page_id, []))


def test_refresh_run_imports_new_child_under_unchanged_parent(sent, client_holder) -> None:
    owner = _make_owner()
    source_id = _make_source(owner.id)
    parent_id, new_child_id = 'P1', 'P2'
    prior_job_id = _make_prior_job(owner.id, parent_id, version=3)
    _make_page_state(source_id, parent_id, version=3, job_id=prior_job_id)

    client_holder['client'] = _TreeClient(
        pages={
            parent_id: _page(parent_id, 'Root Page', '<p>same body</p>', version=3),
            new_child_id: _page(new_child_id, 'New Child', '<p>brand new</p>', version=1),
        },
        children={parent_id: [new_child_id]},
    )

    run_id = _make_refresh_run(owner.id, source_id, scope_value=parent_id)
    import_confluence(run_id, 0)

    run = _get_run(run_id)
    assert run.status == ImportRunStatus.FINISHED
    assert run.state['visited'][parent_id] == prior_job_id
    assert run.pages_imported == 1, run.state
    child_job_id = run.state['visited'].get(new_child_id)
    assert child_job_id, run.state
    assert _get_job(child_job_id).document_version == 1
    assert _get_page_state(source_id, new_child_id).page_version == 1


def _pdf_attachment(page_id: str, attachment_id: str, filename: str) -> AttachmentMeta:
    return AttachmentMeta(
        id=attachment_id, filename=filename, media_type='application/pdf', size_bytes=None,
        download_url=f'{BASE_URL}/wiki/download/attachments/{page_id}/{filename}?version=1',
        page_id=page_id, _fetch=lambda: b'%PDF-1.4 test',
    )


class _AttachmentClient(FakeClient):
    def __init__(self, page: Page, attachments: list[AttachmentMeta]) -> None:
        super().__init__(page)
        self.attachments = attachments

    def iter_attachments(self, page_id: str):
        return iter(self.attachments)


def _artifact_names(job_id: str) -> set[str]:
    db = _db()
    try:
        return set(db.scalars(select(JobArtifact.filename).where(JobArtifact.job_id == job_id)))
    finally:
        db.close()


def test_refresh_imports_attachment_added_without_page_version_bump(sent, client_holder) -> None:
    """Adding an attachment in Confluence does not bump the page version;
    a sync must still pick it up (and then stay stable once it has)."""
    owner = _make_owner()
    source_id = _make_source(owner.id)
    page_id = 'P1'
    page = _page(page_id, 'Root Page', '<p>same body</p>', version=3)
    old = _pdf_attachment(page_id, 'A1', 'Bestand.pdf')

    client_holder['client'] = _AttachmentClient(page, [old])
    first_run_id = _make_normal_run(owner.id, source_id, scope_value=page_id)
    import_confluence(first_run_id, 0)
    first_job_id = _get_run(first_run_id).state['visited'][page_id]
    assert _artifact_names(first_job_id) == {'Bestand.pdf'}

    client_holder['client'] = _AttachmentClient(page, [old, _pdf_attachment(page_id, 'A2', 'Tariftabellen Erklaerung.pdf')])
    refresh_id = _make_refresh_run(owner.id, source_id, scope_value=page_id)
    import_confluence(refresh_id, 0)
    run = _get_run(refresh_id)
    assert run.status == ImportRunStatus.FINISHED
    assert run.pages_imported == 1
    new_job_id = run.state['visited'][page_id]
    assert new_job_id != first_job_id
    assert _get_job(new_job_id).previous_job_id == first_job_id
    assert len(_artifact_names(new_job_id)) == 2

    # Unchanged listing on the next sync: no further re-import.
    second_refresh_id = _make_refresh_run(owner.id, source_id, scope_value=page_id)
    import_confluence(second_refresh_id, 0)
    run = _get_run(second_refresh_id)
    assert run.pages_imported == 0
    assert run.state['visited'][page_id] == new_job_id


def test_refresh_legacy_job_without_signature_detects_new_attachment(sent, client_holder) -> None:
    owner = _make_owner()
    source_id = _make_source(owner.id)
    page_id = 'P1'
    prior_job_id = _make_prior_job(owner.id, page_id, version=3)
    _make_page_state(source_id, page_id, version=3, job_id=prior_job_id)

    client_holder['client'] = _AttachmentClient(
        _page(page_id, 'Root Page', '<p>same body</p>', version=3), [_pdf_attachment(page_id, 'A2', 'Neu.pdf')]
    )
    run_id = _make_refresh_run(owner.id, source_id, scope_value=page_id)
    import_confluence(run_id, 0)

    run = _get_run(run_id)
    assert run.pages_imported == 1
    assert _artifact_names(run.state['visited'][page_id]) == {'Neu.pdf'}
