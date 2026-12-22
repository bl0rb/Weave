"""One id per HTTP request, made here and never taken from the caller, sent
back as `X-Request-Id` with every response. The log lines of a search
(app/api/search.py) and of a technical identity's call
(app/core/technical_audit.py) carry it, so an integration can match its own
record of a call to this log without either side naming the question. So does
one line per error answer (4xx, 5xx), whoever asked, also when no route was
reached:

    request failed: request_id=<X-Request-Id> route=<METHOD template> status=<code>

The same middleware sends the `X-RateLimit-*` headers of a charged request
(app/core/ratelimit.py), because only here they reach every kind of answer:
errors, refusals and streams included.
"""

import logging
import time
import uuid

from fastapi import Request
from starlette.datastructures import MutableHeaders
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

logger = logging.getLogger(__name__)

REQUEST_ID_HEADER = 'X-Request-Id'
# Keys in the request's state.
REQUEST_ID_KEY = 'request_id'
RATE_LIMIT_HEADERS_KEY = 'rate_limit_headers'
PURPOSE_KEY = 'purpose'
PURPOSE_HEADER = 'X-Weave-Purpose'
_STARTED_KEY = 'request_started'


def elapsed_ms(request: Request) -> float:
    """Milliseconds since this request arrived, authentication included."""
    return (time.perf_counter() - getattr(request.state, _STARTED_KEY)) * 1000


class RequestIdMiddleware:
    """Pure ASGI, so streamed answers pass through untouched."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope['type'] != 'http':
            await self.app(scope, receive, send)
            return
        request_id = uuid.uuid4().hex
        # The dict `request.state` reads from.
        state = scope.setdefault('state', {})
        state.update({REQUEST_ID_KEY: request_id, _STARTED_KEY: time.perf_counter()})
        response_started = False

        async def send_with_headers(message: Message) -> None:
            nonlocal response_started
            if message['type'] == 'http.response.start':
                response_started = True
                headers = MutableHeaders(scope=message)
                headers[REQUEST_ID_HEADER] = request_id
                headers.update(state.get(RATE_LIMIT_HEADERS_KEY) or {})
                if purpose := state.get(PURPOSE_KEY):
                    headers[PURPOSE_HEADER] = purpose
                if message['status'] >= 400:
                    # The template, never the path: that is the caller's text.
                    route = getattr(scope.get('route'), 'path', None)
                    logger.info(
                        'request failed: request_id=%s route=%s status=%s', request_id,
                        f"{scope['method']} {route}" if route else None, message['status'],
                    )
            await send(message)

        try:
            await self.app(scope, receive, send_with_headers)
        except Exception:
            # Starlette answers an unhandled error outside of every middleware,
            # so without these headers. Same answer, sent from here; raised on
            # for its traceback in the log.
            if not response_started:
                response = PlainTextResponse('Internal Server Error', status_code=500)
                await response(scope, receive, send_with_headers)
            raise
