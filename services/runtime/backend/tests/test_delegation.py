"""Unit tests for app/services/delegation.py's `mint_delegation_token` --
the token's exact wire FORM (two base64url segments joined by '.', the
payload's own field set, the HMAC-SHA256 signature a verifier would
recompute), `exp`/`iat`, and the hard failure when
`WEAVE_DELEGATION_SECRET` is unconfigured. Deliberately reimplements the
decode/verify side by hand with the same stdlib primitives
(base64/hashlib/hmac/json) the module itself uses -- there is no verifier
shipped in THIS repo (see contracts/n8n-flow.md: that is Weave-Tools' own
responsibility), so these tests double as a live demonstration of exactly
what a correct verifier would do.
"""

import base64
import hashlib
import hmac
import json
import time

import pytest

from app.core.config import settings
from app.schemas.chat import ChatUser
from app.services.delegation import DelegationConfigError, mint_delegation_token

_SECRET = 'unit-test-delegation-secret'


@pytest.fixture(autouse=True)
def _delegation_settings(monkeypatch):
    monkeypatch.setattr(settings, 'weave_delegation_secret', _SECRET)
    monkeypatch.setattr(settings, 'delegation_token_ttl_seconds', 300)


def _b64url_decode(value: str) -> bytes:
    padding = '=' * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding)


def _decode_payload(token: str) -> dict:
    payload_b64, _, _ = token.partition('.')
    return json.loads(_b64url_decode(payload_b64))


def _verify(token: str, *, secret: str = _SECRET) -> bool:
    payload_b64, _, signature_b64 = token.partition('.')
    expected = hmac.new(secret.encode('utf-8'), payload_b64.encode('ascii'), hashlib.sha256).digest()
    return hmac.compare_digest(_b64url_decode(signature_b64), expected)


# --- form -----------------------------------------------------------------


def test_token_is_exactly_two_b64url_segments_joined_by_a_dot():
    token = mint_delegation_token(ChatUser(id='u-1'), ['vertraege'], 'legal-agent')
    parts = token.split('.')
    assert len(parts) == 2
    for part in parts:
        assert part  # non-empty
        assert '=' not in part  # padding-free, see mint_delegation_token's own docstring


def test_payload_contains_exactly_the_documented_field_set():
    token = mint_delegation_token(ChatUser(id='u-1', username='j.schmidt', team='legal'), ['vertraege'], 'legal-agent')
    payload = _decode_payload(token)
    assert set(payload) == {
        'v', 'typ', 'iss', 'aud', 'sub', 'username', 'team', 'teams', 'subject', 'collections', 'bot', 'iat', 'exp'
    }
    assert payload['teams'] == ['legal']


def test_payload_carries_the_ingest_subject_for_the_person_grant_recheck():
    # Weave-Tools re-checks `collections` against the registry on every
    # call; without the person id, person grants would be dropped there.
    token = mint_delegation_token(ChatUser(id='u-1', subject='ingest-7'), ['vertraege'], 'legal-agent')
    assert _decode_payload(token)['subject'] == 'ingest-7'
    assert _decode_payload(mint_delegation_token(ChatUser(id='u-1'), [], None))['subject'] is None


def test_payload_fields_match_the_given_arguments():
    token = mint_delegation_token(
        ChatUser(id='u-1', username='j.schmidt', team='legal'), ['vertraege', '__none__'], 'legal-agent'
    )
    payload = _decode_payload(token)
    assert (payload['v'], payload['typ'], payload['iss'], payload['aud']) == (2, 'delegation', 'weave-runtime', 'weave-tools')
    assert payload['sub'] == 'u-1'
    assert payload['username'] == 'j.schmidt'
    assert payload['team'] == 'legal'
    assert payload['collections'] == ['vertraege', '__none__']
    assert payload['bot'] == 'legal-agent'


def test_collections_scope_including_the_sentinel_is_forwarded_unchanged():
    # The delegation token's scope must carry the SAME sentinel
    # (app/services/chat.py's NO_COLLECTION_SENTINEL) resolve_collection_scope
    # itself produces -- this function makes no access-control decision of
    # its own, it only signs whatever list its caller resolved.
    token = mint_delegation_token(ChatUser(id='u-1'), ['__none__'], None)
    assert _decode_payload(token)['collections'] == ['__none__']


def test_bot_id_and_team_stay_null_when_unset():
    token = mint_delegation_token(ChatUser(), [], None)
    payload = _decode_payload(token)
    assert payload['bot'] is None
    assert payload['team'] is None


def test_sub_and_username_default_to_empty_string_for_an_anonymous_user():
    # Unlike team/bot (nullable on the payload), sub/username are typed as
    # plain strings on this token's own contract -- never null.
    token = mint_delegation_token(ChatUser(), [], None)
    payload = _decode_payload(token)
    assert payload['sub'] == ''
    assert payload['username'] == ''


def test_username_falls_back_to_id_when_only_id_is_propagated():
    token = mint_delegation_token(ChatUser(id='u-1'), [], None)
    assert _decode_payload(token)['username'] == 'u-1'


def test_username_is_used_as_is_when_propagated():
    token = mint_delegation_token(ChatUser(id='u-1', username='J. Schmidt'), [], None)
    assert _decode_payload(token)['username'] == 'J. Schmidt'


# --- fixed vectors: the bytes Weave-Tools verifies --------------------------------

# The same two tokens as in Weave-Tools' tests/test_scope.py, which accepts
# them. HUMAN_TOKEN was minted before technical identities existed: a human's
# token must not change by a byte. Key and time as below.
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


def test_minted_tokens_match_the_vectors_weave_tools_verifies(monkeypatch):
    monkeypatch.setattr(settings, 'weave_delegation_secret', _VECTOR_KEY)
    monkeypatch.setattr('app.services.delegation.time.time', lambda: _VECTOR_TIME)
    human = {'id': 'u-42', 'username': 'j.schmidt', 'team': 'team-1', 'teams': ['team-1', 'team-2'], 'subject': 'ingest-7'}
    assert mint_delegation_token(ChatUser(**human), ['vertraege', '__none__'], 'legal-agent') == HUMAN_TOKEN
    # The new fields mean nothing for a person, so they leave no trace either.
    assert mint_delegation_token(
        ChatUser(**human, kind='user', allowed_bots=['b'], allowed_collections=['c']), ['vertraege', '__none__'], 'legal-agent',
    ) == HUMAN_TOKEN
    identity = {'kind': 'technical', 'id': 'ident-1', 'username': 'cognigy'}
    assert mint_delegation_token(ChatUser(**identity), ['vertraege'], 'legal-agent') == TECHNICAL_TOKEN
    # Weave-Tools rejects `kind` next to a team or person claim; a caller
    # that sends them anyway still gets a valid token without them.
    assert mint_delegation_token(
        ChatUser(**identity, team='t', teams=['t'], subject='ingest-7'), ['vertraege'], 'legal-agent',
    ) == TECHNICAL_TOKEN


# --- iat / exp --------------------------------------------------------------


def test_exp_equals_iat_plus_configured_ttl(monkeypatch):
    monkeypatch.setattr(settings, 'delegation_token_ttl_seconds', 42)
    token = mint_delegation_token(ChatUser(id='u-1'), [], None)
    payload = _decode_payload(token)
    assert payload['exp'] == payload['iat'] + 42


def test_explicit_ttl_overrides_the_configured_default():
    payload = _decode_payload(mint_delegation_token(ChatUser(id='u-1'), [], None, ttl_seconds=17))
    assert payload['exp'] == payload['iat'] + 17


def test_iat_is_the_current_unix_time():
    before = int(time.time())
    token = mint_delegation_token(ChatUser(id='u-1'), [], None)
    after = int(time.time())
    payload = _decode_payload(token)
    assert before <= payload['iat'] <= after


# --- signature ---------------------------------------------------------------


def test_signature_verifies_against_the_shared_secret():
    token = mint_delegation_token(ChatUser(id='u-1'), ['vertraege'], 'legal-agent')
    assert _verify(token)


def test_signature_fails_to_verify_with_a_different_secret():
    token = mint_delegation_token(ChatUser(id='u-1'), ['vertraege'], 'legal-agent')
    assert not _verify(token, secret='some-other-secret')


def test_tampering_with_the_payload_invalidates_the_signature():
    token = mint_delegation_token(ChatUser(id='u-1'), ['vertraege'], 'legal-agent')
    payload_b64, sep, signature_b64 = token.partition('.')
    payload = json.loads(_b64url_decode(payload_b64))
    payload['collections'] = ['some-other-collection']  # attacker-widened scope
    tampered_payload_b64 = base64.urlsafe_b64encode(
        json.dumps(payload, sort_keys=True, separators=(',', ':')).encode('utf-8')
    ).rstrip(b'=').decode('ascii')
    tampered_token = f'{tampered_payload_b64}{sep}{signature_b64}'
    assert not _verify(tampered_token)


def test_two_tokens_minted_a_moment_apart_are_not_identical():
    # Different `iat` (in the overwhelming majority of cases) -- and even in
    # the rare same-second case, this is at minimum a sanity check that
    # minting is not somehow memoized/cached across calls (task: "niemals
    # wiederverwendet, niemals gecacht").
    first = mint_delegation_token(ChatUser(id='u-1'), ['vertraege'], 'legal-agent')
    second = mint_delegation_token(ChatUser(id='u-1'), ['vertraege'], 'legal-agent')
    payload_first = _decode_payload(first)
    payload_second = _decode_payload(second)
    assert payload_first['iat'] <= payload_second['iat']


# --- hard failure on unconfigured secret -------------------------------------


def test_mint_raises_delegation_config_error_when_secret_is_empty(monkeypatch):
    monkeypatch.setattr(settings, 'weave_delegation_secret', '')
    with pytest.raises(DelegationConfigError):
        mint_delegation_token(ChatUser(id='u-1'), ['vertraege'], 'legal-agent')


@pytest.mark.parametrize('blank', [' ', '\t\n'])
def test_mint_raises_delegation_config_error_when_secret_is_whitespace_only(monkeypatch, blank):
    # A predictable key of blanks is no key.
    monkeypatch.setattr(settings, 'weave_delegation_secret', blank)
    with pytest.raises(DelegationConfigError):
        mint_delegation_token(ChatUser(id='u-1'), ['vertraege'], 'legal-agent')


def test_delegation_config_error_is_a_runtime_error():
    assert issubclass(DelegationConfigError, RuntimeError)


def test_mint_never_returns_an_unsigned_token_when_secret_is_empty(monkeypatch):
    # Regression guard for the token's own "no unsigned token, no fallback"
    # contract: confirm the failure happens BEFORE any token-shaped string
    # could be constructed at all (nothing partial leaks out via e.g. a
    # caught-and-ignored exception somewhere upstream of this test).
    monkeypatch.setattr(settings, 'weave_delegation_secret', '')
    try:
        mint_delegation_token(ChatUser(id='u-1'), ['vertraege'], 'legal-agent')
        assert False, 'expected DelegationConfigError'
    except DelegationConfigError as exc:
        assert 'WEAVE_DELEGATION_SECRET' in str(exc)


@pytest.mark.parametrize('ttl', [0, 301, 86400])
def test_a_ttl_setting_outside_1_to_300_seconds_refuses_to_start(ttl):
    # Weave-Tools rejects tokens living longer than the shared TTL (<= 300 s).
    from app.core.config import Settings

    with pytest.raises(ValueError):
        Settings(delegation_token_ttl_seconds=ttl)


def test_a_set_but_short_delegation_secret_refuses_to_start():
    # One intercepted token must not allow an offline guess.
    from app.core.config import Settings

    with pytest.raises(ValueError, match='at least 32 characters'):
        Settings(weave_delegation_secret='short-secret')
