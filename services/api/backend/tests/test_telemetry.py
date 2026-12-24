import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from opentelemetry import propagate, trace
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import Event, ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import Link, SpanContext, SpanKind, Status, StatusCode, TraceFlags
from opentelemetry.util.http import parse_excluded_urls

from app.core import telemetry, telemetry_sdk
from app.core.config import settings
from app.main import app
from app.models.models import MessageRole
from app.services import answer_events, conversations, http_client, runtime_client
from tests.conftest import auth_headers, client, make_user_with_token
from tests.test_quality_export import _disconnecting_request

ENDPOINT = 'http://collector.test:4318'
INCOMING_TRACE_ID = '0af7651916cd43dd8448eb211c80319c'
INCOMING_SPAN_ID = 'b7ad6b7169203331'
INCOMING_TRACEPARENT = f'00-{INCOMING_TRACE_ID}-{INCOMING_SPAN_ID}-01'
TRACE = {
    'intent': 'conversational',
    'confidence': 0.9,
    'needs_retrieval': False,
    'needs_tool': False,
    'retrieval': None,
    'model': 'fake-chat',
    'router_mode': 'rules',
    'timings_ms': {'router_ms': 0.5},
    'guard': None,
}


@pytest.fixture(autouse=True)
def _telemetry_off_after_test():
    yield
    telemetry.shutdown()


@pytest.fixture
def otel(monkeypatch):
    def start(**overrides) -> tuple[InMemorySpanExporter, InMemoryMetricReader]:
        monkeypatch.setattr(settings, 'otel_exporter_otlp_endpoint', ENDPOINT)
        for name, value in overrides.items():
            monkeypatch.setattr(settings, name, value)
        exporter = InMemorySpanExporter()
        reader = InMemoryMetricReader()
        assert telemetry.init(app, span_exporter=exporter, metric_reader=reader) is True
        return exporter, reader

    return start


@pytest.fixture
def runtime(monkeypatch):
    class _Runtime:
        def __init__(self) -> None:
            self.requests: list[httpx.Request] = []

        def handle(self, handler) -> None:
            def recording(request: httpx.Request) -> httpx.Response:
                self.requests.append(request)
                return handler(request)

            transport = httpx.MockTransport(recording)
            real_client = httpx.Client

            def patched(*args, **kwargs):
                kwargs.setdefault('transport', transport)
                return real_client(*args, **kwargs)

            monkeypatch.setattr(runtime_client.httpx, 'Client', patched)

    return _Runtime()


def _answering_runtime(request: httpx.Request) -> httpx.Response:
    if request.url.path == '/internal/conversation-title':
        return httpx.Response(200, json={'title': 'Titel'})
    if request.url.path == '/internal/chat/stream':
        events = [
            {'type': 'trace', 'trace': TRACE},
            {'type': 'delta', 'text': 'Hallo'},
            {'type': 'sources', 'sources': []},
            {'type': 'done'},
        ]
        body = ''.join(f'data: {json.dumps(event)}\n\n' for event in events).encode()
        return httpx.Response(200, content=body, headers={'content-type': 'text/event-stream'})
    assert request.url.path == '/internal/chat'
    return httpx.Response(200, json={'answer': 'Hallo', 'sources': [], 'trace': TRACE})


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


def _metrics(reader: InMemoryMetricReader) -> dict[str, list]:
    found: dict[str, list] = {}
    data = reader.get_metrics_data()
    for resource_metrics in data.resource_metrics if data else []:
        for scope_metrics in resource_metrics.scope_metrics:
            for metric in scope_metrics.metrics:
                found.setdefault(metric.name, []).append(metric)
    return found


def _points(metrics: dict[str, list], name: str) -> list:
    return [point for metric in metrics.get(name, []) for point in metric.data.data_points]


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


def test_off_by_default_nothing_is_created(db_session, runtime):
    previous_propagator = propagate.get_global_textmap()
    with TestClient(app) as lifespan_client:
        assert telemetry.active() is False
        assert not isinstance(trace.get_tracer_provider(), TracerProvider)
        assert not getattr(app, '_is_instrumented_by_opentelemetry', False)
        assert propagate.get_global_textmap() is previous_propagator
        assert not getattr(runtime_client._client(), '_is_instrumented_by_opentelemetry', False)
        _user, raw_token = make_user_with_token(db_session, username='otel-off', team='legal')
        runtime.handle(_answering_runtime)
        response = lifespan_client.post(
            '/v1/chat',
            json={'bot_id': 'legal-support', 'message': 'Hi'},
            headers={**auth_headers(raw_token), 'traceparent': INCOMING_TRACEPARENT},
        )
    assert response.status_code == 200
    assert all('traceparent' not in request.headers for request in runtime.requests)
    with telemetry.span('weave.chat') as current:
        assert current is trace.INVALID_SPAN
    assert telemetry.start_chat_span('chat', 'production') is trace.INVALID_SPAN


def test_off_imports_neither_the_sdk_nor_exporters_nor_instrumentations(tmp_path):
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith('OTEL_')}
    env.update(
        PYTHONPATH=str(Path(__file__).resolve().parents[1]),
        DATABASE_URL=f'sqlite:///{tmp_path}/app.db',
        SECRET_KEY='q7F2k9Lm4Xz8Rt1Vb6Nw3Hy5Pc0Sd2Ge',
    )
    probe = (
        'import sys\n'
        'import app.main\n'
        'from app.services import http_client, runtime_client\n'
        'with http_client.shared_client("http://retrieval.test", "token"):\n'
        '    pass\n'
        'runtime_client._client()\n'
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
    reader = InMemoryMetricReader()

    def span_exporter(**kwargs):
        created['traces'] = kwargs
        return InMemorySpanExporter()

    def metric_exporter(**kwargs):
        created['metrics'] = kwargs
        return object()

    monkeypatch.setattr(telemetry_sdk, 'OTLPSpanExporter', span_exporter)
    monkeypatch.setattr(telemetry_sdk, 'OTLPMetricExporter', metric_exporter)
    monkeypatch.setattr(telemetry_sdk, 'PeriodicExportingMetricReader', lambda exporter, **kwargs: reader)

    with TestClient(app):
        assert telemetry.active() is True
        assert app._is_instrumented_by_opentelemetry is True
        assert isinstance(propagate.get_global_textmap(), telemetry.IngressTraceContextPropagator)
    assert telemetry.active() is False
    assert not getattr(app, '_is_instrumented_by_opentelemetry', False)
    assert not isinstance(propagate.get_global_textmap(), telemetry.IngressTraceContextPropagator)
    assert created['traces']['endpoint'] == 'http://collector.test:4318/v1/traces'
    assert created['metrics']['endpoint'] == 'http://collector.test:4318/v1/metrics'
    assert created['traces']['headers'] == {'authorization': 'Bearer abc', 'x-tenant': 'weave'}
    assert created['metrics']['headers'] == {'authorization': 'Bearer abc', 'x-tenant': 'weave'}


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
    telemetry.init(span_exporter=HangingExporter(), metric_reader=InMemoryMetricReader())
    started = time.monotonic()
    telemetry.shutdown(timeout_seconds=0.2)
    assert time.monotonic() - started < 2
    assert telemetry.active() is False
    released.set()


EXIT_AFTER_SHUTDOWN = '''
from app.core import telemetry

telemetry.init()
with telemetry.chat_span('chat', 'production'):
    telemetry.record_answer(channel='chat', outcome='answered', purpose='production', duration_ms=1200, ttft_ms=300)
telemetry.shutdown(timeout_seconds=0.5)
print('closed', flush=True)
'''


def test_the_process_ends_after_shutdown_while_the_collector_hangs():
    with socket.create_server(('127.0.0.1', 0)) as collector:
        environment = {
            **os.environ,
            'ALLOW_INSECURE_DEV_SECRET_KEY': 'true',
            'OTEL_EXPORTER_OTLP_ENDPOINT': f'http://127.0.0.1:{collector.getsockname()[1]}',
        }
        process = subprocess.Popen(
            [sys.executable, '-c', EXIT_AFTER_SHUTDOWN],
            cwd=Path(__file__).resolve().parents[1], env=environment, stdout=subprocess.PIPE, text=True,
        )
        try:
            assert process.stdout.readline() == 'closed\n'
            assert process.wait(timeout=5) == 0
        finally:
            process.kill()
            process.wait()
            process.stdout.close()


def test_resource_names_the_service_version_and_environment(otel, monkeypatch):
    monkeypatch.setenv('WEAVE_VERSION', '9.9.9')
    exporter, _reader = otel(otel_deployment_environment='staging')
    with telemetry.span('weave.test'):
        pass
    span = _one(_finished_spans(exporter), 'weave.test')
    assert span.resource.attributes['service.name'] == 'weave-api'
    assert span.resource.attributes['service.version'] == '9.9.9'
    assert span.resource.attributes['deployment.environment.name'] == 'staging'


def test_sampler_ratio_zero_exports_no_root_span(otel):
    exporter, _reader = otel(otel_traces_sampler_arg=0.0)
    with telemetry.span('weave.test'):
        pass
    assert _finished_spans(exporter) == []


def test_chat_spans_nest_under_a_new_root_and_propagate_to_runtime(db_session, runtime, otel):
    exporter, _reader = otel()
    _user, raw_token = make_user_with_token(db_session, username='otel-chat', team='legal')
    runtime.handle(_answering_runtime)

    response = client.post(
        '/v1/chat',
        json={'bot_id': 'legal-support', 'message': 'Hi'},
        headers={**auth_headers(raw_token), 'traceparent': INCOMING_TRACEPARENT, 'baggage': 'user=alice'},
    )
    assert response.status_code == 200

    spans = _finished_spans(exporter)
    server = _one(spans, 'POST /v1/chat')
    chat = _one(spans, telemetry.CHAT_SPAN)
    runtime_call = _one(spans, telemetry.RUNTIME_CHAT_SPAN)
    persistence = _one(spans, telemetry.PERSISTENCE_SPAN)
    assert server.kind == SpanKind.SERVER
    assert server.parent is None
    assert format(server.context.trace_id, '032x') != INCOMING_TRACE_ID
    assert _child_of(chat, server)
    assert _child_of(runtime_call, chat)
    assert _child_of(persistence, chat)
    assert dict(chat.attributes) == {
        'weave.channel': 'chat', 'weave.purpose': 'production', 'weave.outcome': 'answered'
    }
    assert server.attributes['http.route'] == '/v1/chat'
    assert server.attributes['http.request.method'] == 'POST'
    assert server.attributes['http.response.status_code'] == 200

    chat_request = next(request for request in runtime.requests if request.url.path == '/internal/chat')
    outgoing = next(
        span for span in spans
        if span.kind == SpanKind.CLIENT and _child_of(span, runtime_call)
    )
    assert chat_request.headers['traceparent'].startswith(
        f'00-{format(server.context.trace_id, "032x")}-{format(outgoing.context.span_id, "016x")}-'
    )
    assert 'baggage' not in chat_request.headers
    assert all(span.context.trace_id == server.context.trace_id for span in spans)


def test_an_opted_in_ingress_continues_the_incoming_trace(db_session, runtime, otel):
    exporter, _reader = otel(otel_trust_incoming_traceparent=True)
    _user, raw_token = make_user_with_token(db_session, username='otel-trust', team='legal')
    runtime.handle(_answering_runtime)

    response = client.post(
        '/v1/chat',
        json={'bot_id': 'legal-support', 'message': 'Hi'},
        headers={**auth_headers(raw_token), 'traceparent': INCOMING_TRACEPARENT},
    )
    assert response.status_code == 200
    server = _one(_finished_spans(exporter), 'POST /v1/chat')
    assert format(server.context.trace_id, '032x') == INCOMING_TRACE_ID
    assert format(server.parent.span_id, '016x') == INCOMING_SPAN_ID


def test_trace_headers_do_not_authenticate(db_session, runtime, otel):
    otel(otel_trust_incoming_traceparent=True)
    runtime.handle(_answering_runtime)
    response = client.post(
        '/v1/chat', json={'bot_id': 'legal-support', 'message': 'Hi'}, headers={'traceparent': INCOMING_TRACEPARENT}
    )
    assert response.status_code == 401
    assert runtime.requests == []


def test_health_probes_create_no_spans(db_session, otel):
    exporter, _reader = otel()
    assert client.get('/health').status_code == 200
    assert client.get('/health', headers={'traceparent': INCOMING_TRACEPARENT}).status_code == 200
    assert client.post('/v1/chat', json={'bot_id': 'legal-support', 'message': 'Hi'}).status_code == 401
    spans = _finished_spans(exporter)
    assert [span.name for span in spans if span.kind == SpanKind.SERVER] == ['POST /v1/chat']
    assert not [span for span in spans if 'health' in span.name]


def test_configured_excluded_urls_still_apply_next_to_the_health_probe(db_session, otel, monkeypatch):
    monkeypatch.setenv('OTEL_PYTHON_FASTAPI_EXCLUDED_URLS', '/v1/chat$')
    exporter, _reader = otel()
    assert client.get('/health').status_code == 200
    assert client.post('/v1/chat', json={'bot_id': 'legal-support', 'message': 'Hi'}).status_code == 401
    assert client.get('/v1/conversations').status_code == 401
    spans = _finished_spans(exporter)
    assert [span.name for span in spans if span.kind == SpanKind.SERVER] == ['GET /v1/conversations']


def test_excluded_urls_match_only_the_health_path():
    exclusions = parse_excluded_urls(telemetry_sdk.excluded_urls())
    assert exclusions.url_disabled('http://testserver/health')
    assert exclusions.url_disabled('https://weave-api:8000/health')
    assert not exclusions.url_disabled('http://testserver/v1/health')
    assert not exclusions.url_disabled('http://testserver/health/providers')
    assert not exclusions.url_disabled('http://testserver/v1/conversations/health')


@pytest.mark.parametrize(
    ('path', 'body', 'channel'),
    [
        ('/v1/chat/stream', {'bot_id': 'legal-support', 'message': 'Hi'}, 'chat_stream'),
        (
            '/v1/chat/completions',
            {'model': 'legal-support', 'stream': True, 'messages': [{'role': 'user', 'content': 'Hi'}]},
            'openai_stream',
        ),
    ],
)
def test_streamed_chat_span_covers_the_stream(db_session, runtime, otel, path, body, channel):
    exporter, _reader = otel()
    _user, raw_token = make_user_with_token(db_session, username='otel-stream', team='legal')
    runtime.handle(_answering_runtime)

    response = client.post(path, json=body, headers=auth_headers(raw_token))
    assert response.status_code == 200

    spans = _finished_spans(exporter)
    server = _one(spans, f'POST {path}')
    chat = _one(spans, telemetry.CHAT_SPAN)
    persistence = _one(spans, telemetry.PERSISTENCE_SPAN)
    runtime_call = _one(spans, telemetry.RUNTIME_CHAT_SPAN)
    assert _child_of(chat, server)
    assert _child_of(runtime_call, chat)
    assert _child_of(persistence, chat)
    assert persistence.end_time <= chat.end_time
    assert chat.attributes['weave.channel'] == channel
    assert chat.attributes['weave.outcome'] == 'answered'
    stream_request = next(request for request in runtime.requests if request.url.path == '/internal/chat/stream')
    assert format(server.context.trace_id, '032x') in stream_request.headers['traceparent']


def test_a_failed_runtime_call_marks_the_chat_span_without_messages(db_session, runtime, otel):
    exporter, reader = otel()
    _user, raw_token = make_user_with_token(db_session, username='otel-fail', team='legal')
    runtime.handle(lambda request: httpx.Response(503, json={'detail': 'upstream secret detail'}))

    response = client.post(
        '/v1/chat', json={'bot_id': 'legal-support', 'message': 'Hi'}, headers=auth_headers(raw_token)
    )
    assert response.status_code == 502

    metrics = _metrics(reader)
    spans = _finished_spans(exporter)
    chat = _one(spans, telemetry.CHAT_SPAN)
    assert chat.status.status_code == StatusCode.ERROR
    assert chat.status.description is None
    assert chat.attributes['weave.outcome'] == 'failed'
    assert chat.attributes['error.type'] == 'runtime_unavailable'
    assert 'upstream secret detail' not in _exported_text(spans)
    [point] = _points(metrics, 'weave.chat.requests')
    assert dict(point.attributes) == {
        'weave.channel': 'chat', 'weave.outcome': 'failed', 'weave.purpose': 'production',
        'error.type': 'runtime_unavailable',
    }


def test_query_strings_authorization_and_exception_messages_never_reach_the_exporter(
    db_session, runtime, otel, monkeypatch
):
    monkeypatch.setenv('OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_REQUEST', 'authorization,user-agent')
    monkeypatch.setenv('OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_RESPONSE', 'x-conversation-id')
    exporter, _reader = otel()
    _user, raw_token = make_user_with_token(db_session, username='otel-private', team='legal')
    runtime.handle(_answering_runtime)

    real_append = conversations.append_message

    def broken_append(db, conversation, *, role, **kwargs):
        if role == MessageRole.ASSISTANT:
            raise RuntimeError('database said: password=hunter2')
        return real_append(db, conversation, role=role, **kwargs)

    monkeypatch.setattr(conversations, 'append_message', broken_append)
    failing_client = TestClient(app, raise_server_exceptions=False)
    response = failing_client.post(
        '/v1/chat?question=secret-query-value',
        json={'bot_id': 'legal-support', 'message': 'my private question'},
        headers={**auth_headers(raw_token), 'user-agent': 'secret-agent/1.0'},
    )
    assert response.status_code == 500

    spans = _finished_spans(exporter)
    text = _exported_text(spans)
    for secret in (raw_token, 'secret-query-value', 'hunter2', 'my private question', 'secret-agent', 'Hallo'):
        assert secret not in text
    exception_events = [event for span in spans for event in span.events if event.name == 'exception']
    assert exception_events
    assert all(set(event.attributes) == {'exception.type'} for event in exception_events)
    assert all(span.status.description is None for span in spans)
    for span in spans:
        assert '?' not in span.name
        for key in span.attributes:
            assert key in telemetry.SPAN_ATTRIBUTES or key.startswith(telemetry.SPAN_ATTRIBUTE_PREFIXES), key
    persistence = _one(spans, telemetry.PERSISTENCE_SPAN)
    assert persistence.status.status_code == StatusCode.ERROR
    assert persistence.attributes['error.type'] == 'RuntimeError'


def test_sanitize_keeps_only_allowlisted_attributes():
    context = SpanContext(trace_id=1, span_id=2, is_remote=False, trace_flags=TraceFlags(TraceFlags.SAMPLED))
    linked = SpanContext(trace_id=3, span_id=4, is_remote=True, trace_flags=TraceFlags(TraceFlags.SAMPLED))
    span = ReadableSpan(
        name='GET /v1/conversations?user=alice',
        context=context,
        resource=Resource.create({'service.name': 'weave-api'}),
        attributes={
            'http.request.method': 'GET',
            'http.route': '/v1/conversations',
            'url.full': 'http://weave/v1/conversations?user=alice',
            'url.query': 'user=alice',
            'url.path': '/v1/conversations/123',
            'http.url': 'http://weave/x?y=z',
            'http.target': '/x?y=z',
            'user_agent.original': 'curl',
            'http.request.header.authorization': ('Bearer abc',),
            'db.statement': 'SELECT secret',
            'messaging.message.body': 'payload',
            'client.address': '10.0.0.1',
            'weave.channel': 'chat',
            'gen_ai.request.model': 'gpt',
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

    assert clean.name == 'GET /v1/conversations'
    assert dict(clean.attributes) == {
        'http.request.method': 'GET',
        'http.route': '/v1/conversations',
        'weave.channel': 'chat',
        'gen_ai.request.model': 'gpt',
        'gen_ai.usage.input_tokens': 12,
    }
    assert [dict(event.attributes) for event in clean.events] == [{'exception.type': 'ValueError'}, {'weave.step': 'x'}]
    assert [dict(link.attributes) for link in clean.links] == [{'weave.link': 'enqueue'}]
    assert clean.links[0].context == linked
    assert clean.status.status_code == StatusCode.ERROR
    assert clean.status.description is None
    assert clean.context == context


def test_internal_clients_inject_trace_context_only_while_on(monkeypatch, otel):
    seen: list[httpx.Request] = []
    transport = httpx.MockTransport(lambda request: seen.append(request) or httpx.Response(200, json={}))
    real_client = httpx.Client
    monkeypatch.setattr(
        http_client.httpx, 'Client', lambda *args, **kwargs: real_client(*args, transport=transport, **kwargs)
    )

    with http_client.shared_client('http://retrieval.test', 'token') as off_client:
        off_client.get('/api/v1/collections')
    http_client._build.cache_clear()
    assert 'traceparent' not in seen[-1].headers

    otel()
    with telemetry.span('weave.test') as current:
        with http_client.shared_client('http://retrieval.test', 'token') as on_client:
            on_client.get('/api/v1/collections')
        trace_id = format(current.get_span_context().trace_id, '032x')
    assert seen[-1].headers['traceparent'].startswith(f'00-{trace_id}-')


def test_metrics_have_allowed_attributes_and_second_units(db_session, runtime, otel):
    _exporter, reader = otel()
    _user, raw_token = make_user_with_token(db_session, username='otel-metrics', team='legal')
    runtime.handle(_answering_runtime)

    assert client.post(
        '/v1/chat', json={'bot_id': 'legal-support', 'message': 'Hi'}, headers=auth_headers(raw_token)
    ).status_code == 200
    assert client.post(
        '/v1/chat/stream', json={'bot_id': 'legal-support', 'message': 'Hi'}, headers=auth_headers(raw_token)
    ).status_code == 200
    answer_events.count('dropped', 'max_age', 3)

    metrics = _metrics(reader)
    assert set(metrics) == {
        'weave.chat.requests', 'weave.chat.duration', 'weave.chat.time_to_first_token', 'weave.export.dropped'
    }
    assert {metric.unit for metric in metrics['weave.chat.duration']} == {'s'}
    assert {metric.unit for metric in metrics['weave.chat.time_to_first_token']} == {'s'}
    requests = {point.attributes['weave.channel']: point.value for point in _points(metrics, 'weave.chat.requests')}
    assert requests == {'chat': 1, 'chat_stream': 1}
    durations = _points(metrics, 'weave.chat.duration')
    assert {point.attributes['weave.channel'] for point in durations} == {'chat', 'chat_stream'}
    assert all(0 < point.sum < 60 for point in durations)
    [ttft] = _points(metrics, 'weave.chat.time_to_first_token')
    assert dict(ttft.attributes) == {
        'weave.channel': 'chat_stream', 'weave.outcome': 'answered', 'weave.purpose': 'production'
    }
    [dropped] = _points(metrics, 'weave.export.dropped')
    assert dropped.value == 3
    assert dict(dropped.attributes) == {'weave.reason': 'max_age'}
    for name in metrics:
        for point in _points(metrics, name):
            assert set(point.attributes) <= telemetry.METRIC_ATTRIBUTES


def test_metric_view_drops_attributes_outside_the_allowlist(otel):
    _exporter, reader = otel()
    telemetry._state.instruments.chat_requests.add(1, {'weave.channel': 'chat', 'user.id': 'alice', 'bot_id': 'b'})
    [point] = _points(_metrics(reader), 'weave.chat.requests')
    assert dict(point.attributes) == {'weave.channel': 'chat'}


def test_a_stream_closed_by_the_client_ends_the_chat_span_as_cancelled(otel):
    exporter, _reader = otel()
    closed = []

    def stream():
        try:
            yield 'a'
            yield 'b'
        finally:
            closed.append(trace.get_current_span().get_span_context().span_id)

    chat = telemetry.start_chat_span('chat_stream', 'production')
    generator = telemetry.traced(chat, stream())
    assert next(generator) == 'a'
    generator.close()

    span = _one(_finished_spans(exporter), telemetry.CHAT_SPAN)
    assert span.attributes['weave.outcome'] == 'cancelled'
    assert closed == [span.context.span_id]


def test_a_finished_stream_keeps_its_recorded_outcome(otel):
    exporter, _reader = otel()

    def stream():
        telemetry.record_answer(channel='chat_stream', outcome='answered', purpose='production', duration_ms=5.0)
        yield 'done'

    chat = telemetry.start_chat_span('chat_stream', 'production')
    assert list(telemetry.traced(chat, stream())) == ['done']
    telemetry.end(chat, outcome='cancelled')

    span = _one(_finished_spans(exporter), telemetry.CHAT_SPAN)
    assert span.attributes['weave.outcome'] == 'answered'


def test_an_abandoned_stream_ends_its_chat_span(otel):
    exporter, _reader = otel()
    chat = telemetry.start_chat_span('openai_stream', 'benchmark')
    telemetry.end(chat, outcome='cancelled')
    span = _one(_finished_spans(exporter), telemetry.CHAT_SPAN)
    assert dict(span.attributes) == {
        'weave.channel': 'openai_stream', 'weave.purpose': 'benchmark', 'weave.outcome': 'cancelled'
    }


@pytest.mark.parametrize(('path', 'body'), [
    ('/v1/chat/stream', {'bot_id': 'legal-support', 'message': 'Hi'}),
    (
        '/v1/chat/completions',
        {'model': 'legal-support', 'messages': [{'role': 'user', 'content': 'Hi'}], 'stream': True},
    ),
])
@pytest.mark.parametrize('marker', [b'Teilantwort', None])
def test_a_client_disconnect_ends_the_chat_span_as_cancelled(db_session, otel, monkeypatch, path, body, marker):
    exporter, reader = otel()
    _user, raw_token = make_user_with_token(db_session, username='otel-disconnect', team='legal')

    def upstream(**kwargs):
        yield {'type': 'trace', 'trace': TRACE}
        yield {'type': 'delta', 'text': 'Teilantwort'}
        for _ in range(200):
            time.sleep(0.01)
            yield {'type': 'keepalive'}
        yield {'type': 'done'}

    monkeypatch.setattr(runtime_client, 'chat_stream', upstream)

    sent = _disconnecting_request(path, body, raw_token, marker)
    assert sent[0]['status'] == 200

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not _points(_metrics(reader), 'weave.chat.requests'):
        time.sleep(0.05)
    [point] = _points(_metrics(reader), 'weave.chat.requests')
    assert point.attributes['weave.outcome'] == 'cancelled'
    chat = _one(_finished_spans(exporter), telemetry.CHAT_SPAN)
    assert chat.attributes['weave.outcome'] == 'cancelled'
    assert chat.end_time is not None
