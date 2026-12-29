import logging

import anyio
from fastapi import status
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.config import settings

logger = logging.getLogger(__name__)

SEARCH_PATHS = frozenset({'/api/v1/search', '/api/v1/memory'})
SLOT_WAIT_SECONDS = 5.0
RETRY_AFTER_SECONDS = 5
OTHER_WORKER_THREADS = 40
_MESSAGE = 'Too many searches are running, please try again later'


def worker_threads() -> int:
    return settings.search_max_concurrent + OTHER_WORKER_THREADS


class SearchLimitMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self.slots = anyio.CapacityLimiter(settings.search_max_concurrent)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope['type'] != 'http' or scope['method'] != 'POST' or scope['path'] not in SEARCH_PATHS:
            await self.app(scope, receive, send)
            return
        body: list[Message] = []
        while True:
            message = await receive()
            body.append(message)
            if message['type'] != 'http.request' or not message.get('more_body', False):
                break

        async def replayed_receive() -> Message:
            return body.pop(0) if body else await receive()

        with anyio.move_on_after(SLOT_WAIT_SECONDS) as wait:
            await self.slots.acquire()
        if wait.cancelled_caught:
            logger.warning('search refused: SEARCH_MAX_CONCURRENT=%d searches are running', settings.search_max_concurrent)
            response = JSONResponse(
                {'detail': _MESSAGE},
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                headers={'Retry-After': str(RETRY_AFTER_SECONDS)},
            )
            await response(scope, replayed_receive, send)
            return
        try:
            await self.app(scope, replayed_receive, send)
        finally:
            self.slots.release()
