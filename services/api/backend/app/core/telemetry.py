import contextlib
import logging
import os
import re
import ssl
import threading
from collections.abc import Generator, Iterator, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import unquote, urlsplit

import httpx
from fastapi import FastAPI
from opentelemetry import context as otel_context
from opentelemetry import propagate, trace
from opentelemetry.context import Context
from opentelemetry.metrics import Counter, Histogram, Meter
from opentelemetry.propagators.textmap import CarrierT, Getter, TextMapPropagator, default_getter
from opentelemetry.trace import Span, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

if TYPE_CHECKING:
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import MetricReader
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SpanExporter

from app.core.config import settings
from app.core.version import weave_version

logger = logging.getLogger(__name__)

SERVICE_NAME = 'weave-api'
TRACES_PATH = '/v1/traces'
METRICS_PATH = '/v1/metrics'
SEMCONV_STABILITY_OPT_IN = 'http'
SHUTDOWN_TIMEOUT_SECONDS = 5.0
METRIC_EXPORT_INTERVAL_MILLIS = 60_000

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
METRIC_ATTRIBUTES = frozenset({'weave.channel', 'weave.outcome', 'weave.purpose', 'weave.reason', 'error.type'})

CHAT_SPAN = 'weave.chat'
PERSISTENCE_SPAN = 'weave.persistence'
RUNTIME_CHAT_SPAN = 'weave.runtime.chat'
CHAT_DURATION_BUCKETS = (0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 20.0, 30.0, 60.0, 120.0, 300.0, 600.0, 900.0)
TTFT_BUCKETS = (0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 3.0, 5.0, 7.5, 10.0, 15.0, 20.0, 30.0, 60.0, 120.0)

_HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_CHAT_SPAN_KEY = otel_context.create_key('weave-chat-span')


@dataclass(frozen=True)
class _Instruments:
    chat_requests: Counter
    chat_duration: Histogram
    chat_time_to_first_token: Histogram
    export_dropped: Counter


@dataclass(frozen=True)
class _State:
    tracer_provider: TracerProvider
    meter_provider: MeterProvider
    tracer: trace.Tracer
    instruments: _Instruments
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


class IngressTraceContextPropagator(TraceContextTextMapPropagator):
    def __init__(self, trust_incoming: bool) -> None:
        self.trust_incoming = trust_incoming

    def extract(
        self, carrier: CarrierT, context: Context | None = None, getter: Getter[CarrierT] = default_getter
    ) -> Context:
        if self.trust_incoming:
            return super().extract(carrier, context, getter)
        return context if context is not None else Context()


def _instruments(meter: Meter) -> _Instruments:
    return _Instruments(
        chat_requests=meter.create_counter('weave.chat.requests', unit='{request}'),
        chat_duration=meter.create_histogram(
            'weave.chat.duration', unit='s', explicit_bucket_boundaries_advisory=CHAT_DURATION_BUCKETS
        ),
        chat_time_to_first_token=meter.create_histogram(
            'weave.chat.time_to_first_token', unit='s', explicit_bucket_boundaries_advisory=TTFT_BUCKETS
        ),
        export_dropped=meter.create_counter('weave.export.dropped', unit='{event}'),
    )


def init(
    app: FastAPI | None = None,
    *,
    span_exporter: SpanExporter | None = None,
    metric_reader: MetricReader | None = None,
) -> bool:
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
        tracer_provider, meter_provider = telemetry_sdk.providers(
            resource_attributes=_resource_attributes(),
            sampler_ratio=settings.otel_traces_sampler_arg,
            traces_endpoint=endpoint + TRACES_PATH,
            metrics_endpoint=endpoint + METRICS_PATH,
            headers=otlp_headers(settings.otel_exporter_otlp_headers),
            certificate_file=_trust_store(),
            span_exporter=span_exporter,
            metric_reader=metric_reader,
        )
        previous_propagator = propagate.get_global_textmap()
        propagate.set_global_textmap(IngressTraceContextPropagator(settings.otel_trust_incoming_traceparent))
        if app is not None:
            telemetry_sdk.instrument_app(app, tracer_provider)
        _state = _State(
            tracer_provider=tracer_provider,
            meter_provider=meter_provider,
            tracer=tracer_provider.get_tracer(__name__),
            instruments=_instruments(meter_provider.get_meter(__name__)),
            previous_propagator=previous_propagator,
            app=app,
        )
    return True


def _close(state: _State, timeout_seconds: float) -> None:
    try:
        state.tracer_provider.shutdown()
        state.meter_provider.shutdown(timeout_millis=timeout_seconds * 1000)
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
    worker = threading.Thread(target=_close, args=(state, timeout_seconds), name='telemetry-shutdown', daemon=True)
    worker.start()
    worker.join(timeout_seconds)
    if worker.is_alive():
        logger.warning('telemetry: flush did not finish within %s s', timeout_seconds)


def instrument_httpx(client: httpx.Client) -> httpx.Client:
    state = _state
    if state is not None:
        from app.core import telemetry_sdk

        telemetry_sdk.instrument_client(client, state.tracer_provider)
    return client


def _attributes_of(span: Span) -> Mapping:
    return getattr(span, 'attributes', None) or {}


def _fail(span: Span, exc: BaseException) -> None:
    if 'error.type' not in _attributes_of(span):
        span.set_attribute('error.type', type(exc).__qualname__)
    span.add_event(EXCEPTION_EVENT, {'exception.type': type(exc).__qualname__})
    span.set_status(StatusCode.ERROR)


@contextlib.contextmanager
def span(name: str, attributes: Mapping[str, str | int | float | bool] | None = None) -> Iterator[Span]:
    state = _state
    if state is None:
        yield trace.INVALID_SPAN
        return
    with state.tracer.start_as_current_span(
        name, attributes=attributes, record_exception=False, set_status_on_exception=False
    ) as current:
        try:
            yield current
        except BaseException as exc:
            _fail(current, exc)
            raise


def start_chat_span(channel: str, purpose: str) -> Span:
    state = _state
    if state is None:
        return trace.INVALID_SPAN
    return state.tracer.start_span(CHAT_SPAN, attributes={'weave.channel': channel, 'weave.purpose': purpose})


def _chat_context(chat: Span) -> Context:
    return otel_context.set_value(_CHAT_SPAN_KEY, chat, trace.set_span_in_context(chat))


@contextlib.contextmanager
def activate(chat: Span) -> Iterator[Span]:
    if not chat.is_recording():
        yield chat
        return
    token = otel_context.attach(_chat_context(chat))
    try:
        yield chat
    except BaseException as exc:
        _fail(chat, exc)
        chat.end()
        raise
    finally:
        otel_context.detach(token)


@contextlib.contextmanager
def chat_span(channel: str, purpose: str) -> Iterator[Span]:
    current = start_chat_span(channel, purpose)
    with activate(current):
        yield current
    end(current)


def end(chat: Span, *, outcome: str | None = None) -> None:
    if not chat.is_recording():
        return
    if outcome is not None and 'weave.outcome' not in _attributes_of(chat):
        chat.set_attribute('weave.outcome', outcome)
    chat.end()


def traced(chat: Span, generator: Generator[str, None, None]) -> Generator[str, None, None]:
    if not chat.is_recording():
        return generator
    return _traced(chat, generator)


def _traced(chat: Span, generator: Generator[str, None, None]) -> Generator[str, None, None]:
    context = _chat_context(chat)
    try:
        while True:
            token = otel_context.attach(context)
            try:
                chunk = next(generator)
            except StopIteration:
                return
            finally:
                otel_context.detach(token)
            yield chunk
    except GeneratorExit:
        if 'weave.outcome' not in _attributes_of(chat):
            chat.set_attribute('weave.outcome', 'cancelled')
        raise
    except BaseException as exc:
        _fail(chat, exc)
        raise
    finally:
        token = otel_context.attach(context)
        try:
            generator.close()
        finally:
            otel_context.detach(token)
            chat.end()


def record_answer(
    *,
    channel: str,
    outcome: str,
    purpose: str,
    duration_ms: float | None,
    ttft_ms: float | None = None,
    error_type: str | None = None,
) -> None:
    state = _state
    if state is None:
        return
    attributes = {'weave.channel': channel, 'weave.outcome': outcome, 'weave.purpose': purpose}
    current = otel_context.get_value(_CHAT_SPAN_KEY)
    if isinstance(current, Span) and current.is_recording():
        current.set_attribute('weave.outcome', outcome)
        if error_type is not None:
            current.set_attribute('error.type', error_type)
            current.set_status(StatusCode.ERROR)
    state.instruments.chat_requests.add(1, {**attributes, 'error.type': error_type} if error_type else attributes)
    if duration_ms is not None:
        state.instruments.chat_duration.record(duration_ms / 1000, attributes)
    if ttft_ms is not None:
        state.instruments.chat_time_to_first_token.record(ttft_ms / 1000, attributes)


def record_export_dropped(reason: str, amount: int = 1) -> None:
    state = _state
    if state is None or amount <= 0:
        return
    state.instruments.export_dropped.add(amount, {'weave.reason': reason})
