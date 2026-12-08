"""Follow-up questions (contracts/internal-chat.md, ChatTrace.suggestions):
the history-aware query rewrite on by default, the suggestions call after a
sourced answer (chat.py's `_suggestions`, bot_graph's `suggest` node) and
the "Weitersuchen" turn (`ChatRequest.continue_search`)."""

import json

import pytest

from app.core.config import settings
from app.services import chat as chat_module
from app.services.botconfig import load_bot as real_load_bot
from app.services.chat import _SUGGESTIONS_SYSTEM_PROMPT, _suggestions
from app.services.llm import FakeLLM, LLMResult, LLMUsage
from tests.conftest import AUTH_HEADERS, client
from tests.test_chat_e2e import (
    _KNOWLEDGE_QUESTION,
    _LEGAL_BODY,
    _FakeResponse,
    _chunk,
    _readable_collections_response,
    _search_response,
)
from tests.test_chat_stream import _parse_sse_events

_THREE_PART_QUESTION = (
    'Wie lang ist die Kündigungsfrist, gilt sie auch in der Probezeit und wer muss die Kündigung unterschreiben?'
)
_TWO_OF_THREE_ANSWER = (
    'Die Kündigungsfrist beträgt drei Monate zum Quartalsende [1]. In der Probezeit gilt eine Frist von zwei '
    'Wochen [1]. Wer die Kündigung unterschreiben muss, geht aus den Quellen nicht hervor.'
)
_OPEN_QUESTION = 'Wer muss die Kündigung unterschreiben?'
_FOLLOW_UPS = ['Gilt die Frist von drei Monaten auch für Teilzeitkräfte?', 'Ab wann läuft die Probezeit?']


def _result(content: str) -> LLMResult:
    return LLMResult(content=content, model='fake-chat', usage=LLMUsage(prompt_tokens=1, completion_tokens=1))


def _scripted_llm(monkeypatch, *, answer: str, suggestions: str | Exception):
    """FakeLLM answers with `answer` (blocking and streaming) and replies to
    the suggestions call with `suggestions`. Returns the suggestions prompts."""
    prompts: list[list[dict[str, str]]] = []

    def _chat(self, messages, model=None, temperature=None):
        if messages[0]['content'] == _SUGGESTIONS_SYSTEM_PROMPT:
            prompts.append(messages)
            if isinstance(suggestions, Exception):
                raise suggestions
            return _result(suggestions)
        return _result(answer)

    def _chat_stream(self, messages, model=None, temperature=None):
        yield from (answer[:40], answer[40:])

    monkeypatch.setattr(FakeLLM, 'chat', _chat)
    monkeypatch.setattr(FakeLLM, 'chat_stream', _chat_stream)
    return prompts


def _one_hit_retrieval(monkeypatch):
    searches: list[dict] = []

    def _post(url, headers=None, json=None, timeout=None):
        searches.append(json)
        return _FakeResponse(200, _search_response(_chunk()))

    monkeypatch.setattr('app.services.retrieval_client.httpx.get', lambda *a, **k: _readable_collections_response())
    monkeypatch.setattr('app.services.retrieval_client.httpx.post', _post)
    return searches


def _patched_bot(monkeypatch, **updates):
    bot = real_load_bot('legal-support')
    patched = bot.model_copy(update=updates)
    monkeypatch.setattr(chat_module, 'load_bot', lambda bot_id: patched)
    return patched


_SUGGESTIONS_REPLY = json.dumps({'follow_ups': _FOLLOW_UPS, 'open_questions': [_OPEN_QUESTION]}, ensure_ascii=False)


# --- acceptance: 2 of 3 sub-questions answered -> the third is named --------------


def test_answer_covering_two_of_three_parts_names_the_third_as_open_question(monkeypatch):
    _one_hit_retrieval(monkeypatch)
    prompts = _scripted_llm(monkeypatch, answer=_TWO_OF_THREE_ANSWER, suggestions=_SUGGESTIONS_REPLY)

    body = client.post(
        '/internal/chat', json={**_LEGAL_BODY, 'message': _THREE_PART_QUESTION}, headers=AUTH_HEADERS,
    ).json()

    assert body['answer'] == _TWO_OF_THREE_ANSWER
    assert body['trace']['suggestions'] == {'follow_ups': _FOLLOW_UPS, 'open_questions': [_OPEN_QUESTION]}
    assert 'suggest_ms' in body['trace']['timings_ms']
    # One extra call, built from the question, the answer and the cited sources only.
    assert len(prompts) == 1
    data = prompts[0][1]['content']
    assert _THREE_PART_QUESTION in data and _TWO_OF_THREE_ANSWER in data
    assert '- arbeitsvertrag.pdf' in data
    assert 'Sprache der Nutzerfrage' in prompts[0][0]['content']


def test_stream_carries_the_suggestions_on_the_closing_trace_only(monkeypatch):
    _one_hit_retrieval(monkeypatch)
    _scripted_llm(monkeypatch, answer=_TWO_OF_THREE_ANSWER, suggestions=_SUGGESTIONS_REPLY)

    resp = client.post(
        '/internal/chat/stream', json={**_LEGAL_BODY, 'message': _THREE_PART_QUESTION}, headers=AUTH_HEADERS,
    )
    events = _parse_sse_events(resp.text)
    types = [event['type'] for event in events]

    assert types[0] == 'trace' and types[-3:] == ['trace', 'sources', 'done']
    assert set(types[1:-3]) == {'delta'}
    assert events[0]['trace']['suggestions'] is None
    assert events[-3]['trace']['suggestions'] == {'follow_ups': _FOLLOW_UPS, 'open_questions': [_OPEN_QUESTION]}
    assert ''.join(event['text'] for event in events if event['type'] == 'delta') == _TWO_OF_THREE_ANSWER


@pytest.mark.parametrize('reply', ['[fake-llm] kein JSON', '{"follow_ups": []}', RuntimeError('provider down')])
def test_unusable_or_failing_suggestions_never_fail_the_turn(monkeypatch, reply):
    _one_hit_retrieval(monkeypatch)
    _scripted_llm(monkeypatch, answer=_TWO_OF_THREE_ANSWER, suggestions=reply)

    resp = client.post('/internal/chat/stream', json=_LEGAL_BODY, headers=AUTH_HEADERS)
    events = _parse_sse_events(resp.text)

    assert [event['type'] for event in events][-3:] == ['trace', 'sources', 'done']
    assert events[-3]['trace']['suggestions'] is None


def test_no_suggestions_for_a_guard_reply(monkeypatch):
    monkeypatch.setattr('app.services.retrieval_client.httpx.get', lambda *a, **k: _readable_collections_response())
    monkeypatch.setattr(
        'app.services.retrieval_client.httpx.post', lambda *a, **k: _FakeResponse(200, _search_response()),
    )
    prompts = _scripted_llm(monkeypatch, answer='unused', suggestions=_SUGGESTIONS_REPLY)

    body = client.post('/internal/chat', json=_LEGAL_BODY, headers=AUTH_HEADERS).json()

    assert body['trace']['guard']['reason'] == 'no_context'
    assert body['trace']['suggestions'] is None and prompts == []


def test_no_suggestions_for_a_conversational_turn_or_when_switched_off(monkeypatch):
    prompts = _scripted_llm(monkeypatch, answer='Hallo!', suggestions=_SUGGESTIONS_REPLY)
    body = client.post(
        '/internal/chat', json={'bot_id': 'general-assistant', 'message': 'Hallo, wie geht es dir?'}, headers=AUTH_HEADERS,
    ).json()
    assert body['trace']['suggestions'] is None and prompts == []

    _one_hit_retrieval(monkeypatch)
    _patched_bot(monkeypatch, suggestions=False)
    body = client.post('/internal/chat', json=_LEGAL_BODY, headers=AUTH_HEADERS).json()
    assert body['trace']['guard'] is None
    assert body['trace']['suggestions'] is None and prompts == []
    assert 'suggest_ms' not in body['trace']['timings_ms']


def test_runtime_default_switches_suggestions_for_bots_that_leave_it_unset(monkeypatch):
    _one_hit_retrieval(monkeypatch)
    prompts = _scripted_llm(monkeypatch, answer=_TWO_OF_THREE_ANSWER, suggestions=_SUGGESTIONS_REPLY)

    monkeypatch.setattr(settings, 'chat_suggestions_default', False)
    assert client.post('/internal/chat', json=_LEGAL_BODY, headers=AUTH_HEADERS).json()['trace']['suggestions'] is None
    _patched_bot(monkeypatch, suggestions=True)
    body = client.post('/internal/chat', json=_LEGAL_BODY, headers=AUTH_HEADERS).json()
    assert body['trace']['suggestions']['open_questions'] == [_OPEN_QUESTION]
    assert len(prompts) == 1


class _StubProvider:
    def __init__(self, reply: str) -> None:
        self.reply = reply

    def chat(self, messages, model=None, temperature=None):
        assert temperature == 0.0
        return _result(self.reply)


@pytest.mark.parametrize(
    ('reply', 'expected'),
    [
        # Fenced, with prose around it.
        (f'Hier:\n```json\n{_SUGGESTIONS_REPLY}\n```', (_FOLLOW_UPS, [_OPEN_QUESTION])),
        # Capped at three each; the question itself, duplicates and an open
        # question repeated as follow-up are dropped; whitespace collapsed.
        (
            json.dumps({
                'follow_ups': ['  A?\n', 'a?', _THREE_PART_QUESTION, 'Offen?', 'B?', 'C?', 'D?'],
                'open_questions': ['Offen?', {'question': 'Auch offen?'}, 42, '', 'x' * 400],
            }),
            (['A?', 'B?', 'C?'], ['Offen?', 'Auch offen?']),
        ),
        ('[fake-llm] keine Antwort', None),
        ('{"follow_ups": "kein Array", "open_questions": null}', None),
        ('[1, 2]', None),
    ],
)
def test_suggestions_parse_the_llm_reply_tolerantly(reply, expected):
    bot = real_load_bot('legal-support')
    result = _suggestions(bot, _THREE_PART_QUESTION, _TWO_OF_THREE_ANSWER, [], _StubProvider(reply))
    if expected is None:
        assert result is None
    else:
        assert (result.follow_ups, result.open_questions) == expected


def test_suggestions_are_skipped_without_answer_or_provider():
    bot = real_load_bot('legal-support')
    provider = _StubProvider(_SUGGESTIONS_REPLY)
    assert _suggestions(bot, 'Frage?', '   ', [], provider) is None
    assert _suggestions(bot, 'Frage?', 'Antwort.', [], None) is None


# --- (a) free follow-ups: the rewrite runs by default when history exists -----------


def test_follow_up_with_history_is_searched_as_a_rewritten_standalone_query(monkeypatch):
    searches = _one_hit_retrieval(monkeypatch)
    rewrite_prompts = []
    standalone = 'Welche Ausnahmen gelten für die Kündigungsfrist laut Arbeitsvertrag?'

    def _chat(self, messages, model=None, temperature=None):
        if messages[0]['content'] == chat_module._QUERY_REWRITE_SYSTEM_PROMPT:
            rewrite_prompts.append(messages)
            return _result(standalone)
        if messages[0]['content'] == _SUGGESTIONS_SYSTEM_PROMPT:
            return _result('{}')
        return _result('Antwort [1]')

    monkeypatch.setattr(FakeLLM, 'chat', _chat)
    body = {
        **_LEGAL_BODY,
        'message': 'Und welche Ausnahmen gelten dafür?',
        'history': [
            {'role': 'user', 'content': _KNOWLEDGE_QUESTION},
            {'role': 'assistant', 'content': 'Drei Monate zum Quartalsende.'},
        ],
    }
    payload = client.post('/internal/chat', json=body, headers=AUTH_HEADERS).json()

    # legal-support leaves retrieval.query_rewrite unset: the default applies.
    assert real_load_bot('legal-support').retrieval.query_rewrite is None
    assert searches[0]['query'] == standalone
    assert payload['trace']['retrieval']['rewritten_query'] == standalone
    assert 'Nutzer: ' + _KNOWLEDGE_QUESTION in rewrite_prompts[0][1]['content']

    # A bot that explicitly opts out searches the raw message.
    bot = real_load_bot('legal-support')
    _patched_bot(monkeypatch, retrieval=bot.retrieval.model_copy(update={'query_rewrite': False}))
    searches.clear()
    payload = client.post('/internal/chat', json=body, headers=AUTH_HEADERS).json()
    assert searches[0]['query'] == 'Und welche Ausnahmen gelten dafür?'
    assert payload['trace']['retrieval']['rewritten_query'] is None
    assert len(rewrite_prompts) == 1


# --- (c) "Weitersuchen": continue_search ----------------------------------------------


def test_continue_search_answers_instead_of_asking_back(monkeypatch):
    bot = real_load_bot('legal-support')
    _patched_bot(monkeypatch, guard=bot.guard.model_copy(update={'clarify_below': 0.99}))
    _one_hit_retrieval(monkeypatch)
    _scripted_llm(monkeypatch, answer='Antwort [1]', suggestions='{}')

    asked_back = client.post('/internal/chat', json=_LEGAL_BODY, headers=AUTH_HEADERS).json()
    assert asked_back['trace']['guard']['reason'] == 'clarify'

    body = client.post('/internal/chat', json={**_LEGAL_BODY, 'continue_search': True}, headers=AUTH_HEADERS).json()
    assert body['trace']['guard'] is None and body['trace']['clarification'] is None
    assert body['answer'] == 'Antwort [1]'
    assert body['trace']['retrieval']['requested_collections'] is None


def test_continue_search_skips_the_memory_focus(monkeypatch):
    monkeypatch.setattr(settings, 'knowledge_memory_mode', 'llm')
    bot = real_load_bot('legal-support')
    _patched_bot(monkeypatch, retrieval=bot.retrieval.model_copy(update={'filters': type(bot.retrieval.filters)()}))
    calls = []

    def _post(url, headers=None, json=None, timeout=None):
        calls.append(url.rsplit('/', 1)[-1])
        if url.endswith('/memory'):
            return _FakeResponse(200, {'collections': [], 'documents': [], 'focus_documents': ['doc-1']})
        return _FakeResponse(200, _search_response(_chunk()))

    monkeypatch.setattr('app.services.retrieval_client.httpx.get', lambda *a, **k: _readable_collections_response())
    monkeypatch.setattr('app.services.retrieval_client.httpx.post', _post)
    _scripted_llm(monkeypatch, answer='Antwort [1]', suggestions='{}')

    client.post('/internal/chat', json=_LEGAL_BODY, headers=AUTH_HEADERS)
    assert calls[0] == 'memory'

    calls.clear()
    body = client.post('/internal/chat', json={**_LEGAL_BODY, 'continue_search': True}, headers=AUTH_HEADERS).json()
    assert calls == ['search']
    assert body['trace']['retrieval']['focus_documents'] is None


def test_continue_search_always_searches_for_a_retrieval_bot(monkeypatch):
    searches = _one_hit_retrieval(monkeypatch)
    _scripted_llm(monkeypatch, answer='Antwort [1]', suggestions='{}')

    plain = client.post('/internal/chat', json={**_LEGAL_BODY, 'message': 'Hallo!'}, headers=AUTH_HEADERS).json()
    assert plain['trace']['intent'] == 'conversational' and searches == []

    body = client.post(
        '/internal/chat', json={**_LEGAL_BODY, 'message': 'Hallo!', 'continue_search': True}, headers=AUTH_HEADERS,
    ).json()
    assert body['trace']['intent'] == 'knowledge' and body['trace']['needs_retrieval'] is True
    assert len(searches) == 1


def test_continue_search_never_widens_the_rights_scope(monkeypatch):
    searches = _one_hit_retrieval(monkeypatch)
    _scripted_llm(monkeypatch, answer='Antwort [1]', suggestions='{}')

    client.post('/internal/chat', json={**_LEGAL_BODY, 'continue_search': True}, headers=AUTH_HEADERS)
    # Exactly the bot's own collections the caller may read, as without the flag.
    assert searches[0]['allowed_collections'] == ['vertraege', '__none__']
