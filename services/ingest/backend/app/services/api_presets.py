"""Presets for API sources (kind 'api'): pure data, served by
GET /api/v1/import/api-presets and consumed by the frontend's setup dialog
and endpoint editor. A preset is nothing but a default ApiConnectionConfig
plus a default ApiEndpointConfig (app/schemas/import_.py) -- there are no
vendor code paths; everything a preset does, a hand-written configuration
can do too. tests/test_api_source_import_api.py validates every preset
against the schemas.
"""

from __future__ import annotations

import copy

# Serviceware Knowledge (sabio) REST API -- facts from the vendor's
# knowledge-api-client-examples repository:
# - base URL https://<host>/sabio-web/services, JSON envelope
#   {success, status, data: {result, total, ...}};
# - auth: long-lived API key in the 'sabio-auth-token' header (recommended),
#   a session token from POST /authentication/credentials, or a Keycloak
#   bearer token;
# - enumeration: POST /text/search with start/limit (limit max 100);
# - detail: GET /text/{id} (mode=view returns the approved version; 403/404
#   for texts without one);
# - files: ids referenced in the content as data-sabio-file-id, attached
#   files via GET /relation/textelement/{fragmentId}?baseOnly=true, metadata
#   via GET /fm/{id}, download via a single-use token
#   (POST /fm/resource/{id} -> data.result.relativeUrl on the same host).
#
# To verify against a live instance: whether every id the relation lookup
# yields is a File Management id usable with /fm/{id} (the vendor guides say
# so for data-sabio-file-id and relation targets). A failed metadata call
# skips that attachment with a recorded error; the record itself is
# imported anyway.
#
# Change detection deliberately uses the record hash over content, title,
# tags and mapped metadata (no list version, no updated_path): approvals and
# tag or tree changes do not move lastModified,
# so a lastModified-based fast-skip would keep stale approved content.
_SABIO_ENDPOINT: dict = {
    'preset': 'serviceware_knowledge',
    'list': {
        'request': {
            'method': 'POST',
            'path': '/text/search',
            'body': {
                'query': '*',
                'fields': ['id', 'title', 'lastModified'],
                'sort': [{'property': 'id', 'direction': 'ASC'}],
                'useDictionary': False,
            },
        },
        'pagination': {
            'type': 'offset',
            'location': 'body',
            'offset_param': 'start',
            'size_param': 'limit',
            'page_size': 100,
            'total_path': 'data.total',
        },
        'items_path': 'data.result',
        'id_path': 'id',
        'title_path': 'title',
        'version_path': None,
    },
    'detail': {
        'request': {'method': 'GET', 'path': '/text/{id}', 'query': {'mode': 'view'}},
        # Never-approved texts answer 404 (editors) or 403 (everyone else).
        'skip_statuses': [403, 404, 410],
    },
    'record_path': 'data.result',
    'title_path': 'title',
    'content_paths': ['fragments[*].content'],
    'content_format': 'html',
    'updated_path': None,
    'tags_path': 'fragments[*].tags[*]',
    'metadata': [
        {'key': 'content_views', 'path': 'branches[*].title'},
        {'key': 'language', 'path': 'branches[*].language'},
        {'key': 'tree_path', 'path': 'treePath'},
        {'key': 'valid_from', 'path': 'validFrom'},
        {'key': 'valid_to', 'path': 'validTo'},
        {'key': 'created', 'path': 'created'},
        {'key': 'last_modified', 'path': 'lastModified'},
        {'key': 'author', 'path': 'lastModifiedBy.login'},
    ],
    # The Knowledge UI's article URL pattern is not documented: set by the
    # user (e.g. 'https://<host>/...{id}...').
    'link_template': None,
    # Evaluated against the whole response envelope, not the record.
    'success_path': 'success',
    'attachments': {
        'enabled': True,
        'items_path': None,
        'id_path': 'id',
        'filename_path': None,
        'media_type_path': 'entityDetails.mimeType',
        'size_path': 'entityDetails.size',
        'html_attribute': 'data-sabio-file-id',
        'lookup': {
            'ids_path': 'fragments[*].id',
            'request': {'method': 'GET', 'path': '/relation/textelement/{id}', 'query': {'baseOnly': 'true'}},
            'items_path': 'data.result',
            'filters': [
                {'path': 'entityType', 'values': ['file']},
                {'path': 'relationType', 'values': ['attached']},
            ],
        },
        'metadata': {'method': 'GET', 'path': '/fm/{id}'},
        'metadata_filename_path': 'data.result.filename',
        'metadata_media_type_path': 'data.result.mimeType',
        'metadata_size_path': 'data.result.size',
        'download': {'method': 'POST', 'path': '/fm/resource/{id}', 'query': {'download': 'true', 'preview': 'false'}},
        'download_url_path': 'data.result.relativeUrl',
        'max_per_record': 50,
    },
    'max_items': None,
}

_PRESETS: list[dict] = [
    {
        'id': 'serviceware_knowledge',
        'label': 'Serviceware Knowledge (sabio)',
        'description': (
            'Freigegebene Texte aus Serviceware Knowledge: Inhalt, Tags, Inhaltsansichten, Gültigkeit '
            'und verknüpfte Dateien. Empfohlen ist ein API-Schlüssel mit den Rechten SEARCH_READ, '
            'TEXT_READ und FILE_READ.'
        ),
        'docs_url': 'https://github.com/Serviceware/knowledge-api-client-examples',
        'base_url_hint': 'https://<host>/sabio-web/services',
        'auth_types': ['api_key', 'token_login', 'oauth2_client', 'bearer'],
        'default_auth_type': 'api_key',
        'connection': {
            'preset': 'serviceware_knowledge',
            'api_key': {'location': 'header', 'name': 'sabio-auth-token', 'prefix': ''},
            'token_login': {
                'request': {
                    'method': 'POST',
                    'path': '/authentication/credentials',
                    'body': {'login': '{username}', 'key': '{password}'},
                },
                'token_path': 'data.key',
                'header_name': 'sabio-auth-token',
                'header_prefix': '',
            },
            'oauth2': None,
            'test_request': {
                'method': 'POST',
                'path': '/text/search',
                'body': {'query': '*', 'start': 0, 'limit': 1, 'fields': ['id']},
            },
        },
        'endpoint': _SABIO_ENDPOINT,
    },
    {
        # "Benutzerdefiniert" in the UI: minimal defaults to start from.
        'id': 'generic',
        'label': 'Benutzerdefinierte REST-API',
        'description': 'Beliebige REST/JSON-Schnittstelle: Liste, Detailabruf und Feldzuordnung frei konfigurierbar.',
        'docs_url': None,
        'base_url_hint': 'https://<host>/api',
        'auth_types': ['none', 'api_key', 'bearer', 'http_basic', 'token_login', 'oauth2_client'],
        'default_auth_type': 'api_key',
        'connection': {
            'preset': 'generic',
            'api_key': {'location': 'header', 'name': 'X-API-Key', 'prefix': ''},
            'token_login': None,
            'oauth2': None,
            'test_request': None,
        },
        'endpoint': {
            'preset': 'generic',
            'list': {
                'request': {'method': 'GET', 'path': '/items'},
                'pagination': {'type': 'none'},
                'items_path': '$',
                'id_path': 'id',
                'title_path': 'title',
                'version_path': None,
            },
            'detail': {'request': {'method': 'GET', 'path': '/items/{id}'}},
            'record_path': '$',
            'title_path': 'title',
            'content_paths': ['content'],
            'content_format': 'html',
            'metadata': [],
            'attachments': {'enabled': False},
        },
    },
]


def list_presets() -> list[dict]:
    """Every preset, as deep copies (callers may mutate them freely)."""
    return copy.deepcopy(_PRESETS)


def get_preset(preset_id: str) -> dict | None:
    for preset in _PRESETS:
        if preset['id'] == preset_id:
            return copy.deepcopy(preset)
    return None
