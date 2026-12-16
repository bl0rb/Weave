"""Signing key separation regressions: Weave-Tools accepts a
Delegations-Token only when it is signed with its own
WEAVE_DELEGATION_SECRET. A token signed with the n8n webhook key -- the key
every n8n flow holds to verify `X-Weave-Signature` -- must be rejected on
every surface (scope resolver, REST, MCP), however plausible its claims are.
No previous/legacy key is accepted (hard cutover).
"""

from __future__ import annotations

import asyncio
import secrets
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from app.core.config import Settings, settings
from app.mcp_server import search as mcp_search
from app.services import scope as scope_module
from app.services.scope import _GENERIC_AUTH_ERROR, ScopeConfigurationError, ScopeError, resolve_scope
from tests.conftest import (
    TOOLS_SERVICE_HEADERS,
    WEAVE_DELEGATION_SECRET,
    client,
    current_delegation_payload,
    forge_delegation_token_with_key,
    make_delegation_token,
    sign_delegation_payload,
)

N8N_WEBHOOK_SECRET = b'n8n-webhook-secret-known-to-every-flow'
RETIRED_SHARED_SECRET = b'old-shared-secret-from-before-ap-01'


@pytest.mark.parametrize('foreign_key', [N8N_WEBHOOK_SECRET, RETIRED_SHARED_SECRET])
def test_token_signed_with_a_foreign_key_is_rejected_by_the_resolver(foreign_key):
    assert foreign_key != WEAVE_DELEGATION_SECRET.encode()
    forged = forge_delegation_token_with_key(foreign_key)
    with pytest.raises(ScopeError) as excinfo:
        resolve_scope(f'Bearer {forged}')
    assert str(excinfo.value) == _GENERIC_AUTH_ERROR


def test_token_signed_with_the_n8n_webhook_key_is_rejected_over_rest_without_reaching_retrieval():
    forged = forge_delegation_token_with_key(N8N_WEBHOOK_SECRET)
    with patch('app.services.tools.httpx.post') as mock_post, patch('app.services.tools.httpx.get') as mock_get:
        search = client.post(
            '/api/v1/tools/search',
            json={'query': 'Gehaltsliste', 'collection': 'streng-geheime-collection'},
            headers={**TOOLS_SERVICE_HEADERS, 'Authorization': f'Bearer {forged}'},
        )
        collections = client.get(
            '/api/v1/tools/collections',
            headers={**TOOLS_SERVICE_HEADERS, 'Authorization': f'Bearer {forged}'},
        )
    assert search.status_code == 401
    assert collections.status_code == 401
    mock_post.assert_not_called()
    mock_get.assert_not_called()


def test_token_signed_with_the_n8n_webhook_key_is_rejected_over_mcp_without_reaching_retrieval(monkeypatch):
    # The registry re-check (stubbed by the autouse fixture) must not even be
    # consulted: the signature check comes first.
    registry_calls = []
    monkeypatch.setattr(
        scope_module, '_currently_delegated_collections', lambda payload: registry_calls.append(payload) or []
    )
    forged = forge_delegation_token_with_key(N8N_WEBHOOK_SECRET)
    ctx = SimpleNamespace(headers={'authorization': f'Bearer {forged}'})
    with patch('app.services.tools.httpx.post') as mock_post, patch('app.services.tools.httpx.get') as mock_get:
        with pytest.raises(ToolError) as excinfo:
            asyncio.run(mcp_search(query='Gehaltsliste', ctx=ctx))
    assert str(excinfo.value) == _GENERIC_AUTH_ERROR
    assert registry_calls == []
    mock_post.assert_not_called()
    mock_get.assert_not_called()


@pytest.mark.parametrize('blank', [' ', '   ', '\t\n'])
def test_whitespace_only_delegation_secret_is_a_configuration_error(monkeypatch, blank):
    # A key of blanks is predictable -- treated exactly like an
    # unset key (503-class configuration error), never used as HMAC key.
    monkeypatch.setattr(settings, 'weave_delegation_secret', blank)
    forged = forge_delegation_token_with_key(blank.encode())
    with pytest.raises(ScopeConfigurationError):
        resolve_scope(f'Bearer {forged}')


def test_rotating_the_delegation_secret_invalidates_tokens_of_the_old_secret(monkeypatch):
    # Hard cutover: once the delegation key is replaced, a token minted with
    # the old value is dead immediately -- there is no previous-key window.
    monkeypatch.setattr(settings, 'weave_delegation_secret', RETIRED_SHARED_SECRET.decode())
    old_token = make_delegation_token(collections=['handbuch'])
    assert resolve_scope(f'Bearer {old_token}').kind == 'delegated'
    monkeypatch.setattr(settings, 'weave_delegation_secret', WEAVE_DELEGATION_SECRET)
    with pytest.raises(ScopeError):
        resolve_scope(f'Bearer {old_token}')



# --- Effective configuration: whenever
# `scripts/weave_config.py check` accepts an env file, Weave-Tools' own
# settings loader reads exactly the same delegation key from it. Files the
# loader would read differently (case variants, inline comments, a key line
# inside a multi-line value, ...) are refused by the tool instead.

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'scripts'))
import weave_config  # noqa: E402

_KEY = secrets.token_urlsafe(48)
_OTHER = secrets.token_urlsafe(48)


@pytest.mark.parametrize(('text', 'accepted'), [
    (f'WEAVE_DELEGATION_SECRET={_KEY}\n', True),
    (f'# comment\nOTHER=1\nWEAVE_DELEGATION_SECRET={_KEY}\nWEAVE_N8N_WEBHOOK_SECRET={_OTHER}\n', True),
    # A quoted value is outside the supported form of a key file.
    (f'NOTES="one line # not a comment"\nWEAVE_DELEGATION_SECRET={_KEY}\n', False),
    (f'WEAVE_DELEGATION_SECRET={_KEY}\nweave_delegation_secret={_OTHER}\n', False),
    (f'weave_delegation_secret={_OTHER}\nWEAVE_DELEGATION_SECRET={_KEY}\n', False),
    (f'WEAVE_DELEGATION_SECRET={_KEY} # comment\n', False),
    (f'WEAVE_DELEGATION_SECRET="{_KEY}"\n', False),
    (f'export WEAVE_DELEGATION_SECRET={_KEY}\n', False),
    (f'NOTES="first\nWEAVE_DELEGATION_SECRET={_OTHER}\nlast"\n', False),
    (f'NOTES="first\nWEAVE_DELEGATION_SECRET={_OTHER}\nlast"\nWEAVE_DELEGATION_SECRET={_KEY}\n', False),
    (f'WEAVE_DELEGATION_SECRET={_KEY}\r\n', False),
    # Both read the second definition for python-dotenv only.
    (f'WEAVE_DELEGATION_SECRET={_KEY}\n\'WEAVE_DELEGATION_SECRET\'={_OTHER}\n', False),
    (f'WEAVE_DELEGATION_SECRET={_KEY}\nRETRIEVAL_API_TOKEN=v\rWEAVE_DELEGATION_SECRET={_OTHER}\n', False),
    (f"NOTES='a\\'\nWEAVE_DELEGATION_SECRET={_KEY}\n", False),
])
def test_config_tool_accepts_only_files_the_tools_loader_reads_identically(tmp_path, monkeypatch, text, accepted):
    monkeypatch.delenv('WEAVE_DELEGATION_SECRET', raising=False)
    env = tmp_path / '.env'
    env.write_bytes(text.encode('utf-8'))
    values, problems = weave_config.read_key_lines(env)
    assert (problems == []) is accepted, problems
    if accepted:
        assert Settings(_env_file=env).weave_delegation_secret == values['WEAVE_DELEGATION_SECRET'] == _KEY


# --- Single-file form: the
# check of the one key source file (deploy/.env or the existingSecret source)
# and the Tools loader agree on the effective delegation key for every
# synthetic file -- including a quoted FOREIGN name opening a multi-line
# value, a case `check` once passed while the loader read an empty key.
# Whatever the check accepts, the loader reads identically; a file in which
# the loader finds no or another key is never accepted.

_HOOK = secrets.token_urlsafe(48)
_OPENERS = [
    '', "'NOTES'='first", '"NOTES"="first', "NOTES='first", 'NOTES="first', "export NOTES='first", " NOTES='first",
    "NOTES = 'first", "'NOTES'=first", "NOTES='a\\'", 'NOTES=first', '# comment', 'export NOTES=x',
]
_INNER = ['', f'WEAVE_DELEGATION_SECRET={_KEY}', f'WEAVE_DELEGATION_SECRET={_OTHER}', f"'WEAVE_DELEGATION_SECRET'={_OTHER}", f'weave_delegation_secret={_OTHER}']
_CLOSERS = ['', "last'", 'last"']
_TAILS = ['', f'WEAVE_DELEGATION_SECRET={_KEY}']


def _synthetic_key_files():
    for opener in _OPENERS:
        for inner in _INNER:
            for closer in _CLOSERS:
                for tail in _TAILS:
                    lines = [line for line in (opener, inner, closer, tail, f'WEAVE_N8N_WEBHOOK_SECRET={_HOOK}') if line]
                    yield '\n'.join(lines) + '\n'


def test_key_file_check_and_tools_loader_agree_on_every_synthetic_file(tmp_path, monkeypatch):
    for name in ('WEAVE_DELEGATION_SECRET', 'weave_delegation_secret', 'WEAVE_N8N_WEBHOOK_SECRET'):
        monkeypatch.delenv(name, raising=False)
    accepted = 0
    for i, text in enumerate(_synthetic_key_files()):
        env = tmp_path / f'source-{i}.env'
        env.write_bytes(text.encode('utf-8'))
        findings = weave_config.key_file_findings(env)
        loaded = Settings(_env_file=env).weave_delegation_secret
        checked = weave_config.read_key_lines(env)[0].get('WEAVE_DELEGATION_SECRET')
        if not findings:
            accepted += 1
            assert loaded and loaded == checked, f'check accepted, Tools loads another key:\n{text!r}'
        if not loaded or loaded != checked:
            assert findings, f'Tools loads no/another key, check must refuse:\n{text!r}'
    assert accepted >= 3  # the canonical forms stay accepted


def test_quoted_foreign_name_case_via_cli_and_loader(tmp_path, monkeypatch, capsys):
    # The concrete reproduction as one source file: --keys-only exits 1;
    # the Tools loader reads an empty delegation key from the same file.
    for name in ('WEAVE_DELEGATION_SECRET', 'WEAVE_N8N_WEBHOOK_SECRET'):
        monkeypatch.delenv(name, raising=False)
    env = tmp_path / 'source.env'
    env.write_text(f"'NOTES'='first\nWEAVE_DELEGATION_SECRET={_KEY}\nlast'\nWEAVE_N8N_WEBHOOK_SECRET={_HOOK}\n", encoding='utf-8')
    assert Settings(_env_file=env).weave_delegation_secret == ''
    assert weave_config.main(['check', '--keys-only', '--env-file', str(env)]) == 1
    out = capsys.readouterr().out
    assert 'nicht ueberpruefbar' in out and _KEY not in out


# --- Contract v3: strict claims, same rules on every surface -----------------

_NOW = int(time.time())


def _without(*claims):
    payload = current_delegation_payload()
    for claim in claims:
        del payload[claim]
    return payload


_INVALID_CLAIMS = {
    'missing iat': lambda: _without('iat'),
    'missing iss': lambda: _without('iss'),
    'missing aud': lambda: _without('aud'),
    'missing typ': lambda: _without('typ'),
    'missing teams': lambda: _without('teams'),
    'wrong iss': lambda: current_delegation_payload(iss='weave-tools'),
    'wrong aud': lambda: current_delegation_payload(aud='weave-retrieval'),
    'other token type': lambda: current_delegation_payload(typ='refresh'),
    'non-integer version': lambda: current_delegation_payload(v=2.0),
    'old version v1': lambda: current_delegation_payload(v=1),
    'iat not an int': lambda: current_delegation_payload(iat=str(_NOW)),
    'iat is a bool': lambda: current_delegation_payload(iat=True),
    'iat beyond the clock skew': lambda: current_delegation_payload(iat=int(time.time()) + 120, exp=int(time.time()) + 300),
    'lifetime above the TTL': lambda: current_delegation_payload(exp=int(time.time()) + 301),
    'far-future exp': lambda: current_delegation_payload(exp=4102444800),
    'exp before iat': lambda: current_delegation_payload(iat=int(time.time()) + 50, exp=int(time.time()) + 10),
    'unexpected claim': lambda: current_delegation_payload(scope='admin'),
    # `kind` is optional, but only ever "technical", and never next to a
    # team or person claim.
    'other kind': lambda: current_delegation_payload(kind='user'),
    'null kind': lambda: current_delegation_payload(kind=None),
    'non-string kind': lambda: current_delegation_payload(kind=['technical']),
    'technical with a team': lambda: current_delegation_payload(kind='technical', team='support'),
    'technical with teams': lambda: current_delegation_payload(kind='technical', teams=['support']),
    'technical with a person': lambda: current_delegation_payload(kind='technical', subject='ingest-7'),
    'kind instead of a mandatory claim': lambda: {**_without('bot'), 'kind': 'technical'},
}


def test_the_reference_payload_for_the_claim_cases_is_accepted():
    assert resolve_scope(f'Bearer {sign_delegation_payload(current_delegation_payload())}').kind == 'delegated'


@pytest.mark.parametrize('build', _INVALID_CLAIMS.values(), ids=_INVALID_CLAIMS.keys())
def test_invalid_claims_are_rejected_alike_by_resolver_rest_and_mcp(build, monkeypatch):
    token = sign_delegation_payload(build())
    registry_calls = []
    monkeypatch.setattr(
        scope_module, '_currently_delegated_collections', lambda payload: registry_calls.append(payload) or []
    )
    with pytest.raises(ScopeError) as excinfo:
        resolve_scope(f'Bearer {token}')
    assert str(excinfo.value) == _GENERIC_AUTH_ERROR
    with patch('app.services.tools.httpx.post') as mock_post, patch('app.services.tools.httpx.get') as mock_get:
        rest = client.post(
            '/api/v1/tools/search',
            json={'query': 'q'},
            headers={**TOOLS_SERVICE_HEADERS, 'Authorization': f'Bearer {token}'},
        )
        with pytest.raises(ToolError) as mcp_error:
            asyncio.run(mcp_search(query='q', ctx=SimpleNamespace(headers={'authorization': f'Bearer {token}'})))
    assert rest.status_code == 401
    assert str(mcp_error.value) == _GENERIC_AUTH_ERROR
    assert registry_calls == []
    mock_post.assert_not_called()
    mock_get.assert_not_called()


@pytest.mark.parametrize('ttl', [0, 301, 86400])
def test_a_ttl_setting_outside_1_to_300_seconds_refuses_to_start(ttl):
    with pytest.raises(ValueError):
        Settings(delegation_token_ttl_seconds=ttl)


@pytest.mark.parametrize('ttl', [30, 300])
def test_documented_cutover_token_check_uses_one_valid_payload(ttl, monkeypatch):
    import subprocess

    text = (Path(__file__).resolve().parents[3] / 'docs' / 'betrieb.md').read_text(encoding='utf-8')
    script = text.split("KEYCHECK=$(cat <<'PY'\n", 1)[1].split('\nPY\n)', 1)[0]
    monkeypatch.setattr(settings, 'delegation_token_ttl_seconds', ttl)
    env = {'WEAVE_DELEGATION_SECRET': WEAVE_DELEGATION_SECRET,
           'WEAVE_N8N_WEBHOOK_SECRET': N8N_WEBHOOK_SECRET.decode(), 'DELEGATION_TOKEN_TTL_SECONDS': str(ttl)}
    run = subprocess.run([sys.executable, '-I', '-c', script, 'mint'], env=env,
                         capture_output=True, text=True, check=True)
    minted = dict(line.split() for line in run.stdout.splitlines())
    assert list(minted) == ['webhook', 'fremd', 'neu']
    assert len({token.split('.')[0] for token in minted.values()}) == 1
    assert resolve_scope(f"Bearer {minted.pop('neu')}").kind == 'delegated'
    for token in minted.values():
        with pytest.raises(ScopeError):
            resolve_scope(f'Bearer {token}')


@pytest.mark.parametrize('field', ['tools_api_token', 'weave_delegation_secret'])
def test_a_set_but_short_secret_refuses_to_start(field):
    # A guessable secret is worse than none (empty fails closed).
    with pytest.raises(ValueError, match='at least 32 characters'):
        Settings(**{field: 'short-secret'})
    assert getattr(Settings(**{field: 'k' * 16 + 'e' * 16 + 'y'}), field)


@pytest.mark.parametrize('seconds', [-1, 61, 3600])
def test_technical_identity_cache_beyond_60_seconds_refuses_to_start(seconds):
    # The cache bounds how long a revoked wti_ token still works.
    with pytest.raises(ValueError):
        Settings(technical_identity_cache_seconds=seconds)
