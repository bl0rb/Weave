"""GET /v1/conversations -- list the caller's own chat history.
GET /v1/conversations/{id} -- fetch one conversation, scoped to its
owner, including every message (with sources/trace).
DELETE /v1/conversations -- permanently remove all conversations owned by
the caller. DELETE /v1/conversations/{id} removes one conversation. Messages
cascade in both cases (see Conversation.messages relationship).
"""

import uuid
from itertools import batched

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, status
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.core.auth import authenticated_by_session
from app.core.db import get_db
from app.core.ratelimit import enforce_rate_limit
from app.models.models import Conversation, MessageFeedback, User
from app.schemas.conversations import ConversationListResponse, ConversationResponse, MessageResponse
from app.schemas.feedback import FeedbackState
from app.services import answer_events, quality_signals

router = APIRouter(prefix='/v1', tags=['conversations'])

DELETE_BLOCK_SIZE = 500


def _visible_conversations(request: Request, user: User):
    """The caller's own threads; with an API token only those without any
    Weave chat turn ("Nur im Chat" boundary): a chat
    thread's answers, title and history may carry chat-only content."""
    conditions = [Conversation.user_id == user.id]
    if not authenticated_by_session(request):
        conditions.append(Conversation.chat_channel.is_(False))
    return conditions


@router.get('/conversations', response_model=ConversationListResponse)
def list_conversations(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(enforce_rate_limit),
) -> ConversationListResponse:
    # Most recently active thread first -- the natural order for a history
    # sidebar. No messages loaded here (see ConversationSummary's own
    # docstring): a caller wanting the transcript follows up with the
    # single-conversation route below.
    conversations = db.scalars(
        select(Conversation).where(*_visible_conversations(request, user)).order_by(Conversation.updated_at.desc())
    ).all()
    return ConversationListResponse(items=list(conversations))


@router.delete('/conversations', status_code=status.HTTP_204_NO_CONTENT)
def delete_all_conversations(
    request: Request,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    user: User = Depends(enforce_rate_limit),
) -> None:
    # Queued quality signals of these conversations become text-free
    # retractions first (app/services/quality_signals.py). An API token
    # deletes only the threads it can see.
    visible = select(Conversation.id).where(*_visible_conversations(request, user)).order_by(Conversation.id)
    retracted = 0
    for block in batched(db.scalars(visible).all(), DELETE_BLOCK_SIZE):
        conversation_ids = list(db.scalars(visible.where(Conversation.id.in_(block)).with_for_update()))
        if not conversation_ids:
            continue
        answer_events.enqueue_erasures(db, conversation_ids)
        retracted += quality_signals.retract_conversation_signals(db, conversation_ids)
        db.execute(delete(Conversation).where(Conversation.id.in_(conversation_ids)))
        db.commit()
    if retracted:
        background_tasks.add_task(quality_signals.flush_outbox_in_background)


@router.get('/conversations/{conversation_id}', response_model=ConversationResponse)
def get_conversation(
    conversation_id: str,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(enforce_rate_limit),
) -> ConversationResponse:
    # A malformed id can never match a real row anyway; treating it the
    # same as "not found" (rather than a 422) avoids leaking id-format
    # validation as a signal distinct from ownership/existence.
    try:
        parsed_id = uuid.UUID(conversation_id)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Conversation not found')

    # (id AND user_id) binding lives in the query itself: another user's
    # conversation_id must 404, never be readable by guessing/enumerating
    # ids (IDOR) -- same discipline as Weave-Ingest's job-authz surface.
    conversation = db.scalar(
        select(Conversation).where(Conversation.id == parsed_id, *_visible_conversations(request, user))
    )
    if conversation is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Conversation not found')

    # The caller's own ratings (app/api/feedback.py), scoped to the caller
    # in the query itself, attached as each message's `feedback`.
    message_ids = [message.id for message in conversation.messages]
    feedback_by_message = (
        {
            feedback.message_id: feedback
            for feedback in db.scalars(
                select(MessageFeedback).where(
                    MessageFeedback.message_id.in_(message_ids), MessageFeedback.user_id == user.id
                )
            )
        }
        if message_ids
        else {}
    )

    # conversation.messages is ordered ASC by Message.id (see the
    # relationship's order_by in app/models/models.py) -- oldest first, the
    # natural reading order for a chat transcript.
    messages = []
    for message in conversation.messages:
        item = MessageResponse.model_validate(message)
        feedback = feedback_by_message.get(message.id)
        if feedback is not None:
            item.feedback = FeedbackState(
                rating=feedback.rating, comment=feedback.comment, updated_at=feedback.updated_at
            )
        messages.append(item)
    return ConversationResponse(
        id=conversation.id,
        bot_id=conversation.bot_id,
        title=conversation.title,
        created_at=conversation.created_at,
        updated_at=conversation.updated_at,
        messages=messages,
    )


@router.delete('/conversations/{conversation_id}', status_code=status.HTTP_204_NO_CONTENT)
def delete_conversation(
    conversation_id: str,
    request: Request,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    user: User = Depends(enforce_rate_limit),
) -> None:
    try:
        parsed_id = uuid.UUID(conversation_id)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Conversation not found')

    # Same ownership-scoped lookup (and same 404-not-403 IDOR discipline)
    # as GET above -- a caller can never tell "not found" apart from
    # "belongs to someone else" by the response they get.
    conversation = db.scalar(
        select(Conversation).where(Conversation.id == parsed_id, *_visible_conversations(request, user))
    )
    if conversation is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Conversation not found')

    # Queued quality signals of its messages become text-free retractions
    # (app/services/quality_signals.py) -- the question must not reach
    # Weave-Ingest after the user deleted it.
    answer_events.enqueue_erasures(db, [conversation.id])
    retracted = quality_signals.retract_conversation_signals(db, [conversation.id])
    # Messages cascade-delete with the conversation (Conversation.messages'
    # own `cascade='all, delete-orphan'`, app/models/models.py).
    db.delete(conversation)
    db.commit()
    if retracted:
        background_tasks.add_task(quality_signals.flush_outbox_in_background)
