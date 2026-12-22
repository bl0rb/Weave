"""Conversation-state helpers for POST /v1/chat (app/api/chat.py):
resolving/creating the Conversation a turn belongs to, persisting each side
of the turn, and building the `{role, content}` history Weave-Runtime's
chat contract expects (app/services/runtime_client.py's chat()).

Kept as a plain function module (not a class) over a caller-supplied
`Session` -- same shape as every other Weave service's thin service layer,
easy to call from a route handler or a test without any extra wiring.
"""

import uuid
from datetime import datetime, timezone

from sqlalchemy import select, update
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from app.core.config import settings
from app.models.models import Conversation, Message, MessageRole, User


class ConversationError(Exception):
    """Base class for get_or_create_conversation() failures."""


class ConversationNotFound(ConversationError):
    """No conversation exists with this id for THIS user -- covers both "no
    such id at all" and "that id belongs to a different user" identically,
    same 404-not-403 IDOR discipline as GET /v1/conversations/{id}
    (app/api/conversations.py): a caller must never be able to distinguish
    "no such conversation" from "that's someone else's conversation" by the
    response they get back."""


class ConversationBotMismatch(ConversationError):
    """The conversation exists and belongs to this caller, but was started
    against a different bot_id than the one this request names. Continuing
    it under a different bot would silently replay one bot's conversation
    history into another bot's context -- rejected as a conflict rather
    than silently ignored or silently switched."""

    def __init__(self, message: str, *, conversation_bot_id: str, requested_bot_id: str) -> None:
        super().__init__(message)
        self.conversation_bot_id = conversation_bot_id
        self.requested_bot_id = requested_bot_id


def _flush_turn(db: Session, conversation: Conversation) -> None:
    conversation_id = conversation.id
    try:
        db.flush()
    except StaleDataError as exc:
        db.rollback()
        raise ConversationNotFound(f'Conversation {conversation_id} not found') from exc


def get_or_create_conversation(
    db: Session,
    *,
    user: User,
    conversation_id: uuid.UUID | None,
    bot_id: str,
    chat_channel: bool,
) -> Conversation:
    """Resolve `conversation_id` (scoped to `user`, per the IDOR discipline
    above) if given, or start a fresh Conversation for `bot_id` otherwise.

    Raises `ConversationNotFound` / `ConversationBotMismatch` rather than
    ever returning None or a conversation that doesn't actually match this
    caller/bot -- app/api/chat.py maps those to 404/409 respectively.

    `chat_channel` is True for a turn from the Weave chat (browser session).
    Such a turn marks the thread as a chat thread for good; an API-token
    turn never sees a chat thread -- it is "not found".
    """
    if conversation_id is None:
        conversation = Conversation(user_id=user.id, bot_id=bot_id, chat_channel=chat_channel)
        db.add(conversation)
        db.flush()
        db.refresh(conversation)
        db.commit()
        return conversation

    conversation = db.scalar(
        select(Conversation).where(Conversation.id == conversation_id, Conversation.user_id == user.id)
    )
    if conversation is None or (conversation.chat_channel and not chat_channel):
        raise ConversationNotFound(f'Conversation {conversation_id} not found')
    if conversation.bot_id != bot_id:
        raise ConversationBotMismatch(
            f'Conversation {conversation_id} belongs to bot {conversation.bot_id!r}, not {bot_id!r}',
            conversation_bot_id=conversation.bot_id,
            requested_bot_id=bot_id,
        )
    if chat_channel and not conversation.chat_channel:
        conversation.chat_channel = True
        _flush_turn(db, conversation)
        db.commit()
    return conversation


def append_message(
    db: Session,
    conversation: Conversation,
    *,
    role: MessageRole,
    content: str,
    sources: list | dict | None = None,
    trace: dict | None = None,
    answer_id: uuid.UUID | None = None,
    benchmark_run_id: str | None = None,
    benchmark_query_id: str | None = None,
) -> Message:
    """Persist one turn (user or assistant) and commit immediately -- NOT
    batched with any later write in the same request. app/api/chat.py
    relies on this: the caller's own message must survive on disk even if
    the following Weave-Runtime call then fails (RuntimeUnavailable -> 502),
    so the turn can be retried without the caller having to re-type it.
    """
    message = Message(
        conversation_id=conversation.id,
        role=role,
        content=content,
        sources=sources,
        trace=trace,
        answer_id=answer_id,
        benchmark_run_id=benchmark_run_id,
        benchmark_query_id=benchmark_query_id,
    )
    db.add(message)

    # First user turn of a still-untitled conversation names it -- purely
    # cosmetic (GET /v1/conversations' history-sidebar list, see
    # app/api/conversations.py), never touched again afterwards so a later
    # turn can't overwrite a name the user has since seen and recognised
    # their conversation by.
    if role == MessageRole.USER and conversation.title is None:
        conversation.title = _title_from_first_message(content)
    # Every turn counts as activity: GET /v1/conversations lists by
    # updated_at, and `onupdate` alone only fires when this row itself
    # changes, which a new Message row does not do.
    conversation.updated_at = datetime.now(timezone.utc)
    db.add(conversation)

    _flush_turn(db, conversation)
    db.refresh(message)
    db.commit()
    return message


def append_user_message_once(db: Session, conversation: Conversation, content: str) -> Message:
    """The caller's message of a new turn, stored once. When the
    conversation's newest message is an unanswered user message with the
    same content, that message is the turn being retried -- the chat
    client re-sends a turn whose stream request failed with 5xx over
    POST /v1/chat (non-streaming fallback), and "retry" sends it again --
    so it is reused (and the conversation's
    activity time refreshed) instead of stored a second time. The same
    question after an answer, or a different one, is a new message.

    Two identical requests running at the same time can both reuse it and
    both get an answer; that stays possible."""
    last = db.scalar(
        select(Message).where(Message.conversation_id == conversation.id).order_by(Message.id.desc()).limit(1)
    )
    if last is None or last.role != MessageRole.USER or last.content != content:
        return append_message(db, conversation, role=MessageRole.USER, content=content)
    conversation.updated_at = datetime.now(timezone.utc)
    db.add(conversation)
    _flush_turn(db, conversation)
    db.commit()
    return last


_TITLE_MAX_LENGTH = 80
# Weave-Runtime's per-item history cap (its ChatRequest schema).
HISTORY_CONTENT_MAX_CHARS = 32_000


def _title_from_first_message(content: str) -> str:
    """First line, collapsed and capped -- good enough to recognise a
    conversation in a list without needing a dedicated summarisation call
    for what is ultimately just a label."""
    first_line = content.strip().splitlines()[0].strip() if content.strip() else ''
    if not first_line:
        return 'Neue Konversation'
    if len(first_line) <= _TITLE_MAX_LENGTH:
        return first_line
    return first_line[: _TITLE_MAX_LENGTH - 1].rstrip() + '…'


def replace_title(db: Session, conversation: Conversation, title: str) -> bool:
    normalized = ' '.join(title.strip().split())
    if not normalized:
        return False
    replaced = db.execute(
        update(Conversation).where(Conversation.id == conversation.id).values(title=normalized[:_TITLE_MAX_LENGTH])
    ).rowcount
    db.commit()
    return replaced > 0


# Weave-Runtime's NO_COLLECTION_SENTINEL: documents without a knowledge space.
_NO_SPACE = '__none__'


def _answer_spaces(message: Message, seen: set[str]) -> set[str]:
    """The spaces a stored answer may retell: all that Weave-Runtime put
    before the LLM (`trace.content_spaces`). An older answer has only its
    cited sources and the passages marked as used; without any it may still
    retell an earlier one and counts as resting on all spaces `seen` so far."""
    trace = message.trace if isinstance(message.trace, dict) else {}
    content_spaces = trace.get('content_spaces')
    if isinstance(content_spaces, list):
        return {str(slug) for slug in content_spaces}
    retrieval = trace.get('retrieval')
    hits = retrieval.get('hits') if isinstance(retrieval, dict) else None
    sources = message.sources if isinstance(message.sources, list) else []
    used = [hit for hit in hits if isinstance(hit, dict) and hit.get('used')] if isinstance(hits, list) else []
    return {str(item.get('collection') or _NO_SPACE) for item in [*sources, *used] if isinstance(item, dict)} or set(seen)


def build_history(
    conversation: Conversation,
    *,
    limit: int | None = None,
    exclude_message_id: int | None = None,
) -> list[dict]:
    """Return `conversation.messages` as the `[{role, content, collections?}]` shape
    Weave-Runtime's chat contract expects, oldest first, capped to the
    `limit` most recent turns (default `settings.history_max_messages`,
    resolved here rather than baked into the signature so a test's
    monkeypatched setting is honoured).

    `exclude_message_id` drops one message (by id) before the limit is
    applied. app/api/chat.py calls this AFTER persisting the turn's own
    user message (see append_message's docstring for why persistence
    happens that early) and passes that message's id here, so it reaches
    Weave-Runtime exactly once -- as the separate `message` argument to
    runtime_client.chat() -- never also duplicated as the newest entry of
    `history`.
    """
    if limit is None:
        limit = settings.history_max_messages

    # Which knowledge spaces each answer rests on, so Weave-Runtime shows it
    # only to an LLM that may see them (ADR 0011).
    spaces_by_message: dict[int, list[str]] = {}
    seen: set[str] = set()
    for message in conversation.messages:
        if message.role == MessageRole.ASSISTANT:
            spaces = _answer_spaces(message, seen)
            seen |= spaces
            spaces_by_message[message.id] = sorted(spaces)

    # conversation.messages is already ordered ASC by Message.id (see the
    # relationship's order_by in app/models/models.py) -- oldest first.
    messages = [m for m in conversation.messages if m.id != exclude_message_id]
    if limit <= 0:
        messages = []
    else:
        messages = messages[-limit:]
    # Weave-Runtime refuses history items over 32,000 characters; a long
    # stored answer must not break every later turn of its conversation.
    return [
        {
            'role': m.role.value, 'content': m.content[:HISTORY_CONTENT_MAX_CHARS],
            **({'collections': spaces_by_message[m.id]} if m.id in spaces_by_message else {}),
        }
        for m in messages
    ]
