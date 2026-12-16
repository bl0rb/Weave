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

3. A Technical-Identity-Token (a standalone integration's or an
   external MCP agent's own long-lived credential, prefixed `wti_...`,
   administered by Weave-Ingest -- never minted here): resolved by asking
   Weave-Ingest's own introspection endpoint which collections that
   identity was explicitly granted, and whether it holds the `search` scope
   this service requires at all. See `_resolve_technical_scope` below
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
    v:           int, always 2 (DELEGATION_TOKEN_VERSION, contract v3).
                 resolve_scope() rejects anything else, v1 included.
    typ:         str, always "delegation" (DELEGATION_TOKEN_TYPE).
    iss:         str, always "weave-runtime" (DELEGATION_TOKEN_ISSUER).
    aud:         str, always "weave-tools" (DELEGATION_TOKEN_AUDIENCE).
    sub:         str, the human's own Weave-API user id.
    username:    str.
    team:        str | None, the human's Weave-Ingest team id (an
                 opaque string, never a team name).
    teams:       list[str], every Weave-Ingest team id of the human.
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

Every one of these keys is mandatory and no other key is accepted
(DELEGATION_TOKEN_KEYS); `team`/`subject`/`bot` are present but may be null.

One optional key exists besides them, `kind`, and its only accepted value is
"technical": the chat turn was asked by a technical identity, not a human.
`sub` is then the identity's id, and as it has neither teams nor a person id,
`team` and `subject` must be null and `teams` empty. A human's token never
carries the key.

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
let response timing leak how many leading bytes matched). Then the exact
key set, `v == 2`, `typ`/`iss`/`aud`, and the time claims: `iat` and `exp`
are ints, `iat <= now + 60` (the only clock-skew allowance, contract v3),
`exp > now` with no leeway, and `0 < exp - iat <= DELEGATION_TOKEN_TTL_SECONDS`
-- the TTL Weave-Runtime mints with (shared setting, at most 300 s), so a
holder of the key cannot mint a long-lived token that is accepted either.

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
import contextlib
import hashlib
import hmac
import json
import logging
import re
import threading
import time
from collections.abc import Iterator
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

DELEGATION_TOKEN_VERSION = 2
DELEGATION_TOKEN_TYPE = 'delegation'
DELEGATION_TOKEN_ISSUER = 'weave-runtime'
DELEGATION_TOKEN_AUDIENCE = 'weave-tools'
DELEGATION_TOKEN_KEYS = frozenset(
    {'v', 'typ', 'iss', 'aud', 'sub', 'username', 'team', 'teams', 'subject', 'collections', 'bot', 'iat', 'exp'}
)
# Only `iat` may lie this far in the future (clock skew Runtime -> Tools);
# `exp` gets no leeway at all.
_IAT_CLOCK_SKEW_SECONDS = 60


class ScopeError(Exception):
    """Raised for any failure resolving an Authorization header to a Scope.
    Always carries `_GENERIC_AUTH_ERROR` -- see this module's own docstring.
    The FastAPI layer (app/api/deps.py) turns this into a 401; app/mcp_server.py
    turns it into the MCP SDK's ToolError with the same generic text.
    """


class ScopeInsufficientScopeError(ScopeError):
    """The credential is valid but lacks a scope this service needs: an OAuth
    token without the delegated scope, or a technical identity without
    `search`. Answered with 403, not 401 -- another token of the same kind
    would not help the caller, an admin's grant would."""


# The message for a technical identity without `search`, the same text
# Weave-API's gateway answers. No oracle: only the holder of a valid token
# ever sees it.
_SCOPE_NOT_GRANTED_ERROR = 'scope not granted'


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
    logging/observability (e.g. telling apart "a human is asking directly"
    from "an agent is asking on a human's behalf" from "a standalone
    integration is asking under its own grant" in an audit trail). The
    `allowed_collections` intersection is enforced the same generic way for
    every kind (see app/services/tools.py); exactly two documented branches
    in app/services/tools.py read `kind`, and neither widens that boundary:

    - 'technical': search_for_scope forwards `allowed_teams=None` (no team
      filter -- a technical identity has no team dimension), leaving
      `allowed_collections` as its only boundary. Relies on the invariant
      that a technical identity's `allowed_collections` never contains
      NO_COLLECTION_SENTINEL ("__none__"): Weave-Ingest only grants slugs of
      existing collections, so legacy uncollected documents (the only rows
      `allowed_teams` applies to) stay out of reach.
      For the same reason list_collections_for_scope looks its spaces up by
      slug: no team or person grant names a technical identity.
    - 'delegated': list_collections_for_scope asks Weave-Retrieval with
      `include_chat_only=true` (a chat turn's loan may carry "Nur im Chat"
      spaces); the listing is then still cut down to `allowed_collections`.

    A Delegations-Token minted for a technical identity's chat turn resolves
    to 'technical' as well (with `bot_id` set), so the same rules apply to it.

    A Delegations-Token still grants EXACTLY the delegating human's own
    rights, never a different or wider set, and a technical identity's
    `allowed_collections` IS its full and only grant.
    """

    kind: str
    user_id: str
    username: str
    # Weave-Ingest team ids, opaque strings -- never team names.
    team: str | None
    allowed_collections: list[str]
    bot_id: str | None = None
    teams: list[str] | None = None
    # The caller's Weave-Ingest user id, when known -- what Weave-Retrieval's
    # registry matches `read_users` (person grants, ADR 0008) against. `None`
    # = team/public grants only (fail closed), never a wildcard.
    subject: str | None = None
    # What an admin granted a technical identity (its `scopes`); every other
    # kind is only ever resolved for searching. Checked by `resolve_scope`,
    # so a Scope without 'search' never reaches a tool.
    scopes: tuple[str, ...] = ('search',)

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
    if not secret.strip():  # whitespace-only is no key either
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
    if not settings.weave_delegation_secret.strip():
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
    kind: str | None = None,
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

    `kind='technical'` marks a technical identity's loan; left out, the
    payload has no `kind` key at all.
    """
    if ttl_seconds is None:
        ttl_seconds = settings.delegation_token_ttl_seconds

    now = int(time.time())
    payload = {
        'v': DELEGATION_TOKEN_VERSION,
        'typ': DELEGATION_TOKEN_TYPE,
        'iss': DELEGATION_TOKEN_ISSUER,
        'aud': DELEGATION_TOKEN_AUDIENCE,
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
    if kind is not None:
        payload['kind'] = kind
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
    if not settings.weave_delegation_secret.strip():
        raise ScopeConfigurationError(_SERVICE_MISCONFIGURED_ERROR)
    try:
        part1, part2 = token.split('.')
        expected_sig = _sign(part1)
        provided_sig = _b64url_decode(part2)
        if not hmac.compare_digest(expected_sig, provided_sig):
            raise ScopeError(_GENERIC_AUTH_ERROR)

        payload = json.loads(_b64url_decode(part1))
        if not isinstance(payload, dict) or set(payload) - {'kind'} != DELEGATION_TOKEN_KEYS:
            raise ScopeError(_GENERIC_AUTH_ERROR)
        if (
            not isinstance(payload['v'], int)
            or payload['v'] != DELEGATION_TOKEN_VERSION
            or payload['typ'] != DELEGATION_TOKEN_TYPE
            or payload['iss'] != DELEGATION_TOKEN_ISSUER
            or payload['aud'] != DELEGATION_TOKEN_AUDIENCE
        ):
            raise ScopeError(_GENERIC_AUTH_ERROR)

        iat, exp = payload['iat'], payload['exp']
        # bool is an int subclass in Python; excluded so `True` never
        # compares as `1` below.
        if any(not isinstance(t, int) or isinstance(t, bool) for t in (iat, exp)):
            raise ScopeError(_GENERIC_AUTH_ERROR)
        now = int(time.time())
        if iat > now + _IAT_CLOCK_SKEW_SECONDS or exp <= now:
            raise ScopeError(_GENERIC_AUTH_ERROR)
        if not 0 < exp - iat <= settings.delegation_token_ttl_seconds:
            raise ScopeError(_GENERIC_AUTH_ERROR)

        collections = payload['collections']
        if not isinstance(collections, list) or not all(isinstance(slug, str) for slug in collections):
            raise ScopeError(_GENERIC_AUTH_ERROR)
        if not isinstance(payload['sub'], str) or not isinstance(payload['username'], str):
            raise ScopeError(_GENERIC_AUTH_ERROR)
        _validated_teams(payload['teams'])
        for nullable in ('team', 'subject', 'bot'):
            if payload[nullable] is not None and not isinstance(payload[nullable], str):
                raise ScopeError(_GENERIC_AUTH_ERROR)
        # Present at all means a technical identity, which has no teams and
        # no person id: a token claiming both is no token Runtime mints.
        if 'kind' in payload and (
            payload['kind'] != 'technical'
            or payload['team'] is not None or payload['teams'] or payload['subject'] is not None
        ):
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

    A technical identity's token names its grant itself (there is no team or
    person to ask for): what is checked is that each space still exists, is
    not "Nur im Chat" and has a fresh mirror. The sentinel is dropped --
    `allowed_teams` does not apply to this kind (see Scope), so nothing would
    gate those documents.
    """
    if payload.get('kind') == 'technical':
        granted = [slug for slug in payload['collections'] if slug != _NO_COLLECTION_SENTINEL]
        usable = {row['slug'] for row in lookup_collections(granted)}
        return [slug for slug in granted if slug in usable]
    readable = set(
        _fetch_readable_collection_slugs(payload['teams'], user=payload['subject'], include_chat_only=True)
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
    if payload.get('kind') == 'technical':
        return Scope(
            kind='technical',
            user_id=payload['sub'],
            username=payload['username'],
            team=None,
            teams=None,
            allowed_collections=allowed_collections,
            bot_id=payload['bot'],
        )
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
    return [item['slug'] for item in _collection_rows(response)]


def lookup_collections(slugs: list[str]) -> list[dict[str, Any]]:
    """POST {RETRIEVAL_BASE_URL}/api/v1/collections/lookup: the rows of
    exactly the named spaces, for a technical identity, whose grant is that
    list of slugs. No slugs, no call. Weave-Retrieval never answers with a
    "Nur im Chat" space or one whose registry mirror is stale."""
    if not slugs:
        return []
    response = httpx.post(
        f'{settings.retrieval_base_url}/api/v1/collections/lookup',
        json={'slugs': slugs},
        headers={'Authorization': f'Bearer {settings.retrieval_api_token}'},
        timeout=settings.retrieval_timeout_seconds,
    )
    return _collection_rows(response)


def _collection_rows(response: httpx.Response) -> list[dict[str, Any]]:
    response.raise_for_status()
    # A malformed answer is an upstream failure like an unreachable one
    #Every caller's `except httpx.HTTPError` handles it, never
    # an unhandled 500.
    try:
        body = response.json()
    except ValueError:
        raise httpx.DecodingError('collections response is not JSON') from None
    if not isinstance(body, list) or not all(
        isinstance(item, dict) and isinstance(item.get('slug'), str) for item in body
    ):
        raise httpx.DecodingError('collections response has an unexpected shape')
    return body


def _resolve_personal_scope(token: str) -> Scope:
    """Introspect a raw Personal-Token against Weave-API, then resolve its
    readable collections against Weave-Retrieval. Two outbound calls, every
    time (see module docstring for why there is no cache) -- except a
    short-lived negative cache, see `_check_introspectable`.
    """
    cache_key = _check_introspectable(token, _OPAQUE_TOKEN_RE)
    try:
        with _introspection_slot():
            response = httpx.post(
                f'{settings.weave_api_base_url}/internal/tokens/introspect',
                json={'token': token},
                headers={'Authorization': f'Bearer {settings.introspection_service_token}'},
                timeout=settings.weave_api_timeout_seconds,
            )
        response.raise_for_status()
        data = response.json()
    except (httpx.HTTPError, ValueError):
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
    if not isinstance(data, dict) or not data.get('active'):
        if isinstance(data, dict):
            _remember_rejected(cache_key)
        raise ScopeError(_GENERIC_AUTH_ERROR)

    # Shape checks before use: a malformed answer is the same
    # generic ScopeError, never a KeyError/500.
    team = data.get('team')
    if team is not None and not isinstance(team, str):
        raise ScopeError(_GENERIC_AUTH_ERROR)
    teams = _validated_teams(data['teams']) if 'teams' in data else None
    # Weave-Ingest user id (only for accounts provisioned via Weave-Ingest):
    # without it, person grants (`read_users`) would be ignored on this
    # surface while the chat honours them.
    subject = data.get('subject')
    if subject is not None and not isinstance(subject, str):
        raise ScopeError(_GENERIC_AUTH_ERROR)
    user_id, username = data.get('user_id'), data.get('username')
    if not isinstance(user_id, (str, int)) or isinstance(user_id, bool) or not isinstance(username, str) or not username:
        raise ScopeError(_GENERIC_AUTH_ERROR)
    try:
        allowed_collections = _fetch_readable_collection_slugs(teams if teams is not None else team, user=subject)
    except httpx.HTTPError:
        logger.exception('collections lookup against Weave-Retrieval failed')
        raise ScopeError(_GENERIC_AUTH_ERROR) from None
    return Scope(
        kind='personal',
        user_id=str(user_id),
        username=username,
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
# (expires_at_monotonic, Scope | None). Negative results live in the
# separate `_rejected_token_cache` (see `_check_introspectable`), so a flood
# of made-up `wti_...` tokens can never evict a valid identity from here.
_technical_scope_cache: dict[str, tuple[float, Scope | None]] = {}
# Tool calls run in worker threads; every read, write and eviction of the
# cache holds this lock.
_technical_scope_lock = threading.Lock()
# Bounded as a second line of defense (only valid identities land here now).
_TECHNICAL_SCOPE_CACHE_MAX_ENTRIES = 10_000

# --- Introspection guards ---------------------------------------
# MCP has no service gate, so every bearer a caller sends could otherwise
# trigger an outbound introspection. Three cheap guards run before one:
#
# 1. Shape: real tokens are `secrets.token_urlsafe(32)` (43 chars; `wti_` +
#    the same for technical identities) or a compact JWT. Anything else is
#    rejected locally, without any outbound call.
_OPAQUE_TOKEN_RE = re.compile(r'[A-Za-z0-9_-]{32,256}')
_TECHNICAL_TOKEN_RE = re.compile(_TECHNICAL_IDENTITY_PREFIX + r'[A-Za-z0-9_-]{32,256}')
_JWT_RE = re.compile(r'[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+')
_JWT_MAX_LENGTH = 8192  # upper bound for every introspected shape
# 2. Negative cache: a definitive "inactive" answer is remembered briefly
#    (sha256 key, never the raw token) so retrying a bad token does not
#    re-introspect. Kept apart from the positive cache, with its own bound.
_REJECTED_TOKEN_CACHE_SECONDS = 30.0
_REJECTED_TOKEN_CACHE_MAX_ENTRIES = 10_000
_rejected_token_cache: dict[str, float] = {}
_rejected_token_lock = threading.Lock()
# 3. At most this many introspections in flight per process; a caller that
#    cannot get a slot quickly is treated like an unreachable upstream (fail
#    closed, never cached), not as holding a valid token.
_MAX_CONCURRENT_INTROSPECTIONS = 16
_INTROSPECTION_SLOT_WAIT_SECONDS = 2.0
_introspection_slots = threading.BoundedSemaphore(_MAX_CONCURRENT_INTROSPECTIONS)


def _check_introspectable(token: str, shape: re.Pattern[str], fingerprint: str | None = None) -> str:
    """Reject a malformed or recently rejected token without any outbound
    call; otherwise return its cache key for `_remember_rejected`."""
    if len(token) > _JWT_MAX_LENGTH or not shape.fullmatch(token):
        raise ScopeError(_GENERIC_AUTH_ERROR)
    cache_key = _technical_cache_key(token, fingerprint)
    _check_not_rejected(cache_key)
    return cache_key


def _check_not_rejected(cache_key: str) -> None:
    with _rejected_token_lock:
        expires_at = _rejected_token_cache.get(cache_key)
        if expires_at is not None:
            if expires_at > time.monotonic():
                raise ScopeError(_GENERIC_AUTH_ERROR)
            del _rejected_token_cache[cache_key]


def _remember_rejected(cache_key: str) -> None:
    with _rejected_token_lock:
        if len(_rejected_token_cache) >= _REJECTED_TOKEN_CACHE_MAX_ENTRIES:
            now = time.monotonic()
            for key in [k for k, expires_at in _rejected_token_cache.items() if expires_at <= now]:
                del _rejected_token_cache[key]
            while len(_rejected_token_cache) >= _REJECTED_TOKEN_CACHE_MAX_ENTRIES:
                del _rejected_token_cache[next(iter(_rejected_token_cache))]
        _rejected_token_cache[cache_key] = time.monotonic() + _REJECTED_TOKEN_CACHE_SECONDS


@contextlib.contextmanager
def _introspection_slot() -> Iterator[None]:
    """Hold one of `_MAX_CONCURRENT_INTROSPECTIONS` slots around an outbound
    introspection. Raises httpx.PoolTimeout when none frees up in time, so
    every path's existing upstream-failure handling (fail closed, logged,
    never cached) applies unchanged."""
    if not _introspection_slots.acquire(timeout=_INTROSPECTION_SLOT_WAIT_SECONDS):
        raise httpx.PoolTimeout('introspection concurrency limit reached')
    try:
        yield
    finally:
        _introspection_slots.release()


def _store_technical_scope(cache_key: str, entry: tuple[float, Scope | None]) -> None:
    with _technical_scope_lock:
        _store_technical_scope_locked(cache_key, entry)


def _store_technical_scope_locked(cache_key: str, entry: tuple[float, Scope | None]) -> None:
    if len(_technical_scope_cache) >= _TECHNICAL_SCOPE_CACHE_MAX_ENTRIES:
        now = time.monotonic()
        for key in [k for k, (expires_at, _) in _technical_scope_cache.items() if expires_at <= now]:
            del _technical_scope_cache[key]
        while len(_technical_scope_cache) >= _TECHNICAL_SCOPE_CACHE_MAX_ENTRIES:
            # Oldest first: dicts keep insertion order.
            del _technical_scope_cache[next(iter(_technical_scope_cache))]
    _technical_scope_cache[cache_key] = entry


def _technical_cache_key(token: str | None, fingerprint: str | None = None) -> str:
    """Cache key over EVERYTHING the caller presented: an mTLS connection's
    answer depends on the client certificate as much as on the token, so a
    cached ('wti_x', certificate A) success must never answer a later
    token-only or ('wti_x', certificate B) call. A token never contains a
    NUL byte (see _TECHNICAL_TOKEN_RE), so the two parts cannot be shifted
    into each other; a certificate-only key is not a hex digest."""
    if token is None:
        return f'fp:{fingerprint}'
    material = token if fingerprint is None else f'{token}\x00{fingerprint}'
    return hashlib.sha256(material.encode('utf-8')).hexdigest()


# Lowercase hex SHA-256 over the DER of the client certificate, as
# app/mcp_client_cert.py computes it from what the edge proxy forwarded.
_FINGERPRINT_RE = re.compile(r'[0-9a-f]{64}')


def _expected_auth_modes(token: str | None, fingerprint: str | None) -> frozenset[str]:
    """Which auth_mode Ingest may answer for what was presented. Ingest
    enforces this itself; checking it again here keeps a mismatch from
    ever widening access (defence in depth). An Ingest without mTLS
    support answers no auth_mode at all, which means 'bearer'."""
    if token is None:
        return frozenset({'mtls'})
    if fingerprint is None:
        return frozenset({'bearer'})
    return frozenset({'bearer', 'bearer_mtls'})


def _require_search(scope: Scope) -> Scope:
    """Refuse a technical identity without the `search` scope. Runs on every
    call, also for a cached answer, and writes the audit line the tool itself
    can no longer write (see app/services/tools.py's `_audit`)."""
    if 'search' not in scope.scopes:
        logger.info(
            'tools call: kind=%s caller=%s tool=%s collection=%s result_count=%s denied=%s',
            scope.kind, scope.user_id, '*', '*', None, True,
        )
        raise ScopeInsufficientScopeError(_SCOPE_NOT_GRANTED_ERROR)
    return scope


def _resolve_technical_scope(token: str | None, fingerprint: str | None = None) -> Scope:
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

    mTLS: `fingerprint` is the SHA-256 of the client certificate a trusted
    edge proxy verified (app/mcp_client_cert.py), never a value the caller
    supplied. It travels to Ingest together with the token (or alone, for
    a certificate-only connection), and both caches are keyed on the pair
    (see `_technical_cache_key`).
    """
    if fingerprint is not None and not _FINGERPRINT_RE.fullmatch(fingerprint):
        raise ScopeError(_GENERIC_AUTH_ERROR)
    if token is None:
        if fingerprint is None:
            raise ScopeError(_GENERIC_AUTH_ERROR)
        cache_key = _technical_cache_key(None, fingerprint)
        _check_not_rejected(cache_key)
    else:
        cache_key = _check_introspectable(token, _TECHNICAL_TOKEN_RE, fingerprint)
    with _technical_scope_lock:
        cached = _technical_scope_cache.get(cache_key)
        if cached is not None and cached[0] <= time.monotonic():
            _technical_scope_cache.pop(cache_key, None)
            cached = None
    if cached is not None:
        cached_scope = cached[1]
        if cached_scope is None:
            raise ScopeError(_GENERIC_AUTH_ERROR)
        return _require_search(cached_scope)

    def _cache_and_return(scope: Scope | None) -> Scope | None:
        _store_technical_scope(
            cache_key, (time.monotonic() + settings.technical_identity_cache_seconds, scope)
        )
        return scope

    body: dict[str, str] = {}
    if token is not None:
        body['token'] = token
    if fingerprint is not None:
        body['client_cert_fingerprint'] = fingerprint
    try:
        with _introspection_slot():
            response = httpx.post(
                f'{settings.ingest_base_url}/api/v1/internal/technical-identities/introspect',
                json=body,
                headers={'Authorization': f'Bearer {settings.tools_introspection_token}'},
                timeout=settings.ingest_timeout_seconds,
            )
        response.raise_for_status()
        data = response.json()
    except (httpx.HTTPError, ValueError):
        # Infrastructure failure, not "this token is invalid" -- same
        # reasoning as _resolve_personal_scope's identical try/except.
        # Deliberately NOT cached: a transient Weave-Ingest outage must not
        # freeze a rejection in place for the cache's full TTL.
        logger.exception('introspection call to Weave-Ingest failed')
        raise ScopeError(_GENERIC_AUTH_ERROR) from None

    if not isinstance(data, dict) or not data.get('active'):
        if isinstance(data, dict):
            _remember_rejected(cache_key)
        raise ScopeError(_GENERIC_AUTH_ERROR)

    collections = data.get('allowed_collections')
    # An Ingest from before contract version 2 sends neither `scopes` nor
    # `allowed_bots`; every identity it knows may search and nothing else.
    scopes = data.get('scopes', ['search'])
    for value in (collections, scopes, data.get('allowed_bots', [])):
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise ScopeError(_GENERIC_AUTH_ERROR)
    identity_id, name = data.get('identity_id'), data.get('name')
    if not isinstance(identity_id, str) or not identity_id or (name is not None and not isinstance(name, str)):
        raise ScopeError(_GENERIC_AUTH_ERROR)
    if (data.get('auth_mode') or 'bearer') not in _expected_auth_modes(token, fingerprint):
        logger.warning('technical identity %s answered an auth_mode that does not match the request', identity_id)
        raise ScopeError(_GENERIC_AUTH_ERROR)

    scope = Scope(
        kind='technical',
        user_id=identity_id,
        username=name or identity_id,
        team=None,
        teams=None,
        allowed_collections=list(collections),
        scopes=tuple(scopes),
    )
    _cache_and_return(scope)
    return _require_search(scope)


def _resolve_oauth_scope(token: str) -> Scope:
    """Validate an IdP JWT via Ingest; resolve current grants on every call."""
    if not settings.tools_introspection_token:
        raise ScopeConfigurationError(_SERVICE_MISCONFIGURED_ERROR)
    cache_key = _check_introspectable(token, _JWT_RE)
    try:
        with _introspection_slot():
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
        _remember_rejected(cache_key)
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


def resolve_scope(authorization: str | None, client_cert_fingerprint: str | None = None) -> Scope:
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

    `client_cert_fingerprint` (MCP surface only, set by
    app/mcp_client_cert.py from a trusted proxy's header): without any
    Authorization header it selects a certificate-only ('mtls') technical
    identity; with a `wti_` token both go to Ingest together. Every other
    token kind ignores it -- a person's credentials are never tied to a
    connection's certificate.
    """
    if not authorization:
        if client_cert_fingerprint:
            return _resolve_technical_scope(None, client_cert_fingerprint)
        raise ScopeError(_GENERIC_AUTH_ERROR)
    if not authorization.startswith(_BEARER_PREFIX):
        raise ScopeError(_GENERIC_AUTH_ERROR)

    token = authorization[len(_BEARER_PREFIX):]
    if token.count('.') == 1:
        return _resolve_delegated_scope(token)
    if token.startswith(_TECHNICAL_IDENTITY_PREFIX):
        return _resolve_technical_scope(token, client_cert_fingerprint)
    if settings.mcp_oauth_issuer and token.count('.') == 2:
        return _resolve_oauth_scope(token)
    return _resolve_personal_scope(token)
