"""A website import through the unchanged chunked crawl task: pages keyed by
URL, main content converted with fetched_at/legal_status frontmatter, linked
documents stored as attachments, a refresh that skips unchanged pages and
chains changed ones, and release-time provenance (source_kind 'website')."""

import itertools
import uuid
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import pytest
import yaml
from sqlalchemy import select

from app.models.models import ImportAuthType, ImportPageState, ImportRun, ImportRunStatus, ImportSource, ImportSync, Job, JobArtifact, JobStatus
from app.services import security, website
from app.services.safe_fetch import SafeFetchError, SafeFetchResponse
from app.services.publications import canonical_snapshot
from app.workers import import_tasks
from app.workers import tasks as worker_tasks
from app.workers.celery_app import celery_app
from app.workers.import_tasks import import_confluence
from tests.conftest import TestingSessionLocal, add_legacy_collection, create_test_user
from tests.test_website_client import PAGES, START, FakeFetch


@pytest.fixture()
def sent(monkeypatch):
    monkeypatch.setattr(import_tasks, 'SessionLocal', TestingSessionLocal)
    monkeypatch.setattr(worker_tasks, 'SessionLocal', TestingSessionLocal)
    captured: list[tuple[str, list]] = []
    monkeypatch.setattr(celery_app, 'send_task', lambda name, args=None, **kw: captured.append((name, list(args or []))))
    return captured


@pytest.fixture()
def fetch(monkeypatch):
    fake = FakeFetch({
        **PAGES,
        START: PAGES[START].replace('<main>', '<main><p>Stand: Zuletzt geändert durch Art. 2 G v. 1.2.2023 I 100</p>'),
    })
    monkeypatch.setattr(website, 'safe_fetch', fake)
    return fake


def _db():
    return TestingSessionLocal()


def _drain(sent, max_rounds=20):
    others = []
    rounds = 0
    while sent:
        name, args = sent.pop(0)
        if name == 'import_confluence':
            rounds += 1
            assert rounds <= max_rounds
            import_confluence(*args)
        else:
            others.append((name, args))
    return others


def _setup(*, legal_source=True, ocr_attachments=False):
    suffix = uuid.uuid4().hex[:8]
    owner = create_test_user(username=f'web-{suffix}', email=f'web-{suffix}@example.com')
    with _db() as db:
        collection = add_legacy_collection(db, owner_id=owner.id, slug=f'web-{suffix}', name='Web space')
        source = ImportSource(
            owner_id=owner.id, name='Docs', kind='website', base_url='https://docs.example.com', server_kind='website',
            auth_type=ImportAuthType.NONE, credential_encrypted=security.encrypt_import_credential(''),
        )
        db.add(source)
        db.flush()
        options = {
            'max_pages': 50, 'max_depth': 10, 'include_attachments': True, 'ocr_attachments': ocr_attachments,
            'ocr_profile_id': None, 'folder': '', 'subfolder': '', 'tags': ['web'], 'email': '',
            'crawl_scope': 'prefix', 'legal_source': legal_source,
        }
        sync = ImportSync(source_id=source.id, owner_id=owner.id, scope_type='url', scope_value=START, collection_id=collection.id, options=options)
        db.add(sync)
        db.flush()
        run_options = {**options, 'collection_id': collection.id, 'collection_slug': collection.slug, 'collection_name': collection.name}
        run = ImportRun(
            source_id=source.id, sync_id=sync.id, owner_id=owner.id, kind='website', scope_type='url', scope_value=START,
            options=run_options, state={'frontier': [[START, 0]], 'visited': {}, 'errors': []},
        )
        db.add(run)
        db.commit()
        return owner, source.id, sync.id, run.id, collection.id, run_options


def _frontmatter(markdown: str) -> dict:
    end = markdown.find('\n---\n', 4)
    return yaml.safe_load(markdown[4:end + 1])


def _jobs(run_id):
    with _db() as db:
        jobs = db.scalars(select(Job).where(Job.import_run_id == run_id).order_by(Job.created_at)).all()
        for job in jobs:
            db.refresh(job)
            db.expunge(job)
        return jobs


def test_website_run_imports_pages_documents_and_provenance(sent, fetch):
    owner, source_id, sync_id, run_id, collection_id, _ = _setup()
    import_confluence(run_id, 0)
    assert _drain(sent) == []

    with _db() as db:
        run = db.get(ImportRun, run_id)
        assert run.status == ImportRunStatus.FINISHED
        assert run.pages_imported == 2 and run.pages_failed == 1  # kapitel-2 is a 404
        assert run.attachments_saved == 2
        assert run.root_page_title == 'Index'
        assert run.state['unavailable_pages'] == ['https://docs.example.com/handbuch/kapitel-2.html']
        states = db.scalars(select(ImportPageState).where(ImportPageState.source_id == source_id)).all()
        assert sorted(state.page_id for state in states) == [START, 'https://docs.example.com/handbuch/kapitel-1.html']
        assert all(state.collection_id == collection_id and state.job_id for state in states)
        sync = db.get(ImportSync, sync_id)
        assert sync.last_success_at is not None and sync.last_error is None and sync.root_page_title == 'Index'

    jobs = _jobs(run_id)
    by_url = {job.processing_info['settings']['import']['source_page_id']: job for job in jobs}
    root = by_url[START]
    assert root.status == JobStatus.FINISHED and root.original_filename == 'index.md'
    assert root.processing_info['execution'] == {'status': 'finished', 'engine': 'website-import'}
    provenance = root.processing_info['settings']['import']
    assert provenance['source_kind'] == 'website' and provenance['source_url'] == START
    assert provenance['fetched_at'].endswith('Z')
    assert provenance['legal_status'] == 'Zuletzt geändert durch Art. 2 G v. 1.2.2023 I 100'
    meta = _frontmatter(root.result_markdown)
    assert meta['title'] == 'Index' and meta['source'] == START and meta['site'] == 'docs.example.com'
    assert meta['fetched_at'] == provenance['fetched_at'] and meta['legal_status'] == provenance['legal_status']
    assert 'confluence_page_id' not in meta
    # Navigation chrome never reaches the markdown; the in-scope child link
    # is rewritten to the imported document at finalize.
    assert 'Andere' not in root.result_markdown
    child = by_url['https://docs.example.com/handbuch/kapitel-1.html']
    assert 'legal_status' not in _frontmatter(child.result_markdown)  # nothing stated on that page: nothing guessed
    with _db() as db:
        artifacts = db.scalars(select(JobArtifact).where(JobArtifact.job_id == root.id).order_by(JobArtifact.filename)).all()
        assert [(a.filename, a.kind, a.content_type) for a in artifacts] == [
            ('anleitung.pdf', 'attachment', 'application/pdf'),
            ('formular.docx', 'attachment', 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'),
        ]
        # Release-time provenance comes from the rows, not the editable YAML.
        from app.models.models import Collection
        collection = db.get(Collection, collection_id)
        job = db.get(Job, root.id)
        _snapshot, _digest, released = canonical_snapshot(db, job, collection)
        assert released['source_kind'] == 'website' and released['source_url'] == START
        assert released['fetched_at'] == provenance['fetched_at'] and released['legal_status'] == provenance['legal_status']
        assert released['uploaded_by'] == owner.username


def test_website_refresh_skips_unchanged_and_chains_changed_pages(sent, fetch):
    from app.workers.refresh_tasks import start_sync_run

    owner, source_id, sync_id, run_id, collection_id, run_options = _setup(legal_source=False)
    import_confluence(run_id, 0)
    _drain(sent)
    first_jobs = {job.processing_info['settings']['import']['source_page_id']: job for job in _jobs(run_id)}

    with _db() as db:
        sync = db.get(ImportSync, sync_id)
        refresh = start_sync_run(db, sync)
        assert refresh is not None and refresh.kind == 'website' and refresh.options['is_refresh'] is True
        refresh_id = refresh.id
    sent.clear()
    import_confluence(refresh_id, 0)
    _drain(sent)
    with _db() as db:
        run = db.get(ImportRun, refresh_id)
        assert run.status == ImportRunStatus.FINISHED and run.pages_imported == 0  # all unchanged
    assert _jobs(refresh_id) == []

    # The chapter changes upstream: only it is re-imported, as version 2 of its predecessor.
    child_url = 'https://docs.example.com/handbuch/kapitel-1.html'
    fetch.pages[child_url] = '<html><title>K1</title><body><main><p>Eins, neu</p></main></body></html>'
    with _db() as db:
        second = start_sync_run(db, db.get(ImportSync, sync_id))
        second_id = second.id
    sent.clear()
    import_confluence(second_id, 0)
    _drain(sent)
    with _db() as db:
        assert db.get(ImportRun, second_id).pages_imported == 1
    [changed] = _jobs(second_id)
    assert changed.processing_info['settings']['import']['source_page_id'] == child_url
    assert changed.document_version == 2 and changed.previous_job_id == first_jobs[child_url].id
    assert 'Eins, neu' in changed.result_markdown


def test_website_run_fails_cleanly_when_start_page_is_gone(sent, fetch):
    owner, source_id, sync_id, run_id, collection_id, _ = _setup()
    with _db() as db:
        run = db.get(ImportRun, run_id)
        run.scope_value = 'https://docs.example.com/handbuch/fehlt.html'
        run.state = {'frontier': [[run.scope_value, 0]], 'visited': {}, 'errors': []}
        db.commit()
    import_confluence(run_id, 0)
    _drain(sent)
    with _db() as db:
        run = db.get(ImportRun, run_id)
        assert run.status == ImportRunStatus.FINISHED and run.pages_imported == 0 and run.pages_failed == 1
        assert 'HTTP 404' in run.state['errors'][0]['error'] and 'page not found' in run.state['errors'][0]['error']


def _refresh(sent, sync_id):
    from app.workers.refresh_tasks import start_sync_run

    with _db() as db:
        run_id = start_sync_run(db, db.get(ImportSync, sync_id)).id
    sent.clear()
    import_confluence(run_id, 0)
    _drain(sent)
    with _db() as db:
        run = db.get(ImportRun, run_id)
        db.expunge(run)
    assert run.status == ImportRunStatus.FINISHED
    return run


PDF_URL = 'https://docs.example.com/handbuch/anleitung.pdf'


def _serve_pdf(monkeypatch, fetch, headers):
    def serve(url, **kwargs):
        response = fetch(url, **kwargs)
        if url == PDF_URL:
            response.headers = headers() if callable(headers) else headers
        return response

    monkeypatch.setattr(website, 'safe_fetch', serve)


def _http_date(age: timedelta) -> str:
    return format_datetime(datetime.now(timezone.utc) - age, usegmt=True)


@pytest.mark.parametrize('dated', [True, False])
def test_a_document_replaced_under_the_same_url_creates_a_new_version(sent, fetch, monkeypatch, dated):
    headers = {'Last-Modified': _http_date(timedelta(days=30))} if dated else {}
    _serve_pdf(monkeypatch, fetch, headers)
    _, _, sync_id, run_id, _, _ = _setup(legal_source=False, ocr_attachments=True)
    import_confluence(run_id, 0)
    _drain(sent)
    first = {job.processing_info['settings']['import']['source_page_id']: job for job in _jobs(run_id) if job.previous_job_id is None and job.processing_info['settings']['mode'] == 'import'}

    assert _refresh(sent, sync_id).pages_imported == 0

    fetch.pages[PDF_URL] = '%PDF-1.4 replaced'
    if dated:
        headers['Last-Modified'] = _http_date(timedelta(days=1))
    else:
        assert _refresh(sent, sync_id).pages_imported == 0
    changed = _refresh(sent, sync_id)
    assert changed.pages_imported == 1
    page, document = sorted(_jobs(changed.id), key=lambda job: job.processing_info['settings']['mode'])
    assert page.previous_job_id == first[START].id
    assert document.original_filename == 'anleitung.pdf'

    assert _refresh(sent, sync_id).pages_imported == 0


@pytest.mark.parametrize('validators', [
    lambda number: {},
    lambda number: {'ETag': f'"{number}"'},
    lambda number: {'ETag': f'"{number}"', 'Last-Modified': _http_date(timedelta(seconds=0))},
    lambda number: {'Last-Modified': 'Mon, 01 Jan 2024 00:00:00 GMT'},
])
def test_a_document_generated_per_request_creates_no_versions(sent, fetch, monkeypatch, validators):
    numbers = itertools.count(1)

    def headers():
        number = next(numbers)
        fetch.pages[PDF_URL] = f'%PDF-1.4 generated {number}'
        return validators(number)

    _serve_pdf(monkeypatch, fetch, headers)
    _, _, sync_id, run_id, _, _ = _setup(legal_source=False, ocr_attachments=True)
    import_confluence(run_id, 0)
    _drain(sent)
    for _ in range(4):
        refreshed = _refresh(sent, sync_id)
        assert refreshed.pages_imported == 0
        assert _jobs(refreshed.id) == []


def test_a_replacement_only_an_etag_tells_is_imported_once_it_lasts(sent, fetch, monkeypatch):
    etag = {'value': '"v1"'}

    def serve(url, *, headers=None, **kwargs):
        response = fetch(url, headers=headers, **kwargs)
        if url == PDF_URL:
            response.headers = {'ETag': etag['value']}
            if (headers or {}).get('If-None-Match') == etag['value']:
                response.status_code, response.body = 304, b''
        return response

    monkeypatch.setattr(website, 'safe_fetch', serve)
    _, _, sync_id, run_id, _, _ = _setup(legal_source=False)
    import_confluence(run_id, 0)
    _drain(sent)
    original = fetch.pages[PDF_URL]
    fetch.pages[PDF_URL], etag['value'] = '%PDF-1.4 replaced', '"v2"'
    assert _refresh(sent, sync_id).pages_imported == 0
    fetch.pages[PDF_URL], etag['value'] = original, '"v3"'
    assert [_refresh(sent, sync_id).pages_imported for _ in range(2)] == [0, 0]
    fetch.pages[PDF_URL], etag['value'] = '%PDF-1.4 replaced', '"v4"'
    assert [_refresh(sent, sync_id).pages_imported for _ in range(3)] == [0, 1, 0]


def test_a_change_check_cut_short_continues_with_the_next_sync(sent, fetch, monkeypatch):
    base = 'https://docs.example.com/handbuch/'
    urls = [f'{base}d{number}.pdf' for number in range(6)]
    fetch.pages[START] = '<html><title>I</title><body><main><a href="weg.html">w</a>' + ''.join(f'<a href="{url}">d</a>' for url in urls) + '</main></body></html>'
    fetch.pages[f'{base}weg.html'] = '<html><title>W</title><body><main><p>W</p></main></body></html>'
    fetch.pages.update({url: f'%PDF-1.4 {url}' for url in urls})
    _, _, sync_id, run_id, _, _ = _setup(legal_source=False)
    import_confluence(run_id, 0)
    _drain(sent)

    clock = {'now': 0.0}
    modified = {'Last-Modified': _http_date(timedelta(days=2))}

    def slow(url, **kwargs):
        response = fetch(url, **kwargs)
        if url in urls:
            clock['now'] += 100
            response.headers = modified
        return response

    monkeypatch.setattr(website, 'safe_fetch', slow)
    monkeypatch.setattr(import_tasks.time, 'monotonic', lambda: clock['now'])
    monkeypatch.setattr(import_tasks.settings, 'import_chunk_budget_seconds', 300)
    fetch.pages[urls[5]] = '%PDF-1.4 replaced'
    first = _refresh(sent, sync_id)
    assert first.pages_imported == 0
    [entry] = first.state['errors']
    assert 'not every attachment was checked' in entry['error']
    assert first.state['missing_pages'] == []
    assert _refresh(sent, sync_id).pages_imported == 1


def test_a_link_to_a_file_without_extension_is_skipped_with_a_note(sent, fetch, monkeypatch):
    base = 'https://docs.example.com/handbuch/'
    links = '<a href="download?id=5">d</a><a href="gross">g</a>'
    fetch.pages[START] = f'<html><title>I</title><body><main>{links}<a href="alt.html">a</a></main></body></html>'
    fetch.pages[f'{base}alt.html'] = '<html><title>Alt</title><body><main><p>Alt</p></main></body></html>'
    fetch.pages[f'{base}download?id=5'] = '%PDF-1.4 junk'

    def typed(url, **kwargs):
        if url == f'{base}gross':
            raise SafeFetchError('response body exceeds 5 byte cap', headers={'Content-Type': 'application/zip'})
        response = fetch(url, **kwargs)
        if url == f'{base}download?id=5':
            response.headers = {'Content-Type': 'application/pdf'}
        return response

    monkeypatch.setattr(website, 'safe_fetch', typed)
    _, _, sync_id, run_id, _, _ = _setup(legal_source=False)
    import_confluence(run_id, 0)
    _drain(sent)
    assert sorted(job.original_filename for job in _jobs(run_id)) == ['alt.md', 'i.md']

    fetch.pages[START] = f'<html><title>I</title><body><main>{links}</main></body></html>'
    refreshed = _refresh(sent, sync_id)
    assert refreshed.pages_failed == 0
    assert [entry['error'] for entry in refreshed.state['errors']] == [
        f'{base}download?id=5 is not an HTML page (content type application/pdf)',
        f'{base}gross is not an HTML page (content type application/zip)',
    ]
    assert [entry['page_id'] for entry in refreshed.state['missing_pages']] == [f'{base}alt.html']


def test_a_page_that_turned_into_a_file_is_reported_missing(sent, fetch, monkeypatch):
    url = 'https://docs.example.com/handbuch/kapitel-1.html'
    _, _, sync_id, run_id, _, _ = _setup(legal_source=False)
    import_confluence(run_id, 0)
    _drain(sent)

    def typed(target, **kwargs):
        response = fetch(target, **kwargs)
        if target == url:
            response.headers = {'Content-Type': 'application/pdf'}
        return response

    monkeypatch.setattr(website, 'safe_fetch', typed)
    assert [entry['page_id'] for entry in _refresh(sent, sync_id).state['missing_pages']] == [url]


def test_a_start_page_that_is_no_html_reports_no_missing_pages(sent, fetch, monkeypatch):
    _, _, sync_id, run_id, _, _ = _setup(legal_source=False)
    import_confluence(run_id, 0)
    _drain(sent)

    def typed(target, **kwargs):
        response = fetch(target, **kwargs)
        response.headers = {'Content-Type': 'application/json'}
        return response

    monkeypatch.setattr(website, 'safe_fetch', typed)
    refreshed = _refresh(sent, sync_id)
    assert refreshed.pages_failed == 1
    assert refreshed.state['missing_pages'] == []


def test_a_document_linked_on_several_pages_is_fetched_once_per_change_check(sent, fetch, monkeypatch):
    url = PDF_URL
    headers = {}
    _serve_pdf(monkeypatch, fetch, headers)
    fetch.pages['https://docs.example.com/handbuch/kapitel-1.html'] = (
        '<html><title>K1</title><body><main><p>Eins</p><a href="anleitung.pdf">PDF</a></main></body></html>'
    )
    _, _, sync_id, run_id, _, _ = _setup(legal_source=False)
    import_confluence(run_id, 0)
    _drain(sent)
    fetch.calls.clear()
    assert _refresh(sent, sync_id).pages_imported == 0
    assert [call[0] for call in fetch.calls].count(url) == 1
    fetch.pages[url] = '%PDF-1.4 replaced'
    headers['Last-Modified'] = _http_date(timedelta(days=1))
    assert _refresh(sent, sync_id).pages_imported == 2


def test_an_error_page_in_place_of_a_document_is_no_change(sent, fetch):
    _, _, sync_id, run_id, _, _ = _setup(legal_source=False)
    import_confluence(run_id, 0)
    _drain(sent)
    fetch.pages['https://docs.example.com/handbuch/anleitung.pdf'] = '<html>Bitte anmelden</html>'
    assert _refresh(sent, sync_id).pages_imported == 0


def test_validators_seen_during_a_change_check_are_used_next_time(sent, fetch, monkeypatch):
    url = 'https://docs.example.com/handbuch/anleitung.pdf'
    _, _, sync_id, run_id, _, _ = _setup(legal_source=False)
    import_confluence(run_id, 0)
    _drain(sent)
    statuses = []

    def conditional(target, *, headers=None, **kwargs):
        response = fetch(target, headers=headers, **kwargs)
        if target != url:
            return response
        unchanged = (headers or {}).get('If-None-Match') == '"v1"'
        statuses.append(304 if unchanged else 200)
        return SafeFetchResponse(
            status_code=statuses[-1], headers={'ETag': '"v1"'}, body=b'' if unchanged else response.body, final_url=target,
        )

    monkeypatch.setattr(website, 'safe_fetch', conditional)
    assert _refresh(sent, sync_id).pages_imported == 0
    assert _refresh(sent, sync_id).pages_imported == 0
    assert statuses == [200, 304]


@pytest.mark.parametrize('links', [('produkte', 'produkte/'), ('produkte/', 'produkte')])
@pytest.mark.parametrize('later_order', [1, -1])
def test_a_redirecting_url_is_not_imported_twice(sent, fetch, monkeypatch, links, later_order):
    base = 'https://docs.example.com/handbuch/'
    fetch.pages[START] = '<html><title>Index</title><body><main>' + ''.join(f'<a href="{link}">x</a>' for link in links) + '</main></body></html>'
    fetch.pages[f'{base}produkte/'] = '<html><title>Produkte</title><body><main><p>Liste</p><a href="detail.html">D</a></main></body></html>'
    fetch.pages[f'{base}produkte/detail.html'] = '<html><title>Detail</title><body><main><p>D</p><a href="/handbuch/produkte">zur\u00fcck</a></main></body></html>'

    def redirecting(url, **kwargs):
        return fetch(f'{url}/' if url == f'{base}produkte' else url, **kwargs)

    monkeypatch.setattr(website, 'safe_fetch', redirecting)
    _, source_id, sync_id, run_id, _, _ = _setup(legal_source=False)
    import_confluence(run_id, 0)
    _drain(sent)
    assert sorted(job.processing_info['settings']['import']['source_page_id'] for job in _jobs(run_id)) == [
        START, f'{base}{links[0]}', f'{base}produkte/detail.html',
    ]
    with _db() as db:
        assert db.get(ImportRun, run_id).pages_discovered == 3

    fetch.pages[START] = '<html><title>Index</title><body><main>' + ''.join(f'<a href="{link}">x</a>' for link in links[::later_order]) + '</main></body></html>'
    refreshed = _refresh(sent, sync_id)
    assert [job.processing_info['settings']['import']['source_page_id'] for job in _jobs(refreshed.id)] == ([START] if later_order == -1 else [])
    assert refreshed.pages_failed == 0
    assert refreshed.state['missing_pages'] == []


def _index(*links):
    return '<html><title>Index</title><body><main>' + ''.join(f'<a href="{link}">x</a>' for link in links) + '</main></body></html>'


def test_a_redirect_added_later_does_not_duplicate_the_page(sent, fetch, monkeypatch):
    base = 'https://docs.example.com/handbuch/'
    fetch.pages[START] = _index('produkte')
    fetch.pages[f'{base}produkte'] = fetch.pages[f'{base}produkte/'] = '<html><title>P</title><body><main><p>L</p></main></body></html>'
    _, _, sync_id, run_id, _, _ = _setup(legal_source=False)
    import_confluence(run_id, 0)
    _drain(sent)

    monkeypatch.setattr(website, 'safe_fetch', lambda url, **kwargs: fetch(f'{url}/' if url == f'{base}produkte' else url, **kwargs))
    assert _refresh(sent, sync_id).pages_imported == 0
    fetch.pages[START] = _index('produkte/', 'produkte')
    refreshed = _refresh(sent, sync_id)
    assert [job.processing_info['settings']['import']['source_page_id'] for job in _jobs(refreshed.id)] == [START]
    assert refreshed.state['missing_pages'] == []


def test_two_addresses_redirecting_to_one_page_stay_one_document(sent, fetch, monkeypatch):
    base = 'https://docs.example.com/handbuch/'
    fetch.pages[START] = _index('a.html', 'alt.html')
    fetch.pages[f'{base}ziel.html'] = '<html><title>Z</title><body><main><p>L</p></main></body></html>'
    monkeypatch.setattr(website, 'safe_fetch', lambda url, **kwargs: fetch(
        f'{base}ziel.html' if url in (f'{base}a.html', f'{base}alt.html') else url, **kwargs))
    _, _, sync_id, run_id, _, _ = _setup(legal_source=False)
    import_confluence(run_id, 0)
    _drain(sent)
    assert sorted(job.original_filename for job in _jobs(run_id)) == ['index.md', 'z.md']

    fetch.pages[START] = _index('alt.html', 'a.html')
    refreshed = _refresh(sent, sync_id)
    assert [job.processing_info['settings']['import']['source_page_id'] for job in _jobs(refreshed.id)] == [START]
    assert refreshed.state['missing_pages'] == []


def test_a_page_known_by_its_redirecting_url_keeps_its_document(sent, fetch, monkeypatch):
    url = 'https://docs.example.com/handbuch/kapitel-1.html'
    _, source_id, sync_id, run_id, _, _ = _setup(legal_source=False)
    import_confluence(run_id, 0)
    _drain(sent)
    [first] = [job for job in _jobs(run_id) if job.processing_info['settings']['import']['source_page_id'] == url]
    fetch.pages[f'{url}/'] = '<html><title>K1</title><body><main><p>Eins, neu</p></main></body></html>'
    monkeypatch.setattr(website, 'safe_fetch', lambda target, **kwargs: fetch(f'{url}/' if target == url else target, **kwargs))

    [changed] = _jobs(_refresh(sent, sync_id).id)
    assert changed.previous_job_id == first.id
    assert changed.processing_info['settings']['import']['source_page_id'] == url


@pytest.mark.parametrize('target', ['aktuell;jsessionid={}', 'satzung-{}'])
def test_a_redirect_to_a_changing_address_keeps_the_page(sent, fetch, monkeypatch, target):
    base = 'https://docs.example.com/handbuch/'
    fetch.pages[START] = '<html><title>I</title><body><main><a href="aktuell">a</a></main></body></html>'
    visits = itertools.count(1)
    text = {'value': 'gleich'}

    def redirecting(url, **kwargs):
        if url != f'{base}aktuell':
            return fetch(url, **kwargs)
        body = f'<html><title>A</title><body><main><p>{text["value"]}</p></main></body></html>'
        return SafeFetchResponse(status_code=200, headers={}, body=body.encode(), final_url=base + target.format(next(visits)))

    monkeypatch.setattr(website, 'safe_fetch', redirecting)
    _, _, sync_id, run_id, _, _ = _setup(legal_source=False)
    import_confluence(run_id, 0)
    _drain(sent)
    [first] = [job for job in _jobs(run_id) if job.original_filename == 'a.md']
    for _ in range(2):
        refreshed = _refresh(sent, sync_id)
        assert refreshed.pages_imported == 0
        assert refreshed.state['missing_pages'] == []
    text['value'] = 'neu'
    refreshed = _refresh(sent, sync_id)
    [changed] = _jobs(refreshed.id)
    assert changed.previous_job_id == first.id
    assert refreshed.state['missing_pages'] == []


def test_a_redirecting_url_keeps_the_children_of_a_target_queued_deeper(sent, fetch, monkeypatch):
    base = 'https://docs.example.com/handbuch/'
    fetch.pages.update({
        START: '<html><title>I</title><body><main><a href="x.html">x</a><a href="produkte">p</a></main></body></html>',
        f'{base}x.html': '<html><title>X</title><body><main><a href="produkte/">p</a></main></body></html>',
        f'{base}produkte/': '<html><title>P</title><body><main><p>L</p><a href="detail.html">D</a></main></body></html>',
        f'{base}produkte/detail.html': '<html><title>D</title><body><main><p>D</p></main></body></html>',
    })
    monkeypatch.setattr(website, 'safe_fetch', lambda url, **kwargs: fetch(f'{url}/' if url == f'{base}produkte' else url, **kwargs))
    _, _, _, run_id, _, _ = _setup(legal_source=False)
    with _db() as db:
        run = db.get(ImportRun, run_id)
        run.options = {**run.options, 'max_depth': 2}
        db.commit()
    import_confluence(run_id, 0)
    _drain(sent)
    assert sorted(job.original_filename for job in _jobs(run_id)) == ['d.md', 'i.md', 'p.md', 'x.md']


def test_links_with_umlauts_and_spaces_are_imported(sent, fetch):
    fetch.pages[START] = (
        '<html><title>Index</title><body><main><a href="geb\u00fchren.pdf">PDF</a> <a href="Satzung 2024.pdf">PDF</a> '
        '<a href="mein bereich">B</a></main></body></html>'
    )
    base = 'https://docs.example.com/handbuch/'
    fetch.pages[f'{base}geb%C3%BChren.pdf'] = '%PDF-1.4 a'
    fetch.pages[f'{base}Satzung%202024.pdf'] = '%PDF-1.4 b'
    fetch.pages[f'{base}mein%20bereich'] = '<html><title>B</title><body><main><p>B</p></main></body></html>'
    _, _, _, run_id, _, _ = _setup(legal_source=False)
    import_confluence(run_id, 0)
    _drain(sent)
    with _db() as db:
        run = db.get(ImportRun, run_id)
        assert (run.pages_imported, run.pages_failed, run.attachments_saved) == (2, 0, 2)
        assert run.state['errors'] == []
