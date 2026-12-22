import os
import re
from collections.abc import Mapping, Sequence

from fastapi import FastAPI
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.metrics import NoOpMeterProvider
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import Event, ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter, SpanExportResult
from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased
from opentelemetry.trace import Link, Status
from opentelemetry.util.types import Attributes

from app.core.telemetry import EXCEPTION_EVENT, EXCEPTION_EVENT_ATTRIBUTES, SPAN_ATTRIBUTE_PREFIXES, SPAN_ATTRIBUTES


def _allowed(key: str) -> bool:
    return key in SPAN_ATTRIBUTES or key.startswith(SPAN_ATTRIBUTE_PREFIXES)


def _clean(attributes: Attributes) -> dict:
    return {key: value for key, value in (attributes or {}).items() if _allowed(key)}


def _clean_event(event: Event) -> Event:
    if event.name == EXCEPTION_EVENT:
        attributes = {
            key: value for key, value in (event.attributes or {}).items() if key in EXCEPTION_EVENT_ATTRIBUTES
        }
    else:
        attributes = _clean(event.attributes)
    return Event(event.name, attributes, event.timestamp)


def sanitize(span: ReadableSpan) -> ReadableSpan:
    return ReadableSpan(
        name=span.name.split('?', 1)[0],
        context=span.context,
        parent=span.parent,
        resource=span.resource,
        attributes=_clean(span.attributes),
        events=[_clean_event(event) for event in span.events],
        links=[Link(link.context, _clean(link.attributes)) for link in span.links],
        kind=span.kind,
        status=Status(span.status.status_code),
        start_time=span.start_time,
        end_time=span.end_time,
        instrumentation_scope=span.instrumentation_scope,
    )


class SanitizingSpanExporter(SpanExporter):
    def __init__(self, delegate: SpanExporter) -> None:
        self.delegate = delegate

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        return self.delegate.export([sanitize(span) for span in spans])

    def shutdown(self) -> None:
        self.delegate.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self.delegate.force_flush(timeout_millis)


def tracer_provider(
    *,
    resource_attributes: Mapping[str, str],
    sampler_ratio: float,
    traces_endpoint: str,
    headers: dict[str, str],
    certificate_file: str | None,
    span_exporter: SpanExporter | None = None,
) -> TracerProvider:
    provider = TracerProvider(
        resource=Resource.create(dict(resource_attributes)),
        sampler=ParentBased(TraceIdRatioBased(sampler_ratio)),
    )
    if span_exporter is None:
        span_exporter = OTLPSpanExporter(endpoint=traces_endpoint, headers=headers, certificate_file=certificate_file)
    provider.add_span_processor(BatchSpanProcessor(SanitizingSpanExporter(span_exporter)))
    return provider


UNTRACED_PATHS = ('/health', '/ready')


def excluded_urls() -> str:
    configured = os.environ.get('OTEL_PYTHON_FASTAPI_EXCLUDED_URLS', os.environ.get('OTEL_PYTHON_EXCLUDED_URLS', ''))
    patterns = [f'^[a-z]+://[^/]*{re.escape(path)}$' for path in UNTRACED_PATHS]
    patterns.extend(pattern.strip() for pattern in configured.split(',') if pattern.strip())
    return ','.join(patterns)


def instrument_app(app: FastAPI, provider: TracerProvider) -> None:
    FastAPIInstrumentor.instrument_app(
        app,
        tracer_provider=provider,
        meter_provider=NoOpMeterProvider(),
        excluded_urls=excluded_urls(),
        exclude_spans=['receive', 'send'],
    )
    app.middleware_stack = app.build_middleware_stack()


def uninstrument_app(app: FastAPI) -> None:
    FastAPIInstrumentor.uninstrument_app(app)
