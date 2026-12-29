"""LLM-provider abstraction for the chat pipeline (see README's "LLM-
Provider-Abstraktion", app/schemas/bot.py's ModelConfig).

Two providers implement the LLMProvider protocol below:

- FakeLLM (provider 'fake', settings.llm_provider's default and every bot
  YAML's ModelConfig.provider default): deterministic, dependency-free --
  no network call, no model, usable in tests and local dev exactly like
  Weave-Retrieval's FakeEmbeddingProvider/FakeReranker are for their own
  pipeline stages (app/services/embeddings.py, app/services/reranker.py in
  that service).
- OpenAICompatibleLLM (provider 'openai'): talks to any OpenAI-compatible
  `POST {base_url}/v1/chat/completions` endpoint over httpx, with the same
  "retry 429/5xx/transport failures, give up on the rest" split
  Weave-Retrieval's OpenAICompatibleProvider/HttpReranker use for their own
  outbound calls.

get_llm() is the seam a caller (the future chat pipeline, tests) is
expected to depend on -- mirrors those same modules' get_provider()/
get_reranker() factories: callers only ever hold an LLMProvider, never
import a concrete provider class themselves.

LLMError is the one exception OpenAICompatibleLLM raises for any provider
failure -- FakeLLM never raises at all, by construction (see its own
docstring). `transient` tells a caller whether retrying the SAME request
later might succeed (an exhausted-retries 429/5xx/transport failure) versus
never (a 4xx -- the request itself is the problem); `status_code` carries
the upstream HTTP status when one was actually received (None for a
network-level failure, where there is no status to report).

Streaming (see app/services/chat.py's `handle_chat_stream`): both providers
also implement `chat_stream(messages, model, temperature) -> Iterator[str]`,
yielding the answer as a sequence of text deltas whose concatenation is
byte-for-byte the same string `chat()` would have returned for the identical
call. `iter_chat_stream()` at the bottom of this module is the seam a caller
is actually expected to use instead of `provider.chat_stream(...)` directly
-- see its own docstring for why: it is what lets a caller treat literally
any LLMProvider-shaped object as streaming-capable, even one that only ever
implements the required `chat()` method, by falling back to that provider's
whole answer as a single delta.

Tool calling (app/services/
agents.py's `run_subagent`): both providers also implement `chat_with_tools(
messages, tools, model, temperature) -> LLMToolResult`, the one additional
method a bot needs for `bot.agent.enabled` (app/schemas/bot.py) -- a plain
`chat()`/`chat_stream()` call never offers `tools` at all, since every
non-agent bot's turn (the vast majority) has no use for them. `messages` may
now also contain an assistant-role message carrying its own `tool_calls`
list (the exact shape `LLMToolResult.tool_calls` is built from, echoed back
so a follow-up request can reference it) and `role: 'tool'` result messages
(`{'role': 'tool', 'tool_call_id': ..., 'content': ...}`) -- both are plain
OpenAI-compatible wire shapes, passed through unchanged by
OpenAICompatibleLLM, and simply additional dict keys FakeLLM's own message
handling has no reason to inspect (see `_last_user_message`, which already
only ever looks at `role`/`content`). `LLMToolResult.content` is `None`
exactly when `tool_calls` is a non-empty list (the model wants to call a
tool, not answer yet); otherwise `tool_calls` is `None` and `content` is the
model's own final text -- never both filled in at once, mirroring the OpenAI
wire contract's own `finish_reason in {'tool_calls', 'stop'}` split (see
`_parse_tool_response`'s own docstring for the exact parsing).
"""

import asyncio
import inspect
import json
import logging
import re
import threading
import time
from collections import deque
from collections.abc import Awaitable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Protocol, TypeVar

import httpx

from app.core.config import settings
from app.core.public_transport import pin_public_address
from app.core.stream_lines import iter_stream_lines

logger = logging.getLogger(__name__)

_T = TypeVar('_T')


@dataclass(frozen=True)
class LLMUsage:
    prompt_tokens: int
    completion_tokens: int


@dataclass(frozen=True)
class LLMResult:
    content: str
    model: str
    usage: LLMUsage | None = None


@dataclass
class LLMStreamResult:
    usage: LLMUsage | None = None
    model: str | None = None


class TurnUsage:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._running = 0
        self._unreported = 0
        self._input_tokens = 0
        self._output_tokens = 0

    def call_started(self) -> None:
        with self._lock:
            self._running += 1

    def call_finished(self, usage: LLMUsage | None) -> None:
        with self._lock:
            self._running -= 1
            if isinstance(usage, LLMUsage):
                self._input_tokens += usage.prompt_tokens
                self._output_tokens += usage.completion_tokens
            else:
                self._unreported += 1

    def mark_unreported(self) -> None:
        with self._lock:
            self._unreported += 1

    def totals(self) -> LLMUsage | None:
        with self._lock:
            if self._running or self._unreported:
                return None
            return LLMUsage(prompt_tokens=self._input_tokens, completion_tokens=self._output_tokens)


_TURN_USAGE: ContextVar[TurnUsage | None] = ContextVar('llm_turn_usage', default=None)


@contextmanager
def counting_turn_usage(usage: TurnUsage | None = None) -> Iterator[TurnUsage]:
    active = usage if usage is not None else TurnUsage()
    token = _TURN_USAGE.set(active)
    try:
        yield active
    finally:
        _TURN_USAGE.reset(token)


def current_turn_usage() -> TurnUsage | None:
    return _TURN_USAGE.get()


def mark_turn_usage_unreported() -> None:
    usage = _TURN_USAGE.get()
    if usage is not None:
        usage.mark_unreported()


_UNSENT_REQUEST_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


def _mark_retried_attempt_unreported(*, exc: httpx.HTTPError | None = None, status_code: int | None = None) -> None:
    if exc is not None and isinstance(exc, _UNSENT_REQUEST_ERRORS):
        return
    if status_code is not None and status_code < 500:
        return
    mark_turn_usage_unreported()


def _counted(call: Any) -> Any:
    usage = _TURN_USAGE.get()
    if usage is None:
        return call()
    usage.call_started()
    reported = None
    try:
        result = call()
        reported = getattr(result, 'usage', None)
    finally:
        usage.call_finished(reported)
    return result


def counted_chat(provider: 'LLMProvider', messages: list[dict[str, str]], **kwargs: Any) -> 'LLMResult':
    return _counted(lambda: provider.chat(messages, **kwargs))


def counted_chat_with_tools(provider: 'LLMProvider', messages: list[dict], **kwargs: Any) -> 'LLMToolResult':
    return _counted(lambda: provider.chat_with_tools(messages, **kwargs))


@dataclass(frozen=True)
class ToolCall:
    """One tool invocation the model asked for -- mirrors the OpenAI wire
    shape's `message.tool_calls[i]`, except `arguments` is already parsed
    JSON (a `dict`), not the raw JSON-encoded string the wire actually
    carries: every caller of this dataclass (app/services/agents.py's
    `run_subagent`) wants the parsed shape, and a response whose `arguments`
    string doesn't even parse as JSON is exactly the "invalid tool
    arguments" case that caller is expected to turn into a `role: 'tool'`
    error result -- see `_parse_tool_response`'s own docstring for where
    that parse failure is surfaced instead of silently swallowed here.
    `id` is the provider's own call id, echoed back verbatim in the
    matching `role: 'tool'` result message's `tool_call_id` (OpenAI's own
    contract for correlating a result to its call)."""

    id: str
    name: str
    arguments: dict


@dataclass(frozen=True)
class LLMToolResult:
    """`chat_with_tools()`'s own return shape -- see this module's docstring
    for the "never both filled in" contract between `content` and
    `tool_calls`."""

    content: str | None
    tool_calls: list[ToolCall] | None
    model: str
    usage: LLMUsage | None = None


class LLMError(Exception):
    """Raised for any OpenAICompatibleLLM failure: an unreachable endpoint, a
    non-2xx response that either exhausted its retries or wasn't retryable
    in the first place, or a response body that doesn't parse as expected.
    See this module's docstring for `transient`/`status_code`.
    """

    def __init__(self, message: str, *, transient: bool = False, status_code: int | None = None) -> None:
        super().__init__(message)
        self.transient = transient
        self.status_code = status_code


class LLMProvider(Protocol):
    """The seam get_llm() returns and every caller (the future chat
    pipeline, tests) depends on instead of a concrete provider class -- see
    this module's docstring."""

    def chat(
        self,
        messages: list[dict[str, str]],
        model: str | None = None,
        temperature: float | None = None,
    ) -> LLMResult: ...

    def chat_stream(
        self,
        messages: list[dict[str, str]],
        model: str | None = None,
        temperature: float | None = None,
    ) -> Iterator[str]: ...

    def chat_with_tools(
        self,
        messages: list[dict],
        tools: list[dict],
        model: str | None = None,
        temperature: float | None = None,
    ) -> LLMToolResult: ...


# --- FakeLLM ---------------------------------------------------------------

# A "context block" is any message with role 'system' whose content embeds
# one or more lines starting with `[source N]` (case-insensitive, N a
# positive integer) -- the convention a retrieval-aware caller is expected
# to use when it prepends retrieved chunks to the system prompt, one such
# marker line per chunk, before that chunk's own text. FakeLLM sums these
# markers across every system-role message in `messages` to get the total
# source count N, and appends ' [context:N]' to its reply whenever N > 0 --
# this lets a test assert "retrieval actually reached the LLM call, with
# exactly this many sources" without FakeLLM understanding anything about
# what a source's text actually says. A real provider (OpenAICompatibleLLM)
# never looks for this marker at all; it is purely a FakeLLM/test-and-dev
# convention.
_CONTEXT_ROLE = 'system'
_SOURCE_MARKER_RE = re.compile(r'^\[source\s+\d+\]', re.IGNORECASE | re.MULTILINE)

_FAKE_DEFAULT_MODEL = 'fake-chat'


def _count_context_sources(messages: list[dict[str, str]]) -> int:
    return sum(
        len(_SOURCE_MARKER_RE.findall(message.get('content') or ''))
        for message in messages
        if message.get('role') == _CONTEXT_ROLE
    )


_TEXT_DELTA_RE = re.compile(r'\S+\s*')


def iter_text_deltas(text: str) -> Iterator[str]:
    """Split `text` into a sequence of small chunks -- each a run of
    non-whitespace plus whatever whitespace immediately follows it -- whose
    concatenation, in order, reconstructs `text` exactly. This is FakeLLM's
    own `chat_stream` behaviour below, but it is deliberately a public,
    standalone function rather than a private method on that class: any
    plain string this pipeline needs to stream out as multiple normal
    'delta' events -- not only an LLM-generated answer, but also
    app/services/chat.py's own static guard/V1-unsupported-intent replies --
    goes through this exact same chunker, so a streamed turn never special-
    cases "this text came from an LLM" vs. "this text is fixed copy" in how
    it is broken into deltas. An empty `text` yields nothing at all (zero
    deltas, not one empty delta).
    """
    return (match.group() for match in _TEXT_DELTA_RE.finditer(text))


def _last_user_message(messages: list[dict[str, str]]) -> str:
    for message in reversed(messages):
        if message.get('role') == 'user':
            return message.get('content') or ''
    # No user-role entry at all is not expected in practice (a chat always
    # has at least one user turn) but is not this function's job to reject
    # -- an empty string just means there is nothing to echo back.
    return ''


class FakeLLM:
    """Deterministic, dependency-free LLMProvider: no network call, no
    model, no state. `chat()` always succeeds and never raises.

    The reply is `'[fake-llm] ' + <the last user-role message's content>`,
    optionally suffixed with `' [context:N]'` when a system-role context
    block carrying N `[source ...]` markers was present -- see this
    module's own comment above for that convention. Same input `messages`
    (and `model`) always produces the exact same LLMResult, every time, in
    this process or any other.

    `usage` is filled in deterministically too, purely by whitespace word
    count (`prompt_tokens` = total words across every message's content,
    `completion_tokens` = words in the reply) -- not real token counts, but
    stable and cheap enough to exercise callers that expect `usage` to be
    present, exactly like a real provider's would be.

    `temperature` is accepted (for LLMProvider conformance) and ignored --
    there is nothing stochastic here to temper.

    `chat_with_tools()` is what makes this provider usable for testing an
    agent-mode tool-calling loop (app/services/agents.py's `run_subagent`)
    with no network in the loop at all -- see `tool_responses`' own
    docstring below for exactly how a test scripts it. `supports_tools` is
    always `True` (app/schemas/bot.py's capability check treats every
    'fake'-provider bot as tool-capable unconditionally, see that module's
    own validator) -- kept as a plain instance attribute rather than a
    class constant purely so a hypothetical future test could still force
    it `False` to exercise the "provider declares no tool support" path
    without needing a second fake class.
    """

    def __init__(self, tool_responses: list['LLMToolResult'] | None = None) -> None:
        # A FIFO queue of scripted `chat_with_tools()` replies, one per
        # call, in order -- e.g. `FakeLLM(tool_responses=[LLMToolResult(
        # content=None, tool_calls=[ToolCall(...)]), LLMToolResult(
        # content='{"facts": [...]}', tool_calls=None)])` scripts a
        # "search once, then answer" loop deterministically. Exhausting the
        # queue (or never providing one at all) falls back to `chat()`'s
        # own ordinary deterministic reply, with `tool_calls=None` -- a
        # scriptless FakeLLM is still a well-behaved, tool-capable
        # provider, it just never itself asks to call one.
        self._tool_responses: deque[LLMToolResult] = deque(tool_responses or [])
        self.supports_tools = True

    def chat(
        self,
        messages: list[dict[str, str]],
        model: str | None = None,
        temperature: float | None = None,
    ) -> LLMResult:
        last_user = _last_user_message(messages)
        reply = f'[fake-llm] {last_user}'

        source_count = _count_context_sources(messages)
        if source_count:
            reply += f' [context:{source_count}]'

        prompt_tokens = sum(len((message.get('content') or '').split()) for message in messages)
        completion_tokens = len(reply.split())

        return LLMResult(
            content=reply,
            model=model or _FAKE_DEFAULT_MODEL,
            usage=LLMUsage(prompt_tokens=prompt_tokens, completion_tokens=completion_tokens),
        )

    def chat_stream(
        self,
        messages: list[dict[str, str]],
        model: str | None = None,
        temperature: float | None = None,
        *,
        result: LLMStreamResult | None = None,
    ) -> Iterator[str]:
        """The exact same deterministic reply `chat()` would return for this
        `messages`/`model`, split into several deltas via `iter_text_deltas`
        -- purely so a caller (and its own tests) can observe genuine
        multi-delta streaming without a real network stream anywhere in the
        loop. `''.join(FakeLLM().chat_stream(messages, model=model)) ==
        FakeLLM().chat(messages, model=model).content` always holds.
        """
        reply = self.chat(messages, model=model, temperature=temperature)
        if result is not None:
            result.usage = reply.usage
            result.model = reply.model
        yield from iter_text_deltas(reply.content)

    def chat_with_tools(
        self,
        messages: list[dict],
        tools: list[dict],
        model: str | None = None,
        temperature: float | None = None,
    ) -> LLMToolResult:
        """The next scripted `tool_responses` entry (see `__init__`'s own
        docstring), with `model` filled in to match this call regardless of
        what the script itself set it to (a test scripting a reply cares
        about `content`/`tool_calls`, never about echoing `model` back
        correctly) -- or, once the queue is empty, `chat()`'s own
        deterministic reply wrapped as a no-tool-calls `LLMToolResult`.
        `tools` is accepted (for LLMProvider conformance, and because a
        real caller always passes at least the `search_knowledge` schema)
        but otherwise ignored -- this provider's whole point is to let a
        test decide the tool-calling OUTCOME directly via `tool_responses`,
        never by having FakeLLM itself interpret a JSON-schema `tools` list.
        """
        if self._tool_responses:
            scripted = self._tool_responses.popleft()
            return LLMToolResult(
                content=scripted.content,
                tool_calls=scripted.tool_calls,
                model=model or _FAKE_DEFAULT_MODEL,
                usage=scripted.usage,
            )
        result = self.chat(messages, model=model, temperature=temperature)
        return LLMToolResult(content=result.content, tool_calls=None, model=result.model, usage=result.usage)


# --- OpenAICompatibleLLM ----------------------------------------------------

# "max 3" per the task spec: the request is attempted up to 3 times total
# (the initial attempt plus up to 2 retries), not 3 retries on top of the
# initial attempt. Same shape and same values as Weave-Retrieval's
# app/services/embeddings.py/app/services/reranker.py.
_DEFAULT_MAX_ATTEMPTS = 3
_RETRY_BACKOFF_SECONDS = (1.0, 2.0, 4.0)
_ERROR_CODE_RE = re.compile(r'[A-Za-z0-9_.-]{1,64}')


def _rejection(response: httpx.Response) -> str:
    try:
        error = json.loads(response.text)['error']
        codes = [error.get('code'), error.get('type')]
    except (ValueError, KeyError, TypeError, AttributeError):
        codes = []
    for code in codes:
        if isinstance(code, str) and _ERROR_CODE_RE.fullmatch(code):
            return f'{response.status_code} ({code})'
    return str(response.status_code)


def _backoff_seconds(attempt: int) -> float:
    index = min(attempt - 1, len(_RETRY_BACKOFF_SECONDS) - 1)
    return _RETRY_BACKOFF_SECONDS[max(index, 0)]


def _parse_chat_response(response: httpx.Response, *, fallback_model: str) -> LLMResult:
    """Extract an LLMResult from a 200 `/v1/chat/completions` response
    shaped like OpenAI's: `{"choices": [{"message": {"content": ...}}, ...],
    "model": ..., "usage": {"prompt_tokens": ..., "completion_tokens":
    ...}}`. `usage` is optional on the wire (some OpenAI-compatible servers
    omit it) and therefore optional on LLMResult too; `model` falls back to
    the model actually requested (`fallback_model`) when the response
    doesn't echo one back, same defensive shape-checking as
    Weave-Retrieval's _parse_embeddings_response/_parse_rerank_response for
    their own externally-controlled response bodies.
    """
    try:
        data = response.json()
    except ValueError as exc:
        raise LLMError('LLM response body is not valid JSON') from exc

    choices = data.get('choices') if isinstance(data, dict) else None
    if not isinstance(choices, list) or not choices:
        raise LLMError("LLM response is missing a non-empty 'choices' list")

    first_choice = choices[0]
    message = first_choice.get('message') if isinstance(first_choice, dict) else None
    content = message.get('content') if isinstance(message, dict) else None
    if not isinstance(content, str):
        raise LLMError('LLM response choice has no message.content string')

    usage = None
    usage_raw = data.get('usage') if isinstance(data, dict) else None
    if isinstance(usage_raw, dict):
        prompt_tokens = usage_raw.get('prompt_tokens')
        completion_tokens = usage_raw.get('completion_tokens')
        if isinstance(prompt_tokens, int) and isinstance(completion_tokens, int):
            usage = LLMUsage(prompt_tokens=prompt_tokens, completion_tokens=completion_tokens)

    model_name = data.get('model') if isinstance(data, dict) else None
    if not isinstance(model_name, str) or not model_name:
        model_name = fallback_model

    return LLMResult(content=content, model=model_name, usage=usage)


def _parse_tool_calls(raw_tool_calls: object) -> list[ToolCall] | None:
    """Parse `message.tool_calls` from an OpenAI-compatible response
    (`[{"id": ..., "type": "function", "function": {"name": ...,
    "arguments": "<JSON string>"}}, ...]`) into `ToolCall`s with already-
    parsed `arguments` dicts -- `None` when `raw_tool_calls` isn't a
    non-empty list at all (the ordinary "model answered with plain text"
    case). A `function.arguments` string that fails to parse as a JSON
    OBJECT becomes `ToolCall(arguments={'_raw': <the original string>})`
    rather than raising here -- exactly the "invalid tool arguments" shape
    `app/services/agents.py`'s own argument validator is already built to
    reject with a bounded, model-visible error, never an exception this
    module itself should raise for content the UPSTREAM PROVIDER sent, not
    this service's own request.
    """
    if not isinstance(raw_tool_calls, list) or not raw_tool_calls:
        return None
    calls: list[ToolCall] = []
    for index, raw_call in enumerate(raw_tool_calls):
        if not isinstance(raw_call, dict):
            continue
        call_id = raw_call.get('id') or f'call_{index}'
        function = raw_call.get('function') if isinstance(raw_call.get('function'), dict) else {}
        name = function.get('name') or ''
        raw_arguments = function.get('arguments')
        arguments: dict
        if isinstance(raw_arguments, str):
            try:
                parsed = json.loads(raw_arguments)
                arguments = parsed if isinstance(parsed, dict) else {'_raw': raw_arguments}
            except ValueError:
                arguments = {'_raw': raw_arguments}
        elif isinstance(raw_arguments, dict):
            arguments = raw_arguments
        else:
            arguments = {}
        calls.append(ToolCall(id=str(call_id), name=name, arguments=arguments))
    return calls or None


def _parse_tool_response(response: httpx.Response, *, fallback_model: str) -> LLMToolResult:
    """`_parse_chat_response`'s tool-calling counterpart: same response
    shape and same defensive parsing, except `message.content` may now
    legitimately be `None`/absent (the model asked to call a tool instead
    of answering, `finish_reason == 'tool_calls'`) -- see this module's own
    docstring for the "never both filled in" contract this enforces:
    `tool_calls` wins whenever the response carries a non-empty one,
    `content` (falling back to `''` when the provider omitted it
    entirely, same permissiveness `_parse_chat_response` already has to
    have for a bare-content response) otherwise.
    """
    try:
        data = response.json()
    except ValueError as exc:
        raise LLMError('LLM response body is not valid JSON') from exc

    choices = data.get('choices') if isinstance(data, dict) else None
    if not isinstance(choices, list) or not choices:
        raise LLMError("LLM response is missing a non-empty 'choices' list")

    first_choice = choices[0]
    message = first_choice.get('message') if isinstance(first_choice, dict) else None
    if not isinstance(message, dict):
        raise LLMError('LLM response choice has no message object')

    tool_calls = _parse_tool_calls(message.get('tool_calls'))
    content = message.get('content')
    if not isinstance(content, str):
        content = None

    if tool_calls is None and content is None:
        raise LLMError('LLM response message has neither content nor tool_calls')

    usage = None
    usage_raw = data.get('usage') if isinstance(data, dict) else None
    if isinstance(usage_raw, dict):
        prompt_tokens = usage_raw.get('prompt_tokens')
        completion_tokens = usage_raw.get('completion_tokens')
        if isinstance(prompt_tokens, int) and isinstance(completion_tokens, int):
            usage = LLMUsage(prompt_tokens=prompt_tokens, completion_tokens=completion_tokens)

    model_name = data.get('model') if isinstance(data, dict) else None
    if not isinstance(model_name, str) or not model_name:
        model_name = fallback_model

    return LLMToolResult(
        content=None if tool_calls is not None else (content or ''),
        tool_calls=tool_calls,
        model=model_name,
        usage=usage,
    )


def _usage_from(raw: object) -> LLMUsage | None:
    if not isinstance(raw, dict):
        return None
    prompt_tokens = raw.get('prompt_tokens')
    completion_tokens = raw.get('completion_tokens')
    if isinstance(prompt_tokens, int) and isinstance(completion_tokens, int):
        return LLMUsage(prompt_tokens=prompt_tokens, completion_tokens=completion_tokens)
    return None


def _iter_sse_deltas(
    response: httpx.Response,
    *,
    url: str,
    cancel: threading.Event | None = None,
    result: LLMStreamResult | None = None,
    read_usage: bool = False,
) -> Iterator[str]:
    """Parse `response` (already confirmed `status_code == 200`, still open
    for streaming reads) as an OpenAI-compatible `/v1/chat/completions` SSE
    stream: each event is one line `'data: <json>'`; blank lines and any
    other SSE fields (e.g. `'event: ...'`) are silently ignored -- an
    OpenAI-compatible server never sends them, but a conforming SSE consumer
    tolerates them anyway. Each parsed JSON object's
    `choices[0].delta.content` is yielded whenever it is present and a
    non-empty string; the literal line `'data: [DONE]'` ends the stream (the
    generator simply returns, it does not raise) -- the same terminal
    marker every OpenAI-compatible streaming endpoint sends, per that API's
    own convention.

    Raises LLMError for an error the provider reports inside the stream, and
    for a data line that isn't valid JSON -- there is no
    retry-worthy classification for a malformed body, exactly like
    `_parse_chat_response`'s identical JSON failure above; any other
    exception (in practice, an httpx transport error while reading the next
    line) propagates unchanged, for `OpenAICompatibleLLM.chat_stream` itself
    to classify.

    `cancel` (optional) is checked on every raw line, including the ones
    that carry no content (reasoning deltas, role-only deltas, comments):
    once set, the generator ends, also while the model is still "thinking".
    """
    for raw_line in iter_stream_lines(response):
        if cancel is not None and cancel.is_set():
            return
        line = raw_line.strip()
        if not line or not line.startswith('data:'):
            continue
        data = line[len('data:'):].strip()
        if data == '[DONE]':
            return
        try:
            event = json.loads(data)
        except ValueError as exc:
            raise LLMError(f'LLM stream from {url!r} sent a non-JSON data line') from exc

        if isinstance(event, dict) and (event.get('error') or event.get('object') == 'error'):
            raise LLMError(f'LLM stream from {url!r} reported an error', transient=True)

        if result is not None and isinstance(event, dict):
            reported_model = event.get('model')
            if isinstance(reported_model, str) and reported_model:
                result.model = reported_model
            reported_usage = _usage_from(event.get('usage')) if read_usage else None
            if reported_usage is not None:
                result.usage = reported_usage

        choices = event.get('choices') if isinstance(event, dict) else None
        if not isinstance(choices, list) or not choices:
            continue
        first_choice = choices[0]
        delta = first_choice.get('delta') if isinstance(first_choice, dict) else None
        content = delta.get('content') if isinstance(delta, dict) else None
        if isinstance(content, str) and content:
            yield content


def _pause(seconds: float, cancel: threading.Event | None) -> None:
    """A retry backoff that a cancel cuts short (the next attempt then
    sees the Event and stops)."""
    if cancel is None:
        time.sleep(seconds)
    else:
        cancel.wait(seconds)


def _accepts(stream, name: str) -> bool:
    try:
        return name in inspect.signature(stream).parameters
    except (TypeError, ValueError):
        return False


def _chat_completions_url(base_url: str) -> str:
    """Accept a provider root as well as the common base ending in /v1."""
    normalized = base_url.rstrip('/')
    return f'{normalized}/chat/completions' if normalized.endswith('/v1') else f'{normalized}/v1/chat/completions'


_streams_without_options: set[tuple[str, str]] = set()


# httpx limits each single read only: an endpoint that trickles or never ends
# its answer would hold a turn's thread, or fill the memory.
_OWNER_STREAM_SECONDS = 600.0
_OWNER_MAX_BYTES = 8 * 1024 * 1024
# A stream carries one JSON object per token, reasoning included.
_OWNER_STREAM_MAX_BYTES = 64 * 1024 * 1024
_CANCEL_CHECK_SECONDS = 0.1


class _TurnCancelled(Exception):
    pass


class _BoundedStream(httpx.SyncByteStream):
    """Raises `LLMError` itself, not an httpx error: asking again would only
    run into the same limit, on the owner's bill."""

    def __init__(self, transport: '_OwnerEndpointTransport', inner: httpx.AsyncByteStream, deadline: float) -> None:
        self._transport = transport
        self._inner = inner
        self._deadline = deadline

    def __iter__(self) -> Iterator[bytes]:
        size = 0
        chunks = aiter(self._inner)
        while (chunk := self._transport.run(anext(chunks, None), self._deadline)) is not None:
            size += len(chunk)
            if size > self._transport.max_bytes:
                raise LLMError('the answer of the LLM is too large', transient=False)
            yield chunk

    def close(self) -> None:
        self._transport.finish(self._inner.aclose())


class _OwnerEndpointTransport(httpx.BaseTransport):
    """For an address a knowledge space's owner entered: public only, and the
    answer has an end (`seconds`) and a size limit."""

    def __init__(
        self, *, open_seconds: float, seconds: float, max_bytes: int, cancel: threading.Event | None = None,
    ) -> None:
        self.max_bytes = max_bytes
        self._open_seconds = open_seconds
        self._seconds = seconds
        self._cancel = cancel
        self._inner = httpx.AsyncHTTPTransport()
        self._connection: Any = None
        self._loop = asyncio.new_event_loop()

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        started = time.monotonic()
        # Uncompressed, or the size limit would not bound what is unpacked.
        request.headers['Accept-Encoding'] = 'identity'
        response = self.run(self._open(request), started + self._open_seconds, transient=True)
        if response.headers.get('Content-Encoding', 'identity').lower() != 'identity':
            self.finish(response.aclose())
            raise LLMError('the LLM answered compressed, which was not asked for', transient=False)
        response.stream = _BoundedStream(self, response.stream, started + self._seconds)
        return response

    async def _open(self, request: httpx.Request) -> httpx.Response:
        await asyncio.to_thread(pin_public_address, request)
        request.extensions = {**request.extensions, 'trace': self._keep_connection}
        return await self._inner.handle_async_request(request)

    async def _keep_connection(self, event: str, info: dict[str, Any]) -> None:
        if event == 'connection.connect_tcp.complete':
            self._connection = info['return_value']

    def run(self, step: Awaitable[_T], deadline: float, *, transient: bool = False) -> _T:
        return self._loop.run_until_complete(self._bounded(step, deadline, transient))

    async def _bounded(self, step: Awaitable[_T], deadline: float, transient: bool) -> _T:
        task = asyncio.ensure_future(step)
        try:
            while not task.done():
                if self._cancel is not None and self._cancel.is_set():
                    raise _TurnCancelled
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise LLMError('the answer of the LLM took too long', transient=transient)
                await asyncio.wait({task}, timeout=min(remaining, _CANCEL_CHECK_SECONDS))
            return task.result()
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    def finish(self, step: Awaitable[None]) -> None:
        self._loop.run_until_complete(step)

    def close(self) -> None:
        try:
            self.finish(self._inner.aclose())
            if self._connection is not None:
                self.finish(self._connection.aclose())
            self.finish(self._loop.shutdown_asyncgens())
        finally:
            self._loop.close()


class OpenAICompatibleLLM:
    """LLMProvider for any OpenAI-compatible `/v1/chat/completions`
    endpoint.

    chat() POSTs `{"model": ..., "messages": [...], "temperature": ...}`
    (temperature omitted entirely when None, so a server-side default
    applies rather than an explicit `null`) to
    `{base_url}/v1/chat/completions` with `Authorization: Bearer {api_key}`.

    Retry policy per request: a 429, a 5xx, or a transport-level failure
    (connection refused, timeout, ...) is retried with backoff up to
    `max_attempts` times total, raising LLMError(transient=True) if every
    attempt fails; any other 4xx (bad request, bad API key, unknown model,
    ...) raises LLMError(transient=False) immediately -- retrying it
    changes nothing. Identical policy to Weave-Retrieval's
    OpenAICompatibleProvider/HttpReranker.
    """

    def __init__(
        self,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
        timeout: float | None = None,
        max_attempts: int = _DEFAULT_MAX_ATTEMPTS,
        public_only: bool = False,
    ) -> None:
        # The address was entered by a knowledge space's owner, not an admin:
        # see app/core/public_transport.py.
        self._public_only = public_only
        resolved_base_url = base_url if base_url is not None else settings.llm_base_url
        self._base_url = resolved_base_url.rstrip('/')
        self._api_key = api_key if api_key is not None else settings.llm_api_key
        self._default_model = model if model is not None else settings.llm_default_model
        self._timeout = timeout if timeout is not None else settings.llm_timeout_seconds
        self._max_attempts = max(1, max_attempts)

    def with_limits(self, timeout: float, max_attempts: int) -> 'OpenAICompatibleLLM':
        """A copy for one short side call (the follow-up rewrite): same
        endpoint, key and model, at most `timeout` seconds per request and
        at most `max_attempts` attempts. Never loosens this instance's own
        budget; this instance is left unchanged."""
        return OpenAICompatibleLLM(
            base_url=self._base_url, api_key=self._api_key, model=self._default_model,
            timeout=min(self._timeout, timeout), max_attempts=min(self._max_attempts, max_attempts),
            public_only=self._public_only,
        )

    def _post(self, url: str, headers: dict[str, str], payload: dict) -> httpx.Response:
        if not self._public_only:
            return httpx.post(url, headers=headers, json=payload, timeout=self._timeout)
        transport = _OwnerEndpointTransport(
            open_seconds=self._timeout, seconds=self._timeout, max_bytes=_OWNER_MAX_BYTES,
        )
        with httpx.Client(transport=transport, timeout=self._timeout) as client:
            return client.post(url, headers=headers, json=payload)

    @contextmanager
    def _stream(
        self, url: str, headers: dict[str, str], payload: dict, cancel: threading.Event | None,
    ) -> Iterator[httpx.Response]:
        if not self._public_only:
            with httpx.stream('POST', url, headers=headers, json=payload, timeout=self._timeout) as response:
                yield response
            return
        transport = _OwnerEndpointTransport(
            open_seconds=self._timeout, seconds=max(self._timeout, _OWNER_STREAM_SECONDS),
            max_bytes=_OWNER_STREAM_MAX_BYTES, cancel=cancel,
        )
        with httpx.Client(transport=transport, timeout=self._timeout) as client:
            with client.stream('POST', url, headers=headers, json=payload) as response:
                yield response

    def chat(
        self,
        messages: list[dict[str, str]],
        model: str | None = None,
        temperature: float | None = None,
    ) -> LLMResult:
        url = _chat_completions_url(self._base_url)
        headers = {'Authorization': f'Bearer {self._api_key}', 'Content-Type': 'application/json'}
        resolved_model = model or self._default_model
        payload: dict = {'model': resolved_model, 'messages': messages}
        if temperature is not None:
            payload['temperature'] = temperature

        for attempt in range(1, self._max_attempts + 1):
            try:
                response = self._post(url, headers, payload)
            except httpx.HTTPError as exc:
                if attempt >= self._max_attempts:
                    raise LLMError(
                        f'LLM request to {url!r} failed after {attempt} attempt(s): {exc}',
                        transient=True,
                    ) from exc
                logger.warning('LLM request to %r failed (attempt %d/%d): %s', url, attempt, self._max_attempts, exc)
                _mark_retried_attempt_unreported(exc=exc)
                time.sleep(_backoff_seconds(attempt))
                continue

            if response.status_code == 200:
                return _parse_chat_response(response, fallback_model=resolved_model)

            if response.status_code == 429 or response.status_code >= 500:
                if attempt >= self._max_attempts:
                    raise LLMError(
                        f'LLM request to {url!r} returned HTTP {response.status_code} after {attempt} attempt(s)',
                        transient=True,
                        status_code=response.status_code,
                    )
                logger.warning(
                    'LLM request to %r returned HTTP %d (attempt %d/%d); retrying',
                    url, response.status_code, attempt, self._max_attempts,
                )
                _mark_retried_attempt_unreported(status_code=response.status_code)
                time.sleep(_backoff_seconds(attempt))
                continue

            # Any other 4xx (400 bad request, 401/403 bad key, 404 unknown
            # model, ...) is not retryable -- retrying an unchanged request
            # against an unchanged endpoint would only get the same 4xx back.
            raise LLMError(
                f'LLM request to {url!r} returned HTTP {_rejection(response)}',
                transient=False,
                status_code=response.status_code,
            )

        # Unreachable -- the loop above always returns or raises on its
        # final iteration (attempt == self._max_attempts). Kept as a
        # defensive backstop rather than trusting that invariant silently.
        raise LLMError(f'LLM request to {url!r} did not complete', transient=True)

    def chat_with_tools(
        self,
        messages: list[dict],
        tools: list[dict],
        model: str | None = None,
        temperature: float | None = None,
    ) -> LLMToolResult:
        """`chat()`'s tool-calling counterpart: identical request/retry
        shape, plus `"tools": tools` and `"tool_choice": "auto"` in the
        payload when `tools` is non-empty. An empty `tools` list is omitted
        entirely (mirroring how `temperature` is only sent when not None)
        rather than sent as `"tools": []"` -- real OpenAI-compatible
        endpoints commonly reject an empty `tools` array with a 400 when
        `tool_choice` is also set, and `app/services/agents.py`'s own
        budget-exhausted final-answer call passes `tools=[]` to mean "no
        more tool calls, answer now", which must not fail against a real
        provider. `_parse_tool_response` (instead of `_parse_chat_response`)
        reads the result back either way. See that function's own
        docstring for exactly how `message.tool_calls` vs `message.content`
        is resolved.
        """
        url = _chat_completions_url(self._base_url)
        headers = {'Authorization': f'Bearer {self._api_key}', 'Content-Type': 'application/json'}
        resolved_model = model or self._default_model
        payload: dict = {'model': resolved_model, 'messages': messages}
        if tools:
            payload['tools'] = tools
            payload['tool_choice'] = 'auto'
        if temperature is not None:
            payload['temperature'] = temperature

        for attempt in range(1, self._max_attempts + 1):
            try:
                response = self._post(url, headers, payload)
            except httpx.HTTPError as exc:
                if attempt >= self._max_attempts:
                    raise LLMError(
                        f'LLM tool-call request to {url!r} failed after {attempt} attempt(s): {exc}',
                        transient=True,
                    ) from exc
                logger.warning(
                    'LLM tool-call request to %r failed (attempt %d/%d): %s', url, attempt, self._max_attempts, exc
                )
                _mark_retried_attempt_unreported(exc=exc)
                time.sleep(_backoff_seconds(attempt))
                continue

            if response.status_code == 200:
                return _parse_tool_response(response, fallback_model=resolved_model)

            if response.status_code == 429 or response.status_code >= 500:
                if attempt >= self._max_attempts:
                    raise LLMError(
                        f'LLM tool-call request to {url!r} returned HTTP {response.status_code} '
                        f'after {attempt} attempt(s)',
                        transient=True,
                        status_code=response.status_code,
                    )
                logger.warning(
                    'LLM tool-call request to %r returned HTTP %d (attempt %d/%d); retrying',
                    url, response.status_code, attempt, self._max_attempts,
                )
                _mark_retried_attempt_unreported(status_code=response.status_code)
                time.sleep(_backoff_seconds(attempt))
                continue

            raise LLMError(
                f'LLM tool-call request to {url!r} returned HTTP {_rejection(response)}',
                transient=False,
                status_code=response.status_code,
            )

        raise LLMError(f'LLM tool-call request to {url!r} did not complete', transient=True)

    def chat_stream(
        self,
        messages: list[dict[str, str]],
        model: str | None = None,
        temperature: float | None = None,
        *,
        cancel: threading.Event | None = None,
        result: LLMStreamResult | None = None,
    ) -> Iterator[str]:
        """`chat()`'s streaming counterpart: the identical request, plus
        `"stream": true`, read incrementally via `_iter_sse_deltas` instead
        of parsed as one JSON body. Same retry policy as `chat()` for
        everything up to and including the response headers (a 429/5xx/
        transport failure retries with backoff up to `max_attempts` times) -- with one
        necessary addition `chat()` has no equivalent of: once at least one
        delta has already been handed to THIS method's own caller for the
        current attempt, a failure while reading the rest of that same
        stream (a transport error mid-read) is never retried either, even
        if it would otherwise qualify -- retrying from scratch at that point
        would silently restart the answer on top of text the caller already
        received, corrupting the transcript instead of merely delaying it.
        That case raises LLMError(transient=True) immediately instead; see
        app/services/chat.py's `_stream_prepared_turn` for how a caller
        turns this into a single terminal `{"type": "error"}` SSE event.

        `cancel` (optional, the turn's cancel Event): checked before every
        attempt, during the retry pause and on every SSE line read; once
        set, the stream ends without an error and the HTTP response is
        closed (see `iter_chat_stream`).
        """
        url = _chat_completions_url(self._base_url)
        headers = {'Authorization': f'Bearer {self._api_key}', 'Content-Type': 'application/json'}
        resolved_model = model or self._default_model
        payload: dict = {'model': resolved_model, 'messages': messages, 'stream': True}
        endpoint = (url, resolved_model)
        read_usage = settings.llm_stream_include_usage and endpoint not in _streams_without_options
        options_rejected = False
        if read_usage:
            payload['stream_options'] = {'include_usage': True}
        if temperature is not None:
            payload['temperature'] = temperature

        attempt = 1
        while attempt <= self._max_attempts:
            if cancel is not None and cancel.is_set():
                return
            started = False
            try:
                with self._stream(url, headers, payload, cancel) as response:
                    if response.status_code == 200:
                        if options_rejected and endpoint not in _streams_without_options:
                            _streams_without_options.add(endpoint)
                            logger.warning(
                                'LLM endpoint %r rejects stream_options for model %r; '
                                'its streamed answers report no token usage',
                                url, resolved_model,
                            )
                        for delta in _iter_sse_deltas(
                            response, url=url, cancel=cancel, result=result, read_usage=read_usage,
                        ):
                            started = True
                            yield delta
                        return

                    response.read()
                    if response.status_code == 429 or response.status_code >= 500:
                        if attempt >= self._max_attempts:
                            raise LLMError(
                                f'LLM streaming request to {url!r} returned HTTP {response.status_code} '
                                f'after {attempt} attempt(s)',
                                transient=True,
                                status_code=response.status_code,
                            )
                        logger.warning(
                            'LLM streaming request to %r returned HTTP %d (attempt %d/%d); retrying',
                            url, response.status_code, attempt, self._max_attempts,
                        )
                        _mark_retried_attempt_unreported(status_code=response.status_code)
                        _pause(_backoff_seconds(attempt), cancel)
                        attempt += 1
                        continue

                    if response.status_code in (400, 422) and 'stream_options' in payload:
                        del payload['stream_options']
                        read_usage = False
                        options_rejected = True
                        continue

                    # Any other 4xx -- not retryable, same reasoning as chat().
                    raise LLMError(
                        f'LLM streaming request to {url!r} returned HTTP {_rejection(response)}',
                        transient=False,
                        status_code=response.status_code,
                    )
            except _TurnCancelled:
                return
            except httpx.HTTPError as exc:
                if started:
                    raise LLMError(f'LLM stream from {url!r} was interrupted: {exc}', transient=True) from exc
                if attempt >= self._max_attempts:
                    raise LLMError(
                        f'LLM streaming request to {url!r} failed after {attempt} attempt(s): {exc}',
                        transient=True,
                    ) from exc
                logger.warning(
                    'LLM streaming request to %r failed (attempt %d/%d): %s',
                    url, attempt, self._max_attempts, exc,
                )
                _mark_retried_attempt_unreported(exc=exc)
                _pause(_backoff_seconds(attempt), cancel)
                attempt += 1
                continue

        # Unreachable -- see the identical backstop at the end of chat().
        raise LLMError(f'LLM streaming request to {url!r} did not complete', transient=True)


def get_llm(provider_name: str | None = None) -> LLMProvider:
    """Instantiate the LLMProvider named by `provider_name` -- normally a
    specific bot's own `BotConfig.model.provider` (app/schemas/bot.py) --
    falling back to `settings.llm_provider` when `provider_name` is falsy
    (None or ''). A bot YAML with no `model.provider` key already resolves
    through ModelConfig's own 'fake' default before this function ever sees
    it; the fallback here matters for a programmatic caller that has no
    BotConfig at hand and passes None directly.

    'fake' -> FakeLLM(), always available, no configuration required.
    'openai' -> OpenAICompatibleLLM(), reads settings.llm_base_url/
    llm_api_key/llm_default_model/llm_timeout_seconds.
    Anything else raises ValueError -- fail fast rather than silently
    falling back to a provider nobody asked for (same discipline as
    Weave-Retrieval's app/services/embeddings.py:get_provider()/
    app/services/reranker.py:get_reranker()).
    """
    resolved = (provider_name or settings.llm_provider).strip().lower()
    if resolved == 'fake':
        return FakeLLM()
    if resolved == 'openai':
        return OpenAICompatibleLLM()
    raise ValueError(f"unknown LLM provider {resolved!r} (expected 'fake' or 'openai')")


def iter_chat_stream(
    provider: LLMProvider,
    messages: list[dict[str, str]],
    model: str | None = None,
    temperature: float | None = None,
    *,
    cancel: threading.Event | None = None,
    result: LLMStreamResult | None = None,
) -> Iterator[str]:
    """The seam app/services/chat.py's `handle_chat_stream` actually calls
    for every streaming turn, instead of `provider.chat_stream(...)`
    directly -- this is what lets that pipeline treat ANY LLMProvider as
    streaming-capable, including a hypothetical one that implements only the
    required `chat()` method. `LLMProvider` is a plain `Protocol` (see this
    module's docstring), never enforced at runtime the way an ABC would be,
    so `chat_stream` being part of its declared shape does not by itself
    guarantee every object handed in here actually has one.

    A provider with no `chat_stream` of its own falls back to its complete
    `chat()` answer, yielded as a single delta -- exactly the "Provider ohne
    Streaming-Faehigkeit" fallback the streaming pipeline needs so IT never
    has to special-case a non-streaming provider itself; the caller can
    always just iterate this function's return value. FakeLLM and
    OpenAICompatibleLLM -- every provider this module actually ships -- both
    implement real, multi-delta `chat_stream`, so this fallback is never
    exercised by either of them in practice; it exists so `LLMProvider` can
    keep growing without forcing a simultaneous update to every provider
    that already implements it.

    `cancel` (optional): the turn's cancel Event, set once the client is
    gone. Checked before the request and before handing on each delta; once
    set, this generator ends and closes the provider's own stream right away
    (for OpenAICompatibleLLM that leaves its `httpx.stream` block, which
    closes the HTTP response), instead of reading the rest of an answer
    nobody receives. A provider whose `chat_stream` takes `cancel` gets the
    Event as well and checks it on every line it reads and before a retry;
    any other provider can only be stopped between two content deltas.
    """
    if cancel is not None and cancel.is_set():
        return
    outcome = result if result is not None else LLMStreamResult()
    usage = _TURN_USAGE.get()
    if usage is not None:
        usage.call_started()
    completed = False
    try:
        stream = getattr(provider, 'chat_stream', None)
        if stream is None:
            reply = provider.chat(messages, model=model, temperature=temperature)
            outcome.usage = getattr(reply, 'usage', None)
            outcome.model = getattr(reply, 'model', None)
            completed = True
            yield reply.content
            return
        # A provider that can watch the Event itself (OpenAICompatibleLLM) also
        # stops while no content arrives yet: reasoning deltas, retry pauses.
        extra: dict[str, Any] = {'cancel': cancel} if cancel is not None and _accepts(stream, 'cancel') else {}
        if _accepts(stream, 'result'):
            extra['result'] = outcome
        inner = stream(messages, model=model, temperature=temperature, **extra)
        try:
            for delta in inner:
                if cancel is not None and cancel.is_set():
                    return
                yield delta
            completed = not (cancel is not None and cancel.is_set())
        finally:
            close = getattr(inner, 'close', None)
            if close is not None:
                close()
    finally:
        if usage is not None:
            usage.call_finished(outcome.usage if completed else None)
