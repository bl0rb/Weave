import json
import re
from datetime import datetime
from typing import Annotated, Any, List, Literal
from urllib.parse import parse_qsl, urlsplit

from pydantic import AfterValidator, BaseModel, Field, field_validator, model_validator

from app.models.models import ImportAuthType, ImportRunStatus, JobStatus
from app.services import json_path


# --- API sources (kind 'api', app/services/api_source.py) ----------------------
#
# Two levels: the connection (ImportSource.api_config, ApiConnectionConfig --
# owner-only, may hold auth details but never a secret) and the import
# configuration (options.api, ApiEndpointConfig -- visible to space members
# and teammates through run/sync responses, so secret-looking parameter
# names are refused outright).


def _check_json_path(value: str) -> str:
    try:
        json_path.parse(value)
    except ValueError as exc:
        raise ValueError(f'invalid JSON path {value!r}: {exc}') from None
    return value


# Dotted path over decoded JSON (see app/services/json_path.py).
JsonPath = Annotated[str, Field(max_length=json_path.MAX_PATH_CHARS), AfterValidator(_check_json_path)]

_CONTROL_OR_SPACE_RE = re.compile(r'[\x00-\x20\x7f]')
_CRLF_RE = re.compile(r'[\r\n]')
_HEADER_NAME_RE = re.compile(r'^[A-Za-z0-9-]{1,64}$')
# Never settable as an extra request header: transport framing, and the
# credential headers the client itself manages.
_DENIED_HEADERS = frozenset({
    'host', 'content-length', 'transfer-encoding', 'connection', 'cookie', 'authorization', 'proxy-authorization',
})
# options.api is readable by space members and teammates: a parameter or
# header whose name suggests a secret is refused there (secrets belong in the
# connection's encrypted credential only).
# Matched per name part, so 'keywords', 'author', 'sortKey' or 'tokenizer'
# stay allowed. Parts come from two splits -- camelCase plus delimiters, and
# delimiters only on the lowercased name -- so a mixed-case spelling such as
# 'X-API-KeY' (HTTP header names are case-insensitive) is still refused.
# Keep in sync with looksLikeSecretName in the frontend's lib/api-sources.ts.
_SECRET_PARTS = frozenset({
    'auth', 'authorization', 'authorisation', 'token', 'tokens', 'secret', 'secrets', 'pwd', 'pass', 'passcode',
    'passphrase', 'session', 'sessionid', 'cookie', 'cookies', 'signature', 'sig', 'jwt', 'credential',
    'credentials', 'bearer',
})
# Glued lowercase names such as 'accesstoken', 'masterkey' or 'phpsessid'.
_SECRET_SUFFIXES = (
    'token', 'secret', 'password', 'passwd', 'key', 'keyid', 'sessionid', 'sessid', 'jwt', 'signature',
    'credentials',
)
# 'key' (alone, last, or glued) is a credential unless qualified by one of
# these ('sortKey' or 'order_key' are not).
_HARMLESS_KEY_PREFIXES = frozenset({
    'sort', 'order', 'group', 'partition', 'primary', 'foreign', 'lookup', 'search', 'filter', 'index', 'row',
    'entity', 'record', 'item', 'object', 'document', 'idempotency', 'cache', 'language', 'locale',
})
_NAME_SPLIT_RE = re.compile(r'[^a-z0-9]+')


def _split_parts(text: str) -> list[str]:
    return [part for part in _NAME_SPLIT_RE.split(text) if part]


def _name_parts(name: str) -> list[list[str]]:
    spaced = re.sub(r'([A-Z]+)([A-Z][a-z])', r'\1 \2', name)
    spaced = re.sub(r'([a-z0-9])([A-Z])', r'\1 \2', spaced)
    return [_split_parts(spaced.lower()), _split_parts(name.lower())]


def _secret_parts(parts: list[str]) -> bool:
    for index, part in enumerate(parts):
        if part in _SECRET_PARTS or part.startswith('passw'):
            return True
        if part.startswith(('authoriz', 'authoris')) or (part.startswith('auth') and not part.startswith('author')):
            return True
        if part == 'key':
            if index == 0 or parts[index - 1] not in _HARMLESS_KEY_PREFIXES:
                return True
            continue
        if part.endswith('key') and part[:-3] in _HARMLESS_KEY_PREFIXES:
            continue
        if part.endswith(_SECRET_SUFFIXES):
            return True
    return False


def looks_like_secret_name(name: str) -> bool:
    """Whether a header, query or JSON body key name suggests a credential."""
    return any(_secret_parts(parts) for parts in _name_parts(name))


_MAX_BODY_BYTES = 16 * 1024


def _check_rel_path(value: str) -> str:
    """A path relative to the connection's base URL: joined by plain
    concatenation (base_url + path), so it can never name another host."""
    if not value.startswith('/') or value.startswith('//'):
        raise ValueError("path must start with a single '/' (it is appended to the connection's base URL)")
    if '://' in value:
        raise ValueError("path must not contain '://' -- it is always relative to the connection's base URL")
    if '#' in value:
        raise ValueError("path must not contain '#'")
    if _CONTROL_OR_SPACE_RE.search(value):
        raise ValueError('path must not contain whitespace or control characters')
    return value


RelPath = Annotated[str, Field(min_length=1, max_length=512), AfterValidator(_check_rel_path)]


def rel_path_query_names(path: str) -> list[str]:
    """Parameter names in the query string a RelPath may carry."""
    query = urlsplit(path).query if '?' in path else ''
    return [name for name, _value in parse_qsl(query, keep_blank_values=True)]


def body_key_names(body: object) -> list[str]:
    """Every object key in a JSON request body, at any depth (iterative:
    the body is at most 16 KiB but may nest deeply)."""
    names: list[str] = []
    stack = [body]
    while stack:
        value = stack.pop()
        if isinstance(value, dict):
            names.extend(str(key) for key in value)
            stack.extend(value.values())
        elif isinstance(value, list):
            stack.extend(value)
    return names


class ApiRequest(BaseModel):
    """One HTTP call template, relative to the connection's base URL.
    '{id}' in path/query/body is replaced by the record or attachment id
    (URL-encoded in path and query; in the body only strings exactly equal
    to '{id}' are replaced)."""

    method: Literal['GET', 'POST'] = 'GET'
    path: RelPath
    query: dict[str, str] = Field(default_factory=dict)
    # JSON body for POST.
    body: dict | list | None = None
    # Extra non-secret headers.
    headers: dict[str, str] = Field(default_factory=dict)

    @field_validator('query')
    @classmethod
    def _check_query(cls, value: dict[str, str]) -> dict[str, str]:
        if len(value) > 30:
            raise ValueError('at most 30 query parameters')
        for key, item in value.items():
            if not 1 <= len(key) <= 100:
                raise ValueError('query parameter names must be 1-100 characters')
            if len(item) > 1000:
                raise ValueError(f'query parameter {key!r} is longer than 1000 characters')
        return value

    @field_validator('headers')
    @classmethod
    def _check_headers(cls, value: dict[str, str]) -> dict[str, str]:
        if len(value) > 10:
            raise ValueError('at most 10 extra headers')
        for name, item in value.items():
            if not _HEADER_NAME_RE.match(name):
                raise ValueError(f'invalid header name {name!r}')
            if name.lower() in _DENIED_HEADERS:
                raise ValueError(f'header {name!r} cannot be set here')
            if len(item) > 1000 or _CRLF_RE.search(item):
                raise ValueError(f'invalid value for header {name!r}')
        return value

    @model_validator(mode='after')
    def _check_body(self) -> 'ApiRequest':
        if self.body is not None:
            if self.method == 'GET':
                raise ValueError('a GET request cannot have a body')
            if len(json.dumps(self.body, separators=(',', ':'))) > _MAX_BODY_BYTES:
                raise ValueError('request body is larger than 16 KiB')
        return self


def _check_param_name(value: str) -> str:
    if not 1 <= len(value) <= 100 or _CONTROL_OR_SPACE_RE.search(value):
        raise ValueError('parameter names must be 1-100 characters without whitespace')
    return value


ParamName = Annotated[str, AfterValidator(_check_param_name)]


class ApiPagination(BaseModel):
    """How the list endpoint pages. Stop rules: offset -- empty page,
    offset >= total (when total_path is set), a page repeating the previous
    page's ids, or a new id beyond the item cap (the offset advances by the
    number of items received); page -- empty or repeated page; cursor --
    missing/empty/repeated cursor, empty or repeated page; next_url --
    missing link, empty or repeated page. There is no short-page rule (APIs
    clamp page sizes). `location='body'` needs a POST list request."""

    type: Literal['none', 'offset', 'page', 'cursor', 'next_url'] = 'none'
    # Where the paging parameters go; 'body' sets a dotted key in the JSON
    # body object, creating nested objects as needed.
    location: Literal['query', 'body'] = 'query'
    offset_param: ParamName = 'offset'
    page_param: ParamName = 'page'
    first_page: int = Field(1, ge=0, le=1)
    # Sent for offset/page/cursor when set.
    size_param: ParamName | None = 'limit'
    page_size: int = Field(50, ge=1, le=1000)
    total_path: JsonPath | None = None
    cursor_param: ParamName = 'cursor'
    cursor_path: JsonPath | None = None
    # 'body': next_url_path in the JSON response; 'link_header': the RFC 8288
    # `Link: <...>; rel="next"` response header. A relative next URL is
    # resolved against the request URL and must stay on the connection's
    # origin.
    next_url_source: Literal['body', 'link_header'] = 'body'
    next_url_path: JsonPath | None = None

    @model_validator(mode='after')
    def _check_type_fields(self) -> 'ApiPagination':
        if self.type == 'cursor' and not self.cursor_path:
            raise ValueError("cursor pagination needs cursor_path")
        if self.type == 'next_url' and self.next_url_source == 'body' and not self.next_url_path:
            raise ValueError("next_url pagination from the body needs next_url_path")
        return self


class ApiListConfig(BaseModel):
    request: ApiRequest
    pagination: ApiPagination = Field(default_factory=ApiPagination)
    # Must evaluate to the list of records (a list value is flattened).
    items_path: JsonPath = '$'
    # Relative to an item; stringified. Items without an id are skipped.
    id_path: JsonPath = 'id'
    title_path: JsonPath | None = 'title'
    # e.g. lastModified: enables the refresh fast-skip (no detail call for
    # a record whose list version is unchanged). Only for APIs whose list
    # version moves on EVERY change that should re-import a record.
    version_path: JsonPath | None = None

    @model_validator(mode='after')
    def _check_body_pagination(self) -> 'ApiListConfig':
        if self.pagination.location == 'body' and self.request.method == 'GET':
            raise ValueError("pagination.location 'body' needs a POST list request (a GET request cannot have a body)")
        return self


class ApiDetailConfig(BaseModel):
    # One call per record; path/query/body use '{id}'.
    request: ApiRequest
    # Detail responses with one of these statuses mark the record as
    # unavailable (skipped, not failed).
    skip_statuses: List[int] = Field(default_factory=lambda: [404, 410], max_length=10)

    @field_validator('skip_statuses')
    @classmethod
    def _check_statuses(cls, value: list[int]) -> list[int]:
        if any(not 400 <= status_code <= 599 for status_code in value):
            raise ValueError('skip_statuses must be HTTP error statuses (400-599)')
        return value


class ApiMetadataField(BaseModel):
    key: str = Field(pattern=r'^[a-z][a-z0-9_]{0,39}$')
    path: JsonPath


class ApiItemFilter(BaseModel):
    path: JsonPath
    # The item is kept if str(first(item, path)) is one of these.
    values: List[str] = Field(min_length=1, max_length=20)


class ApiAttachmentLookup(BaseModel):
    """Per-record lookup call listing attachments, e.g. sabio's
    GET /relation/textelement/{fragmentId}: one call per id found at
    ids_path in the record."""

    ids_path: JsonPath
    request: ApiRequest
    items_path: JsonPath
    # ANDed.
    filters: List[ApiItemFilter] = Field(default_factory=list, max_length=10)
    max_requests: int = Field(20, ge=1, le=50)


class ApiAttachmentsConfig(BaseModel):
    enabled: bool = False
    # Attachment objects inside the record, e.g. 'attachments[*]'.
    items_path: JsonPath | None = None
    # Relative to an attachment item (from items_path or the lookup).
    id_path: JsonPath = 'id'
    filename_path: JsonPath | None = None
    media_type_path: JsonPath | None = None
    size_path: JsonPath | None = None
    # A direct download URL carried by the item.
    url_path: JsonPath | None = None
    # Ids referenced in the content HTML, e.g. 'data-sabio-file-id'.
    html_attribute: str | None = Field(default=None, pattern=r'^[a-z][a-z0-9-]{0,63}$')
    lookup: ApiAttachmentLookup | None = None
    # Per-id metadata call, used when an attachment has no filename yet.
    metadata: ApiRequest | None = None
    metadata_filename_path: JsonPath | None = None
    metadata_media_type_path: JsonPath | None = None
    metadata_size_path: JsonPath | None = None
    # Per-id download call. With download_url_path the call returns JSON and
    # the file is then fetched with GET from that URL (two-step token flow);
    # otherwise the call's body IS the file.
    download: ApiRequest | None = None
    download_url_path: JsonPath | None = None
    # How a download URL starting with '/' (from url_path or
    # download_url_path) is resolved: 'base_url' appends it to the
    # connection's base URL (Serviceware Knowledge's relativeUrl), 'origin'
    # resolves it against the host root (RFC 3986). Paths without a leading
    # '/' are always resolved against the base URL.
    download_url_base: Literal['base_url', 'origin'] = 'base_url'
    max_per_record: int = Field(50, ge=1, le=200)

    @model_validator(mode='after')
    def _check_sources(self) -> 'ApiAttachmentsConfig':
        if self.enabled:
            if not (self.items_path or self.html_attribute or self.lookup):
                raise ValueError('attachments need items_path, html_attribute or lookup')
            if not (self.url_path or self.download):
                raise ValueError('attachments need a download method (url_path or download)')
        return self


def _canonical_link_check(value: str) -> str:
    probe = value.replace('{base_url}', 'https://base.invalid').replace('{id}', '1')
    parts = urlsplit(probe)
    if parts.scheme not in ('http', 'https') or not parts.hostname:
        raise ValueError("link_template must produce an http(s) URL (placeholders: '{id}', '{base_url}')")
    if _CONTROL_OR_SPACE_RE.search(value):
        raise ValueError('link_template must not contain whitespace or control characters')
    return value


# Frontmatter keys an API metadata mapping must not overwrite: every
# property of contracts/frontmatter.schema.json (kept in sync by
# tests/test_api_source_client.py when the schema file is present -- the
# container does not ship contracts/) plus the keys the importer itself
# writes.
RESERVED_FRONTMATTER_KEYS = frozenset({
    'api_source', 'children_titles', 'collection', 'collection_name', 'confluence_page_id', 'confluence_path',
    'confluence_version', 'content_hash', 'content_sha256', 'department', 'depth', 'document_version', 'email',
    'engine', 'external_id', 'external_version', 'fetched_at', 'import_run', 'imported_at', 'is_navigation',
    'job_id', 'legal_status', 'mode', 'original_filename', 'pages', 'parent_title', 'previous_job_id',
    'processed_at', 'profile', 'profile_id', 'review_due', 'site', 'source', 'source_kind', 'source_url', 'space',
    'tags', 'team', 'title', 'uploaded_at', 'uploaded_by', 'used_fallback',
})


class ApiEndpointConfig(BaseModel):
    """options.api: which records to import and how to map them."""

    # Informational, e.g. 'serviceware_knowledge'.
    preset: str | None = Field(default=None, max_length=64)
    list: ApiListConfig
    # Required: the worker re-creates its client per chunk, so a record must
    # be re-fetchable by id.
    detail: ApiDetailConfig
    # Root of the record inside the detail response.
    record_path: JsonPath = '$'
    # Relative to the record; falls back to the list title, then the id.
    title_path: JsonPath | None = 'title'
    # Values joined with a blank line.
    content_paths: List[JsonPath] = Field(min_length=1, max_length=10)
    content_format: Literal['html', 'markdown', 'text'] = 'html'
    # Record-level updated value: frontmatter external_version and, without
    # list.version_path, the change-detection version.
    updated_path: JsonPath | None = None
    # Values become job tags (strings, deduped, at most 30, each <= 64 chars).
    tags_path: JsonPath | None = None
    metadata: List[ApiMetadataField] = Field(default_factory=list, max_length=40)
    # Human-facing URL of a record (becomes source_url); '{id}', '{base_url}'.
    link_template: str | None = Field(default=None, max_length=1024)
    # Envelope check on the WHOLE response (not the record): a present
    # value of false is an error.
    success_path: JsonPath | None = None
    attachments: ApiAttachmentsConfig = Field(default_factory=ApiAttachmentsConfig)
    # Clamped to settings.import_api_max_items.
    max_items: int | None = Field(default=None, ge=1)

    @field_validator('link_template')
    @classmethod
    def _check_link_template(cls, value: str | None) -> str | None:
        return _canonical_link_check(value) if value else None

    @field_validator('metadata')
    @classmethod
    def _check_metadata_keys(cls, value: list[ApiMetadataField]) -> list[ApiMetadataField]:
        seen: set[str] = set()
        for field in value:
            if field.key in RESERVED_FRONTMATTER_KEYS:
                raise ValueError(f'metadata key {field.key!r} is reserved')
            if field.key in seen:
                raise ValueError(f'metadata key {field.key!r} is used twice')
            seen.add(field.key)
        return value

    def requests(self) -> List[tuple[str, ApiRequest]]:
        """Every request template of the configuration, labelled."""
        found = [('list', self.list.request), ('detail', self.detail.request)]
        if self.attachments.metadata is not None:
            found.append(('attachments.metadata', self.attachments.metadata))
        if self.attachments.download is not None:
            found.append(('attachments.download', self.attachments.download))
        if self.attachments.lookup is not None:
            found.append(('attachments.lookup', self.attachments.lookup.request))
        return found

    @model_validator(mode='after')
    def _refuse_secret_names(self) -> 'ApiEndpointConfig':
        for label, request in self.requests():
            names = [
                *request.headers, *request.query, *rel_path_query_names(request.path),
                *body_key_names(request.body),
            ]
            for name in names:
                if looks_like_secret_name(name):
                    raise ValueError(
                        f'{label}: {name!r} looks like a secret; credentials belong in the connection, '
                        'not in the import configuration'
                    )
        return self


def _check_auth_name(value: str) -> str:
    if not re.match(r'^[A-Za-z0-9_.-]{1,64}$', value):
        raise ValueError('names must be 1-64 characters of A-Z, a-z, 0-9, "_", "." or "-"')
    return value


def _check_prefix(value: str) -> str:
    if len(value) > 32 or _CRLF_RE.search(value) or re.search(r'[\x00-\x1f\x7f]', value):
        raise ValueError('prefix must be at most 32 characters without control characters')
    return value


AuthName = Annotated[str, AfterValidator(_check_auth_name)]
AuthPrefix = Annotated[str, AfterValidator(_check_prefix)]


class ApiKeyAuthConfig(BaseModel):
    location: Literal['header', 'query'] = 'header'
    # Header name or query parameter.
    name: AuthName = 'X-API-Key'
    # e.g. 'Token '.
    prefix: AuthPrefix = ''


class TokenLoginAuthConfig(BaseModel):
    """username/password -> session token (e.g. sabio). Strings exactly
    '{username}' / '{password}' in the login body and query are replaced at
    run time; the token is sent in header_name on every further call."""

    request: ApiRequest
    token_path: JsonPath
    header_name: AuthName = 'Authorization'
    header_prefix: AuthPrefix = ''


class OAuth2ClientConfig(BaseModel):
    """OAuth 2.0 client-credentials grant; client id = auth_username, client
    secret = the credential (sent as HTTP Basic, RFC 6749 2.3.1)."""

    token_url: str = Field(max_length=1024)
    scope: str | None = Field(default=None, max_length=512)

    @field_validator('token_url')
    @classmethod
    def _check_token_url(cls, value: str) -> str:
        value = value.strip()
        try:
            parts = urlsplit(value)
            parts.port  # noqa: B018 - raises on a malformed port
        except ValueError:
            raise ValueError('token_url is not a valid URL') from None
        if parts.scheme != 'https' or not parts.hostname:
            raise ValueError('token_url must be an https URL')
        if parts.username or parts.password or parts.fragment:
            raise ValueError('token_url must not contain credentials or a fragment')
        if _CONTROL_OR_SPACE_RE.search(value):
            raise ValueError('token_url must not contain whitespace or control characters')
        return value

    @field_validator('scope')
    @classmethod
    def _check_scope(cls, value: str | None) -> str | None:
        if value is not None and re.search(r'[\x00-\x1f\x7f]', value):
            raise ValueError('scope must not contain control characters')
        return value or None


_LOGIN_PLACEHOLDERS = frozenset({'{username}', '{password}'})


def _secret_request_names(request: ApiRequest, placeholders: frozenset[str]) -> list[str]:
    """Header, query and JSON body key names of `request` that look like a
    secret. A query or body entry whose value is exactly one of
    `placeholders` is a slot filled at run time, not credential material."""
    names = [*request.headers, *rel_path_query_names(request.path)]
    names.extend(key for key, value in request.query.items() if value not in placeholders)
    stack = [request.body]
    while stack:
        value = stack.pop()
        if isinstance(value, dict):
            for key, item in value.items():
                if not (isinstance(item, str) and item in placeholders):
                    names.append(str(key))
                stack.append(item)
        elif isinstance(value, list):
            stack.extend(value)
    return [name for name in names if looks_like_secret_name(name)]


class ApiConnectionConfig(BaseModel):
    """ImportSource.api_config: non-secret connection details."""

    preset: str | None = Field(default=None, max_length=64)
    # Required iff auth_type == 'api_key' / 'token_login' / 'oauth2_client'.
    api_key: ApiKeyAuthConfig | None = None
    token_login: TokenLoginAuthConfig | None = None
    oauth2: OAuth2ClientConfig | None = None
    # Used by /test; default GET of the base URL.
    test_request: ApiRequest | None = None

    @model_validator(mode='after')
    def _refuse_secret_names(self) -> 'ApiConnectionConfig':
        # api_config is stored and returned in plain text: credential
        # material belongs in the encrypted credential only. The login
        # request may name the slots its '{username}'/'{password}'
        # placeholders are substituted into (query and body only).
        checks = []
        if self.test_request is not None:
            checks.append(('test_request', self.test_request, frozenset()))
        if self.token_login is not None:
            checks.append(('token_login.request', self.token_login.request, _LOGIN_PLACEHOLDERS))
        for label, request, placeholders in checks:
            for name in _secret_request_names(request, placeholders):
                raise ValueError(
                    f'{label}: {name!r} looks like a secret; credentials belong in the connection\'s '
                    'credential, not in api_config'
                )
        return self


class ApiPreviewRequest(BaseModel):
    api: ApiEndpointConfig


class ApiPreviewAttachment(BaseModel):
    id: str
    filename: str = ''
    media_type: str = ''


class ApiPreviewSample(BaseModel):
    id: str
    title: str = ''
    version: str | None = None
    source_url: str | None = None
    # The converted markdown (frontmatter included), first 4000 characters.
    markdown: str = ''
    metadata: dict[str, Any] = Field(default_factory=dict)
    tags: List[str] = Field(default_factory=list)
    attachments: List[ApiPreviewAttachment] = Field(default_factory=list)
    error: str | None = None


class ApiPreviewResponse(BaseModel):
    ok: bool
    detail: str | None = None
    total: int | None = None
    items_on_first_page: int = 0
    samples: List[ApiPreviewSample] = Field(default_factory=list)


class ApiPresetResponse(BaseModel):
    id: str
    label: str
    description: str = ''
    docs_url: str | None = None
    base_url_hint: str = ''
    auth_types: List[ImportAuthType]
    default_auth_type: ImportAuthType
    connection: ApiConnectionConfig
    endpoint: ApiEndpointConfig


class ApiPresetListResponse(BaseModel):
    items: List[ApiPresetResponse]


# --- Sources ------------------------------------------------------------------

ImportSourceKind = Literal['confluence', 'website', 'api']


class ImportSourceCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    # 'confluence' (default), 'website' (generic website / intranet) or
    # 'api' (REST/JSON records).
    kind: ImportSourceKind = 'confluence'
    base_url: str = Field(min_length=1, max_length=1024)
    # Must match the kind (models.IMPORT_AUTH_TYPES_BY_KIND); 'none' is the
    # only type without a credential.
    auth_type: ImportAuthType
    # Email for cloud_basic, username for http_basic / token_login, client
    # id for oauth2_client; ignored otherwise.
    auth_username: str = Field(default='', max_length=320)
    # Write-only: no response schema in this module has a credential field.
    # Empty only for auth_type 'none'.
    credential: str = Field(default='', max_length=4096)
    # Website and API sources: release an intranet (private-address) host
    # for this connection. Admin-only; anyone else gets a 403.
    allow_private_target: bool = False
    # API sources only (required there, refused otherwise).
    api_config: ApiConnectionConfig | None = None


class ImportSourceUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    base_url: str | None = Field(default=None, min_length=1, max_length=1024)
    auth_type: ImportAuthType | None = None
    auth_username: str | None = Field(default=None, max_length=320)
    # Write-only update: omitted or empty keeps the stored credential.
    credential: str | None = Field(default=None, max_length=4096)
    allow_private_target: bool | None = None
    # API sources only: replaces the stored connection details.
    api_config: ApiConnectionConfig | None = None


class ImportSourceResponse(BaseModel):
    id: str
    name: str
    kind: str = 'confluence'
    base_url: str
    server_kind: str = ''
    auth_type: ImportAuthType
    auth_username: str = ''
    allow_private_target: bool = False
    # Never the credential itself -- just whether one is on file.
    has_credential: bool = True
    last_validated_at: datetime | None = None
    created_at: datetime
    # Derived: number of configured imports (ImportSync) on this source.
    sync_count: int = 0
    # API sources: the stored ApiConnectionConfig (non-secret by contract).
    api_config: dict | None = None

    model_config = {'from_attributes': True}


class ImportSourceListResponse(BaseModel):
    items: list[ImportSourceResponse]


class ImportSourceTestResponse(BaseModel):
    ok: bool
    detail: str | None = None
    server_kind: str | None = None
    # Machine-readable failure reason the portal localizes; `detail` stays
    # the English/technical text for logs and API clients.
    # 'private_target_blocked': the host (or a redirect target) resolves to a
    # non-public address that is neither released on the connection nor in
    # IMPORT_PRIVATE_HOST_ALLOWLIST (app/services/safe_fetch.py).
    code: Literal['private_target_blocked'] | None = None


# --- Runs ---------------------------------------------------------------------

class ImportRunScope(BaseModel):
    # 'space' / 'page' for Confluence sources, 'url' (a start page) for
    # website sources, 'api' for API sources.
    type: Literal['space', 'page', 'url', 'api']
    # Space key, numeric page id, or a pasted Confluence page URL (the server
    # extracts the pageId before persisting, so this may exceed the stored
    # scope_value's 512 chars). For 'api' any label (e.g. "POST /text/search");
    # the server always derives the stored value from options.api.list.request.
    value: str = Field(min_length=1, max_length=2048)


class ImportRunOptions(BaseModel):
    # Collection assignment is selected by id only; slug and display name are
    # resolved server-side and stored as authoritative snapshots.
    collection_id: str | None = Field(default=None, min_length=1, exclude_if=lambda value: value is None)
    # None = server default; the server clamps to import_max_pages /
    # import_max_depth regardless of the requested value.
    max_pages: int | None = Field(default=None, ge=1)
    max_depth: int | None = Field(default=None, ge=0)
    include_attachments: bool = True
    ocr_attachments: bool = False
    ocr_profile_id: str | None = None
    folder: str = ''
    subfolder: str = ''
    tags: list[str] = Field(default_factory=list)
    email: str = ''
    # When set, each imported page's job additionally gets its Confluence
    # ancestor titles (PageContext.ancestor_titles / convert_page's
    # path_titles) attached as tags, on top of `tags` above -- see
    # app/workers/import_tasks.py's _job_tags.
    path_tags: bool = False
    # Release every finished document of a run without a manual review
    # (app/workers/publication_tasks.py's auto_release_import_jobs).
    auto_release: bool = False
    # Delivery target for this run's 'import_run.finished' event; None = no
    # webhook. Validated against the caller's own enabled connections at
    # create time (app/api/import_routes.py's create_import_run) -- see
    # app/workers/webhook_tasks.py's stage_run_event for the consumer.
    webhook_connection_id: str | None = None
    # --- Website sources only (ignored for Confluence) ---
    # 'page' = the start page only, 'prefix' = pages under the start page's
    # directory, 'host' = every page on the host (see app/services/website.py).
    crawl_scope: Literal['page', 'prefix', 'host'] = 'prefix'
    # Extract the 'Rechtsstand' line of legal texts into frontmatter.
    legal_source: bool = False
    # The source-catalog entry this import was created from, if any.
    catalog_entry_id: str | None = None
    # --- API sources only (required there, refused otherwise) ---
    # Omitted from responses when unset, like collection_id.
    api: ApiEndpointConfig | None = Field(default=None, exclude_if=lambda value: value is None)


class ImportSyncSchedule(BaseModel):
    """Auto-sync of an import configuration. interval_seconds is
    server-clamped to >= settings.confluence_refresh_min_interval_seconds."""

    enabled: bool = False
    interval_seconds: int | None = Field(default=None, ge=1)


class ImportRunCreateRequest(BaseModel):
    source_id: str = Field(min_length=1)
    scope: ImportRunScope
    options: ImportRunOptions = Field(default_factory=ImportRunOptions)
    # Every run belongs to the import configuration of its (source, scope,
    # space); created on first use. Given here, it also sets that
    # configuration's schedule; omitted, an existing schedule is kept.
    sync: ImportSyncSchedule | None = None


class ImportRunOwner(BaseModel):
    id: str
    username: str

    model_config = {'from_attributes': True}


class ImportRunResponse(BaseModel):
    id: str
    sync_id: str | None = None
    kind: str
    status: ImportRunStatus
    scope_type: str
    scope_value: str
    root_page_title: str = ''
    can_sync: bool = False
    can_edit: bool = False
    missing_page_count: int = 0
    pages_discovered: int = 0
    pages_imported: int = 0
    pages_failed: int = 0
    attachments_saved: int = 0
    artifact_bytes: int = 0
    content_bytes: int = 0
    created_at: datetime
    # Refreshed at least once per imported page by the worker -- doubles as
    # the staleness heartbeat the frontend/API read.
    updated_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    owner: ImportRunOwner | None = None

    model_config = {'from_attributes': True}


class ImportRunListResponse(BaseModel):
    items: list[ImportRunResponse]
    total: int


class ImportRunError(BaseModel):
    page_id: str
    title: str = ''
    error: str


class ImportRunJobSummary(BaseModel):
    id: str
    # From Job.original_filename.
    title: str
    status: JobStatus


class ImportRunDetailResponse(ImportRunResponse):
    missing_pages: list[dict] = Field(default_factory=list)
    can_remove_missing: bool = False
    # Needed to prefill the "edit & run again" wizard; the source may since
    # have been deleted (source_id goes NULL on delete, runs keep history).
    source_id: str | None = None
    # The persisted options snapshot (see ImportRun.options). Extra keys
    # written by other run kinds -- e.g. is_refresh on auto-refresh runs --
    # are ignored by ImportRunOptions.model_validate (Pydantic's default
    # extra='ignore' for dict input).
    options: ImportRunOptions = Field(default_factory=ImportRunOptions)
    current_page_title: str = ''
    error_message: str | None = None
    cancel_requested: bool = False
    errors: list[ImportRunError] = Field(default_factory=list)
    jobs: list[ImportRunJobSummary] = Field(default_factory=list)
    # SH-04: lets a FINISHED run that still has unprocessed attachment-OCR
    # children (backstop send failed / startup recovery hasn't caught up
    # yet) be told apart from one that is genuinely all done.
    pending_attachment_jobs: int = 0


# --- Import configurations (syncs) ------------------------------------------------

class ImportSyncLastRun(BaseModel):
    """The configuration's most recent run of any status."""

    id: str
    status: ImportRunStatus
    is_refresh: bool = False
    created_at: datetime
    finished_at: datetime | None = None
    pages_imported: int = 0
    pages_failed: int = 0


class ImportSyncResponse(BaseModel):
    id: str
    source_id: str
    source_name: str = ''
    # The connection's kind: 'confluence' | 'website' | 'api'.
    source_kind: str = 'confluence'
    scope_type: str
    scope_value: str
    root_page_title: str = ''
    collection_id: str | None = None
    collection_name: str | None = None
    options: ImportRunOptions = Field(default_factory=ImportRunOptions)
    enabled: bool = False
    interval_seconds: int | None = None
    last_success_at: datetime | None = None
    last_error: str | None = None
    next_refresh_at: datetime | None = None
    last_run: ImportSyncLastRun | None = None
    created_at: datetime


class ImportSyncListResponse(BaseModel):
    items: list[ImportSyncResponse]


class ImportSyncUpdateRequest(BaseModel):
    enabled: bool | None = None
    interval_seconds: int | None = Field(default=None, ge=1)
    # Replaces the stored options. Scope and knowledge space are fixed for
    # a configuration; options.collection_id must be omitted or unchanged.
    options: ImportRunOptions | None = None


class ImportRunCancelResponse(BaseModel):
    id: str
    status: ImportRunStatus
    cancel_requested: bool = False


class ImportWithdrawalRequest(BaseModel):
    confirm: bool = False


class ImportRunDeleteResponse(BaseModel):
    id: str
    deleted_jobs: int = 0


# --- Job artifacts ------------------------------------------------------------

class JobArtifactResponse(BaseModel):
    id: str
    kind: str
    filename: str
    content_type: str
    size_bytes: int

    model_config = {'from_attributes': True}


class JobArtifactListResponse(BaseModel):
    items: list[JobArtifactResponse]
