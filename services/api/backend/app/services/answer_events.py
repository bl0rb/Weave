import inspect
import logging
import math
import threading
import uuid
from collections.abc import AsyncIterator, Callable, Generator, Iterable
from datetime import datetime, timezone
from typing import NamedTuple

import httpx
from fastapi import Request
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session
from fastapi.responses import StreamingResponse
from starlette.concurrency import iterate_in_threadpool
from starlette.types import Receive, Scope, Send

from app.core import db as db_module
from app.core import telemetry
from app.core.benchmark import BENCHMARK_PURPOSE, BenchmarkMarker, stored_marker
from app.core.config import settings
from app.core.request_id import elapsed_ms
from app.models.models import Conversation, Message, MessageRole, QualityEventOutbox, User
from app.services import runtime_client

logger = logging.getLogger(__name__)

SCHEMA_VERSION = '1.0'
PRODUCTION_PURPOSE = 'production'
NO_COLLECTION = '__none__'
TEXT_MAX_LENGTH = 500
ID_MAX_LENGTH = 200
LOAD_BLOCK_SIZE = 100
ANSWER_ID_HEADER = 'X-Weave-Answer-Id'

ANSWER_COMPLETED = 'weave.answer.completed'
ANSWER_FAILED = 'weave.answer.failed'
ANSWER_CANCELLED = 'weave.answer.cancelled'
FEEDBACK_UPSERTED = 'weave.feedback.upserted'
FEEDBACK_DELETED = 'weave.feedback.deleted'
ERASURE_REQUESTED = 'weave.data.erasure_requested'

STATUS_PENDING = 'pending'
STATUS_DELIVERED = 'delivered'
STATUS_ISOLATED = 'isolated'

CHANNEL_CHAT = 'chat'
CHANNEL_CHAT_STREAM = 'chat_stream'
CHANNEL_OPENAI = 'openai'
CHANNEL_OPENAI_STREAM = 'openai_stream'
PERSISTED_CHANNELS = frozenset({CHANNEL_CHAT, CHANNEL_CHAT_STREAM})

OUTCOMES = frozenset({'answered', 'clarify', 'no_context', 'refused', 'other'})
ERROR_CODES = frozenset(
    {'runtime_unavailable', 'runtime_rejected', 'llm_unavailable', 'llm_failed', 'upstream_interrupted', 'timeout',
     'internal'}
)
STAGES = frozenset({'retrieval', 'generation', 'stream', 'persistence', 'unknown'})
GUARD_OUTCOMES = {
    'blocked_topic': 'refused',
    'clarify': 'clarify',
    'intake': 'clarify',
    'no_context': 'no_context',
    'no_collections': 'no_context',
    'filter_excluded_all': 'other',
}
UNSUPPORTED_INTENTS = frozenset({'document', 'action'})


class ExportIdentity(NamedTuple):
    tenant_id: str
    installation_id: str

    def known(self) -> bool:
        return bool(self.tenant_id) and bool(self.installation_id)


_counters_lock = threading.Lock()
counters: dict[str, int] = {'lost': 0, 'dropped': 0, 'isolated': 0}


def count(name: str, reason: str, amount: int = 1) -> None:
    with _counters_lock:
        counters[name] = counters.get(name, 0) + amount
    telemetry.record_export_dropped(reason, amount)


def purpose(benchmark: BenchmarkMarker | None) -> str:
    return PRODUCTION_PURPOSE if benchmark is None else BENCHMARK_PURPOSE


def now() -> datetime:
    return datetime.now(timezone.utc)


def timestamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def elapsed(request: Request) -> float | None:
    try:
        return elapsed_ms(request)
    except AttributeError:
        return None


def error_code_for(exc: Exception, *, mid_stream: bool = False) -> str:
    if isinstance(exc, runtime_client.RuntimeRejected):
        return 'runtime_rejected'
    if isinstance(exc.__cause__, httpx.TimeoutException):
        return 'timeout'
    if isinstance(exc, runtime_client.RuntimeUnavailable) and exc.code in ERROR_CODES:
        return exc.code
    if isinstance(exc, runtime_client.RuntimeClientError):
        return 'upstream_interrupted' if mid_stream else 'runtime_unavailable'
    return 'internal'


def error_stage_for(exc: Exception | None) -> str:
    stage = exc.stage if isinstance(exc, runtime_client.RuntimeUnavailable) else None
    return stage if stage in STAGES else 'unknown'


def stream_error(event: dict) -> tuple[str, str]:
    code = event.get('code')
    stage = event.get('stage')
    return (code if code in ERROR_CODES else 'llm_failed', stage if stage in STAGES else 'generation')


def _dict(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _text(value: object) -> str | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        value = str(value)
    if isinstance(value, str) and value and len(value) <= TEXT_MAX_LENGTH:
        return value
    return None


def _number(value: object) -> float | int | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return value if math.isfinite(value) else None


def _count_value(value: object) -> int | None:
    number = _number(value)
    if number is None or number < 0:
        return None
    return int(round(number))


def _token_count(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _usage(trace: dict) -> tuple[int | None, int | None]:
    usage = _dict(trace.get('usage'))
    input_tokens = _token_count(usage.get('input_tokens'))
    output_tokens = _token_count(usage.get('output_tokens'))
    if input_tokens is None or output_tokens is None:
        return None, None
    return input_tokens, output_tokens


def _hits(trace: dict) -> list[dict]:
    hits = _dict(trace.get('retrieval')).get('hits')
    return [hit for hit in hits if isinstance(hit, dict)] if isinstance(hits, list) else []


def collection_scope(trace: object, sources: object = None) -> list[str]:
    trace = _dict(trace)
    scope: list[str] = []

    def add(slug: object) -> None:
        if slug not in scope:
            scope.append(slug)

    content_spaces = trace.get('content_spaces')
    if isinstance(content_spaces, list):
        for slug in content_spaces:
            if isinstance(slug, str) and slug:
                add(slug)
    for hit in _hits(trace):
        slug = hit.get('collection')
        add(slug if isinstance(slug, str) and slug else NO_COLLECTION)
    if isinstance(sources, list):
        for source in sources:
            if isinstance(source, dict):
                slug = source.get('collection')
                add(slug if isinstance(slug, str) and slug else NO_COLLECTION)
    if not scope:
        collections = _dict(trace.get('retrieval')).get('collections')
        if isinstance(collections, list):
            for slug in collections:
                if isinstance(slug, str) and slug:
                    add(slug)
    return scope


def allowlisted(scope: list[str]) -> bool:
    allowed = set(settings.quality_export_collections)
    return all(slug in allowed for slug in scope)


def exportable(scope: list[str]) -> bool:
    return settings.quality_export_enabled and allowlisted(scope)


def configured_identity() -> ExportIdentity:
    return ExportIdentity(settings.quality_export_tenant_id, settings.quality_export_installation_id)


def exported_identity(tenant_id: str | None, installation_id: str | None) -> ExportIdentity:
    if tenant_id and installation_id:
        return ExportIdentity(tenant_id, installation_id)
    return configured_identity()


def authorised_scope(user: User, collections: list[str] | None) -> list[str]:
    grant = user.technical
    if grant is not None:
        slugs: Iterable = (slug for slug in grant.allowed_collections if collections is None or slug in collections)
    elif collections is not None:
        slugs = collections
    else:
        slugs = settings.quality_export_collections
    return [slug for slug in dict.fromkeys(slugs) if isinstance(slug, str) and slug]


def unknown_bot(exc: Exception | None) -> bool:
    return isinstance(exc, runtime_client.RuntimeRejected) and exc.status_code == 404


def outcome(trace: object) -> str:
    trace = _dict(trace)
    value = trace.get('outcome')
    if value in OUTCOMES:
        return value
    reason = _dict(trace.get('guard')).get('reason')
    if isinstance(reason, str) and reason:
        return GUARD_OUTCOMES.get(reason, 'other')
    intent = trace.get('intent')
    if not isinstance(intent, str) or not intent:
        return 'other'
    if intent in UNSUPPORTED_INTENTS or (intent == 'complex' and trace.get('retrieval') is None):
        return 'other'
    return 'answered'


def _model(trace: dict) -> str | None:
    sections = trace.get('sections')
    if isinstance(sections, list) and sections:
        models = {section.get('model') if isinstance(section, dict) else None for section in sections}
        return _text(models.pop()) if len(models) == 1 else None
    return _text(trace.get('model'))


def _citation_unknown(trace: dict) -> bool:
    return trace.get('agent') is not None or 'n8n_ms' in _dict(trace.get('timings_ms'))


def _metadata_value(value: object) -> object:
    if isinstance(value, bool):
        return value
    if _number(value) is not None:
        return value
    if isinstance(value, str) and len(value) <= TEXT_MAX_LENGTH:
        return value
    if isinstance(value, list) and all(isinstance(item, str) and len(item) <= TEXT_MAX_LENGTH for item in value):
        return list(value)
    return None


def _source(hit: dict, *, citation_unknown: bool, cited_keys: set) -> dict:
    scores = _dict(hit.get('scores'))
    score_type, score = next(
        ((name, scores[name]) for name in ('rerank', 'rrf') if _number(scores.get(name)) is not None), (None, None)
    )
    rank = hit.get('rank')
    if 'cited' in hit:
        cited = hit['cited'] if isinstance(hit['cited'], bool) else None
    elif citation_unknown:
        cited = None
    else:
        cited = (hit.get('document_id'), hit.get('chunk_id')) in cited_keys
    used = hit.get('used') if isinstance(hit.get('used'), bool) and not citation_unknown else None
    metadata = {}
    for field in settings.quality_export_metadata_allowlist:
        value = _metadata_value(hit.get(field))
        if value is not None:
            metadata[field] = value
    return {
        'lineage_id': _text(hit.get('lineage_id')),
        'source_job_id': _text(hit.get('source_job_id')),
        'document_version': _text(hit.get('document_version')),
        'citation_id': _text(hit.get('citation_id')),
        'collection': _text(hit.get('collection')),
        'rank': rank if isinstance(rank, int) and not isinstance(rank, bool) and rank >= 1 else None,
        'score_type': score_type,
        'score': score,
        'used': used,
        'cited': cited,
        'metadata': metadata,
    }


def answer_completed_data(
    *,
    channel: str,
    bot_id: str,
    trace: object,
    sources: object,
    duration_ms: float | None,
    ttft_ms: float | None,
) -> dict:
    trace = _dict(trace)
    retrieval = _dict(trace.get('retrieval'))
    search = _dict(retrieval.get('search'))
    hits = _hits(trace)
    cited_keys = {
        (source.get('document_id'), source.get('chunk_id'))
        for source in (sources if isinstance(sources, list) else [])
        if isinstance(source, dict) and source.get('ref') is not None and not source.get('uncited')
    }
    citation_unknown = _citation_unknown(trace)
    raw_hits = retrieval.get('hits')
    result_count = len(hits) if isinstance(raw_hits, list) else (_count_value(retrieval.get('candidates')) or 0)
    reason = _dict(trace.get('guard')).get('reason')
    input_tokens, output_tokens = _usage(trace)
    return {
        'channel': channel,
        'bot_id': bot_id,
        'bot_version': _text(trace.get('bot_version')),
        'model': _model(trace),
        'index_version': _text(search.get('index_version')),
        'outcome': outcome(trace),
        'guard_reason': _text(reason),
        'duration_ms': _count_value(duration_ms),
        'ttft_ms': _count_value(ttft_ms),
        'input_tokens': input_tokens,
        'output_tokens': output_tokens,
        'retrieval': {
            'result_count': result_count,
            'scorer': None if search.get('rerank_error') is True else _text(search.get('rerank_model')),
        },
        'sources': [_source(hit, citation_unknown=citation_unknown, cited_keys=cited_keys) for hit in hits],
    }


def envelope(
    *,
    event_name: str,
    answer_id: uuid.UUID,
    scope: list[str],
    data: dict,
    benchmark: BenchmarkMarker | None = None,
    identity: ExportIdentity | None = None,
) -> dict:
    identity = identity or configured_identity()
    payload = {
        'schema_version': SCHEMA_VERSION,
        'event_id': str(uuid.uuid4()),
        'event_name': event_name,
        'occurred_at': timestamp(now()),
        'installation_id': identity.installation_id,
        'tenant_id': identity.tenant_id,
        'answer_id': str(answer_id),
        'purpose': purpose(benchmark),
        'profile': settings.quality_export_profile,
        'collection_scope': list(scope),
        'data': data,
    }
    if benchmark is not None:
        payload['run_id'] = benchmark.run_id
        payload['query_id'] = benchmark.query_id
    return payload


def enqueue(
    db: Session,
    *,
    event_name: str,
    answer_id: uuid.UUID,
    scope: list[str],
    data: dict,
    benchmark: BenchmarkMarker | None = None,
    identity: ExportIdentity | None = None,
) -> QualityEventOutbox:
    payload = envelope(
        event_name=event_name, answer_id=answer_id, scope=scope, data=data, benchmark=benchmark, identity=identity
    )
    created_at = now()
    row = QualityEventOutbox(
        event_id=uuid.UUID(payload['event_id']),
        answer_id=answer_id,
        event_name=event_name,
        payload=payload,
        status=STATUS_PENDING,
        attempts=0,
        next_attempt_at=created_at,
        created_at=created_at,
    )
    db.add(row)
    db.flush()
    return row


def _valid_id(value: object) -> bool:
    return isinstance(value, str) and 1 <= len(value) <= ID_MAX_LENGTH


def _lock_message(db: Session, answer_id: uuid.UUID) -> bool:
    return db.scalar(select(Message.id).where(Message.answer_id == answer_id).with_for_update()) is not None


def _mark_exported(db: Session, answer_id: uuid.UUID) -> None:
    identity = configured_identity()
    db.execute(
        update(Message)
        .where(Message.answer_id == answer_id, Message.quality_exported_at.is_(None))
        .values(
            quality_exported_at=now(),
            quality_export_tenant_id=identity.tenant_id,
            quality_export_installation_id=identity.installation_id,
        )
        .execution_options(synchronize_session=False)
    )


def _record(
    db: Session,
    event_name: str,
    answer_id: uuid.UUID,
    build: Callable[[], tuple[list[str], dict]],
    benchmark: BenchmarkMarker | None = None,
    *,
    requires_message: bool = False,
) -> bool:
    if not settings.quality_export_enabled:
        return False
    try:
        scope, data = build()
        if not exportable(scope):
            return False
        if not _valid_id(data.get('bot_id')):
            logger.warning('quality export: %s for answer %s dropped, bot_id is not a valid id', event_name, answer_id)
            count('lost', 'invalid_bot_id')
            return False
        if requires_message and not _lock_message(db, answer_id):
            db.commit()
            logger.info('quality export: %s for deleted answer %s not queued', event_name, answer_id)
            return False
        enqueue(db, event_name=event_name, answer_id=answer_id, scope=scope, data=data, benchmark=benchmark)
        _mark_exported(db, answer_id)
        db.commit()
    except Exception:  # noqa: BLE001
        logger.exception('quality export: queueing %s for answer %s failed', event_name, answer_id)
        db.rollback()
        count('lost', 'enqueue_failed')
        return False
    return True


def record_answer_completed(
    db: Session,
    *,
    answer_id: uuid.UUID,
    channel: str,
    bot_id: str,
    trace: object,
    sources: object,
    duration_ms: float | None,
    ttft_ms: float | None,
    benchmark: BenchmarkMarker | None = None,
) -> bool:
    telemetry.record_answer(
        channel=channel, outcome=outcome(trace), purpose=purpose(benchmark), duration_ms=duration_ms, ttft_ms=ttft_ms
    )

    def build() -> tuple[list[str], dict]:
        data = answer_completed_data(
            channel=channel, bot_id=bot_id, trace=trace, sources=sources, duration_ms=duration_ms, ttft_ms=ttft_ms
        )
        return collection_scope(trace, sources), data

    return _record(
        db, ANSWER_COMPLETED, answer_id, build, benchmark, requires_message=channel in PERSISTED_CHANNELS
    )


def _scope_or_fallback(trace: object, fallback_scope: list[str] | None) -> list[str]:
    return collection_scope(trace) or list(dict.fromkeys(fallback_scope or []))


def record_answer_failed(
    db: Session,
    *,
    answer_id: uuid.UUID,
    channel: str,
    bot_id: str,
    duration_ms: float | None,
    error_code: str,
    stage: str,
    trace: object = None,
    fallback_scope: list[str] | None = None,
    benchmark: BenchmarkMarker | None = None,
) -> bool:
    error_code = error_code if error_code in ERROR_CODES else 'internal'
    telemetry.record_answer(
        channel=channel, outcome='failed', purpose=purpose(benchmark), duration_ms=duration_ms, error_type=error_code
    )

    def build() -> tuple[list[str], dict]:
        data = {
            'channel': channel,
            'bot_id': bot_id,
            'duration_ms': _count_value(duration_ms),
            'error_code': error_code,
            'stage': stage if stage in STAGES else 'unknown',
        }
        return _scope_or_fallback(trace, fallback_scope), data

    return _record(db, ANSWER_FAILED, answer_id, build, benchmark)


def record_answer_cancelled(
    db: Session,
    *,
    answer_id: uuid.UUID,
    channel: str,
    bot_id: str,
    duration_ms: float | None,
    stage: str,
    trace: object = None,
    fallback_scope: list[str] | None = None,
    benchmark: BenchmarkMarker | None = None,
) -> bool:
    telemetry.record_answer(channel=channel, outcome='cancelled', purpose=purpose(benchmark), duration_ms=duration_ms)

    def build() -> tuple[list[str], dict]:
        data = {
            'channel': channel,
            'bot_id': bot_id,
            'duration_ms': _count_value(duration_ms),
            'stage': stage if stage in STAGES else 'unknown',
        }
        return _scope_or_fallback(trace, fallback_scope), data

    return _record(db, ANSWER_CANCELLED, answer_id, build, benchmark)


def record_in_background(record: Callable[..., bool], **kwargs) -> threading.Thread:
    def run() -> None:
        try:
            with db_module.SessionLocal() as db:
                record(db, **kwargs)
        except Exception:  # noqa: BLE001
            logger.exception('quality export: queueing an answer event failed')
            count('lost', 'enqueue_failed')

    thread = threading.Thread(target=run, name='quality-event-record', daemon=True)
    thread.start()
    return thread


async def close_on_disconnect(generator: Generator[str, None, None]) -> AsyncIterator[str]:
    try:
        async for chunk in iterate_in_threadpool(generator):
            yield chunk
    finally:
        if inspect.getgeneratorstate(generator) != inspect.GEN_CREATED:
            generator.close()


class AnswerStreamingResponse(StreamingResponse):
    def __init__(
        self,
        generator: Generator[str, None, None],
        *,
        upstream: object,
        on_abandoned: Callable[[], None],
        **kwargs,
    ) -> None:
        super().__init__(close_on_disconnect(generator), **kwargs)
        self.generator = generator
        self.upstream = upstream
        self.on_abandoned = on_abandoned

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            try:
                if inspect.getgeneratorstate(self.generator) == inspect.GEN_CREATED:
                    self.generator.close()
                    self.on_abandoned()
            finally:
                close = getattr(self.upstream, 'close', None)
                if callable(close):
                    close()


def enqueue_feedback_event(db: Session, *, message: Message, rating: str | None, deleted: bool = False) -> bool:
    if message.answer_id is None:
        return False
    scope = collection_scope(message.trace, message.sources)
    if not allowlisted(scope):
        return False
    identity = exported_identity(message.quality_export_tenant_id, message.quality_export_installation_id)
    if not settings.quality_export_enabled and not (
        deleted and message.quality_exported_at is not None and identity.known()
    ):
        return False
    db.execute(
        update(Message)
        .where(Message.id == message.id)
        .values(feedback_revision=Message.feedback_revision + 1)
        .execution_options(synchronize_session=False)
    )
    revision = db.scalar(select(Message.feedback_revision).where(Message.id == message.id))
    benchmark = stored_marker(message.benchmark_run_id, message.benchmark_query_id)
    if deleted:
        enqueue(
            db,
            event_name=FEEDBACK_DELETED,
            answer_id=message.answer_id,
            scope=scope,
            data={'revision': revision},
            benchmark=benchmark,
            identity=identity,
        )
    else:
        enqueue(
            db,
            event_name=FEEDBACK_UPSERTED,
            answer_id=message.answer_id,
            scope=scope,
            data={'revision': revision, 'rating': rating, 'reason_code': None},
            benchmark=benchmark,
            identity=identity,
        )
    if message.quality_exported_at is None:
        message.quality_exported_at = now()
        message.quality_export_tenant_id = identity.tenant_id
        message.quality_export_installation_id = identity.installation_id
    return True


def enqueue_erasures(db: Session, conversation_ids: list) -> int:
    if not conversation_ids:
        return 0
    db.execute(
        select(Conversation.id).where(Conversation.id.in_(conversation_ids)).order_by(Conversation.id).with_for_update()
    ).all()
    db.execute(
        select(Message.id).where(Message.conversation_id.in_(conversation_ids)).order_by(Message.id).with_for_update()
    ).all()
    is_answer = (
        Message.conversation_id.in_(conversation_ids),
        Message.role == MessageRole.ASSISTANT,
        Message.answer_id.is_not(None),
    )
    db.execute(
        delete(QualityEventOutbox)
        .where(
            QualityEventOutbox.answer_id.in_(select(Message.answer_id).where(*is_answer)),
            QualityEventOutbox.event_name != ERASURE_REQUESTED,
        )
        .execution_options(synchronize_session=False)
    )
    answers = db.execute(
        select(
            Message.answer_id,
            Message.trace,
            Message.sources,
            Message.quality_export_tenant_id,
            Message.quality_export_installation_id,
            Message.benchmark_run_id,
            Message.benchmark_query_id,
        )
        .where(*is_answer, Message.quality_exported_at.is_not(None))
        .execution_options(yield_per=LOAD_BLOCK_SIZE)
    )
    queued = lost = 0
    for answer in answers:
        identity = exported_identity(answer.quality_export_tenant_id, answer.quality_export_installation_id)
        if not identity.known():
            lost += 1
            continue
        scope = collection_scope(answer.trace, answer.sources)
        enqueue(
            db,
            event_name=ERASURE_REQUESTED,
            answer_id=answer.answer_id,
            scope=scope if allowlisted(scope) else [],
            data={'scope': 'all'},
            benchmark=stored_marker(answer.benchmark_run_id, answer.benchmark_query_id),
            identity=identity,
        )
        queued += 1
    if lost:
        logger.error(
            'quality export: %d erasure request(s) not queued, tenant or installation id is not configured', lost
        )
        count('lost', 'missing_ids', lost)
    return queued
