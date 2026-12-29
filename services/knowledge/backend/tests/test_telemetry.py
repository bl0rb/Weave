import json
import os
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from celery.backends.base import DisabledBackend
from celery.exceptions import WorkerShutdown
from celery.signals import worker_init, worker_process_init, worker_process_shutdown
from celery.worker.request import Request
from fastapi.testclient import TestClient
from opentelemetry import propagate, trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import Event, ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import Link, SpanContext, SpanKind, Status, StatusCode, TraceFlags
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from opentelemetry.util.http import parse_excluded_urls

from app.core import telemetry, telemetry_sdk
from app.core.config import settings
from app.main import app
from app.models.models import Chunk, Document
from app.services import embeddings as embeddings_module
from app.services.embeddings import EmbeddingProviderError, FakeEmbeddingProvider, OpenAICompatibleProvider
from app.workers import tasks as tasks_module
from app.workers.celery_app import INDEX_QUEUE, celery_app
from tests.conftest import AUTH_HEADERS, TestingSessionLocal
from tests.test_index_task import SAMPLE_FRONTMATTER, _make_document, _sample_markdown

ENDPOINT = 'http://collector.test:4318'
INCOMING_TRACE_ID = '0af7651916cd43dd8448eb211c80319c'
INCOMING_SPAN_ID = 'b7ad6b7169203331'
INCOMING_TRACEPARENT = f'00-{INCOMING_TRACE_ID}-{INCOMING_SPAN_ID}-01'


@pytest.fixture(autouse=True)
def _telemetry_off_after_test():
    yield
    telemetry.shutdown()


@pytest.fixture
def otel(monkeypatch):
    def start(**overrides) -> InMemorySpanExporter:
        monkeypatch.setattr(settings, 'otel_exporter_otlp_endpoint', ENDPOINT)
        for name, value in overrides.items():
            monkeypatch.setattr(settings, name, value)
        exporter = InMemorySpanExporter()
        assert telemetry.init(app, span_exporter=exporter) is True
        return exporter

    return start


@pytest.fixture
def worker(monkeypatch):
    def run(name: str, *, args: list, headers: dict | None = None, kwargs: dict | None = None) -> dict:
        task = celery_app.tasks[name]
        monkeypatch.setattr(task, 'backend', DisabledBackend(celery_app))
        monkeypatch.setattr(task, '__trace__', None)
        published = publish(name, args=args, kwargs=kwargs, headers=headers)
        Request(published, app=celery_app, task=task).execute()
        return dict(published.headers)

    return run


@pytest.fixture
def index_tables(monkeypatch):
    monkeypatch.setattr(tasks_module, 'SessionLocal', TestingSessionLocal)
    yield
    db = TestingSessionLocal()
    try:
        db.query(Chunk).delete()
        db.query(Document).delete()
        db.commit()
    finally:
        db.close()


def publish(name: str, *, args: list, kwargs: dict | None = None, headers: dict | None = None):
    with celery_app.connection_for_write('memory://') as conn:
        celery_app.send_task(
            name, args=args, kwargs=kwargs or {}, connection=conn, ignore_result=True, headers=headers or {}
        )
        message = conn.SimpleQueue(INDEX_QUEUE).get(timeout=2)
        message.ack()
        return message


def _finished_spans(exporter: InMemorySpanExporter) -> list[ReadableSpan]:
    telemetry.shutdown()
    return list(exporter.get_finished_spans())


def _named(spans: list[ReadableSpan], name: str) -> list[ReadableSpan]:
    return [span for span in spans if span.name == name]


def _one(spans: list[ReadableSpan], name: str) -> ReadableSpan:
    matches = _named(spans, name)
    assert len(matches) == 1, [span.name for span in spans]
    return matches[0]


def _child_of(span: ReadableSpan, parent: ReadableSpan) -> bool:
    return span.parent is not None and span.parent.span_id == parent.context.span_id


def _exported_text(spans: list[ReadableSpan]) -> str:
    parts = []
    for span in spans:
        parts.append(span.name)
        parts.append(json.dumps(dict(span.attributes or {}), default=str))
        parts.append(str(span.status.description))
        for event in span.events:
            parts.append(event.name)
            parts.append(json.dumps(dict(event.attributes or {}), default=str))
        for link in span.links:
            parts.append(json.dumps(dict(link.attributes or {}), default=str))
    return '\n'.join(parts)


def _assert_allowlisted(spans: list[ReadableSpan]) -> None:
    for span in spans:
        assert '?' not in span.name
        assert span.status.description is None
        for key in span.attributes:
            assert key in telemetry.SPAN_ATTRIBUTES or key.startswith(telemetry.SPAN_ATTRIBUTE_PREFIXES), key


def test_off_by_default_nothing_is_created(worker):
    previous_propagator = propagate.get_global_textmap()
    with TestClient(app) as lifespan_client:
        assert telemetry.active() is False
        assert not isinstance(trace.get_tracer_provider(), TracerProvider)
        assert not getattr(app, '_is_instrumented_by_opentelemetry', False)
        assert propagate.get_global_textmap() is previous_propagator
        response = lifespan_client.get('/health', headers={'traceparent': INCOMING_TRACEPARENT})
    assert response.status_code == 200
    worker_process_init.send(sender='worker@test')
    assert telemetry.active() is False

    with telemetry.span('weave.test') as current:
        assert current is trace.INVALID_SPAN
    with telemetry.embedding_span('fake-embed', 2) as current:
        assert current is trace.INVALID_SPAN
    headers = worker(tasks_module.DELETE_VECTORS_TASK_NAME, args=[['k']])
    assert not set(telemetry.TASK_CONTEXT_HEADERS) & set(headers)
    assert FakeEmbeddingProvider(dimension=4).embed_batch(['a'])


def test_off_imports_neither_the_sdk_nor_exporters_nor_instrumentations(tmp_path):
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith('OTEL_')}
    env['PYTHONPATH'] = str(Path(__file__).resolve().parents[1])
    probe = (
        'import sys\n'
        'heavy = ("opentelemetry.sdk", "opentelemetry.exporter", "opentelemetry.instrumentation", '
        '"opentelemetry.proto", "google.protobuf", "app.core.telemetry_sdk")\n'
        'never = ("opentelemetry.sdk.trace", *heavy[1:])\n'
        'loaded = lambda prefixes: {name for name in sys.modules if name.startswith(prefixes)}\n'
        'import redis\n'
        'from_redis = loaded(heavy)\n'
        'from celery.signals import worker_process_init\n'
        'import app.main\n'
        'from app.core import telemetry\n'
        'from app.services import embeddings\n'
        'from app.workers import celery_app, tasks\n'
        'worker_process_init.send(sender="worker@probe")\n'
        'assert telemetry.init(app.main.app) is False\n'
        'embeddings.FakeEmbeddingProvider(dimension=4).embed_batch(["a"])\n'
        'print("\\n".join(sorted((loaded(heavy) - from_redis) | loaded(never))))\n'
    )
    result = subprocess.run(
        [sys.executable, '-c', probe], cwd=tmp_path, env=env, capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == ''


def test_sdk_disabled_wins_over_a_configured_endpoint(monkeypatch):
    monkeypatch.setattr(settings, 'otel_exporter_otlp_endpoint', ENDPOINT)
    monkeypatch.setattr(settings, 'otel_sdk_disabled', True)
    assert telemetry.init(app) is False
    assert telemetry.active() is False
    assert not getattr(app, '_is_instrumented_by_opentelemetry', False)


def test_lifespan_exports_over_otlp_http_and_shuts_down(monkeypatch):
    monkeypatch.setattr(settings, 'otel_exporter_otlp_endpoint', ENDPOINT + '/')
    monkeypatch.setattr(settings, 'otel_exporter_otlp_headers', 'Authorization=Bearer%20abc,x-tenant=weave')
    created: dict[str, dict] = {}

    def span_exporter(**kwargs):
        created['traces'] = kwargs
        return InMemorySpanExporter()

    monkeypatch.setattr(telemetry_sdk, 'OTLPSpanExporter', span_exporter)

    with TestClient(app):
        assert telemetry.active() is True
        assert app._is_instrumented_by_opentelemetry is True
        assert isinstance(propagate.get_global_textmap(), TraceContextTextMapPropagator)
    assert telemetry.active() is False
    assert not getattr(app, '_is_instrumented_by_opentelemetry', False)
    assert not isinstance(propagate.get_global_textmap(), TraceContextTextMapPropagator)
    assert created['traces']['endpoint'] == 'http://collector.test:4318/v1/traces'
    assert created['traces']['headers'] == {'authorization': 'Bearer abc', 'x-tenant': 'weave'}


def test_worker_processes_start_and_stop_telemetry(monkeypatch):
    monkeypatch.setattr(settings, 'otel_exporter_otlp_endpoint', ENDPOINT)
    monkeypatch.setattr(telemetry_sdk, 'OTLPSpanExporter', lambda **kwargs: InMemorySpanExporter())
    worker_process_init.send(sender='worker@test')
    assert telemetry.active() is True
    worker_process_shutdown.send(sender='worker@test', pid=1, exitcode=0)
    assert telemetry.active() is False


@pytest.mark.parametrize(
    ('endpoint', 'headers', 'problem'),
    [
        ('ftp://collector', '', 'OTEL_EXPORTER_OTLP_ENDPOINT'),
        (ENDPOINT, 'secret-value-without-name', 'OTEL_EXPORTER_OTLP_HEADERS'),
    ],
)
def test_worker_main_process_refuses_to_start_on_invalid_config(monkeypatch, endpoint, headers, problem):
    monkeypatch.setattr(settings, 'otel_exporter_otlp_endpoint', endpoint)
    monkeypatch.setattr(settings, 'otel_exporter_otlp_headers', headers)
    with pytest.raises(WorkerShutdown) as raised:
        worker_init.send(sender='worker@test')
    assert problem in str(raised.value)
    assert 'secret-value-without-name' not in str(raised.value)
    assert telemetry.active() is False


@pytest.mark.parametrize(
    ('endpoint', 'disabled'), [('', False), ('ftp://collector', True), (ENDPOINT, False)]
)
def test_worker_main_process_starts_when_telemetry_is_off_or_valid(monkeypatch, endpoint, disabled):
    monkeypatch.setattr(settings, 'otel_exporter_otlp_endpoint', endpoint)
    monkeypatch.setattr(settings, 'otel_sdk_disabled', disabled)
    worker_init.send(sender='worker@test')
    assert telemetry.active() is False


@pytest.mark.parametrize('endpoint', ['collector:4318', 'ftp://collector', 'http://collector:4318?token=1', 'http://'])
def test_an_invalid_endpoint_refuses_to_start(monkeypatch, endpoint):
    monkeypatch.setattr(settings, 'otel_exporter_otlp_endpoint', endpoint)
    with pytest.raises(RuntimeError, match='OTEL_EXPORTER_OTLP_ENDPOINT'):
        telemetry.init(app)
    assert telemetry.active() is False


def test_malformed_headers_refuse_to_start_without_echoing_them(monkeypatch):
    monkeypatch.setattr(settings, 'otel_exporter_otlp_endpoint', ENDPOINT)
    monkeypatch.setattr(settings, 'otel_exporter_otlp_headers', 'secret-value-without-name')
    with pytest.raises(RuntimeError) as raised:
        telemetry.init(app)
    assert 'secret-value-without-name' not in str(raised.value)
    assert 'OTEL_EXPORTER_OTLP_HEADERS' in str(raised.value)


def test_shutdown_is_bounded_when_the_exporter_hangs(monkeypatch):
    released = threading.Event()

    class HangingExporter(SpanExporter):
        def export(self, spans):
            return SpanExportResult.SUCCESS

        def shutdown(self):
            released.wait(30)

    monkeypatch.setattr(settings, 'otel_exporter_otlp_endpoint', ENDPOINT)
    telemetry.init(span_exporter=HangingExporter())
    started = time.monotonic()
    telemetry.shutdown(timeout_seconds=0.2)
    assert time.monotonic() - started < 2
    assert telemetry.active() is False
    released.set()


def test_resource_names_the_service_version_and_environment(otel, monkeypatch):
    monkeypatch.setenv('WEAVE_VERSION', '9.9.9')
    exporter = otel(otel_deployment_environment='staging')
    with telemetry.span('weave.test'):
        pass
    span = _one(_finished_spans(exporter), 'weave.test')
    assert span.resource.attributes['service.name'] == 'weave-knowledge'
    assert span.resource.attributes['service.version'] == '9.9.9'
    assert span.resource.attributes['deployment.environment.name'] == 'staging'


def test_sampler_ratio_zero_exports_no_root_span(otel):
    exporter = otel(otel_traces_sampler_arg=0.0)
    with telemetry.span('weave.test'):
        pass
    assert _finished_spans(exporter) == []


def test_requests_continue_the_incoming_internal_trace(otel):
    exporter = otel()
    response = TestClient(app).get(
        f'/api/v1/documents/{uuid.uuid4()}', headers={**AUTH_HEADERS, 'traceparent': INCOMING_TRACEPARENT}
    )
    assert response.status_code == 404
    server = _one(_finished_spans(exporter), 'GET /api/v1/documents/{document_id}')
    assert server.kind == SpanKind.SERVER
    assert format(server.context.trace_id, '032x') == INCOMING_TRACE_ID
    assert format(server.parent.span_id, '016x') == INCOMING_SPAN_ID
    assert server.attributes['http.route'] == '/api/v1/documents/{document_id}'


def test_health_and_readiness_probes_create_no_spans(otel):
    exporter = otel()
    client = TestClient(app)
    assert client.get('/health', headers={'traceparent': INCOMING_TRACEPARENT}).status_code == 200
    assert client.get('/ready').status_code == 200
    assert client.get(f'/api/v1/documents/{uuid.uuid4()}', headers=AUTH_HEADERS).status_code == 404
    spans = _finished_spans(exporter)
    assert [span.name for span in spans if span.kind == SpanKind.SERVER] == ['GET /api/v1/documents/{document_id}']
    assert not [span for span in spans if 'health' in span.name or 'ready' in span.name]


def test_configured_excluded_urls_still_apply_next_to_the_probes(otel, monkeypatch):
    monkeypatch.setenv('OTEL_PYTHON_FASTAPI_EXCLUDED_URLS', '/api/v1/documents/[^/]+$')
    exporter = otel()
    client = TestClient(app)
    assert client.get('/health').status_code == 200
    assert client.get(f'/api/v1/documents/{uuid.uuid4()}', headers=AUTH_HEADERS).status_code == 404
    assert client.get('/api/v1/internal/reindex/status').status_code == 503
    spans = _finished_spans(exporter)
    assert [span.name for span in spans if span.kind == SpanKind.SERVER] == ['GET /api/v1/internal/reindex/status']


def test_excluded_urls_match_only_the_probe_paths():
    exclusions = parse_excluded_urls(telemetry_sdk.excluded_urls())
    assert exclusions.url_disabled('http://testserver/health')
    assert exclusions.url_disabled('http://weave-knowledge:8000/ready')
    assert not exclusions.url_disabled('http://testserver/api/v1/health')
    assert not exclusions.url_disabled('http://testserver/health/extra')
    assert not exclusions.url_disabled('http://testserver/readyz')
    assert not exclusions.url_disabled('http://testserver/api/v1/documents/ready')


def test_publishing_injects_the_enqueuing_context_only_while_on(otel):
    off = publish(tasks_module.DELETE_VECTORS_TASK_NAME, args=[['k']])
    assert 'traceparent' not in off.headers

    otel()
    with telemetry.span('weave.enqueue') as enqueuing:
        on = publish(tasks_module.DELETE_VECTORS_TASK_NAME, args=[['k']])
    expected = f'00-{enqueuing.get_span_context().trace_id:032x}-{enqueuing.get_span_context().span_id:016x}-'
    assert on.headers['traceparent'].startswith(expected)

    stale = publish(tasks_module.DELETE_VECTORS_TASK_NAME, args=[['k']], headers={'traceparent': INCOMING_TRACEPARENT})
    assert 'traceparent' not in stale.headers


def test_an_index_task_starts_a_new_trace_linked_to_the_enqueuing_context(otel, worker, index_tables):
    exporter = otel()
    db = TestingSessionLocal()
    try:
        document = _make_document(db, source_job_id='job-v1', frontmatter=SAMPLE_FRONTMATTER, team='Kundenservice')
    finally:
        db.close()
    markdown = _sample_markdown(SAMPLE_FRONTMATTER)

    with telemetry.span('weave.enqueue') as enqueuing:
        with patch('app.workers.tasks.ingest_client.fetch_released_markdown', return_value=markdown):
            headers = worker(tasks_module.INDEX_TASK_NAME, args=[str(document.id)])
    enqueuing_context = enqueuing.get_span_context()

    spans = _finished_spans(exporter)
    task = _one(spans, tasks_module.INDEX_TASK_NAME)
    assert task.parent is None
    assert task.kind == SpanKind.CONSUMER
    assert task.context.trace_id != enqueuing_context.trace_id
    assert [link.context.span_id for link in task.links] == [enqueuing_context.span_id]
    assert task.links[0].context.trace_id == enqueuing_context.trace_id
    assert task.attributes['weave.task.state'] == 'success'
    assert task.attributes['weave.task.retries'] == 0
    assert task.status.status_code == StatusCode.UNSET

    embedding = _one(spans, telemetry.EMBEDDING_SPAN)
    assert _child_of(embedding, task)
    assert embedding.attributes['gen_ai.operation.name'] == 'embeddings'
    assert embedding.attributes['gen_ai.request.model'] == settings.embedding_model
    assert embedding.attributes['weave.embedding.inputs'] == 3

    text = _exported_text(spans)
    for private in (
        str(document.id), headers['id'], 'Handbuch', 'v1.pdf', 'Kundenservice', 'Erster Absatz', 'job-v1',
        settings.weave_ingest_base_url,
    ):
        assert private not in text
    _assert_allowlisted(spans)


def test_a_task_without_an_enqueuing_context_has_no_link(otel, worker):
    exporter = otel()
    worker(tasks_module.DELETE_VECTORS_TASK_NAME, args=[['k']])
    task = _one(_finished_spans(exporter), tasks_module.DELETE_VECTORS_TASK_NAME)
    assert task.parent is None
    assert task.links == ()


def test_a_failing_task_records_only_the_exception_type(otel, worker, monkeypatch):
    exporter = otel()

    def broken(keys, document_id=None):
        raise RuntimeError('s3 said: secret-key=hunter2 for Handbuch.pdf')

    monkeypatch.setattr(tasks_module.vector_index, 'forget_keys', broken)
    with telemetry.span('weave.enqueue'):
        worker(tasks_module.DELETE_VECTORS_TASK_NAME, args=[['collection-key']], kwargs={'document_id': 'doc-1'})

    spans = _finished_spans(exporter)
    task = _one(spans, tasks_module.DELETE_VECTORS_TASK_NAME)
    assert task.status.status_code == StatusCode.ERROR
    assert task.attributes['error.type'] == 'RuntimeError'
    assert task.attributes['weave.task.state'] == 'failure'
    assert [dict(event.attributes) for event in task.events] == [{'exception.type': 'RuntimeError'}]
    text = _exported_text(spans)
    for private in ('hunter2', 'Handbuch.pdf', 'collection-key', 'doc-1'):
        assert private not in text
    _assert_allowlisted(spans)


def test_embedding_calls_are_spans_without_texts_keys_or_urls(otel, monkeypatch):
    exporter = otel()
    sent: list[dict] = []

    def post(url, *, headers, json, timeout):
        sent.append(headers)
        if len(sent) == 1:
            data = [{'index': index, 'embedding': [0.1, 0.2]} for index in range(len(json['input']))]
            return httpx.Response(200, json={'data': data}, request=httpx.Request('POST', url))
        return httpx.Response(400, text='rejected: secret passage text', request=httpx.Request('POST', url))

    monkeypatch.setattr(embeddings_module.httpx, 'post', post)
    monkeypatch.setattr(settings, 'embedding_dimension', 2)
    provider = OpenAICompatibleProvider(
        base_url='http://embeddings.test/?tenant=secret-tenant', api_key='secret-api-key', model='e5-small',
        batch_size=2,
    )
    with telemetry.span('weave.parent') as parent:
        with pytest.raises(EmbeddingProviderError):
            provider.embed_batch(['secret passage one', 'secret passage two', 'secret passage three'])
    assert all('traceparent' not in headers for headers in sent)
    assert parent.get_span_context().is_valid

    spans = _finished_spans(exporter)
    calls = _named(spans, telemetry.EMBEDDING_SPAN)
    assert [call.attributes['weave.embedding.inputs'] for call in calls] == [2, 1]
    assert all(call.attributes['gen_ai.request.model'] == 'e5-small' for call in calls)
    assert all(_child_of(call, _one(spans, 'weave.parent')) for call in calls)
    assert calls[0].status.status_code == StatusCode.UNSET
    assert calls[1].status.status_code == StatusCode.ERROR
    assert calls[1].attributes['error.type'] == 'EmbeddingProviderError'
    text = _exported_text(spans)
    for private in ('secret passage', 'secret-api-key', 'secret-tenant', 'embeddings.test'):
        assert private not in text
    _assert_allowlisted(spans)


def test_query_strings_and_authorization_never_reach_the_exporter(otel, monkeypatch):
    monkeypatch.setenv('OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_REQUEST', 'authorization,user-agent')
    exporter = otel()
    document_id = str(uuid.uuid4())
    response = TestClient(app).get(
        f'/api/v1/documents/{document_id}?filename=secret-file.pdf',
        headers={**AUTH_HEADERS, 'user-agent': 'secret-agent/1.0'},
    )
    assert response.status_code == 404
    spans = _finished_spans(exporter)
    server = _one(spans, 'GET /api/v1/documents/{document_id}')
    assert server.attributes['http.route'] == '/api/v1/documents/{document_id}'
    assert server.attributes['http.response.status_code'] == 404
    text = _exported_text(spans)
    for private in ('secret-file', AUTH_HEADERS['Authorization'], 'secret-agent', document_id):
        assert private not in text
    _assert_allowlisted(spans)


def test_sanitize_keeps_only_allowlisted_attributes():
    context = SpanContext(trace_id=1, span_id=2, is_remote=False, trace_flags=TraceFlags(TraceFlags.SAMPLED))
    linked = SpanContext(trace_id=3, span_id=4, is_remote=True, trace_flags=TraceFlags(TraceFlags.SAMPLED))
    span = ReadableSpan(
        name='GET /api/v1/documents?filename=a.pdf',
        context=context,
        resource=Resource.create({'service.name': 'weave-knowledge'}),
        attributes={
            'http.request.method': 'GET',
            'http.route': '/api/v1/documents',
            'url.full': 'http://knowledge/api/v1/documents?filename=a.pdf',
            'url.query': 'filename=a.pdf',
            'url.path': '/api/v1/documents/123',
            'user_agent.original': 'curl',
            'http.request.header.authorization': ('Bearer abc',),
            'db.statement': 'SELECT secret',
            'messaging.message.body': 'payload',
            'celery.task_id': 'task-1',
            'weave.task.state': 'success',
            'gen_ai.request.model': 'e5',
            'gen_ai.usage.input_tokens': 12,
            'gen_ai.prompt': 'secret prompt',
        },
        events=[
            Event('exception', {
                'exception.type': 'ValueError', 'exception.message': 'secret', 'exception.stacktrace': 'trace',
            }),
            Event('note', {'weave.step': 'x', 'detail': 'secret'}),
        ],
        links=[Link(linked, {'weave.link': 'enqueue', 'messaging.message.id': 'secret'})],
        status=Status(StatusCode.ERROR, 'ValueError: secret'),
        start_time=1,
        end_time=2,
    )

    clean = telemetry_sdk.sanitize(span)

    assert clean.name == 'GET /api/v1/documents'
    assert dict(clean.attributes) == {
        'http.request.method': 'GET',
        'http.route': '/api/v1/documents',
        'weave.task.state': 'success',
        'gen_ai.request.model': 'e5',
        'gen_ai.usage.input_tokens': 12,
    }
    assert [dict(event.attributes) for event in clean.events] == [{'exception.type': 'ValueError'}, {'weave.step': 'x'}]
    assert [dict(link.attributes) for link in clean.links] == [{'weave.link': 'enqueue'}]
    assert clean.links[0].context == linked
    assert clean.status.status_code == StatusCode.ERROR
    assert clean.status.description is None
    assert clean.context == context
