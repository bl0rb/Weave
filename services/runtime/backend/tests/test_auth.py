"""Auth gating for every /internal/* route (require_service_token, see
app/core/auth.py) -- exercised once against GET /internal/bots since the
dependency is applied at the router level (app/api/internal.py) and
therefore behaves identically for every route on it; test_internal_api.py's
own POST /internal/chat tests don't repeat these cases.
"""

import pytest

from app.core.config import settings
from tests.conftest import AUTH_HEADERS, INGEST_HEADERS, client


def test_internal_bots_without_token_is_401():
    resp = client.get('/internal/bots')
    assert resp.status_code == 401


def test_internal_bots_with_malformed_authorization_header_is_401():
    resp = client.get('/internal/bots', headers={'Authorization': 'not-bearer-at-all'})
    assert resp.status_code == 401


def test_internal_bots_with_wrong_token_is_401():
    resp = client.get('/internal/bots', headers={'Authorization': 'Bearer wrong-token'})
    assert resp.status_code == 401


@pytest.mark.parametrize('token', ['t\u00f6k\u00e9n', '\u20ac' * 32, 'wrong-\u4e2d\u6587'])
def test_internal_bots_with_non_ascii_token_is_401_not_500(token):
    # compare_digest raises TypeError on non-ASCII str; _require_bearer
    # compares bytes, so such a bearer is a plain mismatch.
    resp = client.get('/internal/bots', headers={'Authorization': f'Bearer {token}'.encode('utf-8')})
    assert resp.status_code == 401


def test_internal_bots_with_empty_configured_token_is_503(monkeypatch):
    # A misconfigured deployment (RUNTIME_API_TOKEN unset) must refuse every
    # request with 503, even one carrying what *was* a valid token a moment
    # ago -- never fall back to "auth disabled".
    monkeypatch.setattr(settings, 'runtime_api_token', '')
    resp = client.get('/internal/bots', headers=AUTH_HEADERS)
    assert resp.status_code == 503


def test_internal_bots_with_correct_token_succeeds():
    resp = client.get('/internal/bots', headers=AUTH_HEADERS)
    assert resp.status_code == 200


# Weave-Ingest's INGEST_RUNTIME_TOKEN opens GET /internal/bot-configs
# and nothing else; RUNTIME_API_TOKEN (Weave-API) does not open that route.


def test_bot_configs_accept_only_the_ingest_token(monkeypatch):
    monkeypatch.setattr('app.api.internal.list_bots', lambda: [])
    assert client.get('/internal/bot-configs', headers=INGEST_HEADERS).status_code == 200
    assert client.get('/internal/bot-configs', headers=AUTH_HEADERS).status_code == 401
    monkeypatch.setattr(settings, 'ingest_runtime_token', '')
    assert client.get('/internal/bot-configs', headers=INGEST_HEADERS).status_code == 503


def test_ingest_token_opens_no_other_internal_route():
    for method, url in (
        ('GET', '/internal/bots'), ('POST', '/internal/bots/visible'), ('GET', '/internal/bots/general-assistant'),
        ('POST', '/internal/conversation-title'), ('POST', '/internal/chat'), ('POST', '/internal/chat/stream'),
    ):
        assert client.request(method, url, json={}, headers=INGEST_HEADERS).status_code == 401, url
