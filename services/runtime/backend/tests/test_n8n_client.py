"""Unit tests for app/services/n8n_client.py's `run_flow` -- httpx.post
mocked (mirrors tests/test_llm.py's own OpenAICompatibleLLM tests and
tests/test_retrieval_client.py's `_FakeResponse` pattern), no real network
call anywhere in this file. Covers: the request body/headers actually sent
(scope, delegation token, signature), response parsing (success, missing/
invalid `sources`), and the N8nUnavailable/N8nError split for failure
responses -- plus the explicit regression guard the task calls for: the
delegation token never appears in a log record or in any exception message
this module raises.
"""

import base64
import hashlib
import hmac
import json
import logging
import re
import time

import httpx
import pytest

from app.core.config import settings
from app.schemas.bot import BotConfig
from app.schemas.chat import ChatUser
from app.services.delegation import DelegationConfigError
from app.services.n8n_client import N8nError, N8nUnavailable, run_flow

_SECRET = 'unit-test-delegation-secret'
_WEBHOOK_SECRET = 'unit-test-n8n-webhook-secret'
_WEBHOOK_URL = 'https://n8n.example.test/webhook/agent'


@pytest.fixture(autouse=True)
def _n8n_settings(monkeypatch):
    monkeypatch.setattr(settings, 'weave_delegation_secret', _SECRET)
    monkeypatch.setattr(settings, 'weave_n8n_webhook_secret', _WEBHOOK_SECRET)
    monkeypatch.setattr(settings, 'delegation_token_ttl_seconds', 300)
    monkeypatch.setattr(settings, 'tools_base_url', 'https://weave-tools.internal.example.com')


def _bot(*, timeout_seconds: int = 120) -> BotConfig:
    return BotConfig.model_validate(
        {
            'id': 'n8n-agent',
            'name': 'n8n Agent',
            'model': {'provider': 'n8n', 'model': 'n8n-agent-flow'},
            'system_prompt': 'Delegates to n8n.',
            'n8n': {'webhook_url': _WEBHOOK_URL, 'timeout_seconds': timeout_seconds},
        }
    )


def _bot_with_n8n_token() -> BotConfig:
    return BotConfig.model_validate({
        'id': 'n8n-agent', 'name': 'n8n Agent',
        'model': {'provider': 'n8n', 'model': 'n8n-agent-flow'},
        'system_prompt': 'Delegates to n8n.',
        'n8n': {'webhook_url': _WEBHOOK_URL, 'auth_token': 'n8n-secret-token'},
    })


class _FakeResponse:
    """Mirrors tests/test_retrieval_client.py's/tests/test_llm.py's own
    identical helper -- just enough of an httpx.Response for this module's
    own parsing."""

    def __init__(self, status_code: int, json_data=None, text: str = '') -> None:
        self.status_code = status_code
        self._json_data = json_data
        self.text = text

    def json(self):
        if self._json_data is None:
            raise ValueError('no json body on this fake response')
        return self._json_data


def _source(**overrides) -> dict:
    source = {'document_id': 'doc-1', 'chunk_id': 1, 'source': 'confluence', 'score': 0.9}
    source.update(overrides)
    return source


# --- request body / headers ---------------------------------------------------


def test_run_flow_posts_to_the_bots_own_webhook_url(monkeypatch):
    captured = {}

    def _fake_post(url, content=None, headers=None, timeout=None):
        captured['url'] = url
        captured['timeout'] = timeout
        return _FakeResponse(200, {'answer': 'hi'})

    monkeypatch.setattr('app.services.n8n_client.httpx.post', _fake_post)
    run_flow(_bot(timeout_seconds=45), 'hello', [], ChatUser(id='u-1'), ['vertraege'])

    assert captured['url'] == _WEBHOOK_URL
    assert captured['timeout'] == 45  # bot.n8n.timeout_seconds, not settings.llm_timeout_seconds


def test_run_flow_body_carries_message_history_user_bot_id_and_scope(monkeypatch):
    captured = {}

    def _fake_post(url, content=None, headers=None, timeout=None):
        captured['body'] = json.loads(content)
        return _FakeResponse(200, {'answer': 'hi'})

    monkeypatch.setattr('app.services.n8n_client.httpx.post', _fake_post)
    history = [{'role': 'user', 'content': 'first'}, {'role': 'assistant', 'content': 'second'}]
    user = ChatUser(id='u-1', username='j.schmidt', team='legal')

    run_flow(_bot(), 'what next', history, user, ['vertraege', '__none__'])

    body = captured['body']
    assert body['message'] == 'what next'
    assert body['history'] == history
    assert body['user'] == {'id': 'u-1', 'username': 'j.schmidt', 'team': 'legal', 'teams': ['legal']}
    assert body['bot_id'] == 'n8n-agent'
    assert body['allowed_collections'] == ['vertraege', '__none__']
    assert body['tools_base_url'] == 'https://weave-tools.internal.example.com'
    assert isinstance(body['delegation_token'], str) and body['delegation_token']


def test_run_flow_delegation_token_embeds_the_same_scope_and_bot_id(monkeypatch):
    captured = {}

    def _fake_post(url, content=None, headers=None, timeout=None):
        captured['body'] = json.loads(content)
        return _FakeResponse(200, {'answer': 'hi'})

    monkeypatch.setattr('app.services.n8n_client.httpx.post', _fake_post)
    run_flow(_bot(), 'hi', [], ChatUser(id='u-1', team='legal'), ['vertraege'])

    token = captured['body']['delegation_token']
    payload_b64 = token.split('.')[0]
    padding = '=' * (-len(payload_b64) % 4)
    payload = json.loads(base64.urlsafe_b64decode(payload_b64 + padding))
    assert payload['collections'] == ['vertraege']
    assert payload['bot'] == 'n8n-agent'
    assert payload['sub'] == 'u-1'
    assert payload['team'] == 'legal'


@pytest.mark.parametrize('timeout_seconds, expected_ttl', [(30, 40), (600, 300)])
def test_run_flow_delegation_token_does_not_outlive_the_blocking_call(monkeypatch, timeout_seconds, expected_ttl):
    # A revoked/deactivated user's rights must not linger in the flow for
    # the full default TTL once Runtime has given up on the call anyway.
    captured = {}

    def _fake_post(url, content=None, headers=None, timeout=None):
        captured['body'] = json.loads(content)
        return _FakeResponse(200, {'answer': 'hi'})

    monkeypatch.setattr('app.services.n8n_client.httpx.post', _fake_post)
    run_flow(_bot(timeout_seconds=timeout_seconds), 'hi', [], ChatUser(id='u-1', subject='ingest-7'), ['vertraege'])

    payload_b64 = captured['body']['delegation_token'].split('.')[0]
    payload = json.loads(base64.urlsafe_b64decode(payload_b64 + '=' * (-len(payload_b64) % 4)))
    assert payload['exp'] - payload['iat'] == expected_ttl
    assert payload['subject'] == 'ingest-7'


def _capture_two_requests(monkeypatch) -> list[dict]:
    captured = []

    def _fake_post(url, content=None, headers=None, timeout=None):
        captured.append({'content': content, 'headers': headers})
        return _FakeResponse(200, {'answer': 'hi'})

    monkeypatch.setattr('app.services.n8n_client.httpx.post', _fake_post)
    run_flow(_bot(), 'hi', [], ChatUser(id='u-1'), ['vertraege'])
    run_flow(_bot(), 'hi', [], ChatUser(id='u-1'), ['vertraege'])
    return captured


def _v3(secret: bytes, headers: dict, body: bytes) -> str:
    signed = (
        f"v3\n{headers['X-Weave-Timestamp']}\n{headers['X-Weave-Event-Id']}\n{headers['X-Weave-Bot-Id']}\n".encode()
        + body
    )
    return 'v3=' + hmac.new(secret, signed, hashlib.sha256).hexdigest()


def test_run_flow_signs_contract_v3_over_timestamp_event_id_bot_id_and_exact_body(monkeypatch):
    before = int(time.time())
    first, second = _capture_two_requests(monkeypatch)
    for request in (first, second):
        headers = request['headers']
        assert hmac.compare_digest(headers['X-Weave-Signature'], _v3(_WEBHOOK_SECRET.encode(), headers, request['content']))
        assert headers['X-Weave-Bot-Id'] == 'n8n-agent' == json.loads(request['content'])['bot_id']
        assert before <= int(headers['X-Weave-Timestamp']) <= int(time.time())
        assert re.fullmatch(r'[0-9a-f]{32}', headers['X-Weave-Event-Id'])
    # Unique per request: a repeated event ID is always a replay.
    assert first['headers']['X-Weave-Event-Id'] != second['headers']['X-Weave-Event-Id']


def test_run_flow_signature_is_neither_the_old_scheme_nor_keyed_with_the_delegation_secret(monkeypatch):
    # Not verifiable with WEAVE_DELEGATION_SECRET, and the
    # stage-1 scheme (bare hex HMAC over the body) no longer matches.
    (request, _) = _capture_two_requests(monkeypatch)
    headers, body = request['headers'], request['content']
    signature = headers['X-Weave-Signature']
    assert not hmac.compare_digest(signature, _v3(_SECRET.encode(), headers, body))
    assert not hmac.compare_digest(signature, _v3(b'wrong-secret', headers, body))
    old_scheme = hmac.new(_WEBHOOK_SECRET.encode(), body, hashlib.sha256).hexdigest()
    assert old_scheme not in signature


def test_run_flow_content_type_header_is_json(monkeypatch):
    captured = {}

    def _fake_post(url, content=None, headers=None, timeout=None):
        captured['headers'] = headers
        return _FakeResponse(200, {'answer': 'hi'})

    monkeypatch.setattr('app.services.n8n_client.httpx.post', _fake_post)
    run_flow(_bot(), 'hi', [], ChatUser(id='u-1'), [])
    assert captured['headers']['Content-Type'] == 'application/json'


def test_run_flow_sends_configured_bearer_token(monkeypatch):
    captured = {}

    def _fake_post(url, content=None, headers=None, timeout=None):
        captured['headers'] = headers
        return _FakeResponse(200, {'answer': 'hi'})

    monkeypatch.setattr('app.services.n8n_client.httpx.post', _fake_post)
    run_flow(_bot_with_n8n_token(), 'hi', [], ChatUser(id='u-1'), [])

    assert captured['headers']['Authorization'] == 'Bearer n8n-secret-token'


def test_run_flow_propagates_delegation_config_error_when_secret_missing(monkeypatch):
    monkeypatch.setattr(settings, 'weave_delegation_secret', '')

    def _unexpected_post(*args, **kwargs):
        raise AssertionError('must never call the webhook without a valid delegation token')

    monkeypatch.setattr('app.services.n8n_client.httpx.post', _unexpected_post)
    with pytest.raises(DelegationConfigError):
        run_flow(_bot(), 'hi', [], ChatUser(id='u-1'), [])


# --- response parsing ---------------------------------------------------------


def test_run_flow_parses_answer_and_sources(monkeypatch):
    monkeypatch.setattr(
        'app.services.n8n_client.httpx.post',
        lambda *a, **k: _FakeResponse(200, {'answer': 'the answer', 'sources': [_source(chunk_id=1), _source(chunk_id=2)]}),
    )
    result = run_flow(_bot(), 'hi', [], ChatUser(id='u-1'), [])
    assert result.answer == 'the answer'
    assert len(result.sources) == 2
    assert result.sources[0].document_id == 'doc-1'


def test_run_flow_missing_sources_field_defaults_to_empty_list(monkeypatch):
    monkeypatch.setattr('app.services.n8n_client.httpx.post', lambda *a, **k: _FakeResponse(200, {'answer': 'hi'}))
    result = run_flow(_bot(), 'hi', [], ChatUser(id='u-1'), [])
    assert result.sources == []


def test_run_flow_null_sources_field_defaults_to_empty_list(monkeypatch):
    monkeypatch.setattr(
        'app.services.n8n_client.httpx.post', lambda *a, **k: _FakeResponse(200, {'answer': 'hi', 'sources': None})
    )
    result = run_flow(_bot(), 'hi', [], ChatUser(id='u-1'), [])
    assert result.sources == []


def test_run_flow_non_dict_response_raises_n8n_error(monkeypatch):
    monkeypatch.setattr('app.services.n8n_client.httpx.post', lambda *a, **k: _FakeResponse(200, ['not', 'a', 'dict']))
    with pytest.raises(N8nError):
        run_flow(_bot(), 'hi', [], ChatUser(id='u-1'), [])


def test_run_flow_missing_answer_field_raises_n8n_error(monkeypatch):
    monkeypatch.setattr('app.services.n8n_client.httpx.post', lambda *a, **k: _FakeResponse(200, {'sources': []}))
    with pytest.raises(N8nError):
        run_flow(_bot(), 'hi', [], ChatUser(id='u-1'), [])


def test_run_flow_non_string_answer_field_raises_n8n_error(monkeypatch):
    monkeypatch.setattr('app.services.n8n_client.httpx.post', lambda *a, **k: _FakeResponse(200, {'answer': 42}))
    with pytest.raises(N8nError):
        run_flow(_bot(), 'hi', [], ChatUser(id='u-1'), [])


def test_run_flow_non_list_sources_field_raises_n8n_error(monkeypatch):
    monkeypatch.setattr(
        'app.services.n8n_client.httpx.post', lambda *a, **k: _FakeResponse(200, {'answer': 'hi', 'sources': 'nope'})
    )
    with pytest.raises(N8nError):
        run_flow(_bot(), 'hi', [], ChatUser(id='u-1'), [])


def test_run_flow_source_entry_missing_required_fields_raises_n8n_error(monkeypatch):
    monkeypatch.setattr(
        'app.services.n8n_client.httpx.post',
        lambda *a, **k: _FakeResponse(200, {'answer': 'hi', 'sources': [{'source': 'confluence'}]}),
    )
    with pytest.raises(N8nError):
        run_flow(_bot(), 'hi', [], ChatUser(id='u-1'), [])


def test_run_flow_non_json_response_raises_n8n_error(monkeypatch):
    monkeypatch.setattr('app.services.n8n_client.httpx.post', lambda *a, **k: _FakeResponse(200, text='not json'))
    with pytest.raises(N8nError):
        run_flow(_bot(), 'hi', [], ChatUser(id='u-1'), [])


# --- unavailable vs. error split ----------------------------------------------


def test_run_flow_connection_error_raises_n8n_unavailable(monkeypatch):
    def _connection_refused(*args, **kwargs):
        raise httpx.ConnectError('connection refused')

    monkeypatch.setattr('app.services.n8n_client.httpx.post', _connection_refused)
    with pytest.raises(N8nUnavailable):
        run_flow(_bot(), 'hi', [], ChatUser(id='u-1'), [])


def test_run_flow_timeout_raises_n8n_unavailable(monkeypatch):
    def _timeout(*args, **kwargs):
        raise httpx.TimeoutException('timed out')

    monkeypatch.setattr('app.services.n8n_client.httpx.post', _timeout)
    with pytest.raises(N8nUnavailable):
        run_flow(_bot(), 'hi', [], ChatUser(id='u-1'), [])


@pytest.mark.parametrize('status_code', [500, 502, 503])
def test_run_flow_5xx_raises_n8n_unavailable(monkeypatch, status_code):
    monkeypatch.setattr('app.services.n8n_client.httpx.post', lambda *a, **k: _FakeResponse(status_code, text='boom'))
    with pytest.raises(N8nUnavailable):
        run_flow(_bot(), 'hi', [], ChatUser(id='u-1'), [])


@pytest.mark.parametrize('status_code', [400, 401, 404, 422])
def test_run_flow_4xx_raises_n8n_error(monkeypatch, status_code):
    monkeypatch.setattr('app.services.n8n_client.httpx.post', lambda *a, **k: _FakeResponse(status_code, text='bad'))
    with pytest.raises(N8nError):
        run_flow(_bot(), 'hi', [], ChatUser(id='u-1'), [])


# --- the delegation token must never leak into a log or an error message ----


def test_run_flow_token_never_appears_in_the_n8n_unavailable_message(monkeypatch, caplog):
    captured = {}

    def _connection_refused(url, content=None, headers=None, timeout=None):
        captured['content'] = content
        raise httpx.ConnectError('connection refused')

    monkeypatch.setattr('app.services.n8n_client.httpx.post', _connection_refused)
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(N8nUnavailable) as exc_info:
            run_flow(_bot(), 'hi', [], ChatUser(id='u-1'), ['vertraege'])

    token = json.loads(captured['content'])['delegation_token']
    assert token not in str(exc_info.value)
    for record in caplog.records:
        assert token not in record.getMessage()


def test_run_flow_token_never_appears_in_the_n8n_error_message(monkeypatch, caplog):
    captured = {}

    def _fake_post(url, content=None, headers=None, timeout=None):
        captured['content'] = content
        return _FakeResponse(400, text='bad request')

    monkeypatch.setattr('app.services.n8n_client.httpx.post', _fake_post)
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(N8nError) as exc_info:
            run_flow(_bot(), 'hi', [], ChatUser(id='u-1'), ['vertraege'])

    token = json.loads(captured['content'])['delegation_token']
    assert token not in str(exc_info.value)
    for record in caplog.records:
        assert token not in record.getMessage()


def test_run_flow_token_never_appears_in_any_log_record_on_success(monkeypatch, caplog):
    captured = {}

    def _fake_post(url, content=None, headers=None, timeout=None):
        captured['content'] = content
        return _FakeResponse(200, {'answer': 'hi'})

    monkeypatch.setattr('app.services.n8n_client.httpx.post', _fake_post)
    with caplog.at_level(logging.DEBUG):
        run_flow(_bot(), 'hi', [], ChatUser(id='u-1'), ['vertraege'])

    token = json.loads(captured['content'])['delegation_token']
    for record in caplog.records:
        assert token not in record.getMessage()


def test_signature_refuses_an_empty_delegation_secret(monkeypatch):
    # Regression: an empty key still produces a valid HMAC, so _signature
    # must fail closed on its own rather than relying on run_flow minting a
    # token first.
    from app.services import n8n_client
    from app.services.delegation import DelegationConfigError

    monkeypatch.setattr(n8n_client.settings, 'weave_delegation_secret', '')
    with pytest.raises(DelegationConfigError):
        n8n_client._signature_headers(b'{"any":"body"}', 'n8n-agent')


def test_signature_refuses_an_empty_webhook_secret(monkeypatch):
    # No fallback to the delegation secret when the webhook key is unset.
    from app.services import n8n_client

    monkeypatch.setattr(n8n_client.settings, 'weave_n8n_webhook_secret', '')
    with pytest.raises(DelegationConfigError, match='WEAVE_N8N_WEBHOOK_SECRET is not configured'):
        n8n_client._signature_headers(b'{"any":"body"}', 'n8n-agent')


def test_signature_refuses_a_webhook_secret_equal_to_the_delegation_secret(monkeypatch):
    # Identical keys would let every n8n flow mint delegation tokens -- fail closed.
    from app.services import n8n_client

    monkeypatch.setattr(n8n_client.settings, 'weave_n8n_webhook_secret', _SECRET)
    with pytest.raises(DelegationConfigError, match='equals or contains WEAVE_DELEGATION_SECRET'):
        n8n_client._signature_headers(b'{"any":"body"}', 'n8n-agent')


@pytest.mark.parametrize('derive', [
    lambda d: d + ' ', lambda d: ' ' + d, lambda d: d + 'x', lambda d: 'x' + d + 'y', lambda d: d[1:],
])
def test_signature_refuses_a_webhook_secret_overlapping_the_delegation_secret(monkeypatch, derive):
    # A webhook key that contains (or is contained in) the
    # delegation key hands it to every n8n flow just like an equal one.
    from app.services import n8n_client

    monkeypatch.setattr(n8n_client.settings, 'weave_n8n_webhook_secret', derive(_SECRET))
    with pytest.raises(DelegationConfigError, match='equals or contains'):
        n8n_client._signature_headers(b'{"any":"body"}', 'n8n-agent')


@pytest.mark.parametrize('blank', [' ', '   ', '\t\n'])
def test_signature_refuses_whitespace_only_keys(monkeypatch, blank):
    # Blanks are no key -- same refusal as an empty value.
    from app.services import n8n_client

    monkeypatch.setattr(n8n_client.settings, 'weave_n8n_webhook_secret', blank)
    with pytest.raises(DelegationConfigError, match='WEAVE_N8N_WEBHOOK_SECRET is not configured'):
        n8n_client._signature_headers(b'{"any":"body"}', 'n8n-agent')
    monkeypatch.setattr(n8n_client.settings, 'weave_n8n_webhook_secret', _WEBHOOK_SECRET)
    monkeypatch.setattr(n8n_client.settings, 'weave_delegation_secret', blank)
    with pytest.raises(DelegationConfigError, match='WEAVE_DELEGATION_SECRET is not configured'):
        n8n_client._signature_headers(b'{"any":"body"}', 'n8n-agent')


@pytest.mark.parametrize('webhook_secret', ['', '   ', _SECRET])
def test_run_flow_sends_nothing_when_the_webhook_key_is_misconfigured(monkeypatch, webhook_secret):
    monkeypatch.setattr(settings, 'weave_n8n_webhook_secret', webhook_secret)

    def _unexpected_post(*args, **kwargs):
        raise AssertionError('must never call the webhook with a missing or shared webhook key')

    monkeypatch.setattr('app.services.n8n_client.httpx.post', _unexpected_post)
    with pytest.raises(DelegationConfigError):
        run_flow(_bot(), 'hi', [], ChatUser(id='u-1'), [])


# --- Effective configuration: whenever
# `scripts/weave_config.py check` accepts an env file, Weave-Runtime's own
# settings loader reads exactly the same webhook key from it.

def _load_weave_config():
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[4] / 'scripts'))
    import weave_config

    return weave_config


@pytest.mark.parametrize('variant', ['plain', 'case', 'comment', 'quoted', 'multiline', 'crlf'])
def test_config_tool_accepts_only_files_the_runtime_loader_reads_identically(tmp_path, monkeypatch, variant):
    import secrets

    from app.core.config import Settings

    weave_config = _load_weave_config()
    key, other = secrets.token_urlsafe(48), secrets.token_urlsafe(48)
    text = {
        'plain': f'WEAVE_N8N_WEBHOOK_SECRET={key}\n',
        'case': f'WEAVE_N8N_WEBHOOK_SECRET={key}\nweave_n8n_webhook_secret={other}\n',
        'comment': f'WEAVE_N8N_WEBHOOK_SECRET={key} # comment\n',
        'quoted': f"WEAVE_N8N_WEBHOOK_SECRET='{key}'\n",
        'multiline': f'NOTES="a\nWEAVE_N8N_WEBHOOK_SECRET={other}\nb"\nWEAVE_N8N_WEBHOOK_SECRET={key}\n',
        'crlf': f'WEAVE_N8N_WEBHOOK_SECRET={key}\r\n',
    }[variant]
    monkeypatch.delenv('WEAVE_N8N_WEBHOOK_SECRET', raising=False)
    env = tmp_path / '.env'
    env.write_bytes(text.encode('utf-8'))
    values, problems = weave_config.read_key_lines(env)
    loaded = Settings(_env_file=env).weave_n8n_webhook_secret
    if variant == 'plain':
        assert problems == [] and loaded == values['WEAVE_N8N_WEBHOOK_SECRET'] == key
    else:
        assert problems, f'{variant}: the tool must refuse what it cannot read like the service'


# Single-file form: the check
# of the one key source file and the Runtime loader agree on BOTH effective
# keys for every synthetic file -- including a quoted foreign name opening a
# multi-line value. Whatever the check accepts, the production Settings read
# identically; a file in which the loader finds another or no key is never
# accepted.


@pytest.mark.parametrize('var', ['WEAVE_DELEGATION_SECRET', 'WEAVE_N8N_WEBHOOK_SECRET'])
def test_key_file_check_and_runtime_loader_agree_on_every_synthetic_file(tmp_path, monkeypatch, var):
    import secrets

    from app.core.config import Settings

    weave_config = _load_weave_config()
    for name in ('WEAVE_DELEGATION_SECRET', 'WEAVE_N8N_WEBHOOK_SECRET', var.lower()):
        monkeypatch.delenv(name, raising=False)
    keys = {'WEAVE_DELEGATION_SECRET': secrets.token_urlsafe(48), 'WEAVE_N8N_WEBHOOK_SECRET': secrets.token_urlsafe(48)}
    other_var = next(v for v in keys if v != var)
    stray = secrets.token_urlsafe(48)
    openers = ['', "'NOTES'='first", '"NOTES"="first', "NOTES='first", "export NOTES='first", "NOTES='a\\'", '# c']
    inners = ['', f'{var}={keys[var]}', f'{var}={stray}', f"'{var}'={stray}", f'{var.lower()}={stray}']
    closers = ['', "last'", 'last"']
    tails = ['', f'{var}={keys[var]}']
    accepted = 0
    i = 0
    for opener in openers:
        for inner in inners:
            for closer in closers:
                for tail in tails:
                    lines = [line for line in (opener, inner, closer, tail, f'{other_var}={keys[other_var]}') if line]
                    text = '\n'.join(lines) + '\n'
                    i += 1
                    env = tmp_path / f'source-{i}.env'
                    env.write_bytes(text.encode('utf-8'))
                    findings = weave_config.key_file_findings(env)
                    loaded = getattr(Settings(_env_file=env), var.lower())
                    checked = weave_config.read_key_lines(env)[0].get(var)
                    if not findings:
                        accepted += 1
                        assert loaded and loaded == checked, f'check accepted, Runtime loads another {var}:\n{text!r}'
                    if not loaded or loaded != checked:
                        assert findings, f'Runtime loads no/another {var}, check must refuse:\n{text!r}'
    assert accepted >= 2


def test_env_file_from_before_key_separation_fails_the_check_and_loads_no_webhook_key(tmp_path, monkeypatch, capsys):
    # A deploy/.env from the release before the key separation (no webhook
    # key) passed the checks while Runtime's loader read an empty webhook key.
    # The obligation is fixed: both CLI checks exit 1, without weave.yaml
    # having any say in it.
    import secrets

    from app.core.config import Settings

    weave_config = _load_weave_config()
    for name in ('WEAVE_DELEGATION_SECRET', 'WEAVE_N8N_WEBHOOK_SECRET'):
        monkeypatch.delenv(name, raising=False)
    env = tmp_path / '.env'
    env.write_text(f'WEAVE_DELEGATION_SECRET={secrets.token_urlsafe(48)}\n', encoding='utf-8')
    assert Settings(_env_file=env).weave_n8n_webhook_secret == ''
    assert weave_config.main(['check', '--keys-only', '--env-file', str(env)]) == 1
    assert 'WEAVE_N8N_WEBHOOK_SECRET fehlt' in capsys.readouterr().out
    assert weave_config.key_file_findings(env)
