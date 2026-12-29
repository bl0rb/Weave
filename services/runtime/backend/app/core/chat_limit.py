import logging

from fastapi import status
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.config import settings

logger = logging.getLogger(__name__)

CHAT_PATHS = frozenset({'/internal/chat', '/internal/chat/stream'})
RETRY_AFTER_SECONDS = 5
OTHER_WORKER_THREADS = 40
_MESSAGE = 'Too many chats are running, please try again later'


def worker_threads() -> int:
    return settings.runtime_chat_max_concurrent + OTHER_WORKER_THREADS


class ChatLimitMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self.running = 0

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope['type'] != 'http' or scope['method'] != 'POST' or scope['path'] not in CHAT_PATHS:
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

        if self.running >= settings.runtime_chat_max_concurrent:
            logger.warning(
                'chat refused: RUNTIME_CHAT_MAX_CONCURRENT=%d chats are running', settings.runtime_chat_max_concurrent
            )
            response = JSONResponse(
                {'detail': _MESSAGE},
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                headers={'Retry-After': str(RETRY_AFTER_SECONDS)},
            )
            await response(scope, replayed_receive, send)
            return
        self.running += 1
        try:
            await self.app(scope, replayed_receive, send)
        finally:
            self.running -= 1
