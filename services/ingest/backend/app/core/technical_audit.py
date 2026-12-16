"""One log line per document API call of a technical identity, written once
the response has ended, so it carries what really came of the call -- a
refused space (404) or scope (403) as much as a success:

    document api call: kind=technical caller=<identity id> route=<METHOD template>
    params=<repr> collections=<repr> status=<code>

app/api/deps.py starts the record when it recognises the identity. Same
technique as Weave-API's app/core/technical_audit.py.
"""

import logging
from dataclasses import dataclass

from fastapi import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

logger = logging.getLogger(__name__)

_STATE_KEY = 'technical_call'


@dataclass(frozen=True)
class TechnicalCall:
    caller: str
    route: str
    # Path parameters only: a query string may carry a document password.
    params: dict
    # The spaces the identity may use, not only the one this call is about.
    collections: list[str]


def start_technical_call(request: Request, *, caller: str, template: str | None, collections: list[str]) -> None:
    setattr(request.state, _STATE_KEY, TechnicalCall(
        caller=caller, route=f'{request.method} {template}', params=dict(request.path_params), collections=collections,
    ))


class TechnicalAuditMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope['type'] != 'http':
            await self.app(scope, receive, send)
            return
        # The dict `request.state` writes to.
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
                # %r: path parameters are caller-controlled and must not be
                # able to forge a line of their own.
                logger.info(
                    'document api call: kind=technical caller=%s route=%s params=%r collections=%r status=%s',
                    call.caller, call.route, call.params, call.collections, status,
                )
