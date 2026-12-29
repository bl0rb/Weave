"""Universal REST/JSON API importer: a `PageSource` (see
app/services/confluence.py) over the records of one list endpoint, crawled
by the very same chunked `import_confluence` task as a Confluence space or
a website.

Configuration lives on two levels (app/schemas/import_.py): the connection
(`ImportSource.api_config`, ApiConnectionConfig -- base URL, auth details,
test request) and the import configuration (`options.api`,
ApiEndpointConfig -- list, detail, mapping, attachments). Vendor specifics
(e.g. Serviceware Knowledge) are presets of that configuration only
(app/services/api_presets.py); there is no vendor code here.

Flow per run: the worker enumerates the list endpoint page by page into the
frontier (resumable: the pagination position is persisted on the run, see
`ApiClient.list_page`), then fetches every record by id through the detail
request, converts it (`convert_api_record`) and stores its attachments. Page
ids ARE the record ids, so the existing refresh / missing-page / withdraw
paths work unchanged.

Network discipline (security invariants, reviewers check these):
- every call goes through safe_fetch (DNS pinning, private-range block,
  metadata block, size caps, redirect re-validation);
- configured paths are relative and joined to the stored base URL by plain
  concatenation, so a configuration can never point an authenticated call
  at another host;
- credentials (header, query key, session/OAuth token) go to the
  connection's origin only; the custom auth header is stripped on any
  cross-origin redirect; login and token calls never follow redirects;
- a download URL found in a response on another origin is fetched WITHOUT
  credentials and without any private-host exemption; a cross-origin
  pagination link is an error;
- secrets never appear in error messages (built from query-free display
  URLs and scrubbed), stored URLs, frontmatter or run options.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import logging
import mimetypes
import re
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterator
from urllib.parse import parse_qsl, quote, quote_plus, unquote, urlencode, urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup
from pydantic import ValidationError

from app.models.models import ImportAuthType
from app.schemas.import_ import ApiConnectionConfig, ApiEndpointConfig, ApiRequest, rel_path_query_names
from app.services import json_path
from app.services.confluence import (
    PRIVATE_TARGET_BLOCKED,
    TRANSIENT_STATUS_CODES,
    AttachmentMeta,
    ConfluenceError,
    Page,
    PageContext,
)
from app.services.confluence_markdown import ConversionResult, html_to_markdown, render_frontmatter
from app.services.safe_fetch import DEFAULT_TOTAL_TIMEOUT_SECONDS, SafeFetchError, SafeFetchResponse, safe_fetch
from app.services.safe_fetch import _display_url as display_url
from app.services.website import content_version, origin_of, same_origin

logger = logging.getLogger(__name__)

USER_AGENT = 'Weave-Ingest/0.7 (+api import)'
# Hard safety cap on list requests per run (a misbehaving paginator).
MAX_LIST_REQUESTS = 10_000
MAX_ID_CHARS = 512
MAX_TOKEN_CHARS = 4096
_RECORD_CACHE_SIZE = 8
_METADATA_VALUE_MAX_CHARS = 2000
_METADATA_LIST_MAX_ENTRIES = 50
_TAGS_MAX = 30
_TAG_MAX_CHARS = 64
_TOKEN_RE = re.compile(r'[\x20-\x7e]{1,%d}' % MAX_TOKEN_CHARS)
_CONTROL_RE = re.compile(r'[\x00-\x1f\x7f]')
# Header values http.client would reject or that would break the request
# line (CR/LF injection, NUL, other controls); tab is legal in a value.
_HEADER_VALUE_INVALID_RE = re.compile(r'[\x00-\x08\x0a-\x1f\x7f]')
_LINK_NEXT_RE = re.compile(r'<([^>]*)>\s*((?:;\s*[^;,]+)*)')

# Inline references to stored attachments survive the HTML -> markdown
# conversion as links to this reserved, never-resolving host (RFC 2606
# '.invalid'); `resolve_artifact_refs` turns them into artifacts/{name}
# links once the worker knows which files were stored, or into plain text.
ARTIFACT_PLACEHOLDER = 'https://weave-artifact.invalid/'
# Link label for references without a text of their own (<img> aside):
# replaced by the stored filename.
_NAME_LABEL = 'weave-artifact-name'
_ARTIFACT_LINK_RE = re.compile(
    r'(!?)\[([^\]]*)\]\(' + re.escape(ARTIFACT_PLACEHOLDER) + r'([^)\s]+)(?:\s+"[^"]*")?\)'
)
_ARTIFACT_LEFTOVER_RE = re.compile(re.escape(ARTIFACT_PLACEHOLDER) + r'[^\s)>\]]*')
_MEDIA_TAGS = ('object', 'video', 'audio', 'source', 'embed')


class ApiSkipped(ConfluenceError):
    """The detail call answered with one of `detail.skip_statuses`: the
    record is unavailable (e.g. never approved) -- skipped, not failed."""

    skipped = True


class ApiAuthError(ConfluenceError):
    """Credentials rejected (after at most one re-authentication). Fails the
    whole run instead of failing every record one by one."""

    fatal = True


class ApiBudgetExceeded(ConfluenceError):
    """The preview's request cap or deadline was reached."""


class AttachmentListingIncomplete(ConfluenceError):
    """An attachment lookup failed: `partial` holds the attachments that
    were still found. The worker stores them but records no attachments
    signature, and a refresh check treats the record as unchanged, so a
    passing lookup error never creates a version without files."""

    def __init__(self, message: str, partial: list[AttachmentMeta], *, transient: bool = False) -> None:
        super().__init__(message, transient=transient)
        self.partial = partial


@dataclass(frozen=True)
class ApiItemRef:
    id: str
    title: str | None
    # 31-bit hash of the list version value (list.version_path), if any.
    version: int | None


@dataclass
class ApiRecord:
    """One fetched record plus everything the converter needs."""

    id: str
    title: str
    version: int
    raw: dict
    content: str
    content_hash: int
    # Raw updated value as a string (frontmatter external_version).
    updated: str | None
    # Human-facing http(s) link from link_template; '' when none.
    source_url: str
    tags: list[str]
    metadata: dict
    base_url: str
    connection_name: str
    content_format: str
    html_attribute: str | None
    attachments: list[AttachmentMeta] | None = field(default=None, repr=False)


def version_hash(value: Any) -> int:
    """31-bit hash of a version/updated value (ImportPageState.page_version
    is an Integer): the same function for the list value and the record
    value, so both change-detection paths agree."""
    return content_version(value if isinstance(value, str) else json.dumps(value, sort_keys=True, default=str))


def safe_id(value: Any) -> str | None:
    """A record/attachment id usable in a URL path, or None: ids come from
    untrusted responses and content HTML. Refused: empty, '.'/'..' (path
    traversal even when percent-encoded is resolved by some servers),
    control characters, longer than 512 characters, non-scalars."""
    if isinstance(value, bool) or value is None or isinstance(value, (dict, list)):
        return None
    if isinstance(value, float):
        value = int(value) if value.is_integer() else value
    text = str(value)
    if not text or text in ('.', '..') or len(text) > MAX_ID_CHARS or _CONTROL_RE.search(text):
        return None
    return text


def _scalar_text(value: Any) -> str | None:
    if value is None or isinstance(value, (dict, list)):
        return None
    if isinstance(value, bool):
        return 'true' if value else 'false'
    text = str(value).strip()
    return text or None


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _token_lifetime(expires_in: int) -> int:
    """Seconds an OAuth token is reused: `expires_in` minus a safety margin
    of up to 30 s, but at most half the lifetime -- a short-lived token
    (expires_in <= 30) is still reused instead of being fetched again before
    every call. 0 only for a token the server says is already expired."""
    if expires_in <= 0:
        return 0
    return expires_in - min(30, expires_in // 2)


def _substitute(value: Any, mapping: dict[str, str]) -> Any:
    """Replace strings EXACTLY equal to a mapping key, recursively. Partial
    matches are never touched (no template language)."""
    if isinstance(value, str):
        return mapping.get(value, value)
    if isinstance(value, list):
        return [_substitute(item, mapping) for item in value]
    if isinstance(value, dict):
        return {key: _substitute(item, mapping) for key, item in value.items()}
    return value


def _set_dotted(body: dict, dotted_key: str, value: Any) -> None:
    parts = dotted_key.split('.')
    target = body
    for part in parts[:-1]:
        nested = target.get(part)
        if not isinstance(nested, dict):
            nested = {}
            target[part] = nested
        target = nested
    target[parts[-1]] = value


def _header(response: SafeFetchResponse, name: str) -> str:
    wanted = name.lower()
    for key, value in (response.headers or {}).items():
        if key.lower() == wanted:
            return value or ''
    return ''


def _parse_link_next(value: str) -> str | None:
    """The rel="next" target of an RFC 8288 Link header."""
    for match in _LINK_NEXT_RE.finditer(value or ''):
        target, params = match.group(1), match.group(2)
        for param in params.split(';'):
            key, _, raw = param.strip().partition('=')
            if key.strip().lower() == 'rel' and 'next' in raw.strip().strip('"').lower().split():
                return target.strip()
    return None


def _strip_query_param(url: str, name: str | None) -> str:
    if not name:
        return url
    parts = urlsplit(url)
    if not parts.query:
        return url
    kept = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True) if key != name]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(kept), parts.fragment))


def _explain_status(status_code: int) -> str:
    if status_code in (401, 407):
        return 'Anmeldung abgelehnt'
    if status_code == 403:
        return 'Zugriff verweigert'
    if status_code in (404, 410):
        return 'nicht gefunden'
    if status_code == 429:
        return 'Ratenlimit erreicht'
    if status_code >= 500:
        return 'Serverfehler'
    return 'unerwartete Antwort'


def _validation_summary(exc: ValidationError) -> str:
    errors = exc.errors()
    if not errors:
        return 'ungültig'
    first = errors[0]
    location = '.'.join(str(part) for part in first.get('loc', ()))
    return f"{location}: {first.get('msg', '')}"[:300]


def _extension(name: str) -> str:
    last = name.rsplit('/', 1)[-1]
    dot = last.rfind('.')
    return last[dot:].lower() if dot > 0 else ''


def initial_enum_state() -> dict:
    """The persisted enumeration position of an API run (_RunState.api_enum)."""
    return {'done': False, 'cursor': {}, 'requests': 0, 'truncated': False, 'last_total': None}


def auth_header_names(connection: ApiConnectionConfig | None, auth_type: ImportAuthType | str) -> set[str]:
    """Lower-cased names the connection authenticates with (header or query
    parameter): an import configuration must never set them itself."""
    names: set[str] = set()
    kind = ImportAuthType(auth_type)
    if connection is None:
        return names
    if kind is ImportAuthType.API_KEY and connection.api_key is not None:
        names.add(connection.api_key.name.lower())
    if kind is ImportAuthType.TOKEN_LOGIN and connection.token_login is not None:
        names.add(connection.token_login.header_name.lower())
    return names


def conflicting_auth_name(
    endpoint: ApiEndpointConfig, connection: ApiConnectionConfig | None, auth_type: ImportAuthType | str,
) -> str | None:
    """The first header/query name in `endpoint` equal to the connection's
    api-key or token header name, or None."""
    reserved = auth_header_names(connection, auth_type)
    if not reserved:
        return None
    for _label, request in endpoint.requests():
        for name in (*request.headers, *request.query, *rel_path_query_names(request.path)):
            if name.lower() in reserved:
                return name
    return None


def oauth_private_hosts(*, token_url: str, base_url: str, allow_private_target: bool, global_allowlist) -> frozenset[str]:
    """allowed_private_hosts for the OAuth token call: the token URL's exact
    host:port when the global import allowlist names it, or when it is on
    the connection's own origin and an admin released that origin. Never
    inherited from the connection's release for any other host."""
    try:
        parts = urlsplit(token_url)
        host, port = (parts.hostname or '').lower(), parts.port or (443 if parts.scheme == 'https' else 80)
    except ValueError:
        return frozenset()
    if not host:
        return frozenset()
    key = f'[{host}]:{port}' if ':' in host else f'{host}:{port}'
    allowlist = {str(entry).strip().lower() for entry in global_allowlist}
    hosts: set[str] = set()
    if key in allowlist or host in allowlist:
        hosts.add(key)
    if allow_private_target and same_origin(token_url, base_url):
        hosts.add(key)
    return frozenset(hosts)


class ApiClient:
    """PageSource over one API connection and one import configuration.
    Created per chunk by `create_api_client`; the worker never imports this
    class directly. `endpoint` may be None for a connection test."""

    def __init__(
        self,
        *,
        base_url: str,
        endpoint: ApiEndpointConfig | dict | None = None,
        connection: ApiConnectionConfig | dict | None = None,
        auth_type: ImportAuthType | str = ImportAuthType.NONE,
        auth_username: str = '',
        credential: str = '',
        allowed_private_hosts: frozenset[str] = frozenset(),
        token_private_hosts: frozenset[str] = frozenset(),
        timeout: float = 30.0,
        max_response_bytes: int = 5 * 1024 * 1024,
        max_attachment_bytes: int = 20 * 1024 * 1024,
        connection_name: str = '',
        request_budget: int | None = None,
        deadline: float | None = None,
        list_page_size_cap: int | None = None,
    ) -> None:
        self.base_url = base_url.rstrip('/')
        self._origin = origin_of(self.base_url)
        try:
            self.endpoint: ApiEndpointConfig | None = (
                endpoint if isinstance(endpoint, ApiEndpointConfig) or endpoint is None
                else ApiEndpointConfig.model_validate(endpoint)
            )
            self.connection = (
                connection if isinstance(connection, ApiConnectionConfig)
                else ApiConnectionConfig.model_validate(connection or {})
            )
        except ValidationError as exc:
            raise ConfluenceError(f'API-Konfiguration ist ungültig ({_validation_summary(exc)})') from None
        self.auth_type = ImportAuthType(auth_type)
        self._username = auth_username or ''
        self._credential = credential or ''
        self.allowed_private_hosts = allowed_private_hosts
        self.token_private_hosts = token_private_hosts
        self.timeout = timeout
        self.max_response_bytes = max_response_bytes
        self.max_attachment_bytes = max_attachment_bytes
        self.connection_name = connection_name
        self.request_budget = request_budget
        self.deadline = deadline
        self.list_page_size_cap = list_page_size_cap
        self.requests_made = 0
        # Notes for the run's error list (skipped unsafe ids), drained by the
        # worker.
        self.notes: list[str] = []
        # Raw item count of the last list page (preview display).
        self.last_page_item_count = 0
        self._token: str | None = None
        self._token_expires_at: float | None = None
        self._reauthenticated = False
        self._records: OrderedDict[str, ApiRecord] = OrderedDict()
        self._primed: dict[str, tuple[str | None, int | None]] = {}
        self._check_auth_config()
        self._sensitive_headers = frozenset(auth_header_names(self.connection, self.auth_type))
        # Salt of every record version: a changed mapping (content, title,
        # tags, metadata, link, format) re-imports records even when the
        # version comes from list.version_path or updated_path.
        self._mapping_key = self._compute_mapping_key()
        if self.endpoint is not None:
            conflict = conflicting_auth_name(self.endpoint, self.connection, self.auth_type)
            if conflict is not None:
                raise ConfluenceError(
                    f'Die Importkonfiguration setzt {conflict!r}, den Anmeldenamen der Verbindung; nicht erlaubt'
                )

    # --- configuration ---------------------------------------------------------

    def _check_auth_config(self) -> None:
        kind = self.auth_type
        if kind is ImportAuthType.API_KEY and self.connection.api_key is None:
            raise ConfluenceError('Die Verbindung hat keine API-Schlüssel-Konfiguration (api_key)')
        if kind is ImportAuthType.TOKEN_LOGIN and self.connection.token_login is None:
            raise ConfluenceError('Die Verbindung hat keine Anmelde-Konfiguration (token_login)')
        if kind is ImportAuthType.OAUTH2_CLIENT and self.connection.oauth2 is None:
            raise ConfluenceError('Die Verbindung hat keine OAuth-Konfiguration (oauth2)')
        if kind in (ImportAuthType.CLOUD_BASIC, ImportAuthType.PAT_BEARER):
            raise ConfluenceError(f'Anmeldeverfahren {kind.value!r} wird für API-Quellen nicht unterstützt')

    def _compute_mapping_key(self) -> int | None:
        endpoint = self.endpoint
        if endpoint is None:
            return None
        return version_hash(endpoint.model_dump(mode='json', include={
            'record_path', 'title_path', 'content_paths', 'content_format', 'updated_path', 'tags_path', 'metadata',
            'link_template',
        }) | {'html_attribute': endpoint.attachments.html_attribute, 'list_title_path': endpoint.list.title_path})

    def _version(self, value: Any) -> int:
        """The stored record version: `value` salted with the mapping key."""
        return version_hash([self._mapping_key, value])

    def _require_endpoint(self) -> ApiEndpointConfig:
        if self.endpoint is None:
            raise ConfluenceError('keine Importkonfiguration (options.api) vorhanden')
        return self.endpoint

    # --- redaction ---------------------------------------------------------------

    def _secrets(self) -> list[str]:
        values = [self._credential, self._token or '']
        return [value for value in values if value and len(value) >= 3]

    def _scrub(self, text: str) -> str:
        for secret in self._secrets():
            for variant in {secret, quote(secret, safe=''), quote_plus(secret)}:
                text = text.replace(variant, '***')
        return text

    # --- transport -----------------------------------------------------------------

    def _check_budget(self) -> float:
        """Count one outbound request against the preview caps; returns the
        timeout this request may use."""
        if self.request_budget is not None and self.requests_made >= self.request_budget:
            raise ApiBudgetExceeded('Anfragelimit der Vorschau erreicht')
        timeout = self.timeout
        if self.deadline is not None:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise ApiBudgetExceeded('Zeitlimit der Vorschau überschritten')
            timeout = max(1.0, min(timeout, remaining))
        self.requests_made += 1
        return timeout

    def _send(
        self,
        url: str,
        *,
        label: str,
        safe_display: str,
        method: str = 'GET',
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        max_bytes: int | None = None,
        credentials: bool = True,
        max_redirects: int = 5,
        private_hosts: frozenset[str] | None = None,
        redirect_error: str | None = None,
    ) -> SafeFetchResponse:
        """One safe_fetch call. Credentials are attached only to the
        connection's origin; every error message is built from
        `safe_display` (a query-free, token-free description) and scrubbed of
        known secrets."""
        try:
            urlsplit(url).port
        except ValueError:
            raise ConfluenceError(f'{label}: ungültige Adresse ({safe_display})') from None
        timeout = self._check_budget()
        request_headers = {'User-Agent': USER_AGENT, 'Accept': 'application/json, */*;q=0.5', **(headers or {})}
        same = origin_of(url) == self._origin
        if credentials and same:
            request_headers.update(self._auth_headers())
            url = self._with_query_key(url)
        self._check_header_values(request_headers, label)
        try:
            return safe_fetch(
                url,
                method=method,
                headers=request_headers,
                body=body,
                timeout=timeout,
                # Under a preview deadline the remaining budget bounds the
                # whole request, not just each socket operation.
                total_timeout=timeout if self.deadline is not None else DEFAULT_TOTAL_TIMEOUT_SECONDS,
                max_redirects=max_redirects,
                max_bytes=max_bytes or self.max_response_bytes,
                allowed_private_hosts=self.allowed_private_hosts if private_hosts is None else private_hosts,
                extra_sensitive_headers=self._sensitive_headers,
                refuse_cross_origin_body=True,
            )
        except SafeFetchError as exc:
            reason = str(exc).replace(display_url(url), safe_display)
            if redirect_error and 'exceeded max_redirects' in reason:
                raise ApiAuthError(redirect_error) from None
            raise ConfluenceError(
                self._scrub(f'{label}: {reason}'), transient=exc.transient, blocked_target=exc.blocked_target
            ) from None
        except (ValueError, UnicodeError):
            # Header values were checked above; anything else (e.g. a redirect
            # Location with an invalid port, an IDNA error). The exception
            # text may echo a header value or a query key: never pass it on.
            raise ConfluenceError(f'{label}: ungültige Anfrage oder Weiterleitung ({safe_display})') from None

    def _check_header_values(self, headers: dict[str, str], label: str) -> None:
        """Refuse header values http.client cannot send (not latin-1, CR/LF or
        other control characters) before the request; the message never
        carries the value (it may be a secret)."""
        credential_names = self._sensitive_headers | {'authorization'}
        for name, value in headers.items():
            try:
                value.encode('latin-1')
            except UnicodeEncodeError:
                valid = False
            else:
                valid = not _HEADER_VALUE_INVALID_RE.search(value)
            if valid:
                continue
            if name.lower() in credential_names:
                raise ConfluenceError('Ungültiger Header-Wert – Zugangsdaten prüfen')
            raise ConfluenceError(f'{label}: ungültiger Wert für Header {name!r}')

    def _with_query_key(self, url: str) -> str:
        """Add a query-located API key at request time only: stored or
        returned URLs never contain it."""
        if self.auth_type is not ImportAuthType.API_KEY or self.connection.api_key is None:
            return url
        cfg = self.connection.api_key
        if cfg.location != 'query' or not self._credential:
            return url
        url = _strip_query_param(url, cfg.name)
        separator = '&' if urlsplit(url).query else '?'
        return f'{url}{separator}{urlencode({cfg.name: cfg.prefix + self._credential})}'

    def _url_for(self, request: ApiRequest, *, item_id: str | None = None, extra_query: dict | None = None) -> tuple[str, str]:
        """(request URL without credentials, display URL without query)."""
        path = request.path
        if item_id is not None:
            path = path.replace('{id}', quote(item_id, safe=''))
        query = {key: value.replace('{id}', item_id) if item_id is not None else value for key, value in request.query.items()}
        if extra_query:
            query.update({key: str(value) for key, value in extra_query.items()})
        url = self.base_url + path
        if query:
            url += ('&' if '?' in path else '?') + urlencode(query)
        return url, self.base_url + path.split('?', 1)[0]

    def _request(
        self,
        request: ApiRequest,
        *,
        label: str,
        item_id: str | None = None,
        extra_query: dict | None = None,
        body_extra: dict | None = None,
        url_override: str | None = None,
        max_bytes: int | None = None,
    ) -> tuple[SafeFetchResponse, str]:
        """One authenticated API call per template; after a 401 it logs in
        again and retries once (token_login/oauth2_client), at most once per
        token. Returns (response,
        request URL without credentials)."""
        if url_override is not None:
            url, display = url_override, display_url(url_override)
        else:
            url, display = self._url_for(request, item_id=item_id, extra_query=extra_query)
        headers = dict(request.headers)
        body_bytes = None
        if request.body is not None or body_extra:
            body = copy.deepcopy(request.body) if request.body is not None else {}
            if item_id is not None:
                body = _substitute(body, {'{id}': item_id})
            if body_extra:
                if not isinstance(body, dict):
                    raise ConfluenceError(f'{label}: Paginierung im Body braucht ein JSON-Objekt als Body')
                for key, value in body_extra.items():
                    _set_dotted(body, key, value)
            body_bytes = json.dumps(body).encode('utf-8')
            headers['Content-Type'] = 'application/json'

        def call() -> SafeFetchResponse:
            return self._send(
                url, label=label, safe_display=display, method=request.method, headers=headers, body=body_bytes,
                max_bytes=max_bytes,
            )

        response = call()
        if response.status_code == 401 and self._can_reauthenticate():
            self._reauthenticated = True
            self._token = None
            self._token_expires_at = None
            response = call()
            if response.status_code != 401:
                # The fresh token works: a later session expiry in the same
                # chunk may log in again (one re-login per token).
                self._reauthenticated = False
        if response.status_code == 401:
            raise ApiAuthError('Anmeldung abgelehnt (HTTP 401)', status_code=401)
        return response, url

    def _can_reauthenticate(self) -> bool:
        return (
            self.auth_type in (ImportAuthType.TOKEN_LOGIN, ImportAuthType.OAUTH2_CLIENT)
            and not self._reauthenticated
        )

    @staticmethod
    def _ensure_ok(response: SafeFetchResponse, label: str) -> None:
        if not 200 <= response.status_code < 300:
            raise ConfluenceError(
                f'{label}: HTTP {response.status_code} ({_explain_status(response.status_code)})',
                status_code=response.status_code,
            )

    def _decode_json(self, response: SafeFetchResponse, label: str) -> Any:
        content_type = _header(response, 'content-type').lower()
        stripped = response.body.lstrip()
        if 'json' not in content_type and not stripped.startswith((b'{', b'[')):
            raise ConfluenceError(f'{label}: Antwort ist kein JSON')
        try:
            return json.loads(response.body.decode('utf-8-sig'))
        # RecursionError: a deeply nested answer ([[[[...]]]]) is no usable
        # JSON either, never an unhandled 500 of /test or /api-preview.
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
            raise ConfluenceError(f'{label}: Antwort ist kein JSON') from None

    def _check_success(self, doc: Any, label: str) -> None:
        success_path = self.endpoint.success_path if self.endpoint is not None else None
        if success_path and json_path.first(doc, success_path) is False:
            raise ConfluenceError(f'{label}: die API meldet einen Fehler (success = false)')

    def _json_call(self, request: ApiRequest, *, label: str, **kwargs) -> tuple[Any, SafeFetchResponse, str]:
        response, url = self._request(request, label=label, **kwargs)
        self._ensure_ok(response, label)
        doc = self._decode_json(response, label)
        self._check_success(doc, label)
        return doc, response, url

    # --- authentication ------------------------------------------------------------

    def _auth_headers(self) -> dict[str, str]:
        kind = self.auth_type
        if kind is ImportAuthType.NONE:
            return {}
        if not self._credential:
            raise ApiAuthError('Die Verbindung hat keine Zugangsdaten')
        if kind is ImportAuthType.HTTP_BASIC:
            token = base64.b64encode(f'{self._username}:{self._credential}'.encode()).decode('ascii')
            return {'Authorization': f'Basic {token}'}
        if kind is ImportAuthType.BEARER:
            return {'Authorization': f'Bearer {self._credential}'}
        if kind is ImportAuthType.API_KEY:
            cfg = self.connection.api_key
            return {cfg.name: cfg.prefix + self._credential} if cfg.location == 'header' else {}
        if kind is ImportAuthType.TOKEN_LOGIN:
            cfg = self.connection.token_login
            return {cfg.header_name: cfg.header_prefix + self._session_token()}
        if kind is ImportAuthType.OAUTH2_CLIENT:
            return {'Authorization': f'Bearer {self._oauth_token()}'}
        raise ConfluenceError(f'Anmeldeverfahren {kind.value!r} wird für API-Quellen nicht unterstützt')

    @staticmethod
    def _valid_token(value: Any) -> str:
        token = str(value) if isinstance(value, (str, int)) and not isinstance(value, bool) else ''
        if not token or token != token.strip() or not _TOKEN_RE.fullmatch(token):
            raise ApiAuthError('Anmeldung fehlgeschlagen (kein gültiges Token in der Antwort)')
        return token

    def _session_token(self) -> str:
        if self._token is not None:
            return self._token
        cfg = self.connection.token_login
        mapping = {'{username}': self._username, '{password}': self._credential}
        request = cfg.request
        query = {key: mapping.get(value, value) for key, value in request.query.items()}
        url = self.base_url + request.path
        if query:
            url += ('&' if '?' in request.path else '?') + urlencode(query)
        headers = dict(request.headers)
        body = None
        if request.body is not None:
            body = json.dumps(_substitute(request.body, mapping)).encode('utf-8')
            headers['Content-Type'] = 'application/json'
        response = self._send(
            url, label='Anmeldung', safe_display=self.base_url + request.path.split('?', 1)[0], method=request.method,
            headers=headers, body=body, credentials=False, max_redirects=0,
            redirect_error='Anmeldung fehlgeschlagen (Weiterleitung)',
        )
        self._raise_for_login_status(response)
        doc = self._decode_json(response, 'Anmeldung')
        self._token = self._valid_token(json_path.first(doc, cfg.token_path))
        return self._token

    @staticmethod
    def _raise_for_login_status(response: SafeFetchResponse) -> None:
        code = response.status_code
        if 300 <= code < 400:
            raise ApiAuthError('Anmeldung fehlgeschlagen (Weiterleitung)', status_code=code)
        if code in TRANSIENT_STATUS_CODES:
            raise ConfluenceError(f'Anmeldung fehlgeschlagen (HTTP {code})', status_code=code)
        if not 200 <= code < 300:
            raise ApiAuthError(f'Anmeldung fehlgeschlagen (HTTP {code})', status_code=code)

    def _oauth_token(self) -> str:
        if self._token is not None and (self._token_expires_at is None or time.monotonic() < self._token_expires_at):
            return self._token
        cfg = self.connection.oauth2
        # RFC 6749 2.3.1: client id and secret as HTTP Basic (form-encoded
        # first); the body carries only the grant type and scope. safe_fetch
        # strips Authorization on any cross-origin hop -- and none is
        # followed here anyway.
        basic = base64.b64encode(f'{quote_plus(self._username)}:{quote_plus(self._credential)}'.encode()).decode('ascii')
        form = {'grant_type': 'client_credentials'}
        if cfg.scope:
            form['scope'] = cfg.scope
        response = self._send(
            cfg.token_url, label='Token-Abruf', safe_display=display_url(cfg.token_url), method='POST',
            headers={'Authorization': f'Basic {basic}', 'Content-Type': 'application/x-www-form-urlencoded'},
            body=urlencode(form).encode('ascii'), credentials=False, max_redirects=0,
            private_hosts=self.token_private_hosts, redirect_error='Anmeldung fehlgeschlagen (Weiterleitung)',
        )
        self._raise_for_login_status(response)
        doc = self._decode_json(response, 'Token-Abruf')
        token = self._valid_token(json_path.first(doc, 'access_token'))
        expires_in = _as_int(json_path.first(doc, 'expires_in'))
        self._token = token
        self._token_expires_at = time.monotonic() + _token_lifetime(expires_in) if expires_in is not None else None
        return token

    # --- connection test ---------------------------------------------------------

    def test_connection(self) -> tuple[bool, str, str | None]:
        """Authenticate (login/OAuth when needed) and run the connection's
        test request: 2xx required, and JSON when a test request is
        configured. Returns (ok, detail without any secret, error code); the
        code is 'private_target_blocked' for a non-public target that is not
        released (see website.probe), else None."""
        request = self.connection.test_request or ApiRequest(path='/')
        try:
            response, _url = self._request(request, label='Verbindungstest')
            if not 200 <= response.status_code < 300:
                return False, f'Verbindungstest: HTTP {response.status_code} ({_explain_status(response.status_code)})', None
            if self.connection.test_request is not None:
                self._decode_json(response, 'Verbindungstest')
        except ConfluenceError as exc:
            # The structured flag, never the message text (safe_fetch's
            # wording changes; see website.probe).
            if exc.blocked_target:
                return (
                    False,
                    f'{exc} -- eine interne Adresse muss von der Administration freigegeben werden',
                    PRIVATE_TARGET_BLOCKED,
                )
            return False, str(exc), None
        return True, f'Verbunden (HTTP {response.status_code})', None

    # --- enumeration -----------------------------------------------------------------

    def list_page(self, enum: dict, seen, max_items: int) -> tuple[list[ApiItemRef], dict]:
        """Fetch ONE list page from the position in `enum` (see
        initial_enum_state). Returns the refs whose ids are not in `seen`
        (in order, deduped) and the updated enumeration state; `enum` itself
        is never mutated, so the caller persists both together."""
        endpoint = self._require_endpoint()
        state = copy.deepcopy(enum) if enum else initial_enum_state()
        state.setdefault('cursor', {})
        state.setdefault('requests', 0)
        state.setdefault('truncated', False)
        state.setdefault('last_total', None)
        if state.get('done'):
            return [], state
        if state['requests'] >= MAX_LIST_REQUESTS:
            state['done'] = True
            state['truncated'] = True
            return [], state
        # A full `seen` (the item cap) still reads the next page: only a new
        # id there makes the enumeration truncated (room == 0 below), so a
        # list of exactly `max_items` records stays complete.

        listing = endpoint.list
        pagination = listing.pagination
        cursor = state['cursor']
        params: dict[str, Any] = {}
        if pagination.type == 'offset':
            params[pagination.offset_param] = int(cursor.get('offset') or 0)
        elif pagination.type == 'page':
            params[pagination.page_param] = int(cursor.get('page', pagination.first_page))
        elif pagination.type == 'cursor' and cursor.get('cursor'):
            params[pagination.cursor_param] = cursor['cursor']
        if pagination.type in ('offset', 'page', 'cursor') and pagination.size_param:
            size = pagination.page_size
            if self.list_page_size_cap is not None:
                size = min(size, self.list_page_size_cap)
            params[pagination.size_param] = size

        label = f'Liste ({listing.request.method} {listing.request.path.split("?", 1)[0]})'
        if pagination.type == 'next_url' and cursor.get('url'):
            doc, response, request_url = self._json_call(listing.request, label=label, url_override=cursor['url'])
        elif pagination.location == 'body' and params:
            doc, response, request_url = self._json_call(listing.request, label=label, body_extra=params)
        else:
            doc, response, request_url = self._json_call(listing.request, label=label, extra_query=params)
        state['requests'] += 1

        if not json_path.values(doc, listing.items_path):
            # No list at items_path (an empty list is fine): on the first
            # page a configuration error; later an unexpected answer that
            # must never pass for "the end of a complete listing".
            if state['requests'] == 1:
                raise ConfluenceError(f'{label}: keine Liste unter {listing.items_path!r} in der Antwort')
            self.notes.append(f'{label}: Seite {state["requests"]} ohne Liste unter {listing.items_path!r}; Aufzählung unvollständig')
            state['done'] = True
            state['truncated'] = True
            return [], state
        items = json_path.flat_values(doc, listing.items_path)
        self.last_page_item_count = len(items)
        total = _as_int(json_path.first(doc, pagination.total_path)) if pagination.total_path else None
        if total is not None:
            if state['last_total'] is not None and total != state['last_total']:
                # The listing changed under the enumeration (offset paging
                # over a live index can skip records): not a complete view.
                state['truncated'] = True
            state['last_total'] = total

        new: list[ApiItemRef] = []
        batch: set[str] = set()
        page_ids: list[str] = []
        for item in items:
            raw_id = json_path.first(item, listing.id_path)
            item_id = safe_id(raw_id)
            if item_id is None:
                if raw_id is not None:
                    self.notes.append(f'Datensatz mit ungültiger ID übersprungen ({str(raw_id)[:80]!r})')
                continue
            page_ids.append(item_id)
            if item_id in seen or item_id in batch:
                continue
            batch.add(item_id)
            title = _scalar_text(json_path.first(item, listing.title_path)) if listing.title_path else None
            version = None
            if listing.version_path:
                raw_version = json_path.first(item, listing.version_path)
                version = self._version(raw_version) if raw_version is not None else None
            new.append(ApiItemRef(id=item_id, title=title[:512] if title else None, version=version))
        # Stop rule against an API that ignores the paging parameters: the
        # same ids as the previous page. Deliberately NOT "no new ids": a
        # page re-read after an interrupted chunk (its ids already in the
        # frontier) must not end the enumeration early.
        page_signature = version_hash(page_ids)
        repeated = page_signature == state.get('last_page')
        state['last_page'] = page_signature
        # ... nor against one that cycles through several pages or cursors
        # (A, B, A, ...): any page seen before in this enumeration ends it as
        # truncated instead of running to MAX_LIST_REQUESTS. Persisted with
        # the position, so a re-read after an interrupted chunk is not one.
        if page_ids:
            cycle_key = hashlib.sha256('\n'.join(page_ids).encode('utf-8')).hexdigest()[:16]
            seen_pages = state.setdefault('seen_pages', [])
            if cycle_key in seen_pages:
                repeated = True
            else:
                seen_pages.append(cycle_key)
        room = max(max_items - len(seen), 0)
        if len(new) > room:
            new = new[:room]
            state['done'] = True
            state['truncated'] = True

        if pagination.type == 'none':
            state['done'] = True
        elif pagination.type == 'offset':
            offset = int(cursor.get('offset') or 0) + len(items)
            cursor['offset'] = offset
            if not items or repeated or (total is not None and offset >= total):
                state['done'] = True
        elif pagination.type == 'page':
            cursor['page'] = int(cursor.get('page', pagination.first_page)) + 1
            if not items or repeated:
                state['done'] = True
        elif pagination.type == 'cursor':
            following = _scalar_text(json_path.first(doc, pagination.cursor_path))
            if not following or following == cursor.get('cursor') or not items or repeated:
                state['done'] = True
            else:
                cursor['cursor'] = following
        else:  # next_url
            if pagination.next_url_source == 'link_header':
                following = _parse_link_next(_header(response, 'link'))
            else:
                following = _scalar_text(json_path.first(doc, pagination.next_url_path))
            if not following or not items or repeated:
                state['done'] = True
            else:
                resolved = urljoin(request_url, following)
                if not same_origin(resolved, self.base_url) or urlsplit(resolved).scheme not in ('http', 'https'):
                    raise ConfluenceError(f'{label}: die nächste Seite liegt auf einem anderen Host; abgelehnt')
                api_key_name = (
                    self.connection.api_key.name
                    if self.auth_type is ImportAuthType.API_KEY and self.connection.api_key is not None
                    and self.connection.api_key.location == 'query' else None
                )
                cursor['url'] = urlunsplit(urlsplit(_strip_query_param(resolved, api_key_name))._replace(fragment=''))
        if state['done'] and not state['truncated']:
            # Never a complete view when the API repeated a page (it ignores
            # the paging parameters) or delivered fewer distinct ids than the
            # total it reports: missing-record detection stays off.
            enumerated = len(seen) + len(new)
            if (repeated and (total is None or enumerated < total)) or (total is not None and enumerated < total):
                state['truncated'] = True
        if state['done']:
            state.pop('seen_pages', None)  # only needed while pages are still read
        return new, state

    def enumerate(self, max_items: int, *, heartbeat=None) -> Iterator[ApiItemRef]:
        """All record refs (deduped, in order), stopping at `max_items`;
        `truncated` and `total` are set once the generator is exhausted.
        `heartbeat` is called after every list page."""
        state = initial_enum_state()
        seen: set[str] = set()
        while not state['done']:
            refs, state = self.list_page(state, seen, max_items)
            for ref in refs:
                seen.add(ref.id)
                yield ref
            if heartbeat is not None:
                heartbeat()
        self.truncated = bool(state['truncated'])
        self.total = state['last_total']

    def prime(self, page_id: str, title: str | None, version: int | None) -> None:
        """List-level data of a record, carried across chunks by the worker
        (_RunState.api_items): the title fallback and the list version."""
        self._primed[str(page_id)] = (title, version)

    # --- records -----------------------------------------------------------------

    def fetch_page(self, page_id: str) -> Page:
        endpoint = self._require_endpoint()
        item_id = safe_id(page_id)
        if item_id is None:
            raise ConfluenceError('ungültige Datensatz-ID; übersprungen')
        label = f'Datensatz {item_id}'
        detail = endpoint.detail
        response, _url = self._request(detail.request, label=label, item_id=item_id)
        if response.status_code in detail.skip_statuses:
            raise ApiSkipped(
                f'{label} ist nicht verfügbar (HTTP {response.status_code}, {_explain_status(response.status_code)})',
                status_code=response.status_code,
            )
        self._ensure_ok(response, label)
        doc = self._decode_json(response, label)
        self._check_success(doc, label)
        record = json_path.first(doc, endpoint.record_path)
        if not isinstance(record, dict):
            raise ConfluenceError(f'{label}: kein Datensatz unter {endpoint.record_path!r}')

        primed_title, primed_version = self._primed.get(item_id, (None, None))
        title = _scalar_text(json_path.first(record, endpoint.title_path)) if endpoint.title_path else None
        title = (title or primed_title or item_id)[:512]
        content = self._content(record)
        content_hash = content_version(content)
        updated = None
        if endpoint.updated_path:
            raw_updated = json_path.first(record, endpoint.updated_path)
            if raw_updated is not None:
                updated = raw_updated if isinstance(raw_updated, str) else json.dumps(raw_updated, sort_keys=True, default=str)
        tags = self._tags(record)
        metadata = self._metadata(record)
        # One canonical version: the list version when the list carries one
        # (the refresh fast-skip compares exactly that), else the record's
        # updated value, else a hash over content, title, tags and mapped
        # metadata (title, tag or tree changes need not move the content).
        # The last two are salted with the mapping key here; the list version
        # already was (list_page).
        if endpoint.list.version_path and primed_version is not None:
            version = primed_version
        elif updated is not None:
            version = self._version(updated)
        else:
            version = self._version({'content': content, 'title': title, 'tags': tags, 'metadata': metadata})
        source_url = self._link(item_id)
        record_obj = ApiRecord(
            id=item_id, title=title, version=version, raw=record, content=content, content_hash=content_hash,
            updated=updated[:_METADATA_VALUE_MAX_CHARS] if updated else None, source_url=source_url,
            tags=tags, metadata=metadata, base_url=self.base_url,
            connection_name=self.connection_name, content_format=endpoint.content_format,
            html_attribute=endpoint.attachments.html_attribute,
        )
        self._records[item_id] = record_obj
        self._records.move_to_end(item_id)
        while len(self._records) > _RECORD_CACHE_SIZE:
            self._records.popitem(last=False)
        return Page(id=item_id, title=title, version=version, html=content, url=source_url)

    def record(self, page_id: str) -> ApiRecord:
        """The converted-ready record of the last fetch of `page_id`
        (re-fetched on a cache miss)."""
        cached = self._records.get(str(page_id))
        if cached is None:
            self.fetch_page(str(page_id))
            cached = self._records[str(page_id)]
        return cached

    def _content(self, record: dict) -> str:
        parts: list[str] = []
        for path in self._require_endpoint().content_paths:
            for value in json_path.flat_values(record, path):
                if isinstance(value, (dict, list)):
                    continue
                text = value if isinstance(value, str) else str(value)
                if text.strip():
                    parts.append(text)
        return '\n\n'.join(parts)

    def _link(self, item_id: str) -> str:
        template = self._require_endpoint().link_template
        if not template:
            return ''
        url = template.replace('{base_url}', self.base_url).replace('{id}', quote(item_id, safe=''))
        try:
            parts = urlsplit(url)
        except ValueError:
            return ''
        return url if parts.scheme in ('http', 'https') and parts.hostname else ''

    def _tags(self, record: dict) -> list[str]:
        path = self._require_endpoint().tags_path
        if not path:
            return []
        tags: list[str] = []
        for value in json_path.flat_values(record, path):
            text = _scalar_text(value)
            if not text:
                continue
            text = _CONTROL_RE.sub(' ', text)[:_TAG_MAX_CHARS].strip()
            if text and text not in tags:
                tags.append(text)
            if len(tags) >= _TAGS_MAX:
                break
        return tags

    def _metadata(self, record: dict) -> dict:
        def normalize(value: Any) -> Any:
            if isinstance(value, (dict, list)):
                return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)[:_METADATA_VALUE_MAX_CHARS]
            if isinstance(value, str):
                return value[:_METADATA_VALUE_MAX_CHARS]
            return value

        meta: dict = {}
        for mapping in self._require_endpoint().metadata:
            found = [normalize(value) for value in json_path.flat_values(record, mapping.path)]
            if json_path.has_wildcard(mapping.path) or len(found) > 1:
                meta[mapping.key] = found[:_METADATA_LIST_MAX_ENTRIES]
            elif found:
                meta[mapping.key] = found[0]
        return meta

    # --- attachments ---------------------------------------------------------------

    def _html_ids(self, record: ApiRecord) -> list[str]:
        attribute = record.html_attribute
        if not attribute or record.content_format != 'html' or not record.content:
            return []
        soup = BeautifulSoup(record.content, 'html.parser')
        found: list[str] = []
        for element in soup.find_all(attrs={attribute: True}):
            raw = element.get(attribute)
            item_id = safe_id(raw)
            if item_id is None:
                self.notes.append(f'Anhang mit ungültiger ID übersprungen ({str(raw)[:80]!r})')
                continue
            if item_id not in found:
                found.append(item_id)
        return found

    def _candidate_from_item(self, item: Any) -> tuple[str, dict] | None:
        cfg = self._require_endpoint().attachments
        raw_id = json_path.first(item, cfg.id_path)
        item_id = safe_id(raw_id)
        if item_id is None:
            if raw_id is not None:
                self.notes.append(f'Anhang mit ungültiger ID übersprungen ({str(raw_id)[:80]!r})')
            return None
        return item_id, {
            'filename': _scalar_text(json_path.first(item, cfg.filename_path)) if cfg.filename_path else None,
            'media_type': _scalar_text(json_path.first(item, cfg.media_type_path)) if cfg.media_type_path else None,
            'size': _as_int(json_path.first(item, cfg.size_path)) if cfg.size_path else None,
            'url': _scalar_text(json_path.first(item, cfg.url_path)) if cfg.url_path else None,
        }

    @staticmethod
    def _merge(candidates: OrderedDict, item_id: str, fields: dict) -> None:
        existing = candidates.setdefault(item_id, {'filename': None, 'media_type': None, 'size': None, 'url': None})
        for key, value in fields.items():
            if existing.get(key) is None and value is not None:
                existing[key] = value

    def _candidates(self, record: ApiRecord, *, network: bool, failures: list[ConfluenceError] | None = None) -> OrderedDict:
        """id -> partial metadata, in order: ids referenced in the content
        HTML, then items_path items, then (network only) the lookup. A failed
        lookup is appended to `failures` and the others still run."""
        cfg = self._require_endpoint().attachments
        candidates: OrderedDict = OrderedDict()
        for item_id in self._html_ids(record):
            self._merge(candidates, item_id, {})
        if cfg.items_path:
            for item in json_path.flat_values(record.raw, cfg.items_path):
                found = self._candidate_from_item(item)
                if found is not None:
                    self._merge(candidates, *found)
        if network and cfg.lookup is not None:
            lookup = cfg.lookup
            lookup_ids: list[str] = []
            for value in json_path.flat_values(record.raw, lookup.ids_path):
                lookup_id = safe_id(value)
                if lookup_id is not None and lookup_id not in lookup_ids:
                    lookup_ids.append(lookup_id)
            for lookup_id in lookup_ids[:lookup.max_requests]:
                try:
                    doc, _response, _url = self._json_call(
                        lookup.request, label=f'Anhangsliste {lookup_id}', item_id=lookup_id,
                    )
                except ApiAuthError:
                    raise
                except ConfluenceError as exc:
                    # One failed lookup must not drop the candidates found
                    # in the content HTML, items_path or other lookups; the
                    # listing is reported incomplete (iter_attachments).
                    if failures is not None:
                        failures.append(exc)
                    continue
                for item in json_path.flat_values(doc, lookup.items_path):
                    if not isinstance(item, dict):
                        continue
                    if not all(str(json_path.first(item, rule.path)) in rule.values for rule in lookup.filters):
                        continue
                    found = self._candidate_from_item(item)
                    if found is not None:
                        self._merge(candidates, *found)
        return candidates

    def preview_attachments(self, page_id: str) -> list[dict]:
        """Attachments of a record WITHOUT any extra call (the preview):
        ids and whatever filename/media type the record itself carries."""
        cfg = self._require_endpoint().attachments
        if not cfg.enabled:
            return []
        record = self.record(page_id)
        return [
            {'id': item_id, 'filename': fields['filename'] or '', 'media_type': fields['media_type'] or ''}
            for item_id, fields in list(self._candidates(record, network=False).items())[:cfg.max_per_record]
        ]

    def _stable_download_url(self, item_id: str) -> str:
        """Credential-free, stable identifier of an attachment (stored as
        JobArtifact.source_url and hashed into the attachments signature):
        the download request's path without its query, or a fragment
        identifier when only a direct url_path exists. Never a tokenized or
        pre-signed URL."""
        cfg = self._require_endpoint().attachments
        if cfg.download is not None:
            path = cfg.download.path.replace('{id}', quote(item_id, safe='')).split('?', 1)[0]
            return self.base_url + path
        return f'{self.base_url}#attachment-{quote(item_id, safe="")}'

    def _resolve_download_url(self, target: str, label: str) -> str:
        target = target.strip()
        if _CONTROL_RE.search(target) or ' ' in target:
            raise ConfluenceError(f'{label}: ungültige Download-Adresse')
        try:
            parts = urlsplit(target)
        except ValueError:
            raise ConfluenceError(f'{label}: ungültige Download-Adresse') from None
        if not parts.scheme and not parts.netloc and parts.path:
            # Relative: never another host, so credentials stay on the origin.
            if target.startswith('/'):
                if self._require_endpoint().attachments.download_url_base == 'origin':
                    return urljoin(self.base_url, target)
                return self.base_url + target
            return urljoin(self.base_url + '/', target)
        if parts.scheme in ('http', 'https') and parts.hostname and not (parts.username or parts.password):
            return target
        raise ConfluenceError(f'{label}: ungültige Download-Adresse')

    def _fetch_file(self, url: str, *, label: str, safe_display: str) -> bytes:
        """GET a file URL: with credentials on the connection's origin, else
        without credentials and without any private-host exemption (a
        pre-signed storage URL reaches the public internet only)."""
        if origin_of(url) == self._origin:
            response = self._send(url, label=label, safe_display=safe_display, max_bytes=self.max_attachment_bytes)
        else:
            response = self._send(
                url, label=label, safe_display=safe_display, max_bytes=self.max_attachment_bytes,
                credentials=False, private_hosts=frozenset(),
            )
        self._ensure_ok(response, label)
        return response.body

    def _download(self, item_id: str, direct_url: str | None) -> bytes:
        cfg = self._require_endpoint().attachments
        stable = self._stable_download_url(item_id)
        label = f'Download {stable[len(self.base_url):] or stable}'
        if cfg.download is not None:
            if cfg.download_url_path:
                # Two-step token flow: the token URL is single-use, so a failed
                # step 2 restarts from step 1 (a fresh token) at most once and
                # never re-GETs the same token URL. Its URL is never shown.
                last_error: ConfluenceError | None = None
                for _attempt in range(2):
                    doc, _response, _url = self._json_call(cfg.download, label=label, item_id=item_id)
                    target = _scalar_text(json_path.first(doc, cfg.download_url_path))
                    if not target:
                        raise ConfluenceError(f'{label}: keine Download-Adresse in der Antwort')
                    try:
                        return self._fetch_file(self._resolve_download_url(target, label), label=label, safe_display=stable)
                    except ConfluenceError as exc:
                        last_error = exc
                raise last_error  # type: ignore[misc]
            response, _url = self._request(cfg.download, label=label, item_id=item_id, max_bytes=self.max_attachment_bytes)
            self._ensure_ok(response, label)
            return response.body
        if not direct_url:
            raise ConfluenceError(f'{label}: keine Download-Adresse')
        return self._fetch_file(self._resolve_download_url(direct_url, label), label=label, safe_display=stable)

    def iter_attachments(self, page_id: str) -> Iterator[AttachmentMeta]:
        endpoint = self._require_endpoint()
        cfg = endpoint.attachments
        if not cfg.enabled:
            return iter(())
        record = self.record(page_id)
        if record.attachments is not None:
            return iter(list(record.attachments))
        failures: list[ConfluenceError] = []
        candidates = list(self._candidates(record, network=True, failures=failures).items())[:cfg.max_per_record]
        metas: list[AttachmentMeta] = []
        for item_id, fields in candidates:
            metadata_error: ConfluenceError | None = None
            if not fields['filename'] and cfg.metadata is not None:
                try:
                    doc, _response, _url = self._json_call(cfg.metadata, label=f'Anhang {item_id}', item_id=item_id)
                    if cfg.metadata_filename_path:
                        fields['filename'] = _scalar_text(json_path.first(doc, cfg.metadata_filename_path))
                    if cfg.metadata_media_type_path and not fields['media_type']:
                        fields['media_type'] = _scalar_text(json_path.first(doc, cfg.metadata_media_type_path))
                    if cfg.metadata_size_path and fields['size'] is None:
                        fields['size'] = _as_int(json_path.first(doc, cfg.metadata_size_path))
                except ApiAuthError:
                    raise
                except ConfluenceError as exc:
                    # Skips this attachment with a recorded error (raised from
                    # its download), never the record.
                    metadata_error = exc
            filename = (fields['filename'] or item_id).replace('\\', '/').rsplit('/', 1)[-1] or item_id
            media_type = fields['media_type'] or ''
            if not _extension(filename) and media_type:
                # _classify_attachment skips extension-less files.
                extension = mimetypes.guess_extension(media_type.split(';', 1)[0].strip().lower())
                if extension:
                    filename += extension

            def fetch(item_id=item_id, direct_url=fields['url'], error=metadata_error) -> bytes:
                if error is not None:
                    raise error
                return self._download(item_id, direct_url)

            def fetch_changed(validators: dict, fetch=fetch, size=fields['size']) -> bytes | None:
                return None if size is None or validators.get('size') == size else fetch()

            metas.append(AttachmentMeta(
                id=item_id, filename=filename, media_type=media_type, size_bytes=fields['size'],
                download_url=self._stable_download_url(item_id), page_id=record.id, _fetch=fetch,
                fetch_changed=fetch_changed, validators={} if fields['size'] is None else {'size': fields['size']},
            ))
        if failures:
            # Not cached: a later call may find the complete listing.
            first = failures[0]
            raise AttachmentListingIncomplete(
                f'Anhangsliste unvollständig ({len(failures)} Abruf(e) fehlgeschlagen, z. B.: {first})', metas,
                transient=any(failure.transient for failure in failures),
            )
        record.attachments = metas
        return iter(list(metas))

    # --- PageSource remainder ----------------------------------------------------

    def fetch_context(self, page_id: str) -> PageContext:
        # Records are flat: no hierarchy, no HTTP call.
        return PageContext(space_key=None, ancestor_titles=[])

    def iter_children(self, page_id: str) -> Iterator[str]:
        return iter(())

    def resolve_space_root(self, space_key: str) -> str:
        raise ConfluenceError('an API import enumerates its list endpoint; there is no space to resolve')

    def resolve_page_by_title(self, space_key: str, title: str) -> str:
        raise ConfluenceError('an API import enumerates its list endpoint; titles cannot be resolved')


def create_api_client(**kwargs) -> ApiClient:
    return ApiClient(**kwargs)


# --- conversion --------------------------------------------------------------------

def _clean_label(value: str) -> str:
    text = re.sub(r'\s+', ' ', _CONTROL_RE.sub(' ', value or '')).replace('[', '').replace(']', '').strip()
    return text[:200]


def _mark_artifact_refs(html: str, attribute: str) -> str:
    """Replace every element carrying `attribute` (a file reference whose
    href/src is an inert placeholder) with a link/image to the artifact
    placeholder URL; author-supplied placeholder URLs are neutralised first
    so content can never address an attachment the record does not have."""
    soup = BeautifulSoup(html, 'html.parser')
    for element in soup.find_all(href=True):
        if str(element['href']).strip().lower().startswith(ARTIFACT_PLACEHOLDER):
            del element['href']
    for element in soup.find_all(src=True):
        if str(element['src']).strip().lower().startswith(ARTIFACT_PLACEHOLDER):
            del element['src']
    for element in soup.find_all(attrs={attribute: True}):
        if element.parent is None:
            continue  # inside an already replaced reference
        item_id = safe_id(element.get(attribute))
        text = _clean_label(element.get_text(' ', strip=True)) if element.name not in ('img', *_MEDIA_TAGS) else ''
        label = text or _clean_label(str(element.get('title') or element.get('alt') or ''))
        if item_id is None:
            if label:
                element.replace_with(label)
            else:
                element.decompose()
            continue
        target = ARTIFACT_PLACEHOLDER + quote(item_id, safe='')
        if element.name == 'img':
            replacement = soup.new_tag('img', attrs={'src': target, 'alt': label})
        else:
            replacement = soup.new_tag('a', attrs={'href': target})
            replacement.string = label or _NAME_LABEL
        element.replace_with(replacement)
    return str(soup)


def resolve_artifact_refs(markdown: str, stored: dict[str, str]) -> str:
    """Turn artifact placeholders into `artifacts/{stored filename}` links
    when that attachment was stored (`stored`: attachment id -> filename as
    _store_attachments saved it), otherwise into their plain label text."""

    def replace(match: re.Match) -> str:
        image, label, quoted_id = match.groups()
        name = stored.get(unquote(quoted_id))
        if label == _NAME_LABEL:
            label = name or 'Anhang'
        if name:
            return f'{image}[{label}](artifacts/{name})'
        return label

    resolved = _ARTIFACT_LINK_RE.sub(replace, markdown)
    return _ARTIFACT_LEFTOVER_RE.sub('', resolved)


_TEXT_ESCAPE_RE = re.compile(r'([\\`*_\[\]<>])')


def _text_to_markdown(text: str) -> str:
    paragraphs = []
    for block in re.split(r'\n\s*\n', text.replace('\r\n', '\n')):
        lines = [_TEXT_ESCAPE_RE.sub(r'\\\1', line.strip()) for line in block.split('\n') if line.strip()]
        if lines:
            if lines[0].startswith('#'):
                lines[0] = '\\' + lines[0]
            paragraphs.append('  \n'.join(lines))
    return '\n\n'.join(paragraphs)


def convert_api_record(
    page: Page,
    record: ApiRecord,
    *,
    import_run_id: str,
    fetched_at: datetime | None = None,
) -> tuple[ConversionResult, dict]:
    """Markdown + frontmatter for one fetched record. Returns the conversion
    and the provenance dict the worker stores on the job (source_kind 'api',
    source_url only for an http(s) link, fetched_at, external_id). Artifact
    placeholders stay in the markdown until the worker resolves them with
    `resolve_artifact_refs` after storing the attachments. An empty body is
    an error for this record (ConfluenceError), never a crash."""
    if record.content_format == 'html':
        html = _mark_artifact_refs(record.content, record.html_attribute) if record.html_attribute else record.content
        body, _images, _linked = html_to_markdown(html, base_url=record.base_url, capture_attachments=False)
    elif record.content_format == 'markdown':
        body = record.content.strip()
    else:
        body = _text_to_markdown(record.content)
    if not resolve_artifact_refs(body, {}).strip():
        raise ConfluenceError(f'Datensatz {record.id} hat keinen Inhalt')

    moment = (fetched_at or datetime.now(timezone.utc)).astimezone(timezone.utc)
    stamp = moment.strftime('%Y-%m-%dT%H:%M:%SZ')
    connection = record.connection_name or (urlsplit(record.base_url).hostname or record.base_url)
    meta: dict = {
        'title': page.title,
        'source': record.source_url or connection,
        'api_source': connection,
        'external_id': record.id,
    }
    if record.updated is not None:
        meta['external_version'] = record.updated
    meta.update({'fetched_at': stamp, 'content_hash': record.content_hash, 'import_run': import_run_id})
    for key, value in record.metadata.items():
        meta.setdefault(key, value)
    provenance: dict = {'source_kind': 'api', 'fetched_at': stamp, 'external_id': record.id}
    if record.source_url.startswith(('https://', 'http://')):
        provenance['source_url'] = record.source_url
    markdown = render_frontmatter(meta) + body + '\n'
    return ConversionResult(markdown=markdown, images=[], linked_page_ids=[]), provenance


# --- preview -----------------------------------------------------------------------

def run_preview(client: ApiClient, *, max_records: int = 3) -> dict:
    """First list page plus detail + conversion of at most `max_records`
    records, without any attachment call (ApiPreviewResponse shape). Never
    writes anything. Errors become ok=False with the partial samples."""
    result: dict = {'ok': False, 'detail': None, 'total': None, 'items_on_first_page': 0, 'samples': []}
    try:
        refs, state = client.list_page(initial_enum_state(), set(), max_items=MAX_LIST_REQUESTS)
    except ConfluenceError as exc:
        result['detail'] = f'Liste konnte nicht gelesen werden: {exc}'
        return result
    result['total'] = state.get('last_total')
    result['items_on_first_page'] = client.last_page_item_count
    stopped: str | None = None
    for ref in refs[:max_records]:
        sample: dict = {
            'id': ref.id, 'title': ref.title or '', 'version': None, 'source_url': None, 'markdown': '',
            'metadata': {}, 'tags': [], 'attachments': [], 'error': None,
        }
        try:
            client.prime(ref.id, ref.title, ref.version)
            page = client.fetch_page(ref.id)
            record = client.record(ref.id)
            conversion, _provenance = convert_api_record(page, record, import_run_id='preview')
            sample.update({
                'title': page.title,
                'version': record.updated if record.updated is not None else str(page.version),
                'source_url': record.source_url or None,
                'markdown': resolve_artifact_refs(conversion.markdown, {})[:4000],
                'metadata': record.metadata,
                'tags': record.tags,
                'attachments': client.preview_attachments(ref.id),
            })
        except ApiBudgetExceeded as exc:
            stopped = str(exc)
            break
        except ConfluenceError as exc:
            sample['error'] = str(exc)
            if isinstance(exc, ApiAuthError):
                result['samples'].append(sample)
                result['detail'] = str(exc)
                return result
        result['samples'].append(sample)
    if stopped is not None:
        result['detail'] = f'{stopped}; Teilergebnis ({len(result["samples"])} Datensätze)'
        return result
    result['ok'] = True
    count = len(result['samples'])
    total = f' von {result["total"]}' if result['total'] is not None else ''
    result['detail'] = f'{result["items_on_first_page"]} Einträge auf der ersten Seite{total}; {count} Datensätze als Vorschau'
    if refs and not count:
        result['detail'] += ' (keine Datensätze)'
    return result
