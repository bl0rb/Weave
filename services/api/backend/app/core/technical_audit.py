"""One audit line per request of an authenticated technical identity,
whatever came of it (200, 403, 429, 5xx, a stream that broke off):

    gateway call: kind=technical caller=<identity id> route=<METHOD template>
    bot=<repr> collections=<repr> status=<code> request_id=<X-Request-Id>

A technical identity has no person who would notice misuse, so what it did
must be readable from the log (the counterpart of Weave-Tools' own audit
line). Authentication starts the record in the request's state, the routes
add bot and collections, and the middleware writes it once the response has
ended.
"""

import logging
from collections.abc import Iterable
from dataclasses import dataclass

from fastapi import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.request_id import REQUEST_ID_KEY

logger = logging.getLogger(__name__)

_STATE_KEY = 'technical_call'
# `model` of an OpenAI-shaped request has no length limit of its own.
_BOT_MAX_LENGTH = 255


@dataclass
class TechnicalCall:
    caller: str
    route: str
    bot: str | None = None
    # The spaces this call could reach (grant, narrowed by the request's own
    # filter); None where none are involved.
    collections: list[str] | None = None


def route_key(request: Request) -> tuple[str, str]:
    """(method, full route template) of the matched route; an empty template
    when there is none, which no rule ever allows."""
    return request.method, getattr(request.scope.get('route'), 'path', '')


def start_technical_call(request: Request, caller: str) -> None:
    method, path = route_key(request)
    setattr(request.state, _STATE_KEY, TechnicalCall(caller=caller, route=f'{method} {path}'))


def note_technical_call(
    request: Request, *, bot: str | None = None, collections: Iterable[str] | None = None
) -> None:
    """Add what the call is about. Nothing happens for a human caller."""
    call: TechnicalCall | None = getattr(request.state, _STATE_KEY, None)
    if call is None:
        return
    if bot is not None:
        call.bot = bot[:_BOT_MAX_LENGTH]
    if collections is not None:
        call.collections = list(collections)


class TechnicalAuditMiddleware:
    """Pure ASGI, so streamed answers pass through untouched and the line is
    written after their last byte."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope['type'] != 'http':
            await self.app(scope, receive, send)
            return
        # The dict `request.state` writes to, shared by every Request object
        # built from this scope.
        state = scope.setdefault('state', {})
        # Stays 500 when the route fails before any response was started.
        status = 500

        async def tracking_send(message: Message) -> None:
            nonlocal status
            if message['type'] == 'http.response.start':
                status = message['status']
            await send(message)

        try:
            await self.app(scope, receive, tracking_send)
        finally:
            call: TechnicalCall | None = state.get(_STATE_KEY)
            if call is not None:
                # %r: bot and collections are caller-controlled and must not
                # be able to forge a line of their own.
                logger.info(
                    'gateway call: kind=technical caller=%s route=%s bot=%r collections=%r status=%s '
                    'request_id=%s',
                    call.caller, call.route, call.bot, call.collections, status, state.get(REQUEST_ID_KEY),
                )
