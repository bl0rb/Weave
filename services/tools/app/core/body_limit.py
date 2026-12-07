"""Request body limit for the REST app (app/main.py). The MCP app gets the
same limit through the MCP SDK's own `max_request_body_size` (see
app/mcp_server.py).

A fixed constant, not a setting: every legitimate body here is a small JSON
search request (query <= 2 000 chars, app/schemas/tools.py), so 1 MiB is
far above any real call and still bounds what an unauthenticated caller can
make this process buffer and parse -- FastAPI reads and JSON-parses the body
BEFORE the auth dependencies run.
"""

from fastapi import HTTPException, status
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

MAX_REQUEST_BODY_BYTES = 1 * 1024 * 1024


class _BodyTooLarge(HTTPException):
    def __init__(self) -> None:
        super().__init__(status_code=status.HTTP_413_CONTENT_TOO_LARGE, detail='Request body too large')


class BodySizeLimitMiddleware:
    """Refuses request bodies over MAX_REQUEST_BODY_BYTES with 413. Pure ASGI
    (modelled on Weave-API's own app/main.py middleware). A declared
    Content-Length is checked up front, before any route or auth runs; a
    chunked body without one is counted while it is read, so it can never be
    buffered past the limit either."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope['type'] != 'http':
            await self.app(scope, receive, send)
            return
        limit = MAX_REQUEST_BODY_BYTES
        for name, value in scope['headers']:
            if name == b'content-length' and value.isdigit() and int(value) > limit:
                await self._reject(scope, receive, send)
                return

        received = 0
        response_started = False

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            if message['type'] == 'http.request':
                received += len(message.get('body', b''))
                if received > limit:
                    # An HTTPException, so FastAPI's body parsing re-raises
                    # it as-is (anything else becomes a 400 there) and the
                    # exception middleware answers 413.
                    raise _BodyTooLarge()
            return message

        async def tracking_send(message: Message) -> None:
            nonlocal response_started
            if message['type'] == 'http.response.start':
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracking_send)
        except _BodyTooLarge:
            # Only reached if something read the body outside FastAPI's own
            # exception handling; too late to answer once it has started.
            if response_started:
                raise
            await self._reject(scope, receive, send)

    @staticmethod
    async def _reject(scope: Scope, receive: Receive, send: Send) -> None:
        response = JSONResponse({'detail': 'Request body too large'}, status_code=status.HTTP_413_CONTENT_TOO_LARGE)
        await response(scope, receive, send)
