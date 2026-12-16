"""A technical identity's chat turn (`ChatUser.kind == 'technical'`): it uses
exactly the bots and the knowledge spaces an admin granted it, on every path
a turn can take -- direct search, knowledge memory, agent mode with one and
with several subagents, n8n, streaming.

Every turn runs over HTTP against one fake Weave-Retrieval that applies the
real service's access rules to the documents below (`_Retrieval`), so a
widened scope shows up as a foreign document, not only as a changed argument.
Every bot leaves `include_uncollected` at its permissive setting and, unless
the test is about the intersection, names no spaces of its own.
"""

import base64
import json

import pytest
import yaml

from app.core.config import settings
from app.schemas.chat import ChatRequest, ChatUser
from app.services import chat as chat_service
from app.services import space_turns
from app.services.botconfig import load_bot
from app.services.llm import FakeLLM, LLMToolResult, ToolCall
from tests.conftest import AUTH_HEADERS, client

_WEBHOOK_URL = 'https://n8n.example.test/webhook/agent'
_QUESTION = 'Welche Kündigungsfrist gilt laut unserem Arbeitsvertrag?'  # -> 'knowledge' (rules mode)

# slug -> (public, chat_only). None is a document without a space.
_SPACES = {
    'vertraege': (False, False), 'handbuch': (False, False), 'personal': (False, False),
    'offen': (True, False), 'intern': (False, True),
}
_DOCUMENTS = [*_SPACES, None]

_BASE = {
    'system_prompt': 'Du bist ein Bot.', 'model': {'provider': 'fake', 'model': 'fake-chat'},
    'retrieval': {'enabled': True, 'collections': [], 'include_uncollected': True, 'query_rewrite': False},
    'permissions': {'teams': [], 'public': True},
    'guard': {'require_sources': True, 'no_context_reply': 'Nichts gefunden.'},
}


def _subagent(agent_id: str, collections: list[str], **fields) -> dict:
    return {
        'id': agent_id, 'name': agent_id, 'mission': 'Suchen.', 'collections': collections,
        'include_uncollected': True, 'limits': {'max_searches': 6}, **fields,
    }


_ALL_SLUGS = list(_SPACES)
_BOTS = {
    'direkt': {},
    'nur-vertraege': {'retrieval': {**_BASE['retrieval'], 'collections': ['vertraege', 'personal']}},
    'agent': {'agent': {'enabled': True, 'subagents': [_subagent('eins', _ALL_SLUGS)]}},
    'agenten': {'agent': {'enabled': True, 'subagents': [
        _subagent('eins', _ALL_SLUGS), _subagent('zwei', ['personal', 'offen']), _subagent('altbestand', []),
    ]}},
    'flow': {
        'model': {'provider': 'n8n', 'model': 'flow'},
        'n8n': {'webhook_url': _WEBHOOK_URL, 'timeout_seconds': 90},
        'guard': {'require_sources': False, 'no_context_reply': 'Nichts gefunden.'},
    },
    'geschlossen': {'permissions': {'teams': ['nur-dieses-team'], 'public': False}},
}


class _Response:
    def __init__(self, data, status_code: int = 200) -> None:
        self.status_code = status_code
        self._data = data
        self.text = ''

    def json(self):
        return self._data


def _name(slug: str | None) -> str:
    return slug or 'ohne-bereich'


class _Retrieval:
    """Weave-Retrieval's access rules over `_DOCUMENTS`, recording what it was
    asked. The n8n webhook, which shares `httpx.post`, answers `flow_sources`."""

    def __init__(self) -> None:
        self.lookups: list[list[str]] = []
        self.listed = 0
        self.scopes: list[tuple[str, list[str]]] = []
        self.webhook_calls: list[dict] = []
        self.flow_sources: list[dict] = []

    def get(self, url, headers=None, params=None, timeout=None):
        """What a caller without any grant may read: the public spaces."""
        self.listed += 1
        return _Response([self._row(slug) for slug, (public, _) in _SPACES.items() if public])

    def post(self, url, headers=None, json=None, timeout=None, content=None):
        if url == _WEBHOOK_URL:
            self.webhook_calls.append(_json_loads(content))
            return _Response({'answer': 'Antwort des Flows.', 'sources': self.flow_sources})
        if url.endswith('/collections/lookup'):
            self.lookups.append(json['slugs'])
            return _Response([self._row(slug) for slug in json['slugs'] if slug in _SPACES and not _SPACES[slug][1]])
        kind = url.rsplit('/', 1)[-1]
        self.scopes.append((kind, json['allowed_collections']))
        visible = [slug for slug in _DOCUMENTS if self._visible(slug, json)]
        search = {'query': json['query'], 'results': [self._chunk(slug) for slug in visible], 'trace': {}}
        if kind == 'search':
            return _Response(search)
        return _Response({
            'collections': [
                {'collection': slug, 'name': f'Name {slug}', 'document_count': 1, 'documents': [{'title': f'Titel {slug}'}]}
                for slug in visible if slug is not None
            ],
            'documents': [
                {'document_id': f'doc-{_name(slug)}', 'collection': slug, 'title': f'Titel {_name(slug)}', 'document_version': 1}
                for slug in visible
            ],
            'search': search if json.get('include_chunks') else None, 'focus_documents': None, 'cards': [],
        })

    @staticmethod
    def _visible(slug: str | None, body: dict) -> bool:
        allowed, teams = body['allowed_collections'], body['allowed_teams']
        assert allowed is not None, 'a chat turn must always name its spaces'
        # The legacy documents belong to no team the caller could have.
        return slug in allowed if slug is not None else '__none__' in allowed and teams is None

    @staticmethod
    def _row(slug: str) -> dict:
        public, chat_only = _SPACES[slug]
        return {'slug': slug, 'name': f'Name {slug}', 'description': f'Beschreibung {slug}', 'public': public, 'chat_only': chat_only}

    @staticmethod
    def _chunk(slug: str | None) -> dict:
        return {
            'chunk_id': 1, 'document_id': f'doc-{_name(slug)}', 'text': f'Geheimnis {_name(slug)}', 'heading_path': [],
            'document_version': 1, 'source': 'x', 'original_filename': f'{_name(slug)}.pdf', 'collection': slug,
            'scores': {'rrf': 0.5, 'rerank': 0.9},
        }

    @property
    def asked_for(self) -> set[str]:
        return {slug for _, scope in self.scopes for slug in scope}


_json_loads = json.loads


@pytest.fixture
def retrieval(tmp_path, monkeypatch):
    for bot_id, fields in _BOTS.items():
        (tmp_path / f'{bot_id}.yaml').write_text(
            yaml.safe_dump({**_BASE, 'id': bot_id, 'name': bot_id, **fields}), encoding='utf-8',
        )
    monkeypatch.setattr(settings, 'bots_dir', str(tmp_path))
    monkeypatch.setattr(settings, 'n8n_allowed_base_urls', ['https://n8n.example.test/webhook/'])
    monkeypatch.setattr(settings, 'weave_delegation_secret', 'technical-identity-test-secret')
    monkeypatch.setattr(settings, 'weave_n8n_webhook_secret', 'another-secret-for-the-webhook')
    monkeypatch.setattr(settings, 'tools_base_url', 'https://tools.example.test')
    fake = _Retrieval()
    monkeypatch.setattr('app.services.retrieval_client.httpx.get', fake.get)
    monkeypatch.setattr('app.services.retrieval_client.httpx.post', fake.post)
    return fake


def _technical(collections: list[str], bots: list[str] | None = None, **fields) -> dict:
    return {
        'id': 'ident-1', 'kind': 'technical', 'username': 'cognigy', 'team': None, 'teams': [], 'is_admin': False,
        'allowed_collections': collections, 'allowed_bots': list(_BOTS) if bots is None else bots, **fields,
    }


def _ask(bot_id: str, user: dict, *, message: str = _QUESTION, stream: bool = False, **fields) -> dict:
    """The turn's answer, sources and final trace, over either route."""
    body = {'bot_id': bot_id, 'message': message, 'user': user, **fields}
    response = client.post(f"/internal/chat{'/stream' if stream else ''}", json=body, headers=AUTH_HEADERS)
    assert response.status_code == 200, response.text
    if not stream:
        return response.json()
    events = [json.loads(line[len('data: '):]) for line in response.text.splitlines() if line.startswith('data: ')]
    assert events[-1]['type'] == 'done', events[-1]
    return {
        'answer': ''.join(event['text'] for event in events if event['type'] == 'delta'),
        'sources': next(event['sources'] for event in events if event['type'] == 'sources'),
        'trace': [event for event in events if event['type'] == 'trace'][-1]['trace'],
    }


def _documents(body: dict) -> set[str]:
    return {source['document_id'] for source in body['sources']}


_BOTH_ROUTES = pytest.mark.parametrize('stream', [False, True], ids=['blocking', 'stream'])


# --- direct search and knowledge memory ------------------------------------------


@_BOTH_ROUTES
def test_direct_search_reaches_exactly_the_granted_spaces(retrieval, stream):
    """Not the public space, not a document without a space, not the "Nur im
    Chat" space it was granted -- a person without any grant does reach the
    public one and the legacy documents through the same bot."""
    grant = ['vertraege', 'intern', 'gibt-es-nicht', '__none__']
    body = _ask('direkt', _technical(grant, chat_channel=True), stream=stream)
    assert _documents(body) == {'doc-vertraege'}
    assert retrieval.scopes == [('search', ['vertraege'])]
    assert body['trace']['retrieval']['collections'] == body['trace']['content_spaces'] == ['vertraege']
    assert retrieval.listed == 0 and retrieval.lookups == [grant]

    retrieval.scopes.clear()
    person = _ask('direkt', {'id': 'u-1'}, stream=stream)
    assert _documents(person) == {'doc-offen', 'doc-ohne-bereich'}


@_BOTH_ROUTES
@pytest.mark.parametrize('bot_id', ['direkt', 'nur-vertraege', 'agent'])
def test_an_empty_grant_finds_nothing_and_asks_for_no_space(retrieval, monkeypatch, bot_id, stream):
    """The exception that lets a person without any readable space still
    search the legacy documents must not apply."""
    _script(monkeypatch, [_search_call(None)])
    body = _ask(bot_id, _technical([]), stream=stream)
    assert body['sources'] == []
    assert body['answer'] == 'Nichts gefunden.'
    assert retrieval.asked_for == set()
    assert retrieval.lookups == [] and retrieval.listed == 0
    assert body['trace']['content_spaces'] == []


def test_the_bots_own_spaces_and_the_request_filter_narrow_further(retrieval):
    user = _technical(['vertraege', 'handbuch'])
    assert _documents(_ask('nur-vertraege', user)) == {'doc-vertraege'}
    assert _documents(_ask('direkt', user, collections=['handbuch', 'personal', '__none__'])) == {'doc-handbuch'}
    outside = _ask('direkt', user, collections=['personal', '__none__'])
    assert outside['sources'] == [] and outside['trace']['guard']['reason'] == 'filter_excluded_all'
    assert retrieval.asked_for == {'vertraege', 'handbuch'}


@pytest.mark.parametrize('message', [_QUESTION, 'Was weißt du?', 'Welche Dokumente gibt es zum Thema Urlaub?'])
def test_knowledge_memory_stays_inside_the_grant(retrieval, monkeypatch, message):
    monkeypatch.setattr(settings, 'knowledge_memory_mode', 'llm')
    body = _ask('direkt', _technical(['vertraege']), message=message)
    assert {scope for scope, _ in retrieval.scopes} <= {'memory', 'search'} and retrieval.scopes
    assert retrieval.asked_for == {'vertraege'}
    assert {source['collection'] for source in body['sources']} == {'vertraege'}


def test_prompt_and_glossary_name_only_the_granted_spaces(retrieval, monkeypatch):
    glossary: list[list[str]] = []
    monkeypatch.setattr(chat_service, 'fetch_glossary', lambda slugs: glossary.append(slugs) or [])

    def prompt(user: dict) -> str:
        request = ChatRequest(bot_id='direkt', message='Was weißt du?', user=ChatUser(**user))
        [scope] = space_turns.plan(request)
        context, _ = chat_service._prepare_context(request, streaming=False, scope=scope)
        return context.bot.system_prompt

    technical = prompt(_technical(['vertraege', 'intern']))
    assert 'Name vertraege' in technical
    assert all(f'Name {slug}' not in technical for slug in _SPACES if slug != 'vertraege')
    assert 'not assigned to any knowledge space' not in technical
    assert glossary == [['vertraege']]
    # The same bot tells a person about the documents without a space.
    assert 'not assigned to any knowledge space' in prompt({'id': 'u-1'})


# --- agent mode -------------------------------------------------------------------


def _search_call(collection: str | None, tool: str = 'search_knowledge', index: int = 0) -> LLMToolResult:
    arguments = {'query': 'frist', **({'collection': collection} if collection else {})}
    return LLMToolResult(content=None, tool_calls=[ToolCall(id=f'c{index}', name=tool, arguments=arguments)], model='fake-chat')


_DONE = LLMToolResult(content='{"facts": [], "open_points": []}', tool_calls=None, model='fake-chat')


def _script(monkeypatch, *scripts: list[LLMToolResult]) -> None:
    """One FakeLLM per `get_llm` call: with several scripts the first is the
    main bot's, then one per subagent; a single one serves every call."""
    remaining = [[*script, _DONE] for script in scripts]
    monkeypatch.setattr('app.services.llm.get_llm', lambda _provider=None: FakeLLM(
        tool_responses=list(remaining.pop(0) if len(scripts) > 1 else remaining[0])
    ))


@_BOTH_ROUTES
def test_a_subagents_tool_calls_stay_inside_bot_and_grant(retrieval, monkeypatch, stream):
    """Whatever space the model names, each call searches the intersection of
    the bot's, the subagent's and the identity's spaces, or nothing."""
    monkeypatch.setattr(settings, 'knowledge_memory_mode', 'extractive')
    named = [None, 'vertraege', 'personal', 'offen', 'intern', '__none__']
    _script(monkeypatch, [
        _search_call('personal', 'memory_lookup', 90), _search_call(None, 'memory_lookup', 91),
        *(_search_call(slug, index=index) for index, slug in enumerate(named)),
    ])
    body = _ask('agent', _technical(['vertraege', 'handbuch', 'intern']), stream=stream)
    assert [scope for kind, scope in retrieval.scopes if kind == 'search'] == [
        ['vertraege', 'handbuch'], ['vertraege'], [], [], [], [],
    ]
    assert [scope for kind, scope in retrieval.scopes if kind == 'memory'] == [['vertraege', 'handbuch']]
    assert _documents(body) == {'doc-vertraege', 'doc-handbuch'}
    assert body['trace']['agent']['mode'] == 'single'


@_BOTH_ROUTES
def test_several_subagents_stay_inside_the_grant_and_those_without_a_space_are_not_offered(
    retrieval, monkeypatch, stream,
):
    plan = LLMToolResult(content=None, model='fake-chat', tool_calls=[
        ToolCall(id=agent, name='research_area', arguments={'agent_id': agent, 'question': 'Frist?'})
        for agent in ('eins', 'zwei', 'altbestand')
    ])
    # 'altbestand' searches documents without a space only: nothing for it here.
    _script(monkeypatch, [plan], [_search_call(None), _search_call('personal')], [_search_call(None), _search_call('__none__')])
    body = _ask('agenten', _technical(['vertraege', 'offen']), stream=stream)
    assert sorted(scope for _, scope in retrieval.scopes) == [[], [], ['offen'], ['vertraege', 'offen']]
    assert _documents(body) == {'doc-vertraege', 'doc-offen'}
    assert {subagent['id'] for subagent in body['trace']['agent']['subagents']} == {'eins', 'zwei'}


# --- n8n ----------------------------------------------------------------------------


@_BOTH_ROUTES
def test_an_n8n_flow_gets_the_grant_signed_and_cannot_report_anything_else(retrieval, stream):
    """The flow's own claims are checked against the scope signed for it; a
    source without a space is never believed for a technical identity."""
    retrieval.flow_sources = [
        {'document_id': f'doc-{_name(slug)}', 'chunk_id': 1, 'source': 'x', 'collection': slug} for slug in _DOCUMENTS
    ]
    body = _ask('flow', _technical(['vertraege', 'intern', '__none__']), stream=stream)
    assert _documents(body) == {'doc-vertraege'}
    assert body['trace']['n8n'] == {'dropped_sources': len(_DOCUMENTS) - 1}

    [sent] = retrieval.webhook_calls
    assert sent['allowed_collections'] == ['vertraege']
    assert sent['user'] == {'id': 'ident-1', 'username': 'cognigy', 'team': None, 'teams': []}
    payload = sent['delegation_token'].split('.')[0]
    claims = json.loads(base64.urlsafe_b64decode(payload + '=' * (-len(payload) % 4)))
    assert {key: claims[key] for key in ('kind', 'sub', 'username', 'team', 'teams', 'subject', 'collections', 'bot')} == {
        'kind': 'technical', 'sub': 'ident-1', 'username': 'cognigy', 'team': None, 'teams': [], 'subject': None,
        'collections': ['vertraege'], 'bot': 'flow',
    }


def test_an_n8n_flow_for_an_empty_grant_gets_an_empty_scope(retrieval):
    retrieval.flow_sources = [{'document_id': 'doc-x', 'chunk_id': 1, 'source': 'x', 'collection': None}]
    body = _ask('flow', _technical([]))
    assert body['sources'] == []
    assert retrieval.webhook_calls[0]['allowed_collections'] == []


# --- which bots ----------------------------------------------------------------------


@pytest.mark.parametrize('route', ['/internal/chat', '/internal/chat/stream'])
def test_only_a_granted_bot_answers(retrieval, route):
    """The admin's list alone decides: not whether the bot is public, nor
    anything about the caller that would open a bot for a person."""
    def status(bot_id: str, user: dict) -> tuple[int, dict | None]:
        response = client.post(route, json={'bot_id': bot_id, 'message': 'Hallo!', 'user': user}, headers=AUTH_HEADERS)
        return response.status_code, response.json() if response.status_code != 200 else None

    denied = (403, {'detail': 'bot not available'})
    for rights in ({}, {'is_admin': True}, {'team': 'nur-dieses-team', 'teams': ['nur-dieses-team']}):
        user = _technical(['vertraege'], ['agent'], **rights)
        assert status('direkt', user) == denied  # public
        assert status('geschlossen', user) == denied
    assert status('direkt', _technical(['vertraege'], [])) == denied
    assert status('geschlossen', _technical(['vertraege'], ['geschlossen'])) == (200, None)
    # A person gains nothing by sending the lists.
    person = {'id': 'u-1', 'allowed_bots': ['geschlossen'], 'allowed_collections': ['vertraege']}
    assert status('geschlossen', person) == denied


def test_visible_bots_are_the_granted_ones_that_exist(retrieval):
    response = client.post(
        '/internal/bots/visible', json=_technical([], ['geschlossen', 'flow', 'gibt-es-nicht'], is_admin=True),
        headers=AUTH_HEADERS,
    )
    assert [bot['id'] for bot in response.json()] == ['flow', 'geschlossen']


# --- the caller itself -----------------------------------------------------------------


def test_personal_rights_sent_for_a_technical_identity_are_dropped():
    user = ChatUser(
        kind='technical', id='ident-1', team='t', teams=['t', 'u'], subject='ingest-7', is_admin=True, chat_channel=True,
    )
    assert (user.team, user.teams, user.subject, user.is_admin, user.chat_channel) == (None, [], None, False, False)
    assert user.allowed_bots == user.allowed_collections == []
    person = ChatUser(team='t', teams=['t', 'u'], subject='ingest-7', is_admin=True, chat_channel=True)
    assert person.kind == 'user'
    assert (person.team, person.teams, person.subject, person.is_admin, person.chat_channel) == ('t', ['t', 'u'], 'ingest-7', True, True)


def test_allowed_teams_of_a_technical_identity_never_fall_back_to_the_bots(retrieval):
    user = ChatUser(kind='technical', allowed_bots=['geschlossen'])
    assert chat_service._allowed_teams(load_bot('geschlossen'), user) == []


@pytest.mark.parametrize('fields', [{'kind': 'admin'}, {'kind': None}, {'kind': 'technical', 'allowed_bots': None}])
def test_an_unknown_kind_or_a_malformed_grant_is_rejected(retrieval, fields):
    body = {'bot_id': 'direkt', 'message': 'Hallo!', 'user': {**_technical([]), **fields}}
    assert client.post('/internal/chat', json=body, headers=AUTH_HEADERS).status_code == 422


def test_a_retrieval_outage_is_a_503_not_an_unscoped_answer(retrieval, monkeypatch):
    monkeypatch.setattr('app.services.retrieval_client.httpx.post', lambda *a, **k: _Response({}, 503))
    body = {'bot_id': 'direkt', 'message': _QUESTION, 'user': _technical(['vertraege'])}
    assert client.post('/internal/chat', json=body, headers=AUTH_HEADERS).status_code == 503
