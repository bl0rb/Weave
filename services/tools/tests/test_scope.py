"""app/services/scope.py: the Delegations-Token verifier, the
Personal-Token/introspection path, and the non-enumeration/non-leak
discipline both are required to uphold.
"""

from __future__ import annotations

import logging
import time
from unittest.mock import patch

import httpx
import pytest

from app.core.config import settings
from app.services.scope import (
    _GENERIC_AUTH_ERROR,
    _SERVICE_MISCONFIGURED_ERROR,
    Scope,
    ScopeConfigurationError,
    ScopeError,
    ScopeInsufficientScopeError,
    issue_delegation_token,
    resolve_scope,
    warn_if_delegation_secret_unconfigured,
)
from app.services import scope as scope_module
from tests.conftest import (
    REAL_CURRENTLY_DELEGATED_COLLECTIONS,
    current_delegation_payload,
    fake_response,
    forge_delegation_token_with_empty_secret_key,
    make_delegation_token,
    sign_delegation_payload,
    tamper_payload,
)

# --- missing / malformed Authorization header -------------------------------


def test_resolve_scope_without_header_raises():
    with pytest.raises(ScopeError):
        resolve_scope(None)


def test_resolve_scope_without_bearer_prefix_raises():
    with pytest.raises(ScopeError):
        resolve_scope('not-a-bearer-token')


# --- Delegations-Token: valid -----------------------------------------------


def test_valid_delegation_token_resolves_expected_scope():
    token = make_delegation_token(
        user_id='user-42', username='alice', team='kundenservice', collections=['handbuch', 'faq'], bot_id='bot-1'
    )
    scope = resolve_scope(f'Bearer {token}')

    assert scope == Scope(
        kind='delegated',
        user_id='user-42',
        username='alice',
        team='kundenservice',
        teams=['kundenservice'],
        allowed_collections=['handbuch', 'faq'],
        bot_id='bot-1',
    )


@pytest.mark.parametrize('teams', [['sales', 'legal'], []])
def test_signed_memberships_override_legacy_team(teams):
    token = issue_delegation_token(user_id='multi-user', username='multi', team='legacy', teams=teams, collections=['handbuch'])
    scope = resolve_scope(f'Bearer {token}')
    assert scope.effective_teams == teams


def test_valid_delegation_token_may_carry_none_team_and_none_bot():
    token = make_delegation_token(team=None, bot_id=None)
    scope = resolve_scope(f'Bearer {token}')
    assert scope.team is None
    assert scope.bot_id is None


def test_valid_delegation_token_may_carry_no_collection_sentinel():
    token = make_delegation_token(collections=['__none__', 'handbuch'])
    scope = resolve_scope(f'Bearer {token}')
    assert scope.allowed_collections == ['__none__', 'handbuch']


# --- Delegations-Token: expired ----------------------------------------------


def test_expired_delegation_token_raises_generic_error():
    token = make_delegation_token(ttl_seconds=-1)
    with pytest.raises(ScopeError) as excinfo:
        resolve_scope(f'Bearer {token}')
    assert str(excinfo.value) == _GENERIC_AUTH_ERROR


def test_delegation_token_expiring_exactly_now_is_rejected():
    # exp <= now is rejected (strict "> now", no leeway) -- a token minted
    # with ttl_seconds=0 expires the same second it was issued.
    token = issue_delegation_token(user_id='u', username='u', team=None, collections=[], ttl_seconds=0)
    with pytest.raises(ScopeError):
        resolve_scope(f'Bearer {token}')


# --- Delegations-Token: wrong signature --------------------------------------


def test_delegation_token_signed_with_wrong_secret_raises_generic_error(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, 'weave_delegation_secret', 'a-completely-different-secret')
    token = make_delegation_token()
    # Verify with the ORIGINAL secret restored -- simulating a token forged
    # with a secret the verifier doesn't hold.
    monkeypatch.setattr(settings, 'weave_delegation_secret', 'the-real-secret')
    with pytest.raises(ScopeError) as excinfo:
        resolve_scope(f'Bearer {token}')
    assert str(excinfo.value) == _GENERIC_AUTH_ERROR


def test_delegation_token_with_corrupted_signature_raises_generic_error():
    token = make_delegation_token()
    part1, part2 = token.split('.')
    corrupted = part1 + '.' + part2[::-1]
    with pytest.raises(ScopeError):
        resolve_scope(f'Bearer {corrupted}')


# --- Delegations-Token: manipulated payload ----------------------------------


def test_delegation_token_with_tampered_payload_raises_generic_error():
    token = make_delegation_token(collections=['handbuch'])
    tampered = tamper_payload(token, collections=['handbuch', 'geheime-collection'])
    with pytest.raises(ScopeError) as excinfo:
        resolve_scope(f'Bearer {tampered}')
    assert str(excinfo.value) == _GENERIC_AUTH_ERROR


def test_delegation_token_in_the_old_v1_format_raises_generic_error():
    # Hard cut: a properly signed token in the pre-v3 format (v=1,
    # no typ/iss/aud) is rejected like any other invalid token.
    payload = current_delegation_payload(v=1)
    for claim in ('typ', 'iss', 'aud'):
        del payload[claim]

    with pytest.raises(ScopeError) as excinfo:
        resolve_scope(f'Bearer {sign_delegation_payload(payload)}')
    assert str(excinfo.value) == _GENERIC_AUTH_ERROR


def test_delegation_token_with_malformed_payload_shape_raises_generic_error():
    # A properly-signed token whose payload still has the wrong SHAPE
    # (`collections` is a string, not a list) -- Python doesn't enforce
    # issue_delegation_token's own type hints at runtime, so this is built
    # directly (not via tamper_payload, which would break the signature
    # first and mask whether the shape check below it is even reachable).
    # Proves the payload's own field-shape validation in
    # _verify_delegation_token is real, not merely unreachable dead code
    # behind the signature check.
    token = issue_delegation_token(user_id='u', username='u', team=None, collections='not-a-list')  # type: ignore[arg-type]
    with pytest.raises(ScopeError) as excinfo:
        resolve_scope(f'Bearer {token}')
    assert str(excinfo.value) == _GENERIC_AUTH_ERROR


def test_malformed_one_dot_token_raises_same_generic_error():
    # Contains exactly one '.' (so resolve_scope's dispatch treats it as a
    # Delegations-Token attempt) but isn't valid base64/JSON at all.
    with pytest.raises(ScopeError) as excinfo:
        resolve_scope('Bearer not-base64-at-all.also-not-base64')
    assert str(excinfo.value) == _GENERIC_AUTH_ERROR


# --- every Delegations-Token failure collapses into ONE generic message ------


@pytest.mark.parametrize(
    'build_bad_token',
    [
        lambda: make_delegation_token(ttl_seconds=-1),
        lambda: make_delegation_token().split('.')[0] + '.' + 'x' * 40,
        lambda: tamper_payload(make_delegation_token(), v=99),
        lambda: tamper_payload(make_delegation_token(collections=['a']), collections=['a', 'b']),
    ],
)
def test_every_delegation_failure_mode_raises_identical_message(build_bad_token):
    with pytest.raises(ScopeError) as excinfo:
        resolve_scope(f'Bearer {build_bad_token()}')
    assert str(excinfo.value) == _GENERIC_AUTH_ERROR


# --- Delegations-Token: unconfigured secret is fail-CLOSED, never fail-open --
#
# The security bug this section guards against: _verify_delegation_token used
# to hand settings.weave_delegation_secret straight to hmac.new() with no
# check that it was even set. `hmac.new(key=b'', ...)` against an empty
# secret is not an error -- it is a perfectly well-defined, deterministic
# signature that anyone who has read this module's own documented wire
# format (see its docstring) could compute for themselves, so a deployment
# with an unset secret (a typo in the env, a missing entry, drift between
# two deployments that must share one value) would accept a token an
# attacker forged from nothing, carrying whatever `collections` they liked.
# These tests prove that path now raises ScopeConfigurationError -- a type
# distinct from ScopeError precisely so app/api/deps.py can answer 503
# (service misconfigured) instead of 401 (your token is wrong), never
# silently resolving a Scope at all.


def test_unconfigured_secret_rejects_an_otherwise_validly_signed_token(monkeypatch):
    # A token minted by a properly-configured issuer (Weave-Runtime, in
    # production) BEFORE this deployment's own secret went missing --
    # exactly the "config drift between two deployments" scenario from this
    # module's own docstring. Even though the token's signature would
    # verify fine against the ORIGINAL secret, this deployment must never
    # fall back to treating an empty local secret as "matches anything".
    token = make_delegation_token(collections=['handbuch'])
    monkeypatch.setattr(settings, 'weave_delegation_secret', '')

    with pytest.raises(ScopeConfigurationError) as excinfo:
        resolve_scope(f'Bearer {token}')
    assert str(excinfo.value) == _SERVICE_MISCONFIGURED_ERROR
    assert not isinstance(excinfo.value, ScopeError)


def test_unconfigured_secret_rejects_a_self_forged_token_with_arbitrary_collections(monkeypatch):
    # The actual exploit: an empty local secret would let anyone -- with no
    # inside knowledge beyond this module's own published wire format --
    # mint a token for THEMSELVES, granting THEMSELVES read access to any
    # collection they name. Must be refused with the same
    # ScopeConfigurationError as any other unconfigured-secret call, never
    # resolved into a working Scope.
    monkeypatch.setattr(settings, 'weave_delegation_secret', '')
    forged = forge_delegation_token_with_empty_secret_key(collections=['every-collection-ever', 'streng-geheim'])

    with pytest.raises(ScopeConfigurationError) as excinfo:
        resolve_scope(f'Bearer {forged}')
    assert str(excinfo.value) == _SERVICE_MISCONFIGURED_ERROR


def test_configured_secret_still_verifies_the_same_forged_shape_as_invalid(monkeypatch):
    # Sanity check that the fix didn't just make ScopeConfigurationError fire
    # unconditionally: the SAME empty-key-signed token is rejected as a plain
    # bad-signature ScopeError (not ScopeConfigurationError) once the secret
    # IS configured, exactly like any other forged signature.
    monkeypatch.setattr(settings, 'weave_delegation_secret', 'a-real-secret')
    forged = forge_delegation_token_with_empty_secret_key()

    with pytest.raises(ScopeError) as excinfo:
        resolve_scope(f'Bearer {forged}')
    assert str(excinfo.value) == _GENERIC_AUTH_ERROR


def test_issue_delegation_token_also_refuses_to_sign_with_unconfigured_secret(monkeypatch):
    # _sign's own guard -- the second line of defense behind
    # _verify_delegation_token's up-front check -- covers issue_delegation_
    # token too, so this service's own test-token issuer can never itself
    # produce an empty-key-signed token by accident.
    monkeypatch.setattr(settings, 'weave_delegation_secret', '')
    with pytest.raises(ScopeConfigurationError):
        issue_delegation_token(user_id='u', username='u', team=None, collections=[])


def test_configured_secret_delegation_flow_is_unaffected_by_the_fix():
    # A fully-configured secret (the autouse fixture in conftest.py) must
    # keep resolving a valid Delegations-Token exactly as before -- the
    # fail-closed check must never fire for a properly configured
    # deployment.
    token = make_delegation_token(user_id='user-9', username='dana', team='vertrieb', collections=['handbuch'])
    scope = resolve_scope(f'Bearer {token}')
    assert scope == Scope(
        kind='delegated',
        user_id='user-9',
        username='dana',
        team='vertrieb',
        teams=['vertrieb'],
        allowed_collections=['handbuch'],
        bot_id=None,
    )


def test_service_misconfigured_error_message_never_contains_the_secret(monkeypatch):
    monkeypatch.setattr(settings, 'weave_delegation_secret', '')
    token = forge_delegation_token_with_empty_secret_key()
    with pytest.raises(ScopeConfigurationError) as excinfo:
        resolve_scope(f'Bearer {token}')
    # There is no secret value to leak here (that is the whole point), but
    # the message is still checked against a stand-in "secret" to prove the
    # exception carries only the fixed, generic string -- never anything
    # built from settings.weave_delegation_secret at all.
    assert 'a-real-secret' not in str(excinfo.value)
    assert str(excinfo.value) == _SERVICE_MISCONFIGURED_ERROR


def test_startup_warning_logs_when_secret_unconfigured_without_revealing_it(caplog, monkeypatch):
    monkeypatch.setattr(settings, 'weave_delegation_secret', '')
    with caplog.at_level(logging.WARNING):
        warn_if_delegation_secret_unconfigured()

    assert any('WEAVE_DELEGATION_SECRET' in record.message for record in caplog.records)
    assert 'a-real-secret' not in caplog.text


def test_startup_warning_silent_when_secret_configured(caplog):
    with caplog.at_level(logging.WARNING):
        warn_if_delegation_secret_unconfigured()

    assert caplog.records == []


# --- Personal-Token: valid ----------------------------------------------------


def test_valid_personal_token_resolves_scope_via_introspection_and_collections():
    introspect_resp = fake_response(
        200, {'active': True, 'user_id': 'user-7', 'username': 'bob', 'team': 'support', 'is_admin': False}
    )
    collections_resp = fake_response(
        200,
        [
            {'slug': 'handbuch', 'name': 'Handbuch', 'description': None, 'public': True},
            {'slug': 'intern', 'name': 'Intern', 'description': 'nur Support', 'public': False},
        ],
    )

    with patch('app.services.scope.httpx.post', return_value=introspect_resp) as mock_post, patch(
        'app.services.scope.httpx.get', return_value=collections_resp
    ) as mock_get:
        scope = resolve_scope('Bearer some-personal-token-abc123-00000')

    assert scope == Scope(
        kind='personal',
        user_id='user-7',
        username='bob',
        team='support',
        allowed_collections=['handbuch', 'intern'],
    )

    # The introspection call carries the SERVICE credential, never the raw
    # end-user token, as its own Authorization header.
    _, post_kwargs = mock_post.call_args
    assert post_kwargs['headers']['Authorization'] == 'Bearer test-introspection-service-token'
    assert post_kwargs['json'] == {'token': 'some-personal-token-abc123-00000'}

    _, get_kwargs = mock_get.call_args
    assert get_kwargs['params'] == {'team': 'support'}


def test_personal_token_with_no_team_omits_team_query_param():
    introspect_resp = fake_response(
        200, {'active': True, 'user_id': 'user-8', 'username': 'carol', 'team': None, 'is_admin': False}
    )
    collections_resp = fake_response(200, [])

    with patch('app.services.scope.httpx.post', return_value=introspect_resp), patch(
        'app.services.scope.httpx.get', return_value=collections_resp
    ) as mock_get:
        scope = resolve_scope('Bearer some-token-000000000000000000000')

    assert scope.team is None
    _, get_kwargs = mock_get.call_args
    assert get_kwargs['params'] == {}


def test_personal_token_forwards_ingest_subject_so_person_grants_count():
    # A person grant (read_users) on 'hr-richtlinien' must count on the
    # MCP/REST surface exactly like in the chat: the introspected Weave-Ingest
    # id goes to Weave-Retrieval as `user`.
    introspect_resp = fake_response(
        200,
        {'active': True, 'user_id': 'user-9', 'username': 'bob', 'team': None, 'teams': [], 'subject': 'ingest-42', 'is_admin': False},
    )
    collections_resp = fake_response(200, [{'slug': 'hr-richtlinien', 'name': 'HR', 'description': None}])

    with patch('app.services.scope.httpx.post', return_value=introspect_resp), patch(
        'app.services.scope.httpx.get', return_value=collections_resp
    ) as mock_get:
        scope = resolve_scope('Bearer some-token-000000000000000000000')

    assert scope.allowed_collections == ['hr-richtlinien']
    assert scope.subject == 'ingest-42'
    _, get_kwargs = mock_get.call_args
    assert get_kwargs['params'] == {'teams': [], 'user': 'ingest-42'}


# --- Delegations-Token: registry re-check ---------------------------------------


def test_delegated_scope_drops_a_grant_revoked_after_minting(monkeypatch):
    monkeypatch.setattr(scope_module, '_currently_delegated_collections', REAL_CURRENTLY_DELEGATED_COLLECTIONS)
    token = issue_delegation_token(
        user_id='user-1',
        username='alice',
        team='support',
        teams=['support'],
        subject='ingest-7',
        collections=['handbuch', 'vorstand', '__none__'],
    )
    # 'vorstand' was revoked while the n8n flow still holds the token.
    collections_resp = fake_response(200, [{'slug': 'handbuch', 'name': 'Handbuch', 'description': None}])

    with patch('app.services.scope.httpx.get', return_value=collections_resp) as mock_get:
        scope = resolve_scope(f'Bearer {token}')

    assert scope.allowed_collections == ['handbuch', '__none__']
    assert scope.subject == 'ingest-7'
    _, get_kwargs = mock_get.call_args
    # A chat turn's loan may carry "Nur im Chat" spaces, so the re-check asks for them.
    assert get_kwargs['params'] == {'teams': ['support'], 'user': 'ingest-7', 'include_chat_only': 'true'}


def test_delegated_scope_recheck_failure_fails_closed(monkeypatch):
    monkeypatch.setattr(scope_module, '_currently_delegated_collections', REAL_CURRENTLY_DELEGATED_COLLECTIONS)
    token = make_delegation_token(collections=['handbuch'])

    with patch('app.services.scope.httpx.get', side_effect=httpx.ConnectError('boom')):
        with pytest.raises(ScopeError) as excinfo:
            resolve_scope(f'Bearer {token}')
    assert str(excinfo.value) == _GENERIC_AUTH_ERROR


# --- Delegations-Token of a technical identity ------------------------------------

# The same two tokens as in Weave-Runtime's tests/test_delegation.py, which
# mints them: both services must agree on every byte. Key and time as below.
_VECTOR_KEY = 'fixed-vector-delegation-secret-0001'
_VECTOR_TIME = 1_800_000_000
HUMAN_TOKEN = (
    'eyJhdWQiOiJ3ZWF2ZS10b29scyIsImJvdCI6ImxlZ2FsLWFnZW50IiwiY29sbGVjdGlvbnMiOlsidmVydHJhZWdlIiwiX19ub25l'
    'X18iXSwiZXhwIjoxODAwMDAwMzAwLCJpYXQiOjE4MDAwMDAwMDAsImlzcyI6IndlYXZlLXJ1bnRpbWUiLCJzdWIiOiJ1LTQyIiwi'
    'c3ViamVjdCI6ImluZ2VzdC03IiwidGVhbSI6InRlYW0tMSIsInRlYW1zIjpbInRlYW0tMSIsInRlYW0tMiJdLCJ0eXAiOiJkZWxl'
    'Z2F0aW9uIiwidXNlcm5hbWUiOiJqLnNjaG1pZHQiLCJ2IjoyfQ.Vpnybitlh_Cou9C2oYRoh1xpPdSH481p27XNdcR9Y3I'
)
TECHNICAL_TOKEN = (
    'eyJhdWQiOiJ3ZWF2ZS10b29scyIsImJvdCI6ImxlZ2FsLWFnZW50IiwiY29sbGVjdGlvbnMiOlsidmVydHJhZWdlIl0sImV4cCI6'
    'MTgwMDAwMDMwMCwiaWF0IjoxODAwMDAwMDAwLCJpc3MiOiJ3ZWF2ZS1ydW50aW1lIiwia2luZCI6InRlY2huaWNhbCIsInN1YiI6'
    'ImlkZW50LTEiLCJzdWJqZWN0IjpudWxsLCJ0ZWFtIjpudWxsLCJ0ZWFtcyI6W10sInR5cCI6ImRlbGVnYXRpb24iLCJ1c2VybmFt'
    'ZSI6ImNvZ25pZ3kiLCJ2IjoyfQ.J4GAhmvxzaxrs_JLecbWL_jwFIldiFcaXRNWFkqmEfE'
)


def test_tokens_minted_by_weave_runtime_are_accepted_and_reproduced(monkeypatch):
    monkeypatch.setattr(settings, 'weave_delegation_secret', _VECTOR_KEY)
    monkeypatch.setattr(scope_module.time, 'time', lambda: _VECTOR_TIME)
    assert issue_delegation_token(
        user_id='u-42', username='j.schmidt', team='team-1', teams=['team-1', 'team-2'], subject='ingest-7',
        collections=['vertraege', '__none__'], bot_id='legal-agent',
    ) == HUMAN_TOKEN
    assert issue_delegation_token(
        user_id='ident-1', username='cognigy', team=None, collections=['vertraege'], bot_id='legal-agent',
        kind='technical',
    ) == TECHNICAL_TOKEN
    assert resolve_scope(f'Bearer {HUMAN_TOKEN}') == Scope(
        kind='delegated', user_id='u-42', username='j.schmidt', team='team-1', teams=['team-1', 'team-2'],
        subject='ingest-7', allowed_collections=['vertraege', '__none__'], bot_id='legal-agent',
    )
    assert resolve_scope(f'Bearer {TECHNICAL_TOKEN}') == Scope(
        kind='technical', user_id='ident-1', username='cognigy', team=None, teams=None,
        allowed_collections=['vertraege'], bot_id='legal-agent',
    )


def _technical_token(*collections: str) -> str:
    return issue_delegation_token(
        user_id='ident-1', username='cognigy', team=None, collections=list(collections), bot_id='b', kind='technical',
    )


def test_technical_delegation_is_rechecked_by_slug_and_never_carries_the_sentinel(monkeypatch):
    """No team or person grant names a technical identity, so its loan is
    checked against the spaces that exist. Documents without a space have no
    gate for this kind (`allowed_teams=None`), so the sentinel goes."""
    monkeypatch.setattr(scope_module, '_currently_delegated_collections', REAL_CURRENTLY_DELEGATED_COLLECTIONS)
    # 'geloescht' is gone; 'geheim' was never part of the loan.
    answer = fake_response(200, [{'slug': 'geheim', 'name': 'G'}, {'slug': 'handbuch', 'name': 'H'}])
    with patch('app.services.scope.httpx.post', return_value=answer) as post, \
         patch('app.services.scope.httpx.get') as get:
        scope = resolve_scope(f"Bearer {_technical_token('handbuch', '__none__', 'geloescht')}")

    assert scope.kind == 'technical'
    assert scope.allowed_collections == ['handbuch']
    get.assert_not_called()
    assert post.call_args.args[0] == 'http://weave-retrieval.test/api/v1/collections/lookup'
    assert post.call_args.kwargs['json'] == {'slugs': ['handbuch', 'geloescht']}


def test_technical_delegation_with_nothing_to_read_asks_nobody(monkeypatch):
    monkeypatch.setattr(scope_module, '_currently_delegated_collections', REAL_CURRENTLY_DELEGATED_COLLECTIONS)
    with patch('app.services.scope.httpx.post') as post, patch('app.services.scope.httpx.get') as get:
        assert resolve_scope(f"Bearer {_technical_token('__none__')}").allowed_collections == []
    post.assert_not_called()
    get.assert_not_called()


@pytest.mark.parametrize('upstream', [
    {'side_effect': httpx.ConnectError('boom')},
    {'return_value': fake_response(503, {}, method='POST')},
    {'return_value': fake_response(200, {'not': 'a list'}, method='POST')},
])
def test_technical_delegation_recheck_failure_fails_closed(monkeypatch, upstream):
    monkeypatch.setattr(scope_module, '_currently_delegated_collections', REAL_CURRENTLY_DELEGATED_COLLECTIONS)
    with patch('app.services.scope.httpx.post', **upstream):
        with pytest.raises(ScopeError) as excinfo:
            resolve_scope(f"Bearer {_technical_token('handbuch')}")
    assert str(excinfo.value) == _GENERIC_AUTH_ERROR


def test_delegation_token_with_non_string_subject_is_rejected():
    part1 = tamper_payload(make_delegation_token(), subject=42).split('.')[0]
    resigned = f'{part1}.{scope_module._b64url_encode(scope_module._sign(part1))}'
    with pytest.raises(ScopeError):
        resolve_scope(f'Bearer {resigned}')


# --- Personal-Token: inactive -------------------------------------------------


def test_inactive_personal_token_raises_generic_error():
    introspect_resp = fake_response(200, {'active': False})
    with patch('app.services.scope.httpx.post', return_value=introspect_resp):
        with pytest.raises(ScopeError) as excinfo:
            resolve_scope('Bearer an-unknown-or-expired-or-disabled-token')
    assert str(excinfo.value) == _GENERIC_AUTH_ERROR


def test_introspection_transport_failure_raises_generic_error():
    with patch('app.services.scope.httpx.post', side_effect=httpx.ConnectError('boom')):
        with pytest.raises(ScopeError) as excinfo:
            resolve_scope('Bearer some-token-000000000000000000000')
    assert str(excinfo.value) == _GENERIC_AUTH_ERROR


# --- the token itself never appears in a log record --------------------------


def test_delegation_token_failure_never_logs_the_raw_token(caplog):
    marker = 'SENTINEL-DELEGATION-VALUE-should-never-be-logged'
    bad_token = f'{marker}.also-a-marker-{marker}'

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(ScopeError) as excinfo:
            resolve_scope(f'Bearer {bad_token}')

    assert marker not in str(excinfo.value)
    assert marker not in caplog.text


def test_personal_token_failure_never_logs_the_raw_token(caplog):
    marker = 'SENTINEL-PERSONAL-TOKEN-should-never-be-logged'

    # A realistic transport failure message (connection refused) never
    # itself contains the request body/token -- this proves resolve_scope's
    # OWN code (the `except httpx.HTTPError` branch in _resolve_personal_scope,
    # which logs the caught exception but never `token` itself) is what
    # keeps the marker out, not a coincidence of what the fake failure text
    # happens to say.
    with caplog.at_level(logging.DEBUG):
        with patch('app.services.scope.httpx.post', side_effect=httpx.ConnectError('connection refused')):
            with pytest.raises(ScopeError):
                resolve_scope(f'Bearer {marker}')

    assert marker not in caplog.text


def test_inactive_personal_token_failure_never_logs_the_raw_token(caplog):
    marker = 'SENTINEL-INACTIVE-TOKEN-should-never-be-logged'
    introspect_resp = fake_response(200, {'active': False})

    with caplog.at_level(logging.DEBUG):
        with patch('app.services.scope.httpx.post', return_value=introspect_resp):
            with pytest.raises(ScopeError):
                resolve_scope(f'Bearer {marker}')

    assert marker not in caplog.text


def test_expired_delegation_token_ttl_uses_configured_default(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, 'delegation_token_ttl_seconds', 1)
    before = int(time.time())
    token = issue_delegation_token(user_id='u', username='u', team=None, collections=[])
    part1 = token.split('.')[0]
    import base64
    import json

    padding = '=' * (-len(part1) % 4)
    payload = json.loads(base64.urlsafe_b64decode(part1 + padding))
    assert payload['exp'] - payload['iat'] == 1
    assert payload['iat'] >= before


# --- Technical-Identity-Token ------------------------------------


def test_valid_technical_identity_token_resolves_scope_via_ingest():
    introspect_resp = fake_response(
        200, {'active': True, 'identity_id': 'ident-1', 'name': 'n8n-integration', 'allowed_collections': ['handbuch']}
    )
    with patch('app.services.scope.httpx.post', return_value=introspect_resp) as mock_post:
        scope = resolve_scope('Bearer wti_some-technical-identity-token-00')

    assert scope == Scope(
        kind='technical', user_id='ident-1', username='n8n-integration', team=None, allowed_collections=['handbuch'],
    )
    args, kwargs = mock_post.call_args
    assert args[0] == 'http://weave-ingest.test/api/v1/internal/technical-identities/introspect'
    assert kwargs['headers']['Authorization'] == 'Bearer test-tools-introspection-token'
    assert kwargs['json'] == {'token': 'wti_some-technical-identity-token-00'}


def _introspected(**fields):
    return fake_response(200, {
        'active': True, 'identity_id': 'ident-1', 'name': 'cognigy', 'allowed_collections': ['handbuch'], **fields,
    })


def test_technical_identity_needs_the_search_scope_on_every_call(caplog):
    """Without `search` the token is fine but not for this service: a 403
    kind of error, and the same one again when the answer is cached."""
    token = 'wti_chat-only-identity-000000000000000000'
    with caplog.at_level(logging.INFO), patch(
        'app.services.scope.httpx.post', return_value=_introspected(scopes=['chat', 'documents:read'], allowed_bots=['b']),
    ) as post:
        for _ in range(2):
            with pytest.raises(ScopeInsufficientScopeError) as excinfo:
                resolve_scope(f'Bearer {token}')
            assert str(excinfo.value) == 'scope not granted'
    post.assert_called_once()
    audited = [r.getMessage() for r in caplog.records if 'tools call' in r.getMessage()]
    assert len(audited) == 2 and all('kind=technical caller=ident-1' in line and 'denied=True' in line for line in audited)
    assert token not in caplog.text


@pytest.mark.parametrize('fields', [
    {},  # an Ingest from before contract version 2
    {'scopes': ['search'], 'allowed_bots': []},
    {'scopes': ['chat', 'search', 'some-later-scope'], 'allowed_bots': ['b']},
])
def test_technical_identity_with_search_resolves(fields):
    with patch('app.services.scope.httpx.post', return_value=_introspected(**fields)):
        scope = resolve_scope('Bearer wti_search-identity-0000000000000000000')
    assert (scope.kind, scope.allowed_collections) == ('technical', ['handbuch'])


@pytest.mark.parametrize('fields', [
    {'scopes': None}, {'scopes': 'search'}, {'scopes': ['search', 1]}, {'scopes': {'search': True}},
    {'allowed_bots': None}, {'allowed_bots': 'b'}, {'allowed_bots': [None]},
])
def test_malformed_scopes_or_bots_are_a_generic_auth_error(fields):
    with patch('app.services.scope.httpx.post', return_value=_introspected(**fields)):
        with pytest.raises(ScopeError) as excinfo:
            resolve_scope('Bearer wti_malformed-identity-00000000000000000')
    assert not isinstance(excinfo.value, ScopeInsufficientScopeError)
    assert str(excinfo.value) == _GENERIC_AUTH_ERROR


def test_technical_identity_token_never_falls_through_to_personal_path():
    introspect_resp = fake_response(200, {'active': True, 'identity_id': 'i', 'name': 'x', 'allowed_collections': []})
    with patch('app.services.scope.httpx.post', return_value=introspect_resp) as mock_post, patch(
        'app.services.scope.httpx.get'
    ) as mock_get:
        resolve_scope('Bearer wti_abc-0000000000000000000000000000')
    # No collections lookup against Weave-Retrieval for this path -- the
    # identity's own allowed_collections IS the grant.
    mock_get.assert_not_called()
    mock_post.assert_called_once()


def test_inactive_technical_identity_token_raises_generic_error():
    with patch('app.services.scope.httpx.post', return_value=fake_response(200, {'active': False})):
        with pytest.raises(ScopeError) as excinfo:
            resolve_scope('Bearer wti_revoked-or-unknown-0000000000000')
    assert str(excinfo.value) == _GENERIC_AUTH_ERROR


def test_technical_identity_introspection_transport_failure_raises_generic_error():
    with patch('app.services.scope.httpx.post', side_effect=httpx.ConnectError('boom')):
        with pytest.raises(ScopeError):
            resolve_scope('Bearer wti_whatever-00000000000000000000000')


def test_technical_identity_scope_is_cached_within_ttl():
    introspect_resp = fake_response(
        200, {'active': True, 'identity_id': 'ident-2', 'name': 'agent', 'allowed_collections': ['faq']}
    )
    with patch('app.services.scope.httpx.post', return_value=introspect_resp) as mock_post:
        first = resolve_scope('Bearer wti_cached-token-0000000000000000000')
        second = resolve_scope('Bearer wti_cached-token-0000000000000000000')

    assert first == second
    mock_post.assert_called_once()  # second call served from cache, no second HTTP round trip


def test_technical_identity_negative_result_is_also_cached():
    with patch('app.services.scope.httpx.post', return_value=fake_response(200, {'active': False})) as mock_post:
        with pytest.raises(ScopeError):
            resolve_scope('Bearer wti_bad-token-0000000000000000000000')
        with pytest.raises(ScopeError):
            resolve_scope('Bearer wti_bad-token-0000000000000000000000')

    mock_post.assert_called_once()


def test_technical_identity_cache_expires_after_configured_ttl(monkeypatch):
    monkeypatch.setattr(settings, 'technical_identity_cache_seconds', 1)
    introspect_resp = fake_response(
        200, {'active': True, 'identity_id': 'ident-3', 'name': 'agent', 'allowed_collections': ['faq']}
    )
    fake_time = [1000.0]
    with patch('app.services.scope.time.monotonic', side_effect=lambda: fake_time[0]), patch(
        'app.services.scope.httpx.post', return_value=introspect_resp
    ) as mock_post:
        resolve_scope('Bearer wti_ttl-token-0000000000000000000000')
        fake_time[0] += 2  # past the 1s TTL
        resolve_scope('Bearer wti_ttl-token-0000000000000000000000')

    assert mock_post.call_count == 2


def test_technical_identity_transport_failure_is_never_cached():
    with patch('app.services.scope.httpx.post', side_effect=httpx.ConnectError('boom')) as mock_post:
        with pytest.raises(ScopeError):
            resolve_scope('Bearer wti_transient-0000000000000000000000')
        with pytest.raises(ScopeError):
            resolve_scope('Bearer wti_transient-0000000000000000000000')

    assert mock_post.call_count == 2


def test_technical_scope_cache_is_bounded(monkeypatch):
    """Negative entries are keyed by caller-supplied tokens; the cache must
    not grow without limit under a stream of made-up tokens."""
    from app.services import scope as scope_module

    monkeypatch.setattr(scope_module, '_TECHNICAL_SCOPE_CACHE_MAX_ENTRIES', 3)
    monkeypatch.setattr(scope_module, '_technical_scope_cache', {})
    far_future = scope_module.time.monotonic() + 3600
    for index in range(10):
        scope_module._store_technical_scope(f'key-{index}', (far_future, None))
    assert list(scope_module._technical_scope_cache) == ['key-7', 'key-8', 'key-9']


def test_technical_scope_cache_survives_concurrent_store_and_lookup(monkeypatch):
    """Lookups that expire entries and stores that evict run in
    parallel worker threads; neither may raise KeyError or corrupt the dict."""
    import threading

    from app.services import scope as scope_module

    monkeypatch.setattr(scope_module, '_TECHNICAL_SCOPE_CACHE_MAX_ENTRIES', 8)
    monkeypatch.setattr(scope_module, '_technical_scope_cache', {})
    errors: list[BaseException] = []
    expired = scope_module.time.monotonic() - 1
    active_resp = fake_response(200, _TECHNICAL_ACTIVE)

    def worker(index: int) -> None:
        token = 'wti_' + f'{index:0>40}'
        try:
            for round_ in range(200):
                key = scope_module._technical_cache_key(token)
                scope_module._store_technical_scope(key, (expired, None))
                scope_module._store_technical_scope(f'filler-{index}-{round_}', (expired, None))
                scope_module._resolve_technical_scope(token)
        except BaseException as exc:  # noqa: BLE001 -- collected for the assertion below
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(8)]
    # One patch for all workers: patch() is not thread-safe, and entering or
    # leaving it concurrently can restore the real httpx.post while another
    # worker still resolves, which then makes a real network call.
    with patch('app.services.scope.httpx.post', return_value=active_resp):
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    assert errors == []
    assert len(scope_module._technical_scope_cache) <= 8


@pytest.mark.parametrize(
    'introspection',
    [
        {'active': True, 'username': 'alice'},  # user_id missing
        {'active': True, 'user_id': 'u-1'},  # username missing
        {'active': True, 'user_id': 'u-1', 'username': 'alice', 'team': 7},
        ['not', 'an', 'object'],
    ],
)
def test_malformed_personal_introspection_is_a_generic_auth_error(introspection):
    """A malformed answer is the generic 401, never a 500."""
    with patch('app.services.scope.httpx.post', return_value=fake_response(200, introspection)):
        with pytest.raises(ScopeError) as excinfo:
            resolve_scope('Bearer some-token-000000000000000000000')
    assert str(excinfo.value) == _GENERIC_AUTH_ERROR


def test_personal_scope_with_malformed_collections_answer_fails_closed():
    introspect_resp = fake_response(200, {'active': True, 'user_id': 'u-1', 'username': 'alice', 'team': 'support'})
    with (
        patch('app.services.scope.httpx.post', return_value=introspect_resp),
        patch('app.services.scope.httpx.get', return_value=fake_response(200, {'slug': 'not-a-list'})),
        pytest.raises(ScopeError) as excinfo,
    ):
        resolve_scope('Bearer some-token-000000000000000000000')
    assert str(excinfo.value) == _GENERIC_AUTH_ERROR


def test_non_json_introspection_answer_is_a_generic_auth_error():
    broken = httpx.Response(200, content=b'<html>', request=httpx.Request('POST', 'http://upstream.test/'))
    with patch('app.services.scope.httpx.post', return_value=broken):
        with pytest.raises(ScopeError):
            resolve_scope('Bearer some-token-000000000000000000000')
    with patch('app.services.scope.httpx.post', return_value=broken):
        with pytest.raises(ScopeError):
            resolve_scope('Bearer wti_' + 'b' * 40)


# --- introspection guards ---------------------------------------

_TECHNICAL_ACTIVE = {'active': True, 'identity_id': 'ti-1', 'name': 'n8n', 'allowed_collections': ['handbuch']}


@pytest.mark.parametrize(
    'token',
    [
        'short',
        'wti_short',
        'has spaces but is long enough to pass length',
        'x' * 257,
        'wti_' + 'x' * 257,
        'umlaut-tökens-are-never-issued-by-weave-api-0000',
    ],
)
def test_malformed_token_is_rejected_without_any_upstream_call(token):
    with (
        patch('app.services.scope.httpx.post') as mock_post,
        patch('app.services.scope.httpx.get') as mock_get,
        pytest.raises(ScopeError) as excinfo,
    ):
        resolve_scope(f'Bearer {token}')
    assert str(excinfo.value) == _GENERIC_AUTH_ERROR
    mock_post.assert_not_called()
    mock_get.assert_not_called()


def test_malformed_jwt_is_rejected_without_any_upstream_call(monkeypatch):
    monkeypatch.setattr(settings, 'mcp_oauth_issuer', 'https://idp.example.com')
    with patch('app.services.scope.httpx.post') as mock_post:
        for token in ('header..signature', 'a.b.' + 'c' * 9000, 'hdr.pay load.sig'):
            with pytest.raises(ScopeError):
                resolve_scope(f'Bearer {token}')
    mock_post.assert_not_called()


@pytest.mark.parametrize('token', ['an-unknown-or-expired-or-disabled-token', 'wti_' + 'u' * 43])
def test_repeated_rejected_token_is_introspected_only_once(token):
    with patch('app.services.scope.httpx.post', return_value=fake_response(200, {'active': False})) as mock_post:
        for _ in range(5):
            with pytest.raises(ScopeError):
                resolve_scope(f'Bearer {token}')
    assert mock_post.call_count == 1


def test_repeated_rejected_oauth_token_is_introspected_only_once(monkeypatch):
    monkeypatch.setattr(settings, 'mcp_oauth_issuer', 'https://idp.example.com')
    with patch('app.services.scope.httpx.post', return_value=fake_response(200, {'active': False})) as mock_post:
        for _ in range(3):
            with pytest.raises(ScopeError):
                resolve_scope('Bearer header.payload.signature')
    assert mock_post.call_count == 1


def test_flood_of_rejected_tokens_never_evicts_a_cached_valid_identity(monkeypatch):
    monkeypatch.setattr(scope_module, '_TECHNICAL_SCOPE_CACHE_MAX_ENTRIES', 3)
    monkeypatch.setattr(scope_module, '_REJECTED_TOKEN_CACHE_MAX_ENTRIES', 5)
    valid = 'wti_' + 'v' * 43
    with patch('app.services.scope.httpx.post', return_value=fake_response(200, _TECHNICAL_ACTIVE)):
        resolve_scope(f'Bearer {valid}')
    with patch('app.services.scope.httpx.post', return_value=fake_response(200, {'active': False})):
        for index in range(50):
            with pytest.raises(ScopeError):
                resolve_scope(f'Bearer wti_{index:043d}')

    assert len(scope_module._rejected_token_cache) <= 5
    with patch('app.services.scope.httpx.post') as mock_post:
        assert resolve_scope(f'Bearer {valid}').allowed_collections == ['handbuch']
    mock_post.assert_not_called()


def test_no_free_introspection_slot_fails_closed_and_is_not_cached(monkeypatch):
    slots = scope_module.threading.BoundedSemaphore(1)
    monkeypatch.setattr(scope_module, '_introspection_slots', slots)
    monkeypatch.setattr(scope_module, '_INTROSPECTION_SLOT_WAIT_SECONDS', 0.01)
    token = 'wti_' + 'b' * 43
    assert slots.acquire()  # every slot busy with other introspections
    with patch('app.services.scope.httpx.post', return_value=fake_response(200, _TECHNICAL_ACTIVE)) as mock_post:
        with pytest.raises(ScopeError):
            resolve_scope(f'Bearer {token}')
        mock_post.assert_not_called()
        slots.release()
        assert resolve_scope(f'Bearer {token}').user_id == 'ti-1'
    assert mock_post.call_count == 1


# --- mTLS: client certificate fingerprint (app/mcp_client_cert.py) ---------

_FP_A = 'a' * 64
_FP_B = 'b' * 64


def test_technical_token_and_fingerprint_go_to_ingest_together():
    token = 'wti_' + 'c' * 43
    active = {**_TECHNICAL_ACTIVE, 'auth_mode': 'bearer_mtls'}
    with patch('app.services.scope.httpx.post', return_value=fake_response(200, active)) as mock_post:
        assert resolve_scope(f'Bearer {token}', _FP_A).user_id == 'ti-1'
    assert mock_post.call_args.kwargs['json'] == {'token': token, 'client_cert_fingerprint': _FP_A}


def test_fingerprint_alone_resolves_a_certificate_only_identity():
    active = {**_TECHNICAL_ACTIVE, 'auth_mode': 'mtls'}
    with patch('app.services.scope.httpx.post', return_value=fake_response(200, active)) as mock_post:
        scope = resolve_scope(None, _FP_A)
    assert scope.kind == 'technical'
    assert mock_post.call_args.kwargs['json'] == {'client_cert_fingerprint': _FP_A}


@pytest.mark.parametrize('fingerprint', ['A' * 64, 'a' * 63, 'z' * 64, ''])
def test_malformed_or_missing_fingerprint_never_reaches_ingest(fingerprint):
    with patch('app.services.scope.httpx.post') as mock_post, pytest.raises(ScopeError):
        resolve_scope(None, fingerprint)
    mock_post.assert_not_called()


def test_other_token_kinds_ignore_the_fingerprint():
    token = make_delegation_token(team='kundenservice', collections=['handbuch'])
    with patch('app.services.scope.httpx.post') as mock_post:
        assert resolve_scope(f'Bearer {token}', _FP_A).kind == 'delegated'
    mock_post.assert_not_called()


def test_cache_is_keyed_on_token_and_fingerprint():
    """A cached (token, certificate A) success must never answer a
    token-only call or one with another certificate."""
    token = 'wti_' + 'd' * 43
    active = {**_TECHNICAL_ACTIVE, 'auth_mode': 'bearer_mtls'}
    with patch('app.services.scope.httpx.post', return_value=fake_response(200, active)) as mock_post:
        resolve_scope(f'Bearer {token}', _FP_A)
        resolve_scope(f'Bearer {token}', _FP_A)
        assert mock_post.call_count == 1
        mock_post.return_value = fake_response(200, {'active': False})
        with pytest.raises(ScopeError):
            resolve_scope(f'Bearer {token}')
        with pytest.raises(ScopeError):
            resolve_scope(f'Bearer {token}', _FP_B)
        assert mock_post.call_count == 3
        # The negative cache is keyed the same way: the rejected pairs stay
        # rejected without a call, the cached pair still resolves.
        for fingerprint in (None, _FP_B):
            with pytest.raises(ScopeError):
                resolve_scope(f'Bearer {token}', fingerprint)
        assert resolve_scope(f'Bearer {token}', _FP_A).user_id == 'ti-1'
        assert mock_post.call_count == 3


def test_certificate_only_cache_is_separate_from_token_cache():
    token = 'wti_' + 'e' * 43
    mtls = fake_response(200, {**_TECHNICAL_ACTIVE, 'auth_mode': 'mtls'})
    with patch('app.services.scope.httpx.post', return_value=mtls) as mock_post:
        resolve_scope(None, _FP_A)
        resolve_scope(None, _FP_A)
        assert mock_post.call_count == 1
        mock_post.return_value = fake_response(200, {'active': False})
        with pytest.raises(ScopeError):
            resolve_scope(f'Bearer {token}', _FP_A)
    assert mock_post.call_count == 2


@pytest.mark.parametrize(('with_token', 'fingerprint', 'answered_mode'), [
    (True, None, 'mtls'),
    (True, None, 'bearer_mtls'),
    (False, _FP_A, 'bearer'),
    (False, _FP_A, 'bearer_mtls'),
    (True, _FP_A, 'mtls'),
])
def test_auth_mode_not_matching_the_request_is_rejected(with_token, fingerprint, answered_mode):
    header = f'Bearer wti_{"f" * 43}' if with_token else None
    answer = {**_TECHNICAL_ACTIVE, 'auth_mode': answered_mode}
    with patch('app.services.scope.httpx.post', return_value=fake_response(200, answer)), pytest.raises(ScopeError):
        resolve_scope(header, fingerprint)


def test_ingest_without_auth_mode_counts_as_bearer():
    token = 'wti_' + 'g' * 43
    with patch('app.services.scope.httpx.post', return_value=fake_response(200, _TECHNICAL_ACTIVE)):
        assert resolve_scope(f'Bearer {token}').user_id == 'ti-1'
    with patch('app.services.scope.httpx.post', return_value=fake_response(200, _TECHNICAL_ACTIVE)), \
         pytest.raises(ScopeError):
        resolve_scope(None, _FP_B)
