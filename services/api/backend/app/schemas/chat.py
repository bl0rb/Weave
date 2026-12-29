import uuid

from pydantic import BaseModel, Field

from app.core.config import settings
from app.schemas.search import SearchText


class ChatRequest(BaseModel):
    """POST /v1/chat body. `bot_id` is opaque (Weave-Runtime owns bot
    configuration, see app/models/models.py's Conversation docstring) --
    an unknown one surfaces as a 404 once runtime_client.chat() is actually
    called, not validated here. `conversation_id` omitted (or null) starts
    a fresh conversation; given, it must resolve to one of THIS caller's
    own conversations against THIS SAME bot_id (see
    app/services/conversations.py's get_or_create_conversation)."""

    # Bounded like `conversations.bot_id` (VARCHAR(255)): a longer id would
    # otherwise only fail at the conversation INSERT, as a 500 on PostgreSQL.
    bot_id: SearchText = Field(min_length=1, max_length=255)
    message: SearchText = Field(min_length=1, max_length=settings.chat_message_max_length)
    conversation_id: uuid.UUID | None = None
    # Per-request Collections FILTER, never a grant -- field-for-field
    # Weave-Runtime's own `ChatRequest.collections` (that service's
    # app/schemas/chat.py), forwarded verbatim by runtime_client.chat()/
    # chat_stream() (see those functions' own docstrings). `None` (the
    # default) means "no filter": today's behaviour, byte-for-byte
    # unchanged -- omitted entirely from the outgoing Weave-Runtime request
    # rather than sent as an explicit `null`. This is ALWAYS just a further
    # restriction on top of this caller's own read-authority (bot's
    # configured collections ∩ the caller's team-readable collections,
    # resolved entirely on Weave-Runtime's side) -- it can never widen that
    # scope, and naming a slug outside it is silently dropped there, never
    # surfaced as an error here. Deliberately NOT threaded through
    # app/api/openai_compat.py's OpenAI-compatible shim -- see that
    # module's own comment on `chat_completions` for why.
    collections: list[str] | None = None
    # The user's LLM endpoint choice for this turn (Weave-Runtime's
    # `ChatRequest.llm_endpoint`), forwarded only when set; Runtime checks
    # it against the bot's offered endpoints.
    llm_endpoint: str | None = Field(default=None, max_length=36)
    # "Weitersuchen" (Weave-Runtime's `ChatRequest.continue_search`): this
    # turn re-asks one open question of the previous answer and must not be
    # narrowed again (no memory focus, no clarifying question). Forwarded
    # only when true; it can never widen the caller's read-authority.
    continue_search: bool = False


class ChatResponse(BaseModel):
    """README's Output contract: `{ answer, sources[], trace,
    conversation_id }` -- `created_at` is left off here since the assistant
    Message row already carries its own (see MessageResponse in
    app/schemas/conversations.py for a caller that wants it, via
    GET /v1/conversations/{id})."""

    conversation_id: uuid.UUID
    # Id of the persisted assistant Message -- the handle for
    # PUT/DELETE /v1/messages/{message_id}/feedback (app/api/feedback.py).
    message_id: int | None = None
    answer_id: uuid.UUID | None = None
    answer: str
    sources: list | dict | None = None
    trace: dict | None = None
    # Answer metadata: the distinct notices of its sources' knowledge spaces
    # (app/services/notices.py), e.g. "Nur intern"; [] when none is flagged.
    notices: list[str] = Field(default_factory=list)
    # The knowledge spaces the answer draws on, in order of first appearance
    # (app/services/notices.py's answer_knowledge_spaces): which `[N]`
    # citations come from which space, so a client can colour them.
    knowledge_spaces: list[dict] = Field(default_factory=list)
