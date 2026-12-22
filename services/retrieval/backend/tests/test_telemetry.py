import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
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
from app.models.models import Chunk, Document, DocumentStatus
from app.services import outbound, provider_health
from app.services import search as search_service
from app.services.embeddings import FakeEmbeddingProvider
from tests.conftest import AUTH_HEADERS, RUNTIME_HEADERS, TestingSessionLocal, client, make_chunk, make_document

ENDPOINT = 'http://collector.test:4318'
INCOMING_TRACE_ID = '0af7651916cd43dd8448eb211c80319c'
INCOMING_SPAN_ID = 'b7ad6b7169203331'
INCOMING_TRACEPARENT = f'00-{INCOMING_TRACE_ID}-{INCOMING_SPAN_ID}-01'
INCOMING_TRACESTATE = 'vendor=client-state'
EMBEDDING_KEY = 'sk-embedding-secret-key'
RERANK_KEY = 'sk-rerank-secret-key'
RERANK_MODEL = 'rerank-test'
CHUNK_TEXT = 'Der Drucker im dritten Stock hat keine Tinte mehr.'


@pytest.fixture(autouse=True)
def _telemetry_off_after_test():
    outbound._client.cache_clear()
    yield
    telemetry.shutdown()
    outbound._client().close()
    outbound._client.cache_clear()
    provider_health.reset()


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
def providers(monkeypatch):
    received: list[tuple[str, dict]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get('Content-Length') or 0)))
            received.append((self.path, {name.lower(): value for name, value in self.headers.items()}))
            if self.server.failing:
                self._answer(400, {'error': 'bad request'})
            elif self.path == '/v1/embeddings':
                self._answer(200, {'data': [{'embedding': FakeEmbeddingProvider().embed_query(body['input'][0])}]})
            else:
                count = len(body['documents'])
                self._answer(200, {'results': [{'index': i, 'relevance_score': 1.0 - i / count} for i in range(count)]})

        def _answer(self, status: int, payload: dict) -> None:
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    server.daemon_threads = True
    server.failing = False
    server.received = received
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f'http://127.0.0.1:{server.server_address[1]}'
    monkeypatch.setattr(settings, 'embedding_provider', 'openai')
    monkeypatch.setattr(settings, 'embedding_base_url', base_url)
    monkeypatch.setattr(settings, 'embedding_api_key', EMBEDDING_KEY)
    monkeypatch.setattr(settings, 'rerank_provider', 'api')
    monkeypatch.setattr(settings, 'rerank_base_url', base_url)
    monkeypatch.setattr(settings, 'rerank_api_key', RERANK_KEY)
    monkeypatch.setattr(settings, 'rerank_model', RERANK_MODEL)
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def indexed_chunk():
    db = TestingSessionLocal()
    try:
        document = make_document(status=DocumentStatus.INDEXED)
        db.add(document)
        db.flush()
        db.add(make_chunk(
            document, chunk_index=0, text=CHUNK_TEXT, embedding=FakeEmbeddingProvider().embed_query(CHUNK_TEXT),
            embedding_model=settings.embedding_model, meta={'team': document.team},
        ))
        db.commit()
        yield
    finally:
        db.query(Chunk).delete()
        db.query(Document).delete()
        db.commit()
        db.close()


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


def _client_span_under(spans: list[ReadableSpan], parent: ReadableSpan) -> ReadableSpan:
    matches = [span for span in spans if span.kind == SpanKind.CLIENT and _child_of(span, parent)]
    assert len(matches) == 1, [span.name for span in spans]
    return matches[0]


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


def test_off_by_default_nothing_is_created(providers, indexed_chunk):
    previous_propagator = propagate.get_global_textmap()
    with TestClient(app) as lifespan_client:
        assert telemetry.active() is False
        assert not isinstance(trace.get_tracer_provider(), TracerProvider)
        assert not getattr(app, '_is_instrumented_by_opentelemetry', False)
        assert propagate.get_global_textmap() is previous_propagator
        assert not getattr(outbound._client(), '_is_instrumented_by_opentelemetry', False)
        response = lifespan_client.post(
            '/api/v1/search', json={'query': CHUNK_TEXT},
            headers={**RUNTIME_HEADERS, 'traceparent': INCOMING_TRACEPARENT},
        )
    assert response.status_code == 200
    assert response.json()['trace']['rerank_provider'] == 'api'
    assert {path for path, _headers in providers.received} == {'/v1/embeddings', '/rerank'}
    assert all('traceparent' not in headers for _path, headers in providers.received)
    with telemetry.span(telemetry.SEARCH_SPAN) as current:
        assert current is trace.INVALID_SPAN
    assert telemetry.bind(len) is len


def test_off_imports_neither_the_sdk_nor_exporters_nor_instrumentations(tmp_path):
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith('OTEL_')}
    env.update(PYTHONPATH=str(Path(__file__).resolve().parents[1]))
    probe = (
        'import sys\n'
        'import app.main\n'
        'from app.services import outbound\n'
        'outbound._client()\n'
        'heavy = ("opentelemetry.sdk", "opentelemetry.exporter", "opentelemetry.instrumentation", '
        '"opentelemetry.proto", "google.protobuf", "app.core.telemetry_sdk")\n'
        'print("\\n".join(sorted(name for name in sys.modules if name.startswith(heavy))))\n'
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
        assert type(propagate.get_global_textmap()) is TraceContextTextMapPropagator
    assert telemetry.active() is False
    assert not getattr(app, '_is_instrumented_by_opentelemetry', False)
    assert type(propagate.get_global_textmap()) is not TraceContextTextMapPropagator
    assert created['traces']['endpoint'] == 'http://collector.test:4318/v1/traces'
    assert created['traces']['headers'] == {'authorization': 'Bearer abc', 'x-tenant': 'weave'}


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
    assert span.resource.attributes['service.name'] == 'weave-retrieval'
    assert span.resource.attributes['service.version'] == '9.9.9'
    assert span.resource.attributes['deployment.environment.name'] == 'staging'


def test_sampler_ratio_zero_exports_no_root_span(otel):
    exporter = otel(otel_traces_sampler_arg=0.0)
    with telemetry.span('weave.test'):
        pass
    assert _finished_spans(exporter) == []


@pytest.mark.parametrize('timeout_ms', [None, 5000])
def test_search_spans_continue_the_incoming_trace_without_propagating_to_the_providers(
    otel, providers, indexed_chunk, timeout_ms
):
    exporter = otel()
    response = client.post(
        '/api/v1/search',
        json={'query': CHUNK_TEXT, 'timeout_ms': timeout_ms},
        headers={
            **RUNTIME_HEADERS,
            'traceparent': INCOMING_TRACEPARENT,
            'tracestate': INCOMING_TRACESTATE,
            'baggage': 'user=alice',
        },
    )
    assert response.status_code == 200
    assert response.json()['trace']['rerank_provider'] == 'api'
    assert response.json()['trace']['timed_out'] == []

    spans = _finished_spans(exporter)
    server = _one(spans, 'POST /api/v1/search')
    search = _one(spans, telemetry.SEARCH_SPAN)
    embedding = _one(spans, telemetry.EMBEDDING_SPAN)
    vector = _one(spans, telemetry.VECTOR_SPAN)
    fulltext = _one(spans, telemetry.FULLTEXT_SPAN)
    fusion = _one(spans, telemetry.FUSION_SPAN)
    rerank = _one(spans, telemetry.RERANK_SPAN)
    assert server.kind == SpanKind.SERVER
    assert format(server.context.trace_id, '032x') == INCOMING_TRACE_ID
    assert format(server.parent.span_id, '016x') == INCOMING_SPAN_ID
    assert server.attributes['http.route'] == '/api/v1/search'
    assert server.attributes['http.response.status_code'] == 200
    assert _child_of(search, server)
    for leg in (embedding, vector, fulltext, fusion, rerank):
        assert _child_of(leg, search), leg.name
    assert dict(search.attributes) == {
        'weave.search.mode': 'hybrid',
        'weave.search.rerank': True,
        'weave.search.returned': 1,
        'weave.search.timed_out': (),
        'weave.search.embedding_error': False,
        'weave.search.rerank_error': False,
    }
    assert dict(embedding.attributes) == {
        'gen_ai.operation.name': 'embeddings', 'gen_ai.request.model': settings.embedding_model,
    }
    assert dict(vector.attributes) == {'weave.search.vector_backend': 'pgvector', 'weave.search.candidates': 1}
    assert dict(fulltext.attributes) == {'weave.search.candidates': 1}
    assert dict(fusion.attributes) == {'weave.search.candidates': 1}
    assert dict(rerank.attributes) == {'weave.rerank.candidates': 1, 'gen_ai.request.model': RERANK_MODEL}

    provider_port = providers.server_address[1]
    for parent in (embedding, rerank):
        call = _client_span_under(spans, parent)
        assert call.name == 'POST'
        assert dict(call.attributes) == {
            'http.request.method': 'POST',
            'url.scheme': 'http',
            'server.address': '127.0.0.1',
            'server.port': provider_port,
            'http.response.status_code': 200,
        }
        assert call.status.status_code == StatusCode.UNSET

    assert {path for path, _headers in providers.received} == {'/v1/embeddings', '/rerank'}
    for _path, headers in providers.received:
        assert 'traceparent' not in headers
        assert 'tracestate' not in headers
        assert 'baggage' not in headers
    assert all(span.context.trace_id == server.context.trace_id for span in spans)


def test_health_probes_create_no_spans(otel):
    exporter = otel()
    assert client.get('/health').status_code == 200
    assert client.get('/health', headers={'traceparent': INCOMING_TRACEPARENT}).status_code == 200
    assert client.post('/api/v1/search', json={'query': CHUNK_TEXT}).status_code == 401
    spans = _finished_spans(exporter)
    assert [span.name for span in spans if span.kind == SpanKind.SERVER] == ['POST /api/v1/search']
    assert not [span for span in spans if 'health' in span.name]


def test_configured_excluded_urls_still_apply_next_to_the_health_probe(otel, monkeypatch):
    monkeypatch.setenv('OTEL_PYTHON_FASTAPI_EXCLUDED_URLS', '/api/v1/search$')
    exporter = otel()
    assert client.get('/health').status_code == 200
    assert client.post('/api/v1/search', json={'query': CHUNK_TEXT}).status_code == 401
    assert client.get('/api/v1/health/providers').status_code == 401
    spans = _finished_spans(exporter)
    assert [span.name for span in spans if span.kind == SpanKind.SERVER] == ['GET /api/v1/health/providers']


def test_excluded_urls_match_only_the_health_path():
    exclusions = parse_excluded_urls(telemetry_sdk.excluded_urls())
    assert exclusions.url_disabled('http://testserver/health')
    assert exclusions.url_disabled('https://weave-retrieval:8000/health')
    assert not exclusions.url_disabled('http://testserver/api/v1/health')
    assert not exclusions.url_disabled('http://testserver/api/v1/health/providers')
    assert not exclusions.url_disabled('http://testserver/health/providers')


def test_trace_headers_do_not_authenticate(otel, providers):
    otel()
    response = client.post('/api/v1/search', json={'query': CHUNK_TEXT}, headers={'traceparent': INCOMING_TRACEPARENT})
    assert response.status_code == 401
    assert providers.received == []


def test_provider_health_probes_stay_in_the_request_trace(otel, providers):
    exporter = otel()
    response = client.get('/api/v1/health/providers', headers=AUTH_HEADERS)
    assert response.json() == {'embeddings': 'ok', 'reranker': 'ok'}

    spans = _finished_spans(exporter)
    server = _one(spans, 'GET /api/v1/health/providers')
    embedding = _one(spans, telemetry.EMBEDDING_SPAN)
    rerank = _one(spans, telemetry.RERANK_SPAN)
    assert _child_of(embedding, server)
    assert _child_of(rerank, server)
    assert all(span.context.trace_id == server.context.trace_id for span in spans)
    assert providers.received
    assert all('traceparent' not in headers for _path, headers in providers.received)


def test_a_failing_provider_marks_its_span_without_messages(otel, providers, indexed_chunk):
    exporter = otel()
    providers.failing = True
    response = client.post('/api/v1/search', json={'query': CHUNK_TEXT}, headers=RUNTIME_HEADERS)
    assert response.status_code == 200
    assert response.json()['trace']['embedding_error'] is True
    assert response.json()['trace']['rerank_error'] is True

    spans = _finished_spans(exporter)
    search = _one(spans, telemetry.SEARCH_SPAN)
    assert search.attributes['weave.search.embedding_error'] is True
    assert search.attributes['weave.search.rerank_error'] is True
    for name, error_type in ((telemetry.EMBEDDING_SPAN, 'EmbeddingProviderError'), (telemetry.RERANK_SPAN, 'RerankError')):
        span = _one(spans, name)
        assert span.status.status_code == StatusCode.ERROR
        assert span.status.description is None
        assert span.attributes['error.type'] == error_type
        assert [dict(event.attributes) for event in span.events] == [{'exception.type': error_type}]
        call = _client_span_under(spans, span)
        assert call.status.status_code == StatusCode.ERROR
        assert call.attributes['http.response.status_code'] == 400
        assert call.attributes['error.type'] == '400'
    assert _named(spans, telemetry.VECTOR_SPAN) == []
    assert all('traceparent' not in headers for _path, headers in providers.received)


def test_query_strings_authorization_statements_and_exception_messages_never_reach_the_exporter(
    otel, providers, indexed_chunk, monkeypatch
):
    for name in ('SERVER_REQUEST', 'SERVER_RESPONSE', 'CLIENT_REQUEST', 'CLIENT_RESPONSE'):
        monkeypatch.setenv(f'OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_{name}', 'authorization,user-agent,content-type')
    exporter = otel()

    def broken_fulltext(*args, **kwargs):
        raise RuntimeError("SELECT chunks.text FROM chunks WHERE password='hunter2'")

    monkeypatch.setattr(search_service, 'fulltext_search', broken_fulltext)
    monkeypatch.setattr(settings, 'search_parallel_legs', False)
    failing_client = TestClient(app, raise_server_exceptions=False)
    response = failing_client.post(
        '/api/v1/search?question=secret-query-value',
        json={'query': CHUNK_TEXT},
        headers={**RUNTIME_HEADERS, 'user-agent': 'secret-agent/1.0'},
    )
    assert response.status_code == 500

    spans = _finished_spans(exporter)
    text = _exported_text(spans)
    secrets = (
        RUNTIME_HEADERS['Authorization'].split()[1], EMBEDDING_KEY, RERANK_KEY, 'secret-query-value', 'hunter2',
        'SELECT', 'Drucker', 'secret-agent', '/v1/embeddings', '127.0.0.1:',
    )
    for secret in secrets:
        assert secret not in text, secret
    exception_events = [event for span in spans for event in span.events if event.name == 'exception']
    assert exception_events
    assert all(set(event.attributes) == {'exception.type'} for event in exception_events)
    assert all(span.status.description is None for span in spans)
    for span in spans:
        assert '?' not in span.name
        for key in span.attributes:
            assert key in telemetry.SPAN_ATTRIBUTES or key.startswith(telemetry.SPAN_ATTRIBUTE_PREFIXES), key
    fulltext = _one(spans, telemetry.FULLTEXT_SPAN)
    assert fulltext.status.status_code == StatusCode.ERROR
    assert fulltext.attributes['error.type'] == 'RuntimeError'
    assert _one(spans, 'POST /api/v1/search').attributes['http.response.status_code'] == 500


def test_sanitize_keeps_only_allowlisted_attributes():
    context = SpanContext(trace_id=1, span_id=2, is_remote=False, trace_flags=TraceFlags(TraceFlags.SAMPLED))
    linked = SpanContext(trace_id=3, span_id=4, is_remote=True, trace_flags=TraceFlags(TraceFlags.SAMPLED))
    span = ReadableSpan(
        name='POST /api/v1/search?query=alice',
        context=context,
        resource=Resource.create({'service.name': 'weave-retrieval'}),
        attributes={
            'http.request.method': 'POST',
            'http.route': '/api/v1/search',
            'url.full': 'http://embeddings:8080/v1/embeddings?key=secret',
            'url.query': 'query=alice',
            'url.path': '/api/v1/search',
            'http.url': 'http://retrieval/x?y=z',
            'http.target': '/x?y=z',
            'user_agent.original': 'curl',
            'http.request.header.authorization': ('Bearer abc',),
            'db.statement': 'SELECT secret',
            'db.query.text': 'SELECT secret',
            'client.address': '10.0.0.1',
            'weave.search.mode': 'hybrid',
            'gen_ai.request.model': 'embed',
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

    assert clean.name == 'POST /api/v1/search'
    assert dict(clean.attributes) == {
        'http.request.method': 'POST',
        'http.route': '/api/v1/search',
        'weave.search.mode': 'hybrid',
        'gen_ai.request.model': 'embed',
        'gen_ai.usage.input_tokens': 12,
    }
    assert [dict(event.attributes) for event in clean.events] == [{'exception.type': 'ValueError'}, {'weave.step': 'x'}]
    assert [dict(link.attributes) for link in clean.links] == [{'weave.link': 'enqueue'}]
    assert clean.links[0].context == linked
    assert clean.status.status_code == StatusCode.ERROR
    assert clean.status.description is None
    assert clean.context == context


def test_bind_carries_the_current_span_into_worker_threads(otel):
    exporter = otel()
    seen = []
    with telemetry.span('weave.test') as current:
        bound = telemetry.bind(lambda: seen.append(trace.get_current_span().get_span_context()))
    worker = threading.Thread(target=bound)
    worker.start()
    worker.join()
    _finished_spans(exporter)
    assert seen == [current.get_span_context()]
