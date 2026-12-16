"""app/mcp_server.py: the MCP tools' own scope resolution (exercised via
direct calls to the underlying functions, with a lightweight duck-typed
stand-in for the MCP Context -- `@mcp_server.tool()` returns the original
function unchanged, so this calls exactly the same code a real MCP call
would) plus one full wire-level round trip proving the server is genuinely
reachable over the MCP-over-HTTP protocol, not merely callable as plain
Python.
"""

from __future__ import annotations

import asyncio
import inspect
import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from httpx2 import ASGITransport, AsyncClient
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from app.mcp_server import list_collections, mcp_app, search
from tests.conftest import fake_response, make_delegation_token


def _ctx(token: str | None):
    if token is None:
        return SimpleNamespace(headers={})
    return SimpleNamespace(headers={'authorization': f'Bearer {token}'})


# --- direct calls: scope resolution + tool logic wired correctly -------------


def test_list_collections_tool_uses_authorization_header_for_scope():
    token = make_delegation_token(team='kundenservice', collections=['handbuch'])
    retrieval_resp = fake_response(
        200, [{'slug': 'handbuch', 'name': 'Handbuch', 'description': None, 'public': True}]
    )

    with patch('app.services.tools.httpx.get', return_value=retrieval_resp):
        result = asyncio.run(list_collections(ctx=_ctx(token)))

    assert result == [{'slug': 'handbuch', 'name': 'Handbuch', 'description': None}]


def test_list_collections_tool_without_authorization_raises_tool_error():
    with pytest.raises(ToolError):
        asyncio.run(list_collections(ctx=_ctx(None)))


def test_technical_identity_without_the_search_scope_is_told_so():
    """Without MCP OAuth no middleware answers 403; the tool call then
    carries the reason instead of "invalid or expired token"."""
    identity = {'active': True, 'identity_id': 'i', 'name': 'n', 'allowed_collections': ['handbuch'], 'scopes': []}
    with patch('app.services.scope.httpx.post', return_value=fake_response(200, identity)):
        with pytest.raises(ToolError, match='^scope not granted$'):
            asyncio.run(list_collections(ctx=_ctx('wti_no-scope-identity-00000000000000000000')))


def test_search_tool_intersects_collection_and_maps_result():
    token = make_delegation_token(collections=['handbuch'])
    retrieval_resp = fake_response(
        200,
        {
            'results': [
                {
                    'chunk_id': 1,
                    'document_id': 'doc-1',
                    'text': 'hallo',
                    'page_start': 2,
                    'page_end': 2,
                    'original_filename': 'handbuch.pdf',
                    'collection': 'handbuch',
                }
            ]
        },
    )
    with patch('app.services.tools.httpx.post', return_value=retrieval_resp) as mock_post:
        result = asyncio.run(search(query='hallo', collection='handbuch', top_k=None, ctx=_ctx(token)))

    assert result['results'][0]['text'] == 'hallo'
    source = result['results'][0]['source']
    assert {key: source[key] for key in ('document', 'document_id', 'chunk_id', 'page', 'collection')} == {
        'document': 'handbuch.pdf',
        'document_id': 'doc-1',
        'chunk_id': 1,
        'page': '2',
        'collection': 'handbuch',
    }
    assert result['results'][0]['rank'] == 1
    assert result['trace'] is None
    assert mock_post.call_args.kwargs['json']['allowed_collections'] == ['handbuch']
    assert 'final_k' not in mock_post.call_args.kwargs['json']


def test_search_tool_forwards_final_k_and_rejects_final_k_above_top_k():
    token = make_delegation_token(collections=['handbuch'])
    with patch('app.services.tools.httpx.post', return_value=fake_response(200, {'results': []})) as mock_post:
        asyncio.run(search(query='x', top_k=10, final_k=3, ctx=_ctx(token)))
        assert mock_post.call_args.kwargs['json']['top_k'] == 10
        assert mock_post.call_args.kwargs['json']['final_k'] == 3

        with pytest.raises(ToolError):
            asyncio.run(search(query='x', top_k=3, final_k=5, ctx=_ctx(token)))


def test_search_tool_with_out_of_scope_collection_returns_empty_never_calls_retrieval():
    token = make_delegation_token(collections=['handbuch'])
    with patch('app.services.tools.httpx.post') as mock_post:
        result = asyncio.run(search(query='x', collection='fremde-collection', top_k=None, ctx=_ctx(token)))

    assert result == {'query': 'x', 'results': [], 'trace': None}
    mock_post.assert_not_called()


def test_search_tool_signature_has_no_team_or_user_parameter_at_all():
    # Structural proof, not just behavioural: the tool's own signature
    # cannot even accept a team/user_id argument -- passing one raises a
    # TypeError (a direct call) or fails MCP-side schema validation (a real
    # tool call) before any scope logic ever runs.
    params = set(inspect.signature(search).parameters)
    assert params == {'query', 'collection', 'top_k', 'final_k', 'ctx'}
    with pytest.raises(TypeError):
        asyncio.run(search(query='x', team='attacker-team', ctx=_ctx(make_delegation_token())))  # type: ignore[call-arg]


def test_tool_blocked_on_a_slow_upstream_does_not_block_the_event_loop():
    """The tools do blocking HTTP; while one call hangs in a slow
    upstream, the event loop must keep serving other coroutines (requests)."""
    token = make_delegation_token(collections=['handbuch'])
    entered, release = threading.Event(), threading.Event()

    def slow_get(*args, **kwargs):
        entered.set()
        if not release.wait(2):
            raise AssertionError('event loop was blocked by the tool call')
        return fake_response(200, [{'slug': 'handbuch', 'name': 'Handbuch', 'description': None, 'public': True}])

    async def scenario():
        call = asyncio.create_task(list_collections(ctx=_ctx(token)))
        for _ in range(100):  # other coroutines still get scheduled meanwhile
            if entered.is_set():
                break
            await asyncio.sleep(0.01)
        assert entered.is_set() and not call.done()
        release.set()
        return await asyncio.wait_for(call, 5)

    with patch('app.services.tools.httpx.get', side_effect=slow_get):
        result = asyncio.run(scenario())

    assert result == [{'slug': 'handbuch', 'name': 'Handbuch', 'description': None}]


# --- request budgets: same bounds as the REST schema -------------


@pytest.mark.parametrize(
    'arguments',
    [
        {'query': 'x' * 2001},
        {'query': ''},
        {'query': 'x', 'top_k': 0},
        {'query': 'x', 'top_k': 201},
        {'query': 'x', 'final_k': 201},
    ],
)
def test_search_tool_rejects_out_of_bounds_arguments_before_any_call(arguments):
    """Validated by the MCP SDK against the tool's own annotations, before
    scope resolution or Weave-Retrieval are touched."""
    from mcp.server.mcpserver.exceptions import ToolError

    from app.mcp_server import mcp_server

    with patch('app.services.tools.httpx.post') as mock_post, patch('app.mcp_server._resolve_scope') as mock_scope:
        with pytest.raises(ToolError):
            asyncio.run(mcp_server.call_tool('search', arguments))
    mock_scope.assert_not_called()
    mock_post.assert_not_called()


def test_search_tool_schema_advertises_the_bounds():
    from app.mcp_server import mcp_server

    tools = {tool.name: tool for tool in asyncio.run(mcp_server.list_tools())}
    properties = tools['search'].input_schema['properties']
    assert properties['query']['maxLength'] == 2000
    assert properties['query']['minLength'] == 1


def test_mcp_body_over_limit_is_413_before_parsing():
    from app.core.body_limit import MAX_REQUEST_BODY_BYTES

    async def _run():
        async with AsyncClient(transport=ASGITransport(app=mcp_app), base_url='http://localhost:8000') as client:
            return await client.post(
                '/mcp',
                content=b' ' * (MAX_REQUEST_BODY_BYTES + 1),
                headers={'content-type': 'application/json', 'accept': 'application/json, text/event-stream'},
            )

    response = asyncio.run(_run())
    assert response.status_code == 413


# --- full wire round trip over the streamable-HTTP transport -----------------


def test_mcp_server_reachable_over_http_end_to_end():
    """Real MCP client <-> server round trip, in-process over the ASGI
    transport (no TCP socket needed): session initialize, tools/list, and a
    tools/call -- proving the server is genuinely reachable over the
    MCP-over-HTTP wire protocol with a real Authorization header, not just
    callable as plain Python functions (the direct-call tests above).
    """
    token = make_delegation_token(team='kundenservice', collections=['handbuch'])
    collections_resp = fake_response(
        200, [{'slug': 'handbuch', 'name': 'Handbuch', 'description': None, 'public': True}]
    )

    async def _run():
        async with mcp_app.router.lifespan_context(mcp_app):
            transport = ASGITransport(app=mcp_app)
            http_client = AsyncClient(
                transport=transport,
                base_url='http://localhost:8000',
                headers={'authorization': f'Bearer {token}'},
            )
            async with streamable_http_client('http://localhost:8000/mcp', http_client=http_client) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    tools = await session.list_tools()
                    assert {t.name for t in tools.tools} == {'list_collections', 'search'}

                    with patch('app.services.tools.httpx.get', return_value=collections_resp):
                        result = await session.call_tool('list_collections', {})

                    assert result.is_error is False
                    assert result.structured_content == {
                        'result': [{'slug': 'handbuch', 'name': 'Handbuch', 'description': None}]
                    }

    asyncio.run(_run())


def test_mcp_server_token_never_appears_in_a_scope_error_message():
    marker = 'SENTINEL-MCP-TOKEN-should-never-be-logged'
    # No dot in `marker` -> resolved as a Personal-Token, which would
    # otherwise reach out to Weave-API; mocked here purely so this test
    # never depends on real network access, not because the log-leak
    # guarantee itself differs between the two token kinds.
    with patch('app.services.scope.httpx.post', return_value=fake_response(200, {'active': False})):
        with pytest.raises(ToolError) as excinfo:
            asyncio.run(search(query='x', ctx=_ctx(marker)))
    assert marker not in str(excinfo.value)


def test_anticipated_tool_errors_reach_the_client_without_a_traceback(caplog):
    """Scope and argument errors are raised as the SDK's
    ToolError, so a real client session sees the fixed message (not just
    "Error executing tool <name>") and the server logs no traceback."""
    import logging

    from mcp import Client

    from app.mcp_server import mcp_server

    token = make_delegation_token(collections=['handbuch'])

    async def _run():
        # In-process session: the transport carries no HTTP headers, so the
        # first call resolves an absent Authorization header.
        async with Client(mcp_server) as client:
            no_token = await client.call_tool('search', {'query': 'x'})
            with patch('app.mcp_server._authorization_from_context', return_value=f'Bearer {token}'), patch(
                'app.services.tools.httpx.post'
            ) as mock_post:
                bad_k = await client.call_tool('search', {'query': 'x', 'top_k': 3, 'final_k': 5})
            mock_post.assert_not_called()
            return no_token, bad_k

    with caplog.at_level(logging.INFO):
        no_token, bad_k = asyncio.run(_run())

    assert no_token.is_error is True
    assert no_token.content[0].text == 'Error executing tool search: invalid or expired token'
    assert bad_k.is_error is True
    assert bad_k.content[0].text == 'Error executing tool search: final_k must be <= top_k'
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR or r.exc_info]


def test_any_replica_answers_a_call_from_a_session_it_never_saw():
    """stateless_http: a client that initialized against one replica and is
    routed to another by the load balancer still gets its answer -- no
    in-memory session lookup, no 404 "Session not found"."""
    from app.mcp_server import mcp_server

    manager = mcp_server.session_manager
    assert manager.stateless is True
    assert manager.json_response is True

    # The production app's session manager can only run once per process
    # (the end-to-end test above does); a fresh server with the same flags
    # stands in for "another replica".
    replica = MCPServer(name='another replica')
    replica.add_tool(list_collections)
    replica.add_tool(search)
    app = replica.streamable_http_app(stateless_http=True, json_response=True)
    token = make_delegation_token(team='kundenservice', collections=['handbuch'])

    async def _run():
        async with app.router.lifespan_context(app):
            async with AsyncClient(transport=ASGITransport(app=app), base_url='http://localhost:8000') as client:
                return await client.post(
                    '/mcp',
                    json={'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'},
                    headers={
                        'authorization': f'Bearer {token}',
                        'accept': 'application/json, text/event-stream',
                        'mcp-protocol-version': '2025-06-18',
                        'mcp-session-id': 'session-from-another-replica',
                    },
                )

    response = asyncio.run(_run())
    assert response.status_code == 200, response.text
    assert {tool['name'] for tool in response.json()['result']['tools']} == {'list_collections', 'search'}


# --- "Nur im Chat": external callers never reach chat-only spaces -------------


class _FakeUpstreams:
    """Weave-API introspection + Weave-Retrieval, honouring
    `include_chat_only` exactly like the real GET /api/v1/collections: the
    caller's team may read 'handbuch' and the chat-only space 'intern'."""

    def __init__(self) -> None:
        self.collection_params: list[dict] = []
        self.searches: list[dict] = []

    def get(self, url, **kwargs):
        params = dict(kwargs.get('params') or {})
        self.collection_params.append(params)
        rows = [{'slug': 'handbuch', 'name': 'Handbuch', 'description': None, 'public': False, 'chat_only': False}]
        if params.get('include_chat_only') == 'true':
            rows.append({'slug': 'intern', 'name': 'Intern', 'description': None, 'public': False, 'chat_only': True})
        return fake_response(200, rows)

    def post(self, url, **kwargs):
        if url.endswith('/internal/tokens/introspect'):
            return fake_response(200, {'active': True, 'user_id': 'u-1', 'username': 'mitarbeiter', 'team': 'support'}, method='POST')
        self.searches.append(kwargs['json'])
        hits = [
            {'chunk_id': 1, 'document_id': f'doc-{slug}', 'text': f'aus {slug}', 'collection': slug}
            for slug in kwargs['json']['allowed_collections']
        ]
        return fake_response(200, {'results': hits}, method='POST')


def test_personal_token_over_mcp_and_rest_never_returns_chat_only_content():
    """An external service using an employee's Personal-Token (or MCP-OAuth,
    same lookup) gets neither listing nor search hits from a "Nur im Chat"
    space, not even when naming it -- over MCP and over the REST mirror."""
    from tests.conftest import TOOLS_SERVICE_HEADERS, client

    upstream = _FakeUpstreams()
    with patch('httpx.get', side_effect=upstream.get), patch('httpx.post', side_effect=upstream.post):
        ctx = _ctx('personal-token-of-an-employee-00')
        listed = asyncio.run(list_collections(ctx=ctx))
        everything = asyncio.run(search(query='intern', collection=None, top_k=None, ctx=ctx))
        named = asyncio.run(search(query='intern', collection='intern', top_k=None, ctx=ctx))
        rest = client.post(
            '/api/v1/tools/search',
            json={'query': 'intern', 'collection': 'intern'},
            headers={**TOOLS_SERVICE_HEADERS, 'Authorization': 'Bearer personal-token-of-an-employee-00'},
        )

    assert [row['slug'] for row in listed] == ['handbuch']
    assert {hit['source']['collection'] for hit in everything['results']} == {'handbuch'}
    assert named['results'] == []
    assert rest.status_code == 200 and rest.json()['results'] == []
    assert all(search_body['allowed_collections'] == ['handbuch'] for search_body in upstream.searches)
    assert all('include_chat_only' not in params for params in upstream.collection_params)
