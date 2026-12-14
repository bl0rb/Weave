"""Request budgets: app/main.py's BodySizeLimitMiddleware refuses
oversized bodies with 413 before FastAPI reads them -- and so before any
auth dependency runs -- and the request schemas bound free text and lists.
"""

import asyncio

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.core.config import settings
from app.main import SecurityHeadersMiddleware, app, body_limit_for_path
from app.schemas.auth import AdminUserCreateRequest, AdminUserUpdateRequest, LoginRequest
from app.schemas.jobs import (
    MAX_LIST_ITEMS,
    MAX_MARKDOWN_CHARS,
    CollectionCreateRequest,
    CollectionUpdateRequest,
    JobSaveRequest,
)
from app.schemas.portal import PortalEditRequest
from app.schemas.technical_identities import TechnicalIdentityCreateRequest, TechnicalIdentityUpdateRequest
from tests.conftest import BROWSER_HEADERS

MIB = 1024 * 1024
SHA = '0' * 64


def _call(path: str, headers: list[tuple[bytes, bytes]], chunks: list[bytes]) -> tuple[int, int]:
    """Drive the real app over ASGI: (response status, body bytes the app
    pulled from the client)."""
    messages = [
        {'type': 'http.request', 'body': chunk, 'more_body': index < len(chunks) - 1}
        for index, chunk in enumerate(chunks)
    ]
    pulled = 0
    sent: list[dict] = []

    async def receive() -> dict:
        nonlocal pulled
        if not messages:
            return {'type': 'http.disconnect'}
        message = messages.pop(0)
        pulled += len(message['body'])
        return message

    async def send(message: dict) -> None:
        sent.append(message)

    scope = {
        'type': 'http', 'asgi': {'version': '3.0'}, 'http_version': '1.1', 'method': 'POST',
        'scheme': 'http', 'path': path, 'raw_path': path.encode(), 'root_path': '', 'query_string': b'',
        'headers': [(b'host', b'testserver'), (b'content-type', b'application/json'), *headers],
        'client': ('127.0.0.1', 1234), 'server': ('testserver', 80),
    }
    asyncio.run(app(scope, receive, send))
    return sent[0]['status'], pulled


@pytest.mark.parametrize('path', ['/api/v1/auth/login', '/api/v1/jobs/some-job/save', '/api/v1/collections'])
def test_declared_50_mib_body_is_413_without_reading_it(path):
    status, pulled = _call(path, [(b'content-length', str(50 * MIB).encode())], [b'x' * MIB] * 50)
    assert status == 413
    assert pulled == 0


def test_chunked_50_mib_body_is_cut_off_after_the_limit():
    status, pulled = _call('/api/v1/auth/login', [], [b'x' * MIB] * 50)
    assert status == 413
    assert pulled <= body_limit_for_path('/api/v1/auth/login') + MIB


def test_chunked_body_over_the_limit_is_413_through_the_test_client():
    def chunks():
        for _ in range(11):
            yield b'x' * MIB

    response = TestClient(app, headers=BROWSER_HEADERS).post(
        '/api/v1/auth/login', content=chunks(), headers={'content-type': 'application/json'}
    )
    assert 'content-length' not in response.request.headers
    assert response.status_code == 413
    assert response.json() == {'detail': 'Request body too large'}


def test_upload_routes_get_the_upload_limit_and_json_routes_ten_mib():
    upload = settings.max_upload_bytes + MIB
    assert body_limit_for_path('/api/v1/upload') == upload
    assert body_limit_for_path('/api/v1/collections/abc-123/upload') == upload
    assert body_limit_for_path('/api/v1/admin/backup/imports') == settings.backup_max_upload_bytes + MIB
    # Starting a benchmark test run carries up to MAX_UPLOADS own files.
    test_runs = '/api/v1/admin/benchmark/test-runs'
    assert body_limit_for_path(f'{test_runs}/runs') == 5 * settings.max_upload_bytes + MIB
    json_paths = (
        '/api/v1/collections', '/api/v1/collections/a/b/upload', '/api/v1/uploads', '/api/v1/admin/backup/s3/imports',
        f'{test_runs}/settings', f'{test_runs}/preflight', f'{test_runs}/runs/abc/cancel', f'{test_runs}/runs/',
    )
    for path in json_paths:
        assert body_limit_for_path(path) == 10 * MIB
    # A maximal markdown save fits: at most 4 bytes per character as UTF-8.
    assert 4 * MAX_MARKDOWN_CHARS + 1024 < 10 * MIB


def test_upload_over_the_json_limit_still_reaches_the_route():
    status, _ = _call('/api/v1/upload', [(b'content-length', str(11 * MIB).encode())], [b'x' * MIB] * 11)
    assert status != 413
    too_large = str(settings.max_upload_bytes + 2 * MIB).encode()
    status, pulled = _call('/api/v1/upload', [(b'content-length', too_large)], [b''])
    assert status == 413 and pulled == 0


def test_markdown_saves_are_bounded():
    for model, extra in ((JobSaveRequest, {}), (PortalEditRequest, {'markdown_sha256': SHA})):
        assert model(markdown='x' * MAX_MARKDOWN_CHARS, **extra)
        with pytest.raises(ValidationError):
            model(markdown='x' * (MAX_MARKDOWN_CHARS + 1), **extra)


def test_login_fields_are_bounded():
    assert LoginRequest(identifier='a' * 320, password='p' * 1024)
    with pytest.raises(ValidationError):
        LoginRequest(identifier='a' * 321, password='p')
    with pytest.raises(ValidationError):
        LoginRequest(identifier='a', password='p' * 1025)


def test_grant_team_and_collection_lists_are_bounded():
    too_many = MAX_LIST_ITEMS + 1
    grants = [{'user_id': f'u{i}', 'role': 'reader'} for i in range(too_many)]
    with pytest.raises(ValidationError):
        CollectionCreateRequest(grants=grants)
    with pytest.raises(ValidationError):
        CollectionUpdateRequest(grants=grants)
    for model in (AdminUserCreateRequest, AdminUserUpdateRequest):
        base = {'username': 'u', 'email': 'u@example.org'} if model is AdminUserCreateRequest else {}
        with pytest.raises(ValidationError):
            model(**base, team_ids=[f't{i}' for i in range(too_many)])
        with pytest.raises(ValidationError):
            model(**base, team_roles={f't{i}': 'member' for i in range(too_many)})
    with pytest.raises(ValidationError):
        TechnicalIdentityCreateRequest(name='n', allowed_collections=[f'c{i}' for i in range(too_many)])
    with pytest.raises(ValidationError):
        TechnicalIdentityUpdateRequest(allowed_collections=[f'c{i}' for i in range(too_many)])
    with pytest.raises(ValidationError):
        TechnicalIdentityUpdateRequest(description='d' * 2001)
    assert CollectionCreateRequest(grants=grants[:MAX_LIST_ITEMS])


# --- default security headers ---------------------------------------------

SECURITY_HEADERS = {'x-content-type-options': 'nosniff', 'referrer-policy': 'no-referrer', 'x-frame-options': 'DENY'}


@pytest.mark.parametrize('path', ['/api/v1/health', '/api/v1/no-such-route'])
def test_every_response_carries_the_default_security_headers(path: str) -> None:
    response = TestClient(app).get(path)

    for name, value in SECURITY_HEADERS.items():
        assert response.headers[name] == value, name


def test_security_headers_never_override_a_header_the_route_set() -> None:
    from starlette.responses import PlainTextResponse

    inner = PlainTextResponse('x', headers={'Referrer-Policy': 'same-origin'})
    response = TestClient(SecurityHeadersMiddleware(inner)).get('/')

    assert response.headers.get_list('referrer-policy') == ['same-origin']
    assert response.headers['x-content-type-options'] == 'nosniff'
    assert response.headers['x-frame-options'] == 'DENY'
