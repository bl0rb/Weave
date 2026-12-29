"""POST /v1/chat -- the unified chat endpoint (bot_id, conversation_id,
message -> answer + sources + trace, README's Schnittstellen). Sits behind
auth+ratelimit like every other authenticated route.

Turn sequence, in order (see app/services/conversations.py and
app/services/runtime_client.py for why each step is shaped the way it is):

1. Resolve/create the Conversation (`ConversationNotFound` -> 404,
   `ConversationBotMismatch` -> 409 -- see conversations.py's
   get_or_create_conversation).
2. Persist the caller's own message and commit it immediately -- BEFORE
   calling Weave-Runtime, so it survives on disk even if that call then
   fails. A retry of that unanswered turn (same text, still the newest
   message) reuses it instead of storing it twice
   (conversations.append_user_message_once).
3. Build the `{role, content}` history to send alongside it.
4. Call Weave-Runtime. `RuntimeUnavailable` (unreachable/5xx) -> 502, with
   NO assistant message ever created for that failed turn -- the message
   from step 2 is the only trace of it, ready to retry.
   `RuntimeRejected` (any other 4xx, e.g. unknown bot_id, no permission on
   that bot) -> the exact same upstream status code, passed straight
   through with its `detail`.
5. Persist the assistant's reply (with `sources`/`trace` carried verbatim)
   and return it, with its `message_id` (the handle for answer feedback,
   app/api/feedback.py). An unanswered turn (`no_context` guard) also
   queues an anonymous quality signal for Weave-Ingest in the same step
   (app/services/quality_signals.py), forwarded after the response via
   `BackgroundTasks` -- see `_queue_unanswered_signal` below.

Also POST /v1/chat/stream -- the streaming counterpart of the same turn,
for Weave-API's own UI (not the OpenAI-compatible shim, which has its own
streaming path, `"stream": true` on POST /v1/chat/completions, see
app/api/openai_compat.py) -- see that route's own docstring below for how
persistence and streaming interact.
"""

import json
import logging
import uuid
from collections.abc import Iterator

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from app.core import telemetry
from app.core.auth import authenticated_by_session, authorize_technical_bot
from app.core.benchmark import BenchmarkMarker, benchmark_marker
from app.core.db import get_db
from app.core.ratelimit import enforce_rate_limit
from app.models.models import Conversation, Message, MessageRole, User
from app.schemas.chat import ChatRequest, ChatResponse
from app.services import conversations as conversations_service
from app.services import answer_events, quality_signals, runtime_client
from app.services.notices import answer_knowledge_spaces, answer_metadata, answer_notices

router = APIRouter(prefix='/v1', tags=['chat'])
logger = logging.getLogger(__name__)


def _release_db_connection(db: Session) -> None:
    """End the request session's open read transaction so its pooled
    connection goes back to the pool BEFORE a call to Weave-Runtime.
    build_history()'s lazy load starts a new transaction after the last
    commit, and that transaction would otherwise stay open (idle in
    transaction) for the whole upstream call -- up to
    `chat_read_timeout_seconds` for a blocking turn, the whole answer for a
    stream -- so a few slow chats would drain the pool and fail
    every other request. Nothing is pending at these points, so this commit
    writes nothing; SessionLocal's `expire_on_commit=False` keeps every
    loaded object (conversation, its messages, user) usable afterwards, and
    the next write simply checks a connection out again."""
    db.commit()


def _conversation_header(conversation) -> dict[str, str]:
    """X-Conversation-Id on a turn that failed at Weave-Runtime. The
    conversation (new for a first turn) and the caller's question are
    already stored; with the id, the chat client's non-streaming fallback
    and a later retry continue this conversation -- append_user_message_once
    reuses the unanswered question -- instead of starting another
    conversation with the same question every time."""
    return {'X-Conversation-Id': str(conversation.id)}


def _failure_headers(conversation, answer_id: uuid.UUID, exc: Exception) -> dict[str, str]:
    headers = _conversation_header(conversation)
    if not answer_events.unknown_bot(exc):
        headers[answer_events.ANSWER_ID_HEADER] = str(answer_id)
    return headers


def _queue_unanswered_signal(
    db: Session, conversation: Conversation, message: Message, background_tasks: BackgroundTasks
) -> None:
    """Queue the `unanswered` quality signal for a just-persisted
    assistant `message` if the `no_context` guard answered it
    (app/services/quality_signals.py's `enqueue_unanswered_signal`), and
    schedule the best-effort forward to Weave-Ingest after the response.
    The answer itself is already committed: a failure here is logged and
    rolled back, never surfaced to the caller."""
    message_id = message.id
    try:
        queued = quality_signals.enqueue_unanswered_signal(db, message=message, conversation=conversation)
        db.commit()
    except Exception:  # noqa: BLE001 -- the turn must not fail over a quality signal
        logger.exception('Queueing the unanswered-question signal for message %s failed', message_id)
        db.rollback()
        return
    if queued:
        background_tasks.add_task(quality_signals.flush_outbox_in_background)


def _record_failed(
    db: Session,
    request: Request,
    answer_id: uuid.UUID,
    channel: str,
    bot_id: str,
    exc: Exception | None,
    *,
    stage: str | None = None,
    trace: object = None,
    fallback_scope: list[str] | None = None,
    benchmark: BenchmarkMarker | None = None,
) -> None:
    if answer_events.unknown_bot(exc):
        return
    answer_events.record_answer_failed(
        db,
        answer_id=answer_id,
        channel=channel,
        bot_id=bot_id,
        duration_ms=answer_events.elapsed(request),
        error_code=answer_events.error_code_for(exc) if exc is not None else 'internal',
        stage=stage or answer_events.error_stage_for(exc),
        trace=trace,
        fallback_scope=fallback_scope,
        benchmark=benchmark,
    )


def _marker_columns(benchmark: BenchmarkMarker | None) -> dict[str, str | None]:
    return {
        'benchmark_run_id': benchmark.run_id if benchmark else None,
        'benchmark_query_id': benchmark.query_id if benchmark else None,
    }


@router.post('/chat', response_model=ChatResponse)
def chat(
    body: ChatRequest,
    background_tasks: BackgroundTasks,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(enforce_rate_limit),
    benchmark: BenchmarkMarker | None = Depends(benchmark_marker),
) -> ChatResponse:
    authorize_technical_bot(request, user, body.bot_id, body.collections)
    try:
        conversation = conversations_service.get_or_create_conversation(
            db, user=user, conversation_id=body.conversation_id, bot_id=body.bot_id,
            chat_channel=authenticated_by_session(request),
        )
        user_message = conversations_service.append_user_message_once(db, conversation, body.message)
    except conversations_service.ConversationNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except conversations_service.ConversationBotMismatch as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    history = conversations_service.build_history(conversation, exclude_message_id=user_message.id)

    # "Nur im Chat" spaces only for the browser chat session, never for an API token.
    runtime_user = runtime_client.runtime_user(user, chat_channel=authenticated_by_session(request))
    _release_db_connection(db)
    with telemetry.chat_span(answer_events.CHANNEL_CHAT, answer_events.purpose(benchmark)):
        answer_id = uuid.uuid4()
        fallback_scope = answer_events.authorised_scope(user, body.collections)

        try:
            result = runtime_client.chat(
                bot_id=body.bot_id,
                message=body.message,
                history=history,
                user=runtime_user,
                collections=body.collections,
                llm_endpoint=body.llm_endpoint,
                continue_search=body.continue_search,
                benchmark=benchmark is not None,
            )
        except runtime_client.RuntimeUnavailable as exc:
            _record_failed(
                db, request, answer_id, answer_events.CHANNEL_CHAT, body.bot_id, exc, fallback_scope=fallback_scope,
                benchmark=benchmark,
            )
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc),
                headers=_failure_headers(conversation, answer_id, exc),
            ) from exc
        except runtime_client.RuntimeRejected as exc:
            _record_failed(
                db, request, answer_id, answer_events.CHANNEL_CHAT, body.bot_id, exc, fallback_scope=fallback_scope,
                benchmark=benchmark,
            )
            raise HTTPException(
                status_code=exc.status_code, detail=exc.detail or str(exc),
                headers=_failure_headers(conversation, answer_id, exc),
            ) from exc

        is_first_assistant = len(conversation.messages) == 1
        with telemetry.span(telemetry.PERSISTENCE_SPAN):
            try:
                assistant_message = conversations_service.append_message(
                    db,
                    conversation,
                    role=MessageRole.ASSISTANT,
                    content=result.get('answer', ''),
                    sources=result.get('sources'),
                    trace=result.get('trace'),
                    answer_id=answer_id,
                    **_marker_columns(benchmark),
                )
            except Exception as exc:
                db.rollback()
                _record_failed(
                    db, request, answer_id, answer_events.CHANNEL_CHAT, body.bot_id, None, stage='persistence',
                    trace=result.get('trace'), fallback_scope=fallback_scope, benchmark=benchmark,
                )
                if isinstance(exc, conversations_service.ConversationNotFound):
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND, detail=str(exc),
                        headers={answer_events.ANSWER_ID_HEADER: str(answer_id)},
                    ) from exc
                raise
            answer_events.record_answer_completed(
                db,
                answer_id=answer_id,
                channel=answer_events.CHANNEL_CHAT,
                bot_id=body.bot_id,
                trace=assistant_message.trace,
                sources=assistant_message.sources,
                duration_ms=answer_events.elapsed(request),
                ttft_ms=None,
                benchmark=benchmark,
            )
        if benchmark is None:
            _queue_unanswered_signal(db, conversation, assistant_message, background_tasks)
        if is_first_assistant:
            _release_db_connection(db)
            try:
                title = runtime_client.conversation_title(question=body.message, answer=assistant_message.content)
                conversations_service.replace_title(db, conversation, title)
            except runtime_client.RuntimeClientError:
                pass

        return ChatResponse(
            conversation_id=conversation.id,
            message_id=assistant_message.id,
            answer_id=answer_id,
            answer=assistant_message.content,
            sources=assistant_message.sources,
            trace=assistant_message.trace,
            notices=answer_notices(assistant_message.sources),
            knowledge_spaces=answer_knowledge_spaces(assistant_message.sources),
        )


def _sse_line(event: dict) -> str:
    """One already-JSON-decoded runtime_client.chat_stream() event,
    re-framed as one outgoing SSE line -- same `'data: <json>\\n\\n'`
    framing contracts/internal-chat.md documents for Weave-Runtime's own
    stream, since this route passes those events through close to
    verbatim (see `_stream_and_persist` below)."""
    return f'data: {json.dumps(event)}\n\n'


def _stream_and_persist(
    db,
    conversation: Conversation,
    events: Iterator[dict],
    background_tasks: BackgroundTasks | None = None,
    *,
    request: Request,
    answer_id: uuid.UUID,
    fallback_scope: list[str] | None = None,
    benchmark: BenchmarkMarker | None = None,
) -> Iterator[str]:
    """The actual StreamingResponse body for POST /v1/chat/stream below --
    forwards every runtime_client.chat_stream() event to OUR OWN caller
    close to verbatim (`trace`/`delta`/`sources`/`done`/`error`, exactly
    the five event types contracts/internal-chat.md defines), while also
    accumulating the pieces of the assistant's turn (`answer` from every
    `delta.text`, `sources`, `trace`) needed to persist it exactly the way
    the non-streaming `chat()` route above does.

    Persistence decision (deliberately asymmetric with step 2 above, worth
    spelling out): the caller's own message was already persisted and
    committed BEFORE this generator was even constructed (same as `chat()`
    above), but the ASSISTANT message is written here ONLY once a `done`
    event is actually seen -- never speculatively, never partially. Three
    ways this stream can end instead of reaching `done`, and every one of
    them leaves NO assistant message behind, only the user's own turn from
    step 2:

    1. Weave-Runtime itself sends a terminal `error` event (a real
       provider's generation failure mid-stream, see
       contracts/internal-chat.md's "Fehlerverhalten" section) -- forwarded
       to our own caller as-is, nothing persisted.
    2. `events` raises `RuntimeClientError` while being iterated (a
       transport failure mid-stream, re-raised by
       runtime_client._iter_chat_stream_events as `RuntimeUnavailable`) --
       our own stream has already committed its `200`/`text/event-stream`
       response by this point, so (exactly like Weave-Runtime's own
       in-band `error` event) the only way left to signal this to OUR
       caller is a synthetic `{"type": "error", ...}` event of our own,
       sent here and nowhere else in this codebase.
    3. The underlying connection to Weave-Runtime is simply cut with no
       terminal event at all (`events` runs out with neither `done` nor
       `error` ever seen, no exception raised either) -- the generator
       just ends here too, silently, exactly mirroring what a genuinely
       dropped connection looks like from either side.

    A half-written assistant message (partial `answer` text, guessed at
    from whatever `delta`s happened to arrive before the drop) would be
    worse than none: it would look like a complete, successful turn to
    anyone reading the conversation back later, with no marker that it was
    actually cut off. Losing the streamed-so-far text on any non-`done`
    ending and leaving the turn retryable (the persisted user message is
    still right there) is the same trade-off `chat()` above already makes
    for `RuntimeUnavailable` on the non-streaming path.
    """
    bot_id = conversation.bot_id
    answer_parts: list[str] = []
    sources: list | dict | None = None
    trace: dict | None = None
    ttft_ms: float | None = None
    terminal_recorded = False

    def record_failed(error_code: str, stage: str) -> None:
        nonlocal terminal_recorded
        terminal_recorded = True
        answer_events.record_answer_failed(
            db,
            answer_id=answer_id,
            channel=answer_events.CHANNEL_CHAT_STREAM,
            bot_id=bot_id,
            duration_ms=answer_events.elapsed(request),
            error_code=error_code,
            stage=stage,
            trace=trace,
            fallback_scope=fallback_scope,
            benchmark=benchmark,
        )

    try:
        for event in events:
            event_type = event.get('type')
            if event_type == 'keepalive':
                # Not one of contracts/internal-chat.md's five event types --
                # a synthetic marker runtime_client._iter_chat_stream_events
                # makes out of Weave-Runtime's own SSE comment line, re-sent
                # here as OUR OWN comment line so a caller sitting behind a
                # proxy with its own idle-read timeout stays alive too,
                # without ever touching answer_parts/sources/trace or
                # counting as a `done`/`error` terminal event below.
                yield ': keepalive\n\n'
                continue
            if event_type == 'trace':
                # The last one wins: Weave-Runtime closes the stream with
                # the complete trace, right before `sources`.
                trace = event.get('trace')
            elif event_type == 'delta':
                answer_parts.append(event.get('text', ''))
            elif event_type == 'sources':
                sources = event.get('sources')
                # Answer metadata (ChatResponse.notices/knowledge_spaces)
                # rides on this event, only when flagged or mixing knowledge
                # spaces -- a plain stream stays verbatim.
                if metadata := answer_metadata(sources):
                    event = {**event, **metadata}

            if event_type == 'done':
                # Persist BEFORE yielding this event -- if append_message
                # itself somehow fails, our caller must never see a `done`
                # for a turn that was never actually written to disk.
                is_first_assistant = len(conversation.messages) == 1
                with telemetry.span(telemetry.PERSISTENCE_SPAN):
                    try:
                        assistant_message = conversations_service.append_message(
                            db,
                            conversation,
                            role=MessageRole.ASSISTANT,
                            content=''.join(answer_parts),
                            sources=sources,
                            trace=trace,
                            answer_id=answer_id,
                            **_marker_columns(benchmark),
                        )
                    except Exception:
                        db.rollback()
                        record_failed('internal', 'persistence')
                        raise
                    terminal_recorded = True
                    answer_events.record_answer_completed(
                        db,
                        answer_id=answer_id,
                        channel=answer_events.CHANNEL_CHAT_STREAM,
                        bot_id=bot_id,
                        trace=trace,
                        sources=sources,
                        duration_ms=answer_events.elapsed(request),
                        ttft_ms=ttft_ms,
                        benchmark=benchmark,
                    )
                # The persisted message's id rides on `done` (additive
                # field) -- the handle for answer feedback.
                event = {**event, 'message_id': assistant_message.id, 'answer_id': str(answer_id)}
                if background_tasks is not None and benchmark is None:
                    # Tasks added here still run: Starlette executes the
                    # response's BackgroundTasks after the whole stream.
                    _queue_unanswered_signal(db, conversation, assistant_message, background_tasks)
                # `done` goes out right away; the first answer's title (an
                # LLM call of up to ~15 s) is generated AFTER it and sent as
                # one extra `title` event, so the caller sees the answer as
                # finished immediately. A caller that stops reading at
                # `done` only misses the event -- the title is still saved
                # whenever the generator gets to run on.
                yield _sse_line(event)
                if is_first_assistant:
                    _release_db_connection(db)
                    try:
                        title = runtime_client.conversation_title(
                            question=conversation.messages[0].content,
                            answer=''.join(answer_parts),
                        )
                        titled = conversations_service.replace_title(db, conversation, title)
                    except runtime_client.RuntimeClientError:
                        pass
                    else:
                        if titled:
                            yield _sse_line({'type': 'title', 'title': conversation.title})
                return

            if event_type == 'delta' and ttft_ms is None:
                ttft_ms = answer_events.elapsed(request)
            if event_type == 'error':
                record_failed(*answer_events.stream_error(event))

            yield _sse_line(event)

            if event_type == 'error':
                return
    except runtime_client.RuntimeClientError as exc:
        # Case 2 above: the stream broke mid-flight. Our own response
        # already committed to text/event-stream -- an HTTP status can no
        # longer change, so the failure goes out as one more in-band event
        # instead, then the generator ends. Nothing is persisted.
        record_failed(answer_events.error_code_for(exc, mid_stream=True), 'stream')
        yield _sse_line({'type': 'error', 'detail': str(exc)})
        return
    except conversations_service.ConversationNotFound as exc:
        yield _sse_line({'type': 'error', 'detail': str(exc)})
        return
    except GeneratorExit:
        if not terminal_recorded:
            terminal_recorded = True
            answer_events.record_in_background(
                answer_events.record_answer_cancelled,
                answer_id=answer_id,
                channel=answer_events.CHANNEL_CHAT_STREAM,
                bot_id=bot_id,
                duration_ms=answer_events.elapsed(request),
                stage='generation' if ttft_ms is None else 'stream',
                trace=trace,
                fallback_scope=fallback_scope,
                benchmark=benchmark,
            )
        raise
    # Falling off the end of the loop with neither `done` nor `error` seen,
    # and no exception raised either, is case 3 above -- the generator
    # simply ends here too, exactly as silently as the dropped connection
    # that caused it.
    if not terminal_recorded:
        record_failed('upstream_interrupted', 'stream')


@router.post('/chat/stream')
def chat_stream(
    body: ChatRequest,
    background_tasks: BackgroundTasks,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(enforce_rate_limit),
    benchmark: BenchmarkMarker | None = Depends(benchmark_marker),
) -> StreamingResponse:
    """The streaming counterpart to POST /v1/chat above, for Weave-API's
    own UI: same request body (`ChatRequest`), same conversation
    resolution and same up-front user-message persistence (steps 1-3 of
    `chat()`'s own docstring, run here identically and just as
    synchronously -- a `ConversationNotFound`/`ConversationBotMismatch`/
    `RuntimeUnavailable`/`RuntimeRejected` all still become a normal
    404/409/502/passed-through-4xx HTTP response here, never an in-band SSE
    event, because every one of them is raised BEFORE this route returns
    its StreamingResponse -- i.e. before any byte of the `200 OK`/
    `text/event-stream` response is committed), but `text/event-stream`
    instead of one JSON object: every event runtime_client.chat_stream()
    yields (`trace`/`delta`/`sources`/`done`/`error`) is forwarded to this
    route's own caller, and the assistant's reply is persisted exactly
    once, at `done` -- see `_stream_and_persist` above for the full
    decision on why persistence and streaming interact that way, and for
    every way this can end WITHOUT persisting anything.

    The response also carries an `X-Conversation-Id` header (not part of
    contracts/internal-chat.md's own five event types, and not one of them
    either) -- the one piece of README's `/v1/chat` output contract
    (`{answer, sources, trace, conversation_id}`) that has nowhere else to
    go here: a caller starting a brand-new conversation (`conversation_id`
    omitted from the request body) has no other way to learn the id it was
    just assigned, needed to continue that same conversation on its next
    turn.
    """
    authorize_technical_bot(request, user, body.bot_id, body.collections)
    try:
        conversation = conversations_service.get_or_create_conversation(
            db, user=user, conversation_id=body.conversation_id, bot_id=body.bot_id,
            chat_channel=authenticated_by_session(request),
        )
        user_message = conversations_service.append_user_message_once(db, conversation, body.message)
    except conversations_service.ConversationNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except conversations_service.ConversationBotMismatch as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    history = conversations_service.build_history(conversation, exclude_message_id=user_message.id)

    # "Nur im Chat" spaces only for the browser chat session, never for an API token.
    runtime_user = runtime_client.runtime_user(user, chat_channel=authenticated_by_session(request))
    # Also covers the whole stream: `_stream_and_persist` touches the
    # session again only once `done` arrives.
    _release_db_connection(db)
    answer_id = uuid.uuid4()
    fallback_scope = answer_events.authorised_scope(user, body.collections)

    chat = telemetry.start_chat_span(answer_events.CHANNEL_CHAT_STREAM, answer_events.purpose(benchmark))
    with telemetry.activate(chat):
        try:
            events = runtime_client.chat_stream(
                bot_id=body.bot_id,
                message=body.message,
                history=history,
                user=runtime_user,
                collections=body.collections,
                llm_endpoint=body.llm_endpoint,
                continue_search=body.continue_search,
                benchmark=benchmark is not None,
            )
        except runtime_client.RuntimeUnavailable as exc:
            _record_failed(
                db, request, answer_id, answer_events.CHANNEL_CHAT_STREAM, body.bot_id, exc,
                fallback_scope=fallback_scope, benchmark=benchmark,
            )
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc),
                headers=_failure_headers(conversation, answer_id, exc),
            ) from exc
        except runtime_client.RuntimeRejected as exc:
            _record_failed(
                db, request, answer_id, answer_events.CHANNEL_CHAT_STREAM, body.bot_id, exc,
                fallback_scope=fallback_scope, benchmark=benchmark,
            )
            raise HTTPException(
                status_code=exc.status_code, detail=exc.detail or str(exc),
                headers=_failure_headers(conversation, answer_id, exc),
            ) from exc

    def abandoned() -> None:
        answer_events.record_in_background(
            answer_events.record_answer_cancelled,
            answer_id=answer_id,
            channel=answer_events.CHANNEL_CHAT_STREAM,
            bot_id=conversation.bot_id,
            duration_ms=answer_events.elapsed(request),
            stage='generation',
            fallback_scope=fallback_scope,
            benchmark=benchmark,
        )
        telemetry.end(chat, outcome='cancelled')

    response = answer_events.AnswerStreamingResponse(
        telemetry.traced(chat, _stream_and_persist(
            db, conversation, events, background_tasks, request=request, answer_id=answer_id,
            fallback_scope=fallback_scope, benchmark=benchmark,
        )),
        upstream=events,
        on_abandoned=abandoned,
        media_type='text/event-stream',
        background=background_tasks,
    )
    response.headers['X-Conversation-Id'] = str(conversation.id)
    return response
