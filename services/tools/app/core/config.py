import ipaddress
import re
from urllib.parse import urlsplit

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file='.env', env_file_encoding='utf-8', extra='ignore', hide_input_in_errors=True)

    app_name: str = 'Weave Tools'

    # --- Incoming service auth for the REST mirror (app/api/tools.py) only
    # -- NOT the MCP server (app/mcp_server.py, which has no such gate at
    # all), and NOT the same credential as the Authorization bearer BOTH
    # surfaces read to resolve a caller's Scope (app/services/scope.py).
    # This is a coarse, deployment-level gate ("is this caller even allowed
    # to reach Weave-Tools' REST surface at all" -- e.g. n8n's own static
    # integration secret, configured once), carried on a dedicated header
    # (X-Tools-Service-Token, see app/api/deps.py) precisely so it can never
    # collide with the per-request Authorization header that carries WHOSE
    # rights a given call should run under. Same fail-closed default as
    # every other Weave service's own static service token (Weave-
    # Retrieval's RETRIEVAL_API_TOKEN, Weave-Runtime's RUNTIME_API_TOKEN):
    # left empty, the REST routes answer 503 rather than silently accepting
    # an empty header as a match -- a real deployment MUST set this.
    tools_api_token: str = ''
    # Opt-out of the gate above for deployments where every REST caller
    # (n8n, other integrations) should authenticate with nothing but
    # `Authorization: Bearer` -- a delegation, personal or technical-
    # identity (`wti_`) token, exactly like the MCP surface already does.
    # Scope resolution (app/api/deps.py:get_scope) is unaffected and still
    # rejects every call without a valid token.
    tools_rest_require_service_token: bool = True

    # --- Personal-Token path of scope resolution (app/services/scope.py).
    # Weave-Tools is the CALLER here: introspection_service_token is the
    # credential THIS service presents to Weave-API's own
    # POST /internal/tokens/introspect, a completely different secret from
    # tools_api_token above (that one authenticates callers OF this
    # service; this one authenticates this service AS a caller of
    # Weave-API) -- the same split Weave-Runtime's own runtime_api_token vs.
    # retrieval_api_token draws in that service's config.py.
    weave_api_base_url: str = 'http://localhost:8004'
    introspection_service_token: str = ''
    weave_api_timeout_seconds: float = 10.0

    # --- Both scope-resolution paths' onward calls to Weave-Retrieval
    # (app/services/tools.py): listing a caller's readable collections
    # (GET .../api/v1/collections) and running the actual hybrid search
    # (POST .../api/v1/search). retrieval_api_token is this service's own
    # static Bearer towards Weave-Retrieval (TOOLS_RETRIEVAL_TOKEN there),
    # accepted on exactly those two routes (that service's
    # app/core/auth.py `require_caller`) -- yet another distinct secret from
    # the two settings above.
    retrieval_base_url: str = 'http://localhost:8002'
    retrieval_api_token: str = ''
    retrieval_timeout_seconds: float = 10.0

    # --- Delegations-Token (see app/services/scope.py's module docstring
    # for the full wire format). A symmetric secret: Weave-Runtime signs
    # with it when minting a short-lived token for an external agent (n8n,
    # an MCP client) acting on one specific human's behalf; Weave-Tools
    # verifies with the SAME value. Unlike every *_api_token above this is
    # never itself sent over the wire as a bearer credential -- only used
    # locally, on both ends, to compute/check an HMAC. Empty by default so
    # an unconfigured deployment fails every delegation-token verification
    # (see scope.py's _verify_delegation_token) rather than an empty secret
    # on this side ever matching an attacker-supplied empty-secret
    # signature.
    weave_delegation_secret: str = ''
    # How long a freshly minted delegation token stays valid, in seconds.
    # Deliberately short: the entire point of delegating instead of handing
    # the external agent a copy of the user's own long-lived Personal-Token
    # is that the loan expires almost immediately on its own -- it never
    # needs to outlive the single chat turn/tool call it was minted for.
    # Shared with Weave-Runtime (weave.yaml) and the verifier's ceiling:
    # a token with `exp - iat` above it is rejected (contract v3). Bounded
    # to 1..300 s; anything else refuses to start.
    delegation_token_ttl_seconds: int = Field(default=300, gt=0, le=300)

    # --- Technical-identity path of scope resolution (Schritt 5 --
    # app/services/scope.py's third branch). A standalone integration's own
    # long-lived 'wti_...' token, minted and administered by Weave-Ingest
    # (app/api/technical_identities.py there), never by this service.
    # Weave-Tools is the CALLER here, exactly like the Personal-Token path's
    # calls to Weave-API -- ingest_base_url/tools_introspection_token are
    # this path's own, distinct pair of settings (not weave_api_base_url/
    # introspection_service_token above, which is a different upstream and
    # a different shared secret).
    ingest_base_url: str = 'http://localhost:8000'
    tools_introspection_token: str = ''
    ingest_timeout_seconds: float = 10.0
    # The ONE deliberate exception to this module's otherwise absolute
    # "never cache a scope" rule (see module docstring) -- scoped only to
    # this technical-identity path. A revoked/edited technical identity can
    # therefore remain effective for up to this many seconds after Ingest's
    # own state changes, where every OTHER path here still revokes
    # instantly. Kept short (30-60s) so that latency stays a deliberate,
    # bounded trade-off rather than a de facto "never revoked".
    technical_identity_cache_seconds: int = Field(default=45, ge=0, le=60)

    # Optional OAuth resource-server discovery for native MCP clients.
    # The external IdP issues access tokens; Ingest validates them and
    # resolves existing users. Neither value comes from request headers.
    mcp_oauth_issuer: str = ''
    mcp_oauth_resource_url: str = ''
    mcp_oauth_scopes: list[str] = ['mcp.read']

    # Extra Host header values the MCP transport accepts besides loopback
    # (and the OAuth resource host): `host` or `host:port`, `host:*` for any
    # port. DNS-rebinding protection stays on; this only widens its list.
    mcp_allowed_hosts: list[str] = []

    # mTLS for external MCP connections (technical identities with
    # auth_mode 'mtls'/'bearer_mtls', see app/mcp_client_cert.py). TLS ends
    # at an edge proxy, which verifies the client certificate and forwards
    # it in `mcp_client_cert_header` (URL-escaped PEM or base64 DER). The
    # header is honoured ONLY when the immediate TCP peer is one of
    # `mcp_client_cert_trusted_proxies` (IPs or CIDRs; empty = never) and,
    # if `mcp_client_cert_proxy_secret` is set, X-Weave-Proxy-Secret
    # matches it. Otherwise it is dropped, so mTLS connections fail closed
    # and bearer connections are unaffected.
    mcp_client_cert_header: str = 'ssl-client-cert'
    mcp_client_cert_trusted_proxies: list[str] = []
    mcp_client_cert_proxy_secret: str = ''

    @field_validator('mcp_oauth_issuer', 'mcp_oauth_resource_url')
    @classmethod
    def validate_oauth_url(cls, value: str, info) -> str:
        if not value:
            return value
        url = urlsplit(value)
        local_http = info.field_name == 'mcp_oauth_resource_url' and url.hostname in ('localhost', '127.0.0.1', '::1')
        if (not url.hostname or url.username or url.password or url.query or url.fragment
                or not (url.scheme == 'https' or (url.scheme == 'http' and local_http))):
            raise ValueError('OAuth URLs require HTTPS (HTTP allowed only for a loopback MCP resource)')
        if info.field_name == 'mcp_oauth_resource_url' and not url.path.endswith('/mcp'):
            raise ValueError('MCP resource URL must end in /mcp')
        return value

    @field_validator('mcp_client_cert_header')
    @classmethod
    def validate_client_cert_header(cls, value: str) -> str:
        # The middleware strips this header from every request, so it must
        # never name one the MCP transport itself needs.
        if not re.fullmatch(r'[A-Za-z0-9-]{1,64}', value) or value.lower() in (
            'authorization', 'host', 'origin', 'content-type', 'content-length', 'x-weave-proxy-secret',
        ):
            raise ValueError('MCP client certificate header must be a plain, unreserved HTTP header name')
        return value.lower()

    @field_validator('mcp_client_cert_trusted_proxies')
    @classmethod
    def validate_trusted_proxies(cls, entries: list[str]) -> list[str]:
        for entry in entries:
            try:
                ipaddress.ip_network(entry, strict=False)
            except ValueError:
                raise ValueError(f'MCP client certificate trusted proxy is not an IP or CIDR: {entry!r}') from None
        return entries

    @field_validator('tools_api_token', 'weave_delegation_secret', 'mcp_client_cert_proxy_secret')
    @classmethod
    def validate_secret_strength(cls, value: str, info) -> str:
        # Empty stays fail-closed at request time; a set value must be a
        # generated secret (weave_config.py MIN_KEY_LENGTH).
        if value and len(value.strip()) < 32:
            raise ValueError(f'{info.field_name} must be at least 32 characters (openssl rand -hex 32)')
        return value

    @field_validator('mcp_oauth_scopes')
    @classmethod
    def validate_oauth_scopes(cls, scopes: list[str]) -> list[str]:
        if not scopes or any(not scope or any(ord(c) < 33 or ord(c) > 126 or c in '"\\' for c in scope) for scope in scopes):
            raise ValueError('OAuth scopes must be nonempty scope tokens')
        return scopes

    @field_validator('mcp_allowed_hosts')
    @classmethod
    def validate_allowed_hosts(cls, hosts: list[str]) -> list[str]:
        # A URL or a bare '*' would silently match nothing in the MCP SDK's
        # check, so reject it at startup instead.
        for host in hosts:
            name = host.removesuffix(':*')
            if not name or any(c in '*/@' or ord(c) < 33 or ord(c) > 126 for c in name):
                raise ValueError('MCP allowed hosts must be host[:port] values, optionally host:*')
        return hosts


settings = Settings()
