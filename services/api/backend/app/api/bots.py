"""GET /v1/bots and GET /v1/bots/{id} -- authenticated, rate-limited,
read-only proxy to Weave-Runtime's internal bot registry (see
app/services/runtime_client.py). Weave-API owns no bot configuration of its
own (README's Nicht-Ziele: "Kein Bot-Management" -- bots are configured in
Weave-Runtime), so every call here is a live pass-through, never a locally
cached copy.
"""

from fastapi import APIRouter, Depends, HTTPException, Request, status

from app.core.ratelimit import enforce_rate_limit
from app.core.technical_audit import note_technical_call
from app.models.models import User
from app.services.runtime_client import RuntimeClientError, get_bot, granted_bots, list_bots, runtime_user

router = APIRouter(prefix='/v1', tags=['bots'], dependencies=[Depends(enforce_rate_limit)])


@router.get('/bots')
def get_bots(user: User = Depends(enforce_rate_limit)) -> list:
    """Only the bots the caller may chat with (ADR 0008)."""
    try:
        return granted_bots(user, list_bots(runtime_user(user)))
    except RuntimeClientError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc


@router.get('/bots/{bot_id}')
def get_bot_by_id(bot_id: str, request: Request, user: User = Depends(enforce_rate_limit)) -> dict:
    """A bot the caller may chat with; any other bot is a 404,
    indistinguishable from one that doesn't exist. Only admins get the full
    configuration -- everyone else the same summary as GET /v1/bots, never
    the system prompt, filters, n8n connection or the persons granted
    (ADR 0008: even bot owners do not see the technical connection)."""
    note_technical_call(request, bot=bot_id)
    try:
        visible = {bot.get('id'): bot for bot in granted_bots(user, list_bots(runtime_user(user)))}
        if bot_id not in visible:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Bot not found')
        if not user.is_admin:
            return visible[bot_id]
        return get_bot(bot_id)
    except RuntimeClientError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
