"""Unit tests for app/services/conversations.py's title-from-first-message
helper -- the part of append_message() covered by test_chat_api.py's own
end-to-end assertions only for the plain, no-truncation case."""

from app.services.conversations import _title_from_first_message


def test_short_message_becomes_the_title_verbatim():
    assert _title_from_first_message('Wie setze ich mein VPN-Passwort zurueck?') == 'Wie setze ich mein VPN-Passwort zurueck?'


def test_long_message_is_truncated_with_an_ellipsis():
    content = 'a' * 100
    title = _title_from_first_message(content)
    assert len(title) == 80
    assert title.endswith('…')
    assert title[:-1] == 'a' * 79


def test_only_the_first_line_of_a_multiline_message_is_used():
    assert _title_from_first_message('Erste Zeile\nZweite Zeile\nDritte Zeile') == 'Erste Zeile'


def test_blank_message_falls_back_to_a_generic_title():
    assert _title_from_first_message('   \n   ') == 'Neue Konversation'


def test_a_retried_unanswered_message_is_reused_and_counts_as_activity(db_session):
    from datetime import datetime, timedelta, timezone

    from app.models.models import Conversation, Message, MessageRole
    from app.services.conversations import append_user_message_once
    from tests.conftest import make_user_with_token

    user, _ = make_user_with_token(db_session, username='conv-reuse-unit')
    long_ago = datetime.now(timezone.utc) - timedelta(days=3)
    conversation = Conversation(user_id=user.id, bot_id='faq-bot', chat_channel=False)
    db_session.add(conversation)
    db_session.commit()

    first = append_user_message_once(db_session, conversation, 'Wo ist das Handbuch?')
    conversation.updated_at = long_ago
    db_session.commit()
    again = append_user_message_once(db_session, conversation, 'Wo ist das Handbuch?')

    assert again.id == first.id
    assert db_session.query(Message).filter(Message.conversation_id == conversation.id).count() == 1
    db_session.refresh(conversation)
    updated = conversation.updated_at if conversation.updated_at.tzinfo else conversation.updated_at.replace(tzinfo=timezone.utc)
    assert updated > long_ago + timedelta(days=2)
    assert conversation.title == 'Wo ist das Handbuch?'
    assert first.role == MessageRole.USER


def test_an_answer_with_the_same_text_never_swallows_the_next_question(db_session):
    from app.models.models import Conversation, Message, MessageRole
    from app.services.conversations import append_message, append_user_message_once
    from tests.conftest import make_user_with_token

    user, _ = make_user_with_token(db_session, username='conv-reuse-role')
    conversation = Conversation(user_id=user.id, bot_id='faq-bot', chat_channel=False)
    db_session.add(conversation)
    db_session.commit()
    append_message(db_session, conversation, role=MessageRole.USER, content='Sag Ja')
    answer = append_message(db_session, conversation, role=MessageRole.ASSISTANT, content='Ja')

    question = append_user_message_once(db_session, conversation, 'Ja')

    assert question.id != answer.id and question.role == MessageRole.USER
    rows = db_session.query(Message).filter(Message.conversation_id == conversation.id).order_by(Message.id).all()
    assert [(m.role, m.content) for m in rows] == [
        (MessageRole.USER, 'Sag Ja'), (MessageRole.ASSISTANT, 'Ja'), (MessageRole.USER, 'Ja'),
    ]


def test_an_unanswered_question_in_another_conversation_is_never_reused(db_session):
    from app.models.models import Conversation, Message, MessageRole
    from app.services.conversations import append_user_message_once
    from tests.conftest import make_user_with_token

    user, _ = make_user_with_token(db_session, username='conv-reuse-scope')
    first = Conversation(user_id=user.id, bot_id='faq-bot', chat_channel=False)
    db_session.add(first)
    db_session.commit()
    left_open = append_user_message_once(db_session, first, 'Wie spät ist es?')
    second = Conversation(user_id=user.id, bot_id='faq-bot', chat_channel=False)
    db_session.add(second)
    db_session.commit()

    asked = append_user_message_once(db_session, second, 'Wie spät ist es?')

    assert asked.id != left_open.id and asked.conversation_id == second.id
    assert db_session.query(Message).filter(Message.conversation_id == second.id).count() == 1
    assert asked.role == MessageRole.USER
