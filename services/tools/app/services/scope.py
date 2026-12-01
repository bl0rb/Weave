"""Scope resolution -- the single place in this whole service that decides
"whose reading rights does this request run under, and which collections
does that cover". Every tool (app/mcp_server.py's list_collections/search,
app/api/tools.py's REST mirror of both) calls resolve_scope() itself, fresh,
on every single call; nothing else in this codebase is allowed to construct
a Scope by any other path, and no caller-supplied argument (a `collection`
on `search`, or anything else a request body/tool-call might carry) is ever
treated as a grant -- see Scope's own docstring and the Grundregel Rechte
this whole contract exists to enforce.

Three ways to arrive at a Scope, chosen purely by shape of the raw bearer
token (never by a client-declared "type" field, which would just be another
unauthenticated input to trust):

1. A Delegations-Token: a short-lived, HMAC-signed credential Weave-Runtime
   mints so it can loan an external agent (n8n, an MCP client) EXACTLY the
   reading rights of the human who is currently asking, without handing
   that agent a copy of the human's own long-lived Personal-Token. The
   token IS the scope -- everything resolve_scope needs is embedded in its
   signed payload -- except for one re-check against Weave-Retrieval's
   registry on every call, so a grant revoked while an agent still holds
   the token stops working at once (see `_resolve_delegated_scope`).

2. A Personal-Token (an end user's own long-lived API token, as issued by
   Weave-API): resolved by asking Weave-API's own introspection endpoint
   who it belongs to, then asking Weave-Retrieval which collections that
   person's team may read. Two outbound HTTP calls, every time.

3. A Technical-Identity-Token (Schritt 5: a standalone integration's or an
   external MCP agent's own long-lived credential, prefixed `wti_...`,
   administered by Weave-Ingest -- never minted here): resolved by asking
   Weave-Ingest's own introspection endpoint which collections that
   identity was explicitly granted. See `_resolve_technical_scope` below
   for the one deliberate exception this path carves out of the "never
   cache" rule in the very next paragraph.

Deliberately no caching of path 1 or 2's result across requests: the whole
point of a scope that can be resolved fresh on every call is that revoking
a Personal-Token (Weave-API disables it) or a team's access to a collection
(Weave-Retrieval's own registry changes) takes effect on this service's very
next request, not whenever some TTL happens to expire. A Delegations-Token
already carries its own short TTL (settings.delegation_token_ttl_seconds)
for exactly the same reason -- see issue_delegation_token below. Path 3 is
the one narrow, documented exception -- see `_resolve_technical_scope`.

--- Delegations-Token wire format -----------------------------------------

Deliberately dependency-free (only hmac/hashlib/json/base64.b64/time from
the standard library) -- this is NOT a JWT (no header segment, no algorithm
negotiation: there is exactly one algorithm, HMAC-SHA256, and exactly one
key, settings.weave_delegation_secret, so there is nothing for a header
segment to usefully name) and pulling in a JWT library for a two-field,
one-algorithm token would be pure surface area.

    token = b64url(json(payload)) + "." + b64url(hmac_sha256(secret, b64url(json(payload))))

`b64url` is urlsafe base64 WITHOUT padding (`=` stripped on encode, restored
on decode -- see _b64url_encode/_b64url_decode). `json(payload)` is
`json.dumps(payload, sort_keys=True, separators=(',', ':'))`: sorted keys and
no whitespace make the encoding deterministic, which matters here because
the HMAC is computed over this exact string -- two callers must arrive at
byte-identical bytes for the same payload, or a correct signature computed
by one would fail verification by the other for no security reason at all.

`payload`:
    v:           int, always 1 today (DELEGATION_TOKEN_VERSION). Bumped only
                 on a breaking wire-format change; resolve_scope() rejects
                 anything else.
    sub:         str, the human's own Weave-API user id.
    username:    str.
    team:        str | None.
    subject:     str | None, the human's Weave-Ingest user id --
                 what the re-check against Weave-Retrieval matches
                 `read_users` (person grants) with. Null = team/public
                 grants only (fail closed).
    collections: list[str], the exact set of collection slugs this loan
                 covers -- MAY include NO_COLLECTION_SENTINEL
                 ("__none__", Weave-Retrieval's own sentinel for "documents
                 with no collection at all" -- see that service's
                 app/services/search.py) alongside real slugs, carried
                 through unexamined; app/services/tools.py is the one place
                 that gives this list any further meaning.
    bot:         str | None, the id of the bot/workflow this loan was minted
                 for, when applicable. Never consulted for access control by
                 this service -- purely informational/audit context, exactly
                 like `username`.
    iat:         int, unix seconds, when this token was minted.
    exp:         int, unix seconds, when this token stops being accepted.

Both `sub`/`username`/`team`/`collections` here are the issuer's (Weave-
Runtime's) own already-resolved answer to "what may this human read right
now" -- baking them into the signed payload, rather than a bare user id this
service would have to re-resolve itself, is exactly what lets this whole
path skip calling Weave-API; resolve_scope() trusts them exactly as far as
the signature does, and only lets Weave-Retrieval's current registry narrow
`collections` further (a revoked grant), never widen it.

--- Verification discipline ------------------------------------------------

hmac.compare_digest for the signature (constant-time; a byte-length branch
elsewhere in this function is fine since the payload's length is not a
secret, but a byte-by-byte comparison of the signature itself must never
let response timing leak how many leading bytes matched). `v == 1`, then
`exp > now` with NO clock-skew leeway at all (0 seconds) -- comfortably
under the contract's own "no window bigger than 60s" ceiling, and simpler to
reason about than picking a nonzero number for no concrete reason.

Every failure mode -- bad base64, invalid JSON, a missing/wrong-typed field,
wrong version, a bad signature, or an expired token -- raises the exact same
ScopeError with the exact same generic message. This is deliberate and
non-negotiable (see the contract): a distinguishable error ("signature
invalid" vs. "token expired" vs. "malformed payload") hands an attacker a
free oracle for probing the verifier, and there is no legitimate caller who
needs to tell these apart either -- a rejected token is a rejected token.

Before any of that: settings.weave_delegation_secret itself must be
non-empty, checked and rejected with a SEPARATE exception,
ScopeConfigurationError (503 via app/api/deps.py, not 401), before a single
byte of the token is even looked at. This is not merely one more entry in
the collapsed-ScopeError list above -- `hmac.new(key=b'', ...)` against an
empty secret is not an error at all, it is a valid, deterministic
signature. Skipping this check would mean any caller who has read this
very docstring (the wire format is documented, on purpose, right here)
could compute that signature themselves and forge a token carrying
whatever `collections` it likes, on any deployment where the secret is
merely unset -- a typo in the env, a missing entry, drift between two
deployments that must share one value. See ScopeConfigurationError's own
docstring.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import time
from dataclasses import dataclass
from typing import Any

import httpx

from app.core.config import settings

logger = logging.getLogger(__name__)

_BEARER_PREFIX = 'Bearer '

# The one and only generic message every ScopeError carries -- see this
# module's own docstring ("Verification discipline") for why no failure
# path is ever allowed to say more than this, and why nothing in this
# module ever logs a raw token (see resolve_scope's docstring).
_GENERIC_AUTH_ERROR = 'invalid or expired token'

DELEGATION_TOKEN_VERSION = 1


class ScopeError(Exception):
    """Raised for any failure resolving an Authorization header to a Scope.
    Always carries `_GENERIC_AUTH_ERROR` -- see this module's own docstring.
    The FastAPI layer (app/api/deps.py) turns this into a 401; app/mcp_server.py
    turns it into a plain ValueError with the same generic text.
    """


class ScopeInsufficientScopeError(ScopeError):
    """A valid OAuth token needs an additional delegated scope."""


# The one and only message every ScopeConfigurationError carries -- deliberately
# distinct from _GENERIC_AUTH_ERROR (never mentions the secret itself, but is
# free to say "misconfigured" since, unlike a rejected token, there is no
# attacker-facing oracle risk here: this fires the same way for every caller,
# regardless of what they presented, until an operator fixes the deployment).
_SERVICE_MISCONFIGURED_ERROR = 'service misconfigured'


class ScopeConfigurationError(Exception):
    """Raised when this deployment cannot safely verify ANY Delegations-Token
    because settings.weave_delegation_secret is itself unset -- a typo in the
    env, a missing entry, or drift between two deployments that are supposed
    to share one secret (see app/core/config.py's own docstring for this
    setting, and this module's own docstring for the wire format). Always
    carries `_SERVICE_MISCONFIGURED_ERROR`.

    Deliberately NOT a ScopeError, and never allowed to collapse into one:
    a ScopeError means "the caller's own credential is invalid or expired"
    (the caller's fault, and app/api/deps.py answers 401 for exactly that);
    this means "this deployment cannot verify anything right now regardless
    of what the caller presented" (an operator's fault, 503) -- the same
    fail-closed distinction app/api/deps.py's require_tools_service_token
    already draws for the coarser TOOLS_API_TOKEN gate. Confusing the two
    would let an operator's own config mistake masquerade as "your token is
    wrong" -- and on this specific path it would be worse than a confusing
    error message: `hmac.new(key=b'', ...)` against an empty secret computes
    a perfectly well-defined signature that anyone who has read this
    module's own documented wire format could compute for themselves and
    forge a token carrying whatever `collections` they like. An empty
    secret must therefore never even reach hmac.new, on either the signing
    or the verifying side -- see _sign and _verify_delegation_token below.
    """


@dataclass(frozen=True)
class Scope:
    """Everything a tool (app/services/tools.py) is allowed to know about
    who is calling it and what they may read. `allowed_collections` is
    ALWAYS a concrete list here -- never `None` -- precisely because `None`
    is Weave-Retrieval's own SearchRequest.allowed_collections sentinel for
    "no restriction at all, full visibility" (see that service's
    app/schemas/search.py), a meaning no caller of Weave-Tools is ever
    trusted with. An empty list correctly means "reads nothing" and must
    still be passed through as such, never treated as "unset".

    `kind` is 'personal', 'delegated', 'technical', or 'oauth' -- carried for
    logging/observability only (e.g. telling apart "a human is asking
    directly" from "an agent is asking on a human's behalf" from "a
    standalone integration is asking under its own grant" in an audit
    trail); no code path in this service is allowed to branch
    access-control decisions on it, since the whole point of a
    Delegations-Token is that it grants EXACTLY the delegating human's own
    rights, never a different or wider set -- and a technical identity's
    `allowed_collections` already IS the full and only grant, enforced the
    same generic way as every other kind (see app/services/tools.py).
    """

    kind: str
    user_id: str
    username: str
    team: str | None
    allowed_collections: list[str]
    bot_id: str | None = None
    teams: list[str] | None = None
    # The caller's Weave-Ingest user id, when known -- what Weave-Retrieval's
    # registry matches `read_users` (person grants, ADR 0008) against. `None`
    # = team/public grants only (fail closed), never a wildcard.
    subject: str | None = None

    @property
    def effective_teams(self) -> list[str]:
        return list(self.teams) if self.teams is not None else ([self.team] if self.team else [])


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode('ascii')


def _b64url_decode(data: str) -> bytes:
    # urlsafe_b64decode requires the input's length to be a multiple of 4;
    # the wire format strips padding on encode (see _b64url_encode), so it
    # is restored here before decoding.
    padding = '=' * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + padding)


def _canonical_json(payload: dict[str, Any]) -> bytes:
    """`json(payload)` from this module's own docstring: sorted keys, no
    whitespace -- the exact bytes the HMAC is computed over, on both the
    issuing and verifying side. Any other json.dumps() call (different key
    order, a stray space after ':') would still be valid JSON but would NOT
    reproduce the same signature.
    """
    return json.dumps(payload, sort_keys=True, separators=(',', ':')).encode('utf-8')


def _sign(part1: str) -> bytes:
    secret = settings.weave_delegation_secret
    if not secret:
        # Never compute an HMAC with an empty key -- see ScopeConfigurationError's
        # own docstring for why. _verify_delegation_token already checks this
        # up front and never reaches here with an empty secret; this is the
        # second line of defense, and the ONLY guard for issue_delegation_token
        # below (this service's own test-token issuer -- see its docstring for
        # why the production issuer is Weave-Runtime, not this function).
        raise ScopeConfigurationError(_SERVICE_MISCONFIGURED_ERROR)
    return hmac.new(secret.encode('utf-8'), part1.encode('ascii'), hashlib.sha256).digest()


def warn_if_delegation_secret_unconfigured() -> None:
    """Log a clear, secret-free warning if settings.weave_delegation_secret is
    empty. Called once at process start by BOTH ASGI entry points
    (app/main.py, app/mcp_server.py -- see each module's own top-level call),
    not only lazily on the first verification attempt: a deployment that
    fails closed (see _verify_delegation_token) but never logs the reason
    until its first Delegations-Token arrives could sit misconfigured,
    silently rejecting everything, for a long time before anyone notices in
    an operator's own startup log.
    """
    if not settings.weave_delegation_secret:
        logger.warning(
            'WEAVE_DELEGATION_SECRET is not configured -- every Delegations-Token '
            'verification will be rejected (503) until this is set, and it must '
            'match the value Weave-Runtime signs with exactly.'
        )


def issue_delegation_token(
    *,
    user_id: str,
    username: str,
    team: str | None,
    collections: list[str],
    bot_id: str | None = None,
    ttl_seconds: int | None = None,
    teams: list[str] | None = None,
    subject: str | None = None,
) -> str:
    """Mint a Delegations-Token for `user_id`'s current, already-resolved
    scope. The production issuer of these tokens is Weave-Runtime, not this
    service (see this module's own docstring) -- this function exists here
    so the wire format has exactly one implementation for both sides to stay
    byte-for-byte compatible against (Weave-Runtime's own issuer is expected
    to mirror this function exactly), and so this service's own test suite
    can construct valid/tampered tokens without duplicating the format.

    `ttl_seconds` defaults to settings.delegation_token_ttl_seconds, read at
    CALL time (not as a mutable default argument) so a test that
    monkeypatches the setting is honoured.
    """
    if ttl_seconds is None:
        ttl_seconds = settings.delegation_token_ttl_seconds

    now = int(time.time())
    payload = {
        'v': DELEGATION_TOKEN_VERSION,
        'sub': user_id,
        'username': username,
        'team': team,
        'teams': teams if teams is not None else ([team] if team else []),
        'subject': subject,
        'collections': collections,
        'bot': bot_id,
        'iat': now,
        'exp': now + ttl_seconds,
    }
    part1 = _b64url_encode(_canonical_json(payload))
    part2 = _b64url_encode(_sign(part1))
    return f'{part1}.{part2}'


def _verify_delegation_token(token: str) -> dict[str, Any]:
    """Verify `token` (already known to contain exactly one '.') and return
    its decoded payload, or raise ScopeError -- see this module's own
    docstring ("Verification discipline") for why every failure mode below
    collapses into the exact same exception with the exact same message.
    `token` itself is never included in the exception, a log line, or
    anything derived from either: it is a bearer secret for as long as it
    remains valid (see the contract).

    Raises ScopeConfigurationError instead -- BEFORE any of the above even
    runs -- if settings.weave_delegation_secret is unset. This check must
    live here, ahead of the try/except below, rather than relying solely on
    _sign's own guard: _sign would raise from inside that try block, where
    the trailing `except Exception` would otherwise catch it right alongside
    every genuine token-shaped failure and collapse it into the very same
    ScopeError/401 a bad token gets -- exactly the "operator's mistake looks
    like the caller's fault" conflation ScopeConfigurationError exists to
    prevent (see its own docstring). An empty secret is a deployment fact,
    not a property of any particular token, so it is checked once, up front,
    for every verification attempt.
    """
    if not settings.weave_delegation_secret:
        raise ScopeConfigurationError(_SERVICE_MISCONFIGURED_ERROR)
    try:
        part1, part2 = token.split('.')
        expected_sig = _sign(part1)
        provided_sig = _b64url_decode(part2)
        if not hmac.compare_digest(expected_sig, provided_sig):
            raise ScopeError(_GENERIC_AUTH_ERROR)

        payload = json.loads(_b64url_decode(part1))
        if not isinstance(payload, dict):
            raise ScopeError(_GENERIC_AUTH_ERROR)
        if payload.get('v') != DELEGATION_TOKEN_VERSION:
            raise ScopeError(_GENERIC_AUTH_ERROR)

        exp = payload.get('exp')
        # bool is an int subclass in Python; excluding it here is cheap
        # insurance against a payload where `exp` was somehow `True`
        # comparing as `1` below rather than being rejected outright.
        if not isinstance(exp, int) or isinstance(exp, bool):
            raise ScopeError(_GENERIC_AUTH_ERROR)
        # No leeway at all (see this module's own docstring) -- comfortably
        # inside the contract's "no window bigger than 60s" ceiling.
        if exp <= int(time.time()):
            raise ScopeError(_GENERIC_AUTH_ERROR)

        collections = payload.get('collections')
        if not isinstance(collections, list) or not all(isinstance(slug, str) for slug in collections):
            raise ScopeError(_GENERIC_AUTH_ERROR)
        if not isinstance(payload.get('sub'), str) or not isinstance(payload.get('username'), str):
            raise ScopeError(_GENERIC_AUTH_ERROR)
        team = payload.get('team')
        if team is not None and not isinstance(team, str):
            raise ScopeError(_GENERIC_AUTH_ERROR)
        if 'teams' in payload:
            _validated_teams(payload['teams'])
        subject = payload.get('subject')
        if subject is not None and not isinstance(subject, str):
            raise ScopeError(_GENERIC_AUTH_ERROR)
        bot_id = payload.get('bot')
        if bot_id is not None and not isinstance(bot_id, str):
            raise ScopeError(_GENERIC_AUTH_ERROR)

        return payload
    except ScopeError:
        raise
    except Exception:
        # Malformed base64, invalid JSON, a `.split('.')` that didn't
        # produce exactly two parts, ... every one of these is just another
        # shape of "not a valid token", collapsed into the same generic
        # error as a bad signature or an expired one (see module docstring).
        # Deliberately not logged with `exc_info` / the raw exception text:
        # that could echo attacker-controlled bytes (a base64-decoded
        # fragment of `token`) into the log stream.
        raise ScopeError(_GENERIC_AUTH_ERROR) from None


_NO_COLLECTION_SENTINEL = '__none__'


def _currently_delegated_collections(payload: dict[str, Any]) -> list[str]:
    """The token's `collections`, narrowed to what the delegating human may
    STILL read right now per Weave-Retrieval's registry (same teams, same
    person id). The token can only ever narrow: a grant revoked after the
    token was minted takes effect on the agent's very next call (ADR 0008:
    "Freigabe entziehen ... wirkt sofort") instead of after the TTL.
    NO_COLLECTION_SENTINEL is no registry row and is carried through --
    Weave-Retrieval gates those legacy documents by `allowed_teams`.
    """
    teams = payload.get('teams')
    readable = set(
        _fetch_readable_collection_slugs(
            teams if teams is not None else payload.get('team'), user=payload.get('subject'), include_chat_only=True
        )
    )
    return [slug for slug in payload['collections'] if slug == _NO_COLLECTION_SENTINEL or slug in readable]


def _resolve_delegated_scope(token: str) -> Scope:
    payload = _verify_delegation_token(token)
    try:
        allowed_collections = _currently_delegated_collections(payload)
    except httpx.HTTPError:
        # Fail closed, same generic error as every other scope failure.
        logger.exception('collections re-check against Weave-Retrieval failed')
        raise ScopeError(_GENERIC_AUTH_ERROR) from None
    return Scope(
        kind='delegated',
        user_id=payload['sub'],
        username=payload['username'],
        team=payload.get('team'),
        teams=payload.get('teams'),
        allowed_collections=allowed_collections,
        bot_id=payload.get('bot'),
        subject=payload.get('subject'),
    )


def _validated_teams(value: object) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(team, str) or not team for team in value):
        raise ScopeError(_GENERIC_AUTH_ERROR)
    return list(dict.fromkeys(value))


def _fetch_readable_collection_slugs(
    team: str | list[str] | None, *, user: str | None = None, include_chat_only: bool = False
) -> list[str]:
    """GET {RETRIEVAL_BASE_URL}/api/v1/collections?team=<team> and return
    just the slugs -- the Personal-Token path's answer to "which collections
    may this team read", per the Collections contract's read-authority split
    (Weave-Retrieval's own app/services/collections.py:readable_collections).
    `team=None` is passed through as NO query parameter at all (see that
    endpoint's own docstring: omitting it entirely, not merely passing an
    empty string, is what selects "public collections only"). `user` (the
    caller's Weave-Ingest id) adds the spaces granted to that person.

    "Nur im Chat" spaces are left out unless `include_chat_only=True`, which
    only the Delegations-Token re-check passes: such a token is loaned by a
    chat turn and may carry them, while a Personal-Token or MCP-OAuth caller
    is an external API client and never may.
    """
    params: dict[str, Any] = {'teams': team} if isinstance(team, list) else ({'team': team} if team is not None else {})
    if user is not None:
        params['user'] = user
    if include_chat_only:
        params['include_chat_only'] = 'true'
    response = httpx.get(
        f'{settings.retrieval_base_url}/api/v1/collections',
        params=params,
        headers={'Authorization': f'Bearer {settings.retrieval_api_token}'},
        timeout=settings.retrieval_timeout_seconds,
    )
    response.raise_for_status()
    return [collection['slug'] for collection in response.json()]


def _resolve_personal_scope(token: str) -> Scope:
    """Introspect a raw Personal-Token against Weave-API, then resolve its
    readable collections against Weave-Retrieval. Two outbound calls, every
    time (see module docstring for why there is no cache).
    """
    try:
        response = httpx.post(
            f'{settings.weave_api_base_url}/internal/tokens/introspect',
            json={'token': token},
            headers={'Authorization': f'Bearer {settings.introspection_service_token}'},
            timeout=settings.weave_api_timeout_seconds,
        )
        response.raise_for_status()
        data = response.json()
    except httpx.HTTPError:
        # An unreachable/misbehaving Weave-API is an infrastructure failure,
        # not "this token is invalid" -- still never anything but the one
        # generic auth message reaches the caller (see get_scope, app/mcp_
        # server.py), but logged with the actual exception so an operator
        # can tell the two apart from server-side logs alone.
        logger.exception('introspection call to Weave-API failed')
        raise ScopeError(_GENERIC_AUTH_ERROR) from None

    # Weave-API's own non-enumeration discipline (see its app/api/internal.py):
    # an unknown/expired/disabled-user token comes back as plain
    # `{"active": false}`, HTTP 200 -- never a 401/404 this service would
    # have to specially interpret.
    if not data.get('active'):
        raise ScopeError(_GENERIC_AUTH_ERROR)

    team = data.get('team')
    teams = _validated_teams(data['teams']) if 'teams' in data else None
    # Weave-Ingest user id (only for accounts provisioned via Weave-Ingest):
    # without it, person grants (`read_users`) would be ignored on this
    # surface while the chat honours them.
    subject = data.get('subject')
    if subject is not None and not isinstance(subject, str):
        raise ScopeError(_GENERIC_AUTH_ERROR)
    allowed_collections = _fetch_readable_collection_slugs(teams if teams is not None else team, user=subject)
    return Scope(
        kind='personal',
        user_id=str(data['user_id']),
        username=data['username'],
        team=team,
        teams=teams,
        allowed_collections=allowed_collections,
        subject=subject,
    )


_TECHNICAL_IDENTITY_PREFIX = 'wti_'

# The one deliberate, narrowly-scoped exception to this module's "never
# cache" rule (see module docstring) -- keyed by sha256(token), never the
# raw token itself, purely so a heap dump/debugger inspecting this dict
# never shows a live bearer credential in the clear. Value is
# (expires_at_monotonic, Scope | None); None caches a NEGATIVE result too
# (an unknown/revoked/expired/disabled token) so a misbehaving or malicious
# caller retrying a bad token in a hot loop doesn't turn into a hot loop of
# outbound calls to Weave-Ingest either.
_technical_scope_cache: dict[str, tuple[float, Scope | None]] = {}
# Bounded: negative entries are keyed by whatever token a caller sends, so
# without a cap a stream of made-up `wti_...` tokens would grow this dict
# for the process's whole lifetime.
_TECHNICAL_SCOPE_CACHE_MAX_ENTRIES = 10_000


def _store_technical_scope(cache_key: str, entry: tuple[float, Scope | None]) -> None:
    if len(_technical_scope_cache) >= _TECHNICAL_SCOPE_CACHE_MAX_ENTRIES:
        now = time.monotonic()
        for key in [k for k, (expires_at, _) in _technical_scope_cache.items() if expires_at <= now]:
            del _technical_scope_cache[key]
        while len(_technical_scope_cache) >= _TECHNICAL_SCOPE_CACHE_MAX_ENTRIES:
            # Oldest first: dicts keep insertion order.
            del _technical_scope_cache[next(iter(_technical_scope_cache))]
    _technical_scope_cache[cache_key] = entry


def _technical_cache_key(token: str) -> str:
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


def _resolve_technical_scope(token: str) -> Scope:
    """Introspect a `wti_...` Technical-Identity-Token against Weave-Ingest
    (app/api/technical_identities.py there), with a short in-process TTL
    cache (settings.technical_identity_cache_seconds, 30-60s) -- the ONE
    deliberate exception to this module's otherwise absolute "resolve fresh
    on every call, never cache" discipline (see module docstring).

    Why an exception is acceptable HERE specifically, and nowhere else in
    this module: a Personal-Token's revocation or a team's collection
    access can change at any moment for reasons entirely outside this
    integration's own control (an admin disables the human's account, a
    collection's ACL changes) and callers rightly expect that to take
    effect immediately. A technical identity is different in kind -- it is
    itself an administered, deliberately-provisioned grant, reviewed and
    revoked through the same admin surface that created it, not something
    a caller can be surprised out from under. Tolerating up to
    `technical_identity_cache_seconds` of revocation latency in exchange for
    not hammering Weave-Ingest with an introspection call on every single
    MCP/REST tool invocation is judged a reasonable, EXPLICIT trade-off --
    never extended to either token kind above.

    A cache hit still re-validates nothing; a cache miss (or an expired
    entry) does exactly one outbound call, same failure handling as
    `_resolve_personal_scope`: an unreachable/misbehaving Weave-Ingest is
    logged and raises the one generic ScopeError, never a distinguishable
    error for the caller.
    """
    cache_key = _technical_cache_key(token)
    cached = _technical_scope_cache.get(cache_key)
    if cached is not None:
        expires_at, cached_scope = cached
        if expires_at > time.monotonic():
            if cached_scope is None:
                raise ScopeError(_GENERIC_AUTH_ERROR)
            return cached_scope
        del _technical_scope_cache[cache_key]

    def _cache_and_return(scope: Scope | None) -> Scope | None:
        _store_technical_scope(
            cache_key, (time.monotonic() + settings.technical_identity_cache_seconds, scope)
        )
        return scope

    try:
        response = httpx.post(
            f'{settings.ingest_base_url}/api/v1/internal/technical-identities/introspect',
            json={'token': token},
            headers={'Authorization': f'Bearer {settings.tools_introspection_token}'},
            timeout=settings.ingest_timeout_seconds,
        )
        response.raise_for_status()
        data = response.json()
    except httpx.HTTPError:
        # Infrastructure failure, not "this token is invalid" -- same
        # reasoning as _resolve_personal_scope's identical try/except.
        # Deliberately NOT cached: a transient Weave-Ingest outage must not
        # freeze a rejection in place for the cache's full TTL.
        logger.exception('introspection call to Weave-Ingest failed')
        raise ScopeError(_GENERIC_AUTH_ERROR) from None

    if not data.get('active'):
        _cache_and_return(None)
        raise ScopeError(_GENERIC_AUTH_ERROR)

    collections = data.get('allowed_collections')
    if not isinstance(collections, list) or not all(isinstance(slug, str) for slug in collections):
        raise ScopeError(_GENERIC_AUTH_ERROR)

    scope = Scope(
        kind='technical',
        user_id=str(data['identity_id']),
        username=data.get('name') or str(data['identity_id']),
        team=None,
        teams=None,
        allowed_collections=list(collections),
    )
    _cache_and_return(scope)
    return scope


def _resolve_oauth_scope(token: str) -> Scope:
    """Validate an IdP JWT via Ingest; resolve current grants on every call."""
    if not settings.tools_introspection_token:
        raise ScopeConfigurationError(_SERVICE_MISCONFIGURED_ERROR)
    try:
        response = httpx.post(
            f'{settings.ingest_base_url}/api/v1/internal/mcp-oauth/introspect',
            json={'token': token, 'issuer': settings.mcp_oauth_issuer},
            headers={'Authorization': f'Bearer {settings.tools_introspection_token}'},
            timeout=settings.ingest_timeout_seconds,
        )
        if response.status_code != 200:
            raise ScopeConfigurationError(_SERVICE_MISCONFIGURED_ERROR)
        data = response.json()
    except (httpx.HTTPError, ValueError):
        raise ScopeConfigurationError(_SERVICE_MISCONFIGURED_ERROR) from None
    if isinstance(data, dict) and data.get('error') == 'insufficient_scope':
        raise ScopeInsufficientScopeError(_GENERIC_AUTH_ERROR)
    if not isinstance(data, dict) or data.get('active') is not True:
        raise ScopeError(_GENERIC_AUTH_ERROR)
    for name in ('user_id', 'username', 'subject'):
        if not isinstance(data.get(name), str) or not data[name]:
            raise ScopeError(_GENERIC_AUTH_ERROR)
    teams = _validated_teams(data.get('teams'))
    try:
        collections = _fetch_readable_collection_slugs(teams, user=data['subject'])
    except httpx.HTTPError:
        raise ScopeConfigurationError(_SERVICE_MISCONFIGURED_ERROR) from None
    return Scope(
        kind='oauth', user_id=data['user_id'], username=data['username'],
        team=None, teams=teams, subject=data['subject'], allowed_collections=collections,
    )


def resolve_scope(authorization: str | None) -> Scope:
    """Resolve one request's `Authorization` header to a Scope -- the ONLY
    entry point into this module every tool is expected to call, and it is
    called fresh on every single request for the Delegations- and
    Personal-Token paths (see module docstring; the Technical-Identity path
    is the one documented exception -- see `_resolve_technical_scope`).
    Never accepts a scope override from anywhere else.

    Dispatch between the three token kinds is purely structural, in this
    order: a raw bearer token containing EXACTLY one '.' is handled as a
    Delegations-Token (see this module's own docstring for the wire format
    -- `part1.part2`); a token starting with `wti_` is handled as a
    Technical-Identity-Token (Weave-Ingest's own minted shape -- see
    app/api/technical_identities.py there); neither a Personal-Token (an
    opaque string from Weave-API) nor a Delegations-Token is ever expected
    to start with that literal prefix. Anything else goes through the
    Personal-Token/introspection path, except three-part JWTs when MCP OAuth
    is enabled: those are signature/issuer/audience/scope-checked by Ingest.
    The shape only selects the verifier and never establishes identity.
    A malformed one-dot or `wti_`-shaped
    string that isn't actually valid still ends up at the exact same
    generic ScopeError as any other invalid token, never a different one
    merely for guessing the wrong shape.

    One exception is not collapsed into that generic ScopeError: a one-dot
    token still raises ScopeConfigurationError, uncaught, when
    settings.weave_delegation_secret is unset -- see
    _verify_delegation_token and ScopeConfigurationError's own docstring for
    why that specific failure must stay distinguishable (503, not 401) all
    the way out to app/api/deps.py/app/mcp_server.py.
    """
    if not authorization or not authorization.startswith(_BEARER_PREFIX):
        raise ScopeError(_GENERIC_AUTH_ERROR)

    token = authorization[len(_BEARER_PREFIX):]
    if token.count('.') == 1:
        return _resolve_delegated_scope(token)
    if token.startswith(_TECHNICAL_IDENTITY_PREFIX):
        return _resolve_technical_scope(token)
    if settings.mcp_oauth_issuer and token.count('.') == 2:
        return _resolve_oauth_scope(token)
    return _resolve_personal_scope(token)
