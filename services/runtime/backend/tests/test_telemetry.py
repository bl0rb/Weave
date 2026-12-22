import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from opentelemetry import propagate, trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import Event, ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import Link, SpanContext, SpanKind, Status, StatusCode, TraceFlags
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from app.core import telemetry, telemetry_sdk
from app.core.config import settings
from app.main import app
from app.services import chat_config_client, llm, retrieval_client
from app.services.botconfig import list_bots
from app.services.llm import FakeLLM, LLMToolResult, ToolCall
from tests.conftest import AUTH_HEADERS, TEST_TOKEN, client

ENDPOINT = 'http://collector.test:4318'
INCOMING_TRACE_ID = '0af7651916cd43dd8448eb211c80319c'
INCOMING_SPAN_ID = 'b7ad6b7169203331'
INCOMING_TRACEPARENT = f'00-{INCOMING_TRACE_ID}-{INCOMING_SPAN_ID}-01'
UNSAMPLED_TRACEPARENT = f'00-{INCOMING_TRACE_ID}-{INCOMING_SPAN_ID}-00'
RETRIEVAL_URL = 'http://retrieval.test:8002'
KNOWLEDGE_QUESTION = 'Welche Kündigungsfrist gilt laut unserem Arbeitsvertrag?'
LEGAL_BODY = {'bot_id': 'legal-support', 'message': KNOWLEDGE_QUESTION, 'user': {'id': 'u-1', 'team': 'PLATZHALTER-team-id-legal'}}
PASSAGE = 'Die Kündigungsfrist beträgt drei Monate zum Quartalsende.'
WEBHOOK_URL = 'https://n8n.example.test/webhook/agent'


class _FakeResponse:
    def __init__(self, status_code: int, json_data=None, text: str = '') -> None:
        self.status_code = status_code
        self._json_data = json_data
        self.text = text

    def json(self):
        if self._json_data is None:
            raise ValueError('no json body on this fake response')
        return self._json_data


def _collection(slug: str = 'vertraege', name: str = 'Vertraege') -> dict:
    return {'slug': slug, 'name': name, 'description': None, 'public': False}


def _chunk(document_id: str = 'doc-1', chunk_id: int = 1, collection: str = 'vertraege', text: str = PASSAGE) -> dict:
    return {
        'chunk_id': chunk_id,
        'document_id': document_id,
        'text': text,
        'heading_path': ['Arbeitsvertrag'],
        'page_start': 1,
        'page_end': 1,
        'document_version': 1,
        'source': 'confluence',
        'original_filename': f'{document_id}.pdf',
        'collection': collection,
        'scores': {'vector': 0.7, 'fulltext': 0.4, 'rrf': 0.6, 'rerank': 0.95},
    }


def _search_response(*results: dict) -> dict:
    return {'query': 'q', 'results': list(results), 'trace': {}}


class _Retrieval:
    def __init__(self, collections: list[dict], search: dict | None = None, *, status_code: int = 200) -> None:
        self.collections = collections
        self.search = search if search is not None else _search_response(_chunk())
        self.status_code = status_code
        self.requests: list[tuple[str, str, dict]] = []

    def get(self, url, headers=None, params=None, timeout=None):
        self.requests.append(('GET', url, dict(headers or {})))
        return _FakeResponse(200, self.collections)

    def post(self, url, headers=None, json=None, timeout=None):
        self.requests.append(('POST', url, dict(headers or {})))
        if self.status_code != 200:
            return _FakeResponse(self.status_code, {'detail': 'upstream secret detail'})
        return _FakeResponse(200, self.search)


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
def retrieval(monkeypatch):
    def install(collections: list[dict] | None = None, search: dict | None = None, **kwargs) -> _Retrieval:
        fake = _Retrieval(collections or [_collection()], search, **kwargs)
        monkeypatch.setattr(settings, 'retrieval_base_url', RETRIEVAL_URL)
        monkeypatch.setattr('app.services.retrieval_client.httpx.get', fake.get)
        monkeypatch.setattr('app.services.retrieval_client.httpx.post', fake.post)
        return fake

    return install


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


def _traceparent(span: ReadableSpan) -> str:
    return f'00-{format(span.context.trace_id, "032x")}-{format(span.context.span_id, "016x")}-'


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


def _parse_sse_events(text: str) -> list[dict]:
    return [
        json.loads(block.strip('\n')[len('data: '):])
        for block in text.split('\n\n')
        if block.strip('\n').startswith('data: ')
    ]


def _write_bot(tmp_path, monkeypatch, bot_yaml: dict) -> None:
    (tmp_path / f'{bot_yaml["id"]}.yaml').write_text(yaml.safe_dump(bot_yaml), encoding='utf-8')
    monkeypatch.setattr(settings, 'bots_dir', str(tmp_path))
    assert {bot.id for bot in list_bots()} == {bot_yaml['id']}


def test_off_by_default_nothing_is_created(retrieval):
    previous_propagator = propagate.get_global_textmap()
    fake = retrieval()
    with TestClient(app) as lifespan_client:
        assert telemetry.active() is False
        assert not isinstance(trace.get_tracer_provider(), TracerProvider)
        assert not getattr(app, '_is_instrumented_by_opentelemetry', False)
        assert propagate.get_global_textmap() is previous_propagator
        response = lifespan_client.post(
            '/internal/chat', json=LEGAL_BODY, headers={**AUTH_HEADERS, 'traceparent': INCOMING_TRACEPARENT}
        )
    assert response.status_code == 200
    assert fake.requests
    assert all('traceparent' not in headers for _method, _url, headers in fake.requests)
    with telemetry.span(telemetry.ROUTE_SPAN) as current:
        assert current is trace.INVALID_SPAN
    with telemetry.generation('fake', 'fake-chat') as generation:
        assert generation is trace.INVALID_SPAN
    headers = {'Authorization': 'Bearer x'}
    assert telemetry.internal_call('weave.test', 'GET', RETRIEVAL_URL, headers, lambda sent: sent) is headers


def test_off_imports_neither_the_sdk_nor_exporters_nor_instrumentations(tmp_path):
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith('OTEL_')}
    env['PYTHONPATH'] = str(Path(__file__).resolve().parents[1])
    probe = (
        'import sys\n'
        'import langsmith.client\n'
        'loaded_by_langsmith = set(sys.modules)\n'
        'from fastapi.testclient import TestClient\n'
        'from app.core import telemetry\n'
        'from app.main import app\n'
        'with TestClient(app) as test_client:\n'
        '    assert test_client.get("/health").status_code == 200\n'
        'with telemetry.span(telemetry.ROUTE_SPAN):\n'
        '    pass\n'
        'telemetry.internal_call("weave.test", "GET", "http://retrieval.test", {}, lambda headers: headers)\n'
        'never = ("opentelemetry.exporter", "opentelemetry.instrumentation", "opentelemetry.proto", '
        '"google.protobuf", "app.core.telemetry_sdk")\n'
        'heavy = never + ("opentelemetry.sdk",)\n'
        'print("\\n".join(sorted(name for name in sys.modules if name.startswith(never) '
        'or (name.startswith(heavy) and name not in loaded_by_langsmith))))\n'
    )
    result = subprocess.run(
        [sys.executable, '-c', probe], cwd=tmp_path, env=env, capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == ''


def test_health_probes_create_no_spans(otel):
    exporter = otel()
    assert client.get('/health').status_code == 200
    assert client.get('/internal/bots', headers=AUTH_HEADERS).status_code == 200
    spans = _finished_spans(exporter)
    assert [span.name for span in spans if span.kind == SpanKind.SERVER] == ['GET /internal/bots']


def test_health_exclusion_keeps_configured_fastapi_exclusions(otel, monkeypatch):
    monkeypatch.setenv('OTEL_PYTHON_FASTAPI_EXCLUDED_URLS', '/internal/bots$')
    exporter = otel()
    assert client.get('/health').status_code == 200
    assert client.get('/internal/bots', headers=AUTH_HEADERS).status_code == 200
    assert client.get('/internal/bots/legal-support', headers=AUTH_HEADERS).status_code == 200
    spans = _finished_spans(exporter)
    assert [span.name for span in spans if span.kind == SpanKind.SERVER] == ['GET /internal/bots/{bot_id}']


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
    previous_propagator = propagate.get_global_textmap()

    with TestClient(app):
        assert telemetry.active() is True
        assert app._is_instrumented_by_opentelemetry is True
        assert type(propagate.get_global_textmap()) is TraceContextTextMapPropagator
    assert telemetry.active() is False
    assert not getattr(app, '_is_instrumented_by_opentelemetry', False)
    assert propagate.get_global_textmap() is previous_propagator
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
    assert span.resource.attributes['service.name'] == 'weave-runtime'
    assert span.resource.attributes['service.version'] == '9.9.9'
    assert span.resource.attributes['deployment.environment.name'] == 'staging'


def test_sampler_ratio_zero_drops_new_roots_but_follows_a_sampled_parent(otel, retrieval):
    exporter = otel(otel_traces_sampler_arg=0.0)
    retrieval()
    with telemetry.span('weave.test'):
        pass
    sampled = client.post('/internal/chat', json=LEGAL_BODY, headers={**AUTH_HEADERS, 'traceparent': INCOMING_TRACEPARENT})
    unsampled = client.post(
        '/internal/chat', json=LEGAL_BODY, headers={**AUTH_HEADERS, 'traceparent': UNSAMPLED_TRACEPARENT}
    )
    assert sampled.status_code == unsampled.status_code == 200
    spans = _finished_spans(exporter)
    assert _named(spans, 'weave.test') == []
    assert len(_named(spans, 'POST /internal/chat')) == 1
    assert {format(span.context.trace_id, '032x') for span in spans} == {INCOMING_TRACE_ID}


def test_a_knowledge_turn_continues_the_incoming_trace_and_propagates_to_retrieval(otel, retrieval):
    exporter = otel()
    fake = retrieval()

    response = client.post(
        '/internal/chat',
        json=LEGAL_BODY,
        headers={**AUTH_HEADERS, 'traceparent': INCOMING_TRACEPARENT, 'baggage': 'user=alice'},
    )
    assert response.status_code == 200

    spans = _finished_spans(exporter)
    server = _one(spans, 'POST /internal/chat')
    prepare = _one(spans, telemetry.PREPARE_SPAN)
    route = _one(spans, telemetry.ROUTE_SPAN)
    context_build = _one(spans, telemetry.CONTEXT_BUILD_SPAN)
    search = _one(spans, telemetry.RETRIEVAL_SEARCH_SPAN)
    generation = _one(spans, 'chat fake-chat')
    assert server.kind == SpanKind.SERVER
    assert format(server.context.trace_id, '032x') == INCOMING_TRACE_ID
    assert format(server.parent.span_id, '016x') == INCOMING_SPAN_ID
    assert all(span.context.trace_id == server.context.trace_id for span in spans)
    assert server.attributes['http.route'] == '/internal/chat'
    assert _child_of(prepare, server)
    assert _child_of(route, server)
    assert _child_of(context_build, server)
    assert _child_of(search, context_build)
    assert _child_of(generation, server)
    assert _named(spans, telemetry.RETRIEVAL_COLLECTIONS_SPAN)
    assert all(_child_of(span, server) for span in _named(spans, telemetry.RETRIEVAL_COLLECTIONS_SPAN))
    assert dict(route.attributes) == {'weave.intent': 'knowledge', 'weave.branch': 'knowledge', 'weave.router_mode': 'rules'}
    assert search.kind == SpanKind.CLIENT
    assert dict(search.attributes) == {
        'http.request.method': 'POST',
        'url.scheme': 'http',
        'server.address': 'retrieval.test',
        'server.port': 8002,
        'http.response.status_code': 200,
    }
    assert generation.kind == SpanKind.CLIENT
    assert generation.attributes['gen_ai.operation.name'] == 'chat'
    assert generation.attributes['gen_ai.provider.name'] == 'fake'
    assert generation.attributes['gen_ai.request.model'] == 'fake-chat'
    assert generation.attributes['gen_ai.response.model'] == 'fake-chat'
    assert generation.attributes['gen_ai.usage.input_tokens'] > 0
    assert generation.attributes['gen_ai.usage.output_tokens'] > 0

    search_headers = next(headers for method, url, headers in fake.requests if url.endswith('/api/v1/search'))
    assert search_headers['traceparent'].startswith(_traceparent(search))
    assert search_headers['Authorization'] == f'Bearer {settings.retrieval_api_token}'
    assert all('baggage' not in headers for _method, _url, headers in fake.requests)


def test_trace_headers_do_not_authenticate(otel, retrieval):
    otel()
    fake = retrieval()
    response = client.post('/internal/chat', json=LEGAL_BODY, headers={'traceparent': INCOMING_TRACEPARENT})
    assert response.status_code == 401
    assert fake.requests == []


def test_the_streamed_generation_span_lasts_until_the_stream_ends(otel, retrieval, monkeypatch):
    exporter = otel()
    retrieval()
    stream_finished: list[int] = []

    def chat_stream(self, messages, model=None, temperature=None):
        try:
            yield 'Drei Monate '
            time.sleep(0.05)
            yield 'zum Quartalsende [1].'
        finally:
            stream_finished.append(time.time_ns())

    monkeypatch.setattr(FakeLLM, 'chat_stream', chat_stream)

    response = client.post(
        '/internal/chat/stream', json=LEGAL_BODY, headers={**AUTH_HEADERS, 'traceparent': INCOMING_TRACEPARENT}
    )
    assert response.status_code == 200
    assert [event['type'] for event in _parse_sse_events(response.text)][-1] == 'done'

    spans = _finished_spans(exporter)
    server = _one(spans, 'POST /internal/chat/stream')
    generation = _one(spans, 'chat fake-chat')
    assert _child_of(generation, server)
    assert generation.context.trace_id == server.context.trace_id
    assert generation.end_time >= stream_finished[0]
    assert generation.end_time - generation.start_time >= 50_000_000
    assert generation.end_time <= server.end_time
    assert 'gen_ai.response.model' not in generation.attributes


def test_a_failing_stream_marks_the_generation_span_without_its_message(otel, retrieval, monkeypatch):
    exporter = otel()
    retrieval()

    def chat_stream(self, messages, model=None, temperature=None):
        yield 'Teil'
        raise llm.LLMError('provider said: api_key=sk-secret', transient=True)

    monkeypatch.setattr(FakeLLM, 'chat_stream', chat_stream)

    response = client.post('/internal/chat/stream', json=LEGAL_BODY, headers=AUTH_HEADERS)
    assert response.status_code == 200
    assert _parse_sse_events(response.text)[-1]['type'] == 'error'

    spans = _finished_spans(exporter)
    generation = _one(spans, 'chat fake-chat')
    assert generation.status.status_code == StatusCode.ERROR
    assert generation.status.description is None
    assert generation.attributes['error.type'] == 'LLMError'
    assert [dict(event.attributes) for event in generation.events] == [{'exception.type': 'LLMError'}]
    assert 'sk-secret' not in _exported_text(spans)


def test_a_failed_retrieval_call_is_marked_without_details(otel, retrieval):
    exporter = otel()
    retrieval(status_code=503)

    response = client.post('/internal/chat', json=LEGAL_BODY, headers=AUTH_HEADERS)
    assert response.status_code == 503

    spans = _finished_spans(exporter)
    search = _one(spans, telemetry.RETRIEVAL_SEARCH_SPAN)
    context_build = _one(spans, telemetry.CONTEXT_BUILD_SPAN)
    assert search.attributes['http.response.status_code'] == 503
    assert search.attributes['error.type'] == '503'
    assert search.status.status_code == StatusCode.ERROR
    assert context_build.attributes['error.type'] == 'RetrievalUnavailable'
    assert 'upstream secret detail' not in _exported_text(spans)
    assert RETRIEVAL_URL not in _exported_text(spans)


def test_query_strings_authorization_and_exception_messages_never_reach_the_exporter(otel, retrieval, monkeypatch):
    monkeypatch.setenv('OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_REQUEST', 'authorization,user-agent')
    exporter = otel()
    retrieval()

    def broken_prepare(*args, **kwargs):
        raise RuntimeError('config said: password=hunter2')

    monkeypatch.setattr('app.services.chat.load_bot', broken_prepare)
    failing_client = TestClient(app, raise_server_exceptions=False)
    response = failing_client.post(
        '/internal/chat?question=secret-query-value',
        json=LEGAL_BODY,
        headers={**AUTH_HEADERS, 'user-agent': 'secret-agent/1.0'},
    )
    assert response.status_code == 500

    spans = _finished_spans(exporter)
    text = _exported_text(spans)
    for secret in (TEST_TOKEN, 'secret-query-value', 'hunter2', KNOWLEDGE_QUESTION, 'secret-agent', 'u-1'):
        assert secret not in text
    exception_events = [event for span in spans for event in span.events if event.name == 'exception']
    assert exception_events
    assert all(set(event.attributes) == {'exception.type'} for event in exception_events)
    assert all(span.status.description is None for span in spans)
    for span in spans:
        assert '?' not in span.name
        for key in span.attributes:
            assert key in telemetry.SPAN_ATTRIBUTES or key.startswith(telemetry.SPAN_ATTRIBUTE_PREFIXES), key
    prepare = _one(spans, telemetry.PREPARE_SPAN)
    assert prepare.status.status_code == StatusCode.ERROR
    assert prepare.attributes['error.type'] == 'RuntimeError'


def test_sanitize_keeps_only_allowlisted_attributes():
    context = SpanContext(trace_id=1, span_id=2, is_remote=False, trace_flags=TraceFlags(TraceFlags.SAMPLED))
    linked = SpanContext(trace_id=3, span_id=4, is_remote=True, trace_flags=TraceFlags(TraceFlags.SAMPLED))
    span = ReadableSpan(
        name='POST /internal/chat?bot=legal',
        context=context,
        resource=Resource.create({'service.name': 'weave-runtime'}),
        attributes={
            'http.request.method': 'POST',
            'http.route': '/internal/chat',
            'url.full': 'http://runtime/internal/chat?bot=legal',
            'url.query': 'bot=legal',
            'url.path': '/internal/bots/legal-support',
            'user_agent.original': 'curl',
            'http.request.header.authorization': ('Bearer abc',),
            'client.address': '10.0.0.1',
            'weave.intent': 'knowledge',
            'gen_ai.request.model': 'gpt',
            'gen_ai.usage.output_tokens': 7,
            'gen_ai.prompt': 'secret prompt',
            'gen_ai.completion': 'secret answer',
        },
        events=[
            Event('exception', {
                'exception.type': 'LLMError', 'exception.message': 'secret', 'exception.stacktrace': 'trace',
            }),
            Event('note', {'weave.step': 'x', 'detail': 'secret'}),
        ],
        links=[Link(linked, {'weave.link': 'x', 'messaging.message.id': 'secret'})],
        status=Status(StatusCode.ERROR, 'LLMError: secret'),
        start_time=1,
        end_time=2,
    )

    clean = telemetry_sdk.sanitize(span)

    assert clean.name == 'POST /internal/chat'
    assert dict(clean.attributes) == {
        'http.request.method': 'POST',
        'http.route': '/internal/chat',
        'weave.intent': 'knowledge',
        'gen_ai.request.model': 'gpt',
        'gen_ai.usage.output_tokens': 7,
    }
    assert [dict(event.attributes) for event in clean.events] == [{'exception.type': 'LLMError'}, {'weave.step': 'x'}]
    assert [dict(link.attributes) for link in clean.links] == [{'weave.link': 'x'}]
    assert clean.status.status_code == StatusCode.ERROR
    assert clean.status.description is None
    assert clean.context == context


def test_config_reads_carry_the_trace_but_llm_calls_never_do(otel, monkeypatch):
    seen: list[tuple[str, dict]] = []
    monkeypatch.setattr(settings, 'chat_config_base_url', 'http://ingest.test:8000')
    monkeypatch.setattr(settings, 'chat_config_service_token', 'ingest-token')

    def fake_get(url, headers=None, params=None, timeout=None):
        seen.append((url, dict(headers or {})))
        return _FakeResponse(200, {'enabled': False})

    def fake_post(url, headers=None, json=None, timeout=None):
        seen.append((url, dict(headers or {})))
        return _FakeResponse(200, {'choices': [{'message': {'content': 'ok'}}], 'model': 'gpt'})

    monkeypatch.setattr('app.services.chat_config_client.httpx.get', fake_get)
    monkeypatch.setattr('app.services.llm.httpx.post', fake_post)

    chat_config_client.fetch_chat_provider()
    assert 'traceparent' not in seen[-1][1]

    exporter = otel()
    with telemetry.span('weave.test'):
        chat_config_client.fetch_chat_provider()
        llm.OpenAICompatibleLLM(base_url='https://llm.example.test', api_key='k', model='gpt').chat(
            [{'role': 'user', 'content': 'hi'}]
        )
    (config_url, config_headers), (llm_url, llm_headers) = seen[-2:]
    assert config_url == 'http://ingest.test:8000/api/v1/internal/chat-provider'
    assert llm_url.startswith('https://llm.example.test')
    config_span = _one(_finished_spans(exporter), telemetry.CONFIG_CHAT_PROVIDER_SPAN)
    assert config_headers['traceparent'].startswith(_traceparent(config_span))
    assert config_headers['Authorization'] == 'Bearer ingest-token'
    assert 'traceparent' not in llm_headers


def test_an_n8n_turn_has_named_steps_and_sends_no_trace_headers_to_the_flow(otel, retrieval, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, 'weave_delegation_secret', 'chat-n8n-test-secret-with-32-characters')
    monkeypatch.setattr(settings, 'weave_n8n_webhook_secret', 'unit-test-n8n-webhook-secret')
    monkeypatch.setattr(settings, 'n8n_allowed_base_urls', ['https://n8n.example.test/webhook/'])
    _write_bot(tmp_path, monkeypatch, {
        'id': 'n8n-agent',
        'name': 'n8n Agent',
        'model': {'provider': 'n8n', 'model': 'n8n-agent-flow'},
        'system_prompt': 'Delegates to n8n.',
        'n8n': {'webhook_url': WEBHOOK_URL, 'timeout_seconds': 90},
        'retrieval': {'enabled': True, 'collections': ['vertraege']},
        'permissions': {'teams': []},
        'guard': {'require_sources': False},
    })
    retrieval()
    webhook_headers: list[dict] = []

    def fake_webhook(url, content=None, json=None, headers=None, timeout=None):
        assert url == WEBHOOK_URL
        webhook_headers.append(dict(headers or {}))
        return _FakeResponse(200, {'answer': 'Drei Vertraege laufen aus.', 'sources': []})

    monkeypatch.setattr('app.services.n8n_client.httpx.post', fake_webhook)
    exporter = otel()

    response = client.post(
        '/internal/chat',
        json={'bot_id': 'n8n-agent', 'message': 'Welche Vertraege laufen naechsten Monat aus?', 'user': {'id': 'u-1', 'team': 'legal'}},
        headers={**AUTH_HEADERS, 'traceparent': INCOMING_TRACEPARENT},
    )
    assert response.status_code == 200
    assert webhook_headers and 'traceparent' not in webhook_headers[0]

    spans = _finished_spans(exporter)
    server = _one(spans, 'POST /internal/chat')
    scope = _one(spans, telemetry.N8N_SCOPE_SPAN)
    flow = _one(spans, telemetry.N8N_FLOW_SPAN)
    assert _child_of(scope, server)
    assert _child_of(flow, server)
    assert not any(span.attributes.get('gen_ai.operation.name') for span in spans)
    assert WEBHOOK_URL not in _exported_text(spans)


def test_an_agent_turn_has_named_steps_with_retrieval_under_the_subagent(otel, retrieval, tmp_path, monkeypatch):
    _write_bot(tmp_path, monkeypatch, {
        'id': 'agent-bot',
        'name': 'Agent Bot',
        'model': {'provider': 'fake', 'model': 'fake-chat'},
        'system_prompt': 'You answer using your subagent research.',
        'retrieval': {'enabled': True, 'collections': [], 'include_uncollected': True},
        'permissions': {'teams': []},
        'guard': {'require_sources': True, 'no_context_reply': 'Nichts gefunden.'},
        'agent': {
            'enabled': True,
            'subagents': [
                {'id': 'it-support', 'name': 'IT Support', 'mission': 'IT-Fragen.', 'collections': ['it-docs']},
            ],
        },
    })
    answer = json.dumps({
        'facts': [{'text': 'VPN nutzt WireGuard.', 'source_refs': [{'document_id': 'doc-1', 'chunk_id': 1}]}],
        'open_points': [],
    })
    scripted = [
        LLMToolResult(content=None, tool_calls=[ToolCall(id='c1', name='search_knowledge', arguments={'query': 'vpn'})], model='fake-chat'),
        LLMToolResult(content=answer, tool_calls=None, model='fake-chat'),
    ]
    monkeypatch.setattr('app.services.llm.get_llm', lambda provider_name=None: FakeLLM(tool_responses=list(scripted)))
    fake = retrieval([_collection('it-docs', 'IT Docs')], _search_response(_chunk(collection='it-docs')))
    exporter = otel()

    response = client.post(
        '/internal/chat',
        json={'bot_id': 'agent-bot', 'message': KNOWLEDGE_QUESTION, 'user': {'id': 'u-1', 'team': 'it'}},
        headers=AUTH_HEADERS,
    )
    assert response.status_code == 200

    spans = _finished_spans(exporter)
    server = _one(spans, 'POST /internal/chat')
    prepare = _one(spans, telemetry.AGENT_PREPARE_SPAN)
    single = _one(spans, telemetry.AGENT_SINGLE_SPAN)
    subagent = _one(spans, telemetry.AGENT_SUBAGENT_SPAN)
    search = _one(spans, telemetry.RETRIEVAL_SEARCH_SPAN)
    generation = _one(spans, 'chat fake-chat')
    assert _child_of(prepare, server)
    assert _child_of(single, server)
    assert _child_of(subagent, single)
    assert _child_of(search, subagent)
    assert _child_of(generation, server)
    search_headers = next(headers for method, url, headers in fake.requests if url.endswith('/api/v1/search'))
    assert search_headers['traceparent'].startswith(_traceparent(search))
    assert 'VPN nutzt WireGuard' not in _exported_text(spans)


def test_a_multi_agent_turn_traces_plan_research_merge_and_answer(otel, retrieval, tmp_path, monkeypatch):
    _write_bot(tmp_path, monkeypatch, {
        'id': 'multi-agent-bot',
        'name': 'Multi Agent Bot',
        'model': {'provider': 'fake', 'model': 'fake-chat'},
        'system_prompt': 'You answer using your subagents research.',
        'retrieval': {'enabled': True, 'collections': [], 'include_uncollected': True},
        'permissions': {'teams': []},
        'guard': {'require_sources': True, 'no_context_reply': 'Nichts gefunden.'},
        'agent': {
            'enabled': True,
            'limits': {'max_parallel': 2, 'max_followups': 1, 'budget_searches': 9, 'timeout_seconds': 30},
            'subagents': [
                {'id': 'it-support', 'name': 'IT Support', 'mission': 'IT-Fragen.', 'collections': ['it-docs']},
                {'id': 'hr-support', 'name': 'HR Support', 'mission': 'HR-Fragen.', 'collections': ['hr-docs']},
            ],
        },
    })

    def facts(text: str, document_id: str, chunk_id: int) -> str:
        return json.dumps({
            'facts': [{'text': text, 'source_refs': [{'document_id': document_id, 'chunk_id': chunk_id}]}],
            'open_points': [],
        })

    scripts = [
        [LLMToolResult(content=None, tool_calls=[
            ToolCall(id='p1', name='research_area', arguments={'agent_id': 'it-support', 'question': 'IT'}),
            ToolCall(id='p2', name='research_area', arguments={'agent_id': 'hr-support', 'question': 'HR'}),
        ], model='fake-chat')],
        [
            LLMToolResult(content=None, tool_calls=[ToolCall(id='s1', name='search_knowledge', arguments={'query': 'it'})], model='fake-chat'),
            LLMToolResult(content=facts('IT-Fakt.', 'doc-it', 1), tool_calls=None, model='fake-chat'),
        ],
        [
            LLMToolResult(content=None, tool_calls=[ToolCall(id='s2', name='search_knowledge', arguments={'query': 'hr'})], model='fake-chat'),
            LLMToolResult(content=facts('HR-Fakt.', 'doc-hr', 2), tool_calls=None, model='fake-chat'),
        ],
    ]
    monkeypatch.setattr('app.services.llm.get_llm', lambda provider_name=None: FakeLLM(tool_responses=scripts.pop(0)))
    retrieval(
        [_collection('it-docs', 'IT Docs'), _collection('hr-docs', 'HR Docs')],
        _search_response(_chunk('doc-it', 1, 'it-docs'), _chunk('doc-hr', 2, 'hr-docs')),
    )
    exporter = otel()

    response = client.post(
        '/internal/chat/stream',
        json={'bot_id': 'multi-agent-bot', 'message': KNOWLEDGE_QUESTION, 'user': {'id': 'u-1', 'team': 'it'}},
        headers=AUTH_HEADERS,
    )
    assert response.status_code == 200
    assert _parse_sse_events(response.text)[-1]['type'] == 'done'

    spans = _finished_spans(exporter)
    server = _one(spans, 'POST /internal/chat/stream')
    graph = _one(spans, telemetry.AGENT_GRAPH_SPAN)
    plan = _one(spans, telemetry.AGENT_PLAN_SPAN)
    research = _named(spans, telemetry.AGENT_RESEARCH_SPAN)
    merge = _one(spans, telemetry.AGENT_MERGE_SPAN)
    answer = _one(spans, telemetry.AGENT_ANSWER_SPAN)
    generation = _one(spans, 'chat fake-chat')
    assert _child_of(graph, server)
    assert all(_child_of(step, graph) for step in (plan, merge, answer, *research))
    assert len(research) == 2
    subagents = _named(spans, telemetry.AGENT_SUBAGENT_SPAN)
    assert len(subagents) == 2
    assert {subagent.parent.span_id for subagent in subagents} == {step.context.span_id for step in research}
    assert _child_of(generation, answer)
    assert generation.end_time <= answer.end_time
    assert all(span.context.trace_id == server.context.trace_id for span in spans)
