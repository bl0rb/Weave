import contextlib
import functools
import logging
import os
import re
import ssl
import threading
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, ParamSpec, TypeVar
from urllib.parse import unquote, urlsplit

from fastapi import FastAPI
from opentelemetry import propagate, trace
from opentelemetry.propagators.textmap import TextMapPropagator
from opentelemetry.trace import Span, SpanKind, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

if TYPE_CHECKING:
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SpanExporter

from app.core.config import settings
from app.core.version import weave_version

logger = logging.getLogger(__name__)

SERVICE_NAME = 'weave-runtime'
TRACES_PATH = '/v1/traces'
SEMCONV_STABILITY_OPT_IN = 'http'
SHUTDOWN_TIMEOUT_SECONDS = 5.0
UNTRACED_PATHS = ('/health',)

SPAN_ATTRIBUTES = frozenset({
    'http.request.method',
    'http.response.status_code',
    'http.route',
    'url.scheme',
    'server.address',
    'server.port',
    'network.protocol.version',
    'error.type',
    'gen_ai.operation.name',
    'gen_ai.system',
    'gen_ai.provider.name',
    'gen_ai.request.model',
    'gen_ai.response.model',
})
SPAN_ATTRIBUTE_PREFIXES = ('gen_ai.usage.', 'weave.')
EXCEPTION_EVENT = 'exception'
EXCEPTION_EVENT_ATTRIBUTES = frozenset({'exception.type'})

PREPARE_SPAN = 'weave.prepare'
ROUTE_SPAN = 'weave.route'
CONTEXT_BUILD_SPAN = 'weave.context.build'
RETRIEVAL_SEARCH_SPAN = 'weave.retrieval.search'
RETRIEVAL_MEMORY_SPAN = 'weave.retrieval.memory'
RETRIEVAL_COLLECTIONS_SPAN = 'weave.retrieval.collections'
RETRIEVAL_COLLECTIONS_LOOKUP_SPAN = 'weave.retrieval.collections.lookup'
CONFIG_CHAT_PROVIDER_SPAN = 'weave.config.chat_provider'
CONFIG_CHAT_ENDPOINTS_SPAN = 'weave.config.chat_endpoints'
CONFIG_BOTS_SPAN = 'weave.config.bots'
CONFIG_GLOSSARY_SPAN = 'weave.config.glossary'
CONFIG_LLM_ACCESS_SPAN = 'weave.config.llm_access'
N8N_SCOPE_SPAN = 'weave.n8n.scope'
N8N_FLOW_SPAN = 'weave.n8n.flow'
AGENT_PREPARE_SPAN = 'weave.agent.prepare'
AGENT_SINGLE_SPAN = 'weave.agent.single'
AGENT_GRAPH_SPAN = 'weave.agent.graph'
AGENT_PLAN_SPAN = 'weave.agent.plan'
AGENT_RESEARCH_SPAN = 'weave.agent.research'
AGENT_SUBAGENT_SPAN = 'weave.agent.subagent'
AGENT_MERGE_SPAN = 'weave.agent.merge'
AGENT_ANSWER_SPAN = 'weave.agent.answer'
GENERATION_OPERATION = 'chat'

_HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_DEFAULT_PORTS = {'http': 80, 'https': 443}

_P = ParamSpec('_P')
_R = TypeVar('_R')


@dataclass(frozen=True)
class _State:
    tracer_provider: TracerProvider
    tracer: trace.Tracer
    previous_propagator: TextMapPropagator
    app: FastAPI | None


_state: _State | None = None
_lock = threading.Lock()


def enabled() -> bool:
    return bool(settings.otel_exporter_otlp_endpoint.strip()) and not settings.otel_sdk_disabled


def active() -> bool:
    return _state is not None


def otlp_headers(value: str) -> dict[str, str]:
    headers: dict[str, str] = {}
    for item in value.split(','):
        if not item.strip():
            continue
        name, separator, header_value = item.partition('=')
        name = unquote(name).strip().lower()
        if not separator or not _HEADER_NAME.fullmatch(name):
            raise ValueError('OTEL_EXPORTER_OTLP_HEADERS must be a comma separated list of name=value pairs')
        headers[name] = unquote(header_value).strip()
    return headers


def config_problem() -> str | None:
    endpoint = urlsplit(settings.otel_exporter_otlp_endpoint.strip())
    if endpoint.scheme not in ('http', 'https') or not endpoint.netloc or endpoint.query or endpoint.fragment:
        return 'OTEL_EXPORTER_OTLP_ENDPOINT must be an http(s) base URL'
    try:
        otlp_headers(settings.otel_exporter_otlp_headers)
    except ValueError as exc:
        return str(exc)
    return None


def _resource_attributes() -> dict[str, str]:
    attributes = {'service.name': SERVICE_NAME}
    version = weave_version()
    if version:
        attributes['service.version'] = version
    environment = settings.otel_deployment_environment.strip()
    if environment:
        attributes['deployment.environment.name'] = environment
    return attributes


def _trust_store() -> str | None:
    paths = ssl.get_default_verify_paths()
    return os.environ.get('OTEL_EXPORTER_OTLP_CERTIFICATE') or paths.cafile or paths.capath


def excluded_urls() -> str:
    patterns = [f'^[^/]*//[^/]*{re.escape(path)}$' for path in UNTRACED_PATHS]
    configured = os.environ.get('OTEL_PYTHON_FASTAPI_EXCLUDED_URLS') or os.environ.get('OTEL_PYTHON_EXCLUDED_URLS')
    if configured:
        patterns.append(configured)
    return ','.join(patterns)


def init(app: FastAPI | None = None, *, span_exporter: SpanExporter | None = None) -> bool:
    global _state
    if not enabled():
        return False
    with _lock:
        if _state is not None:
            return True
        problem = config_problem()
        if problem:
            raise RuntimeError(f'{problem} -- refusing to start.')
        from app.core import telemetry_sdk

        os.environ['OTEL_SEMCONV_STABILITY_OPT_IN'] = SEMCONV_STABILITY_OPT_IN
        endpoint = settings.otel_exporter_otlp_endpoint.strip().rstrip('/')
        tracer_provider = telemetry_sdk.tracer_provider(
            resource_attributes=_resource_attributes(),
            sampler_ratio=settings.otel_traces_sampler_arg,
            traces_endpoint=endpoint + TRACES_PATH,
            headers=otlp_headers(settings.otel_exporter_otlp_headers),
            certificate_file=_trust_store(),
            span_exporter=span_exporter,
        )
        previous_propagator = propagate.get_global_textmap()
        propagate.set_global_textmap(TraceContextTextMapPropagator())
        if app is not None:
            telemetry_sdk.instrument_app(app, tracer_provider, excluded_urls())
        _state = _State(
            tracer_provider=tracer_provider,
            tracer=tracer_provider.get_tracer(__name__),
            previous_propagator=previous_propagator,
            app=app,
        )
    return True


def _close(state: _State) -> None:
    try:
        state.tracer_provider.shutdown()
    except Exception as exc:  # noqa: BLE001
        logger.warning('telemetry: shutdown failed (%s)', type(exc).__name__)


def shutdown(timeout_seconds: float = SHUTDOWN_TIMEOUT_SECONDS) -> None:
    global _state
    with _lock:
        state, _state = _state, None
    if state is None:
        return
    if state.app is not None:
        from app.core import telemetry_sdk

        telemetry_sdk.uninstrument_app(state.app)
    propagate.set_global_textmap(state.previous_propagator)
    worker = threading.Thread(target=_close, args=(state,), name='telemetry-shutdown', daemon=True)
    worker.start()
    worker.join(timeout_seconds)
    if worker.is_alive():
        logger.warning('telemetry: flush did not finish within %s s', timeout_seconds)


def _attributes_of(span: Span) -> Mapping:
    return getattr(span, 'attributes', None) or {}


def _fail(span: Span, exc: BaseException) -> None:
    if 'error.type' not in _attributes_of(span):
        span.set_attribute('error.type', type(exc).__qualname__)
    span.add_event(EXCEPTION_EVENT, {'exception.type': type(exc).__qualname__})
    span.set_status(StatusCode.ERROR)


@contextlib.contextmanager
def span(
    name: str,
    attributes: Mapping[str, str | int | float | bool] | None = None,
    *,
    kind: SpanKind = SpanKind.INTERNAL,
) -> Iterator[Span]:
    state = _state
    if state is None:
        yield trace.INVALID_SPAN
        return
    with state.tracer.start_as_current_span(
        name, kind=kind, attributes=attributes, record_exception=False, set_status_on_exception=False
    ) as current:
        try:
            yield current
        except BaseException as exc:
            _fail(current, exc)
            raise


def in_span(name: str) -> Callable[[Callable[_P, _R]], Callable[_P, _R]]:
    def decorate(function: Callable[_P, _R]) -> Callable[_P, _R]:
        @functools.wraps(function)
        def wrapper(*args: _P.args, **kwargs: _P.kwargs) -> _R:
            if _state is None:
                return function(*args, **kwargs)
            with span(name):
                return function(*args, **kwargs)

        return wrapper

    return decorate


def set_attributes(attributes: Mapping[str, str | int | float | bool]) -> None:
    if _state is None:
        return
    current = trace.get_current_span()
    if current.is_recording():
        current.set_attributes(attributes)


def _client_attributes(method: str, url: str) -> dict[str, str | int]:
    target = urlsplit(url)
    attributes: dict[str, str | int] = {'http.request.method': method, 'url.scheme': target.scheme}
    if target.hostname:
        attributes['server.address'] = target.hostname
    port = target.port or _DEFAULT_PORTS.get(target.scheme)
    if port:
        attributes['server.port'] = port
    return attributes


def internal_call(
    name: str, method: str, url: str, headers: dict[str, str], send: Callable[[dict[str, str]], _R]
) -> _R:
    if _state is None:
        return send(headers)
    with span(name, _client_attributes(method, url), kind=SpanKind.CLIENT) as current:
        carrier = dict(headers)
        propagate.inject(carrier)
        response = send(carrier)
        status_code = response.status_code
        current.set_attribute('http.response.status_code', status_code)
        if status_code >= 400:
            current.set_attribute('error.type', str(status_code))
            current.set_status(StatusCode.ERROR)
        return response


@contextlib.contextmanager
def generation(provider: str, model: str | None) -> Iterator[Span]:
    if _state is None:
        yield trace.INVALID_SPAN
        return
    attributes = {'gen_ai.operation.name': GENERATION_OPERATION, 'gen_ai.provider.name': provider}
    if model:
        attributes['gen_ai.request.model'] = model
    name = f'{GENERATION_OPERATION} {model}' if model else GENERATION_OPERATION
    with span(name, attributes, kind=SpanKind.CLIENT) as current:
        yield current


def record_generation(
    current: Span,
    *,
    response_model: str | None = None,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
) -> None:
    if not current.is_recording():
        return
    if response_model:
        current.set_attribute('gen_ai.response.model', response_model)
    if input_tokens is not None:
        current.set_attribute('gen_ai.usage.input_tokens', input_tokens)
    if output_tokens is not None:
        current.set_attribute('gen_ai.usage.output_tokens', output_tokens)
