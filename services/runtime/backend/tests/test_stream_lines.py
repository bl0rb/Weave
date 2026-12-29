import json

import httpx
import pytest

from app.core.stream_lines import iter_stream_lines
from app.schemas.chat import ChatStreamDeltaEvent, ChatStreamDoneEvent
from app.services import chat as chat_service
from app.services import llm, n8n_client
from tests.conftest import AUTH_HEADERS, client

TEXT = 'Zeile eins\u2028Zeile zwei\u2029Zeile\u0085drei\x0b\x0c\x1c\x1d\x1e'


def _response(body: str, *, size: int = 3) -> httpx.Response:
    raw = body.encode()
    return httpx.Response(200, content=(raw[i:i + size] for i in range(0, len(raw), size)))


@pytest.mark.parametrize('size', [1, 3, 1000])
def test_only_line_feeds_end_a_line(size):
    lines = list(iter_stream_lines(_response(f'a{TEXT}b\r\n\r\nc\n\nlast', size=size)))
    assert lines == [f'a{TEXT}b', '', 'c', '', 'last']
    assert list(iter_stream_lines(_response('a\n', size=size))) == ['a']
    assert list(iter_stream_lines(_response('', size=size))) == []


def test_an_unescaped_line_separator_does_not_break_an_llm_stream():
    event = json.dumps({'choices': [{'delta': {'content': TEXT}}]}, ensure_ascii=False)
    response = _response(f'data: {event}\r\n\r\ndata: [DONE]\r\n\r\n')
    assert list(llm._iter_sse_deltas(response, url='http://llm.test')) == [TEXT]


@pytest.mark.parametrize('parse, prefix, event', [
    (n8n_client._iter_sse_frames, 'data: ', {'type': 'delta', 'text': TEXT}),
    (n8n_client._iter_ndjson_frames, '', {'type': 'item', 'content': TEXT}),
])
def test_an_unescaped_line_separator_does_not_break_an_n8n_stream(parse, prefix, event):
    body = f'{prefix}{json.dumps(event, ensure_ascii=False)}\n{prefix}{json.dumps({"type": "done"})}\n'
    events = list(parse(_response(body), webhook_url='http://n8n.test', cancel=None))
    assert events == [n8n_client.N8nStreamDelta(text=TEXT), n8n_client.N8nStreamDone()]


def test_the_chat_stream_escapes_line_separators(monkeypatch):
    monkeypatch.setattr(
        chat_service, 'handle_chat_stream',
        lambda _request: iter([ChatStreamDeltaEvent(text=TEXT + 'ä'), ChatStreamDoneEvent()]),
    )
    response = client.post(
        '/internal/chat/stream', json={'bot_id': 'general-assistant', 'message': 'Hallo!'}, headers=AUTH_HEADERS
    )
    assert response.text.isascii()
    lines = [line for line in response.text.splitlines() if line]
    assert [json.loads(line.removeprefix('data: ')) for line in lines] == [
        {'type': 'delta', 'text': TEXT + 'ä'}, {'type': 'done'},
    ]
