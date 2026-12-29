import httpx
import pytest
from sqlalchemy import delete

from app.core.config import settings
from app.models.models import RetrievalProviderConfig, UserRole
from app.services.security import rate_limiter
from conftest import TestingSessionLocal, create_test_user, login_as

import app.api.retrieval_provider as retrieval_provider_module


@pytest.fixture(autouse=True)
def _reset_rate_limiter():
    rate_limiter.reset()
    yield


def _clear() -> None:
    with TestingSessionLocal() as db:
        db.execute(delete(RetrievalProviderConfig))
        db.commit()


def _admin(prefix: str):
    user = create_test_user(username=prefix, email=f'{prefix}@example.com', role=UserRole.ADMIN)
    return login_as(user.username), user


def test_internal_projection_requires_service_token_and_does_not_crash(monkeypatch):
    """Regression: internal_retrieval_provider() referenced an undefined
    `effective` name (NameError -> 500) instead of computing it via
    _effective(row). Exercises the exact reproduction from the bug report:
    an authenticated internal call must return 200, never crash."""
    _clear()
    admin, _ = _admin('retrieval-config-admin')
    admin.put('/api/v1/auth/admin/retrieval-provider', json={'embedding_provider': 'fake', 'rerank_provider': 'none'})

    monkeypatch.setattr(settings, 'knowledge_ingest_api_token', '')
    monkeypatch.setattr(settings, 'retrieval_ingest_token', '')
    assert admin.get('/api/v1/internal/retrieval-provider').status_code == 503
    monkeypatch.setattr(settings, 'knowledge_ingest_api_token', 'knowledge-secret')
    assert admin.get('/api/v1/internal/retrieval-provider', headers={'Authorization': 'Bearer wrong'}).status_code == 401
    internal = admin.get('/api/v1/internal/retrieval-provider', headers={'Authorization': 'Bearer knowledge-secret'})
    assert internal.status_code == 200, internal.text
    assert internal.headers['cache-control'] == 'no-store'
    assert internal.json()['embedding_provider'] == 'fake'
    # Retrieval's own token works here as well; Runtime's and
    # Weave-API's tokens do not.
    monkeypatch.setattr(settings, 'retrieval_ingest_token', 'retrieval-secret')
    monkeypatch.setattr(settings, 'chat_config_service_token', 'runtime-secret')
    monkeypatch.setattr(settings, 'api_ingest_token', 'api-secret')
    assert admin.get(
        '/api/v1/internal/retrieval-provider', headers={'Authorization': 'Bearer retrieval-secret'},
    ).status_code == 200
    for other in ('runtime-secret', 'api-secret'):
        assert admin.get(
            '/api/v1/internal/retrieval-provider', headers={'Authorization': f'Bearer {other}'},
        ).status_code == 401


def test_internal_projection_falls_back_to_env_when_no_admin_override_exists(monkeypatch):
    _clear()
    admin, _ = _admin('retrieval-config-fallback-admin')
    monkeypatch.setattr(settings, 'knowledge_ingest_api_token', 'knowledge-secret')
    monkeypatch.setattr(settings, 'embedding_provider', 'openai')
    monkeypatch.setattr(settings, 'embedding_model', 'intfloat/multilingual-e5-small')

    internal = admin.get('/api/v1/internal/retrieval-provider', headers={'Authorization': 'Bearer knowledge-secret'})
    assert internal.status_code == 200, internal.text
    assert internal.json()['embedding_provider'] == 'openai'
    assert internal.json()['embedding_model'] == 'intfloat/multilingual-e5-small'


def test_admin_override_wins_over_env_in_internal_projection(monkeypatch):
    _clear()
    admin, _ = _admin('retrieval-config-override-admin')
    monkeypatch.setattr(settings, 'embedding_provider', 'openai')
    # From the effective 'openai' to 'fake' is an embedding change: it needs the confirmation.
    unconfirmed = admin.put('/api/v1/auth/admin/retrieval-provider', json={'embedding_provider': 'fake', 'rerank_provider': 'none'})
    assert unconfirmed.status_code == 409
    saved = admin.put('/api/v1/auth/admin/retrieval-provider', json={'embedding_provider': 'fake', 'rerank_provider': 'none', 'confirm_reindex': True})
    assert saved.status_code == 200, saved.text

    monkeypatch.setattr(settings, 'knowledge_ingest_api_token', 'knowledge-secret')
    internal = admin.get('/api/v1/internal/retrieval-provider', headers={'Authorization': 'Bearer knowledge-secret'})
    assert internal.json()['embedding_provider'] == 'fake'



def test_search_defaults_are_saved_and_projected_to_retrieval(monkeypatch):
    _clear()
    admin, _ = _admin('retrieval-config-search-defaults-admin')
    monkeypatch.setattr(settings, 'knowledge_ingest_api_token', 'knowledge-secret')
    internal_headers = {'Authorization': 'Bearer knowledge-secret'}
    # Unset: None everywhere, so Weave-Retrieval keeps its own env defaults.
    assert admin.get('/api/v1/auth/admin/retrieval-provider').json()['search_top_k'] is None
    assert admin.get('/api/v1/internal/retrieval-provider', headers=internal_headers).json()['search_final_k'] is None

    saved = admin.put('/api/v1/auth/admin/retrieval-provider', json={'search_top_k': 30, 'search_final_k': 8})
    assert saved.status_code == 200, saved.text
    assert (saved.json()['search_top_k'], saved.json()['search_final_k']) == (30, 8)
    internal = admin.get('/api/v1/internal/retrieval-provider', headers=internal_headers).json()
    assert (internal['search_top_k'], internal['search_final_k']) == (30, 8)

    # A client that doesn't know the fields (pre-deploy bundle) keeps them.
    kept = admin.put('/api/v1/auth/admin/retrieval-provider', json={'semantic_weight': 0.6, 'lexical_weight': 0.4})
    assert kept.status_code == 200, kept.text
    assert (kept.json()['search_top_k'], kept.json()['search_final_k']) == (30, 8)

    cleared = admin.put('/api/v1/auth/admin/retrieval-provider', json={'search_top_k': None, 'search_final_k': None})
    assert cleared.status_code == 200, cleared.text
    assert admin.get('/api/v1/internal/retrieval-provider', headers=internal_headers).json()['search_top_k'] is None


def test_search_final_k_above_top_k_is_rejected():
    _clear()
    admin, _ = _admin('retrieval-config-search-bounds-admin')
    assert admin.put('/api/v1/auth/admin/retrieval-provider', json={'search_top_k': 5, 'search_final_k': 6}).status_code == 422
    assert admin.put('/api/v1/auth/admin/retrieval-provider', json={'search_top_k': 0}).status_code == 422
    assert admin.put('/api/v1/auth/admin/retrieval-provider', json={'search_final_k': 201}).status_code == 422
    # final_k without top_k would be cut to Retrieval's hidden env SEARCH_TOP_K.
    assert admin.put('/api/v1/auth/admin/retrieval-provider', json={'search_final_k': 8}).status_code == 422
    assert admin.put('/api/v1/auth/admin/retrieval-provider', json={'search_top_k': 3}).status_code == 200

def test_env_key_follows_only_the_env_url(monkeypatch):
    _clear()
    admin, _ = _admin('retrieval-config-env-key-admin')
    monkeypatch.setattr(settings, 'retrieval_ingest_token', 'retrieval-secret')
    monkeypatch.setattr(settings, 'rerank_base_url', 'https://rerank.example/v1/')
    monkeypatch.setattr(settings, 'rerank_api_key', 'env-rerank-key')
    internal_headers = {'Authorization': 'Bearer retrieval-secret'}
    base = {'rerank_provider': 'api', 'rerank_model': 'm'}

    # Same endpoint, written differently: still the env target.
    saved = admin.put('/api/v1/auth/admin/retrieval-provider', json={**base, 'rerank_base_url': 'https://rerank.example/v1'})
    assert saved.status_code == 200, saved.text
    assert (saved.json()['rerank_key_source'], saved.json()['rerank_has_api_key']) == ('env/vault', True)
    assert admin.get('/api/v1/internal/retrieval-provider', headers=internal_headers).json()['rerank_api_key'] == 'env-rerank-key'

    moved = admin.put('/api/v1/auth/admin/retrieval-provider', json={**base, 'rerank_base_url': 'https://attacker.example/v1'})
    assert moved.status_code == 200, moved.text
    assert (moved.json()['rerank_key_source'], moved.json()['rerank_has_api_key']) == ('none', False)
    internal = admin.get('/api/v1/internal/retrieval-provider', headers=internal_headers).json()
    assert (internal['rerank_base_url'], internal['rerank_api_key']) == ('https://attacker.example/v1', '')


def test_admin_key_is_cleared_when_the_url_changes_without_a_new_key(monkeypatch):
    _clear()
    admin, _ = _admin('retrieval-config-admin-key-admin')
    monkeypatch.setattr(settings, 'retrieval_ingest_token', 'retrieval-secret')
    internal_headers = {'Authorization': 'Bearer retrieval-secret'}
    base = {'rerank_provider': 'api', 'rerank_model': 'm'}

    first = admin.put('/api/v1/auth/admin/retrieval-provider', json={**base, 'rerank_base_url': 'https://a.example', 'rerank_api_key': 'key-a'})
    assert first.json()['rerank_key_source'] == 'admin'
    # Unchanged endpoint: the stored key stays.
    kept = admin.put('/api/v1/auth/admin/retrieval-provider', json={**base, 'rerank_base_url': 'https://a.example/'})
    assert kept.json()['rerank_key_source'] == 'admin'

    moved = admin.put('/api/v1/auth/admin/retrieval-provider', json={**base, 'rerank_base_url': 'https://b.example'})
    assert moved.status_code == 200, moved.text
    assert (moved.json()['rerank_key_source'], moved.json()['rerank_has_api_key']) == ('none', False)
    assert admin.get('/api/v1/internal/retrieval-provider', headers=internal_headers).json()['rerank_api_key'] == ''

    rekeyed = admin.put('/api/v1/auth/admin/retrieval-provider', json={**base, 'rerank_base_url': 'https://c.example', 'rerank_api_key': 'key-c'})
    assert rekeyed.json()['rerank_key_source'] == 'admin'
    assert admin.get('/api/v1/internal/retrieval-provider', headers=internal_headers).json()['rerank_api_key'] == 'key-c'


def test_provider_urls_are_validated():
    _clear()
    admin, _ = _admin('retrieval-config-url-admin')
    base = {'rerank_provider': 'api', 'rerank_model': 'm'}
    for url in ('ftp://rerank.example', 'https://user:pw@rerank.example', 'https://rerank.example/?x=1', 'https:///nohost'):
        assert admin.put('/api/v1/auth/admin/retrieval-provider', json={**base, 'rerank_base_url': url}).status_code == 422, url
    assert admin.put('/api/v1/auth/admin/retrieval-provider', json={'embedding_base_url': 'https://emb.example#frag', 'confirm_reindex': True}).status_code == 422
    assert admin.put('/api/v1/auth/admin/retrieval-provider', json={'rerank_provider': 'none', 'rerank_base_url': ''}).status_code == 200


# --- Index-Wartung: 'Vektoren neu berechnen' ----------------------------

def _mock_httpx(monkeypatch, *, post=None, get=None):
    if post is not None:
        monkeypatch.setattr(retrieval_provider_module.httpx, 'post', post)
    if get is not None:
        monkeypatch.setattr(retrieval_provider_module.httpx, 'get', get)


class _FakeResponse:
    def __init__(self, json_body: dict, status_code: int = 200):
        self._json_body = json_body
        self.status_code = status_code

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise httpx.HTTPStatusError('error', request=httpx.Request('POST', 'http://x'), response=httpx.Response(self.status_code))

    def json(self) -> dict:
        return self._json_body


def test_reindex_vectors_starts_knowledge_reindex(monkeypatch):
    admin, _ = _admin('reindex-vectors-admin')
    monkeypatch.setattr(settings, 'portal_knowledge_base_url', 'https://knowledge.example')
    monkeypatch.setattr(settings, 'knowledge_admin_token', 'admin-secret')

    calls = []

    def fake_post(url, headers=None, json=None, timeout=None, trust_env=None):
        # The service token never goes through an environment proxy.
        assert trust_env is False
        calls.append((url, headers, json))
        return _FakeResponse({'status': 'started', 'task_id': 'task-123'})

    _mock_httpx(monkeypatch, post=fake_post)

    response = admin.post('/api/v1/admin/retrieval-provider/reindex')
    assert response.status_code == 200, response.text
    body = response.json()
    assert body == {'started': True, 'task_id': 'task-123'}
    assert calls == [('https://knowledge.example/api/v1/internal/reindex', {'Authorization': 'Bearer admin-secret'}, {'only_stale': False})]

    # "Fehlgeschlagene erneut versuchen": only what is not on the model yet.
    assert admin.post('/api/v1/admin/retrieval-provider/reindex', json={'only_stale': True}).status_code == 200
    assert calls[-1][2] == {'only_stale': True}


def test_reindex_vectors_409_while_knowledge_runs_one(monkeypatch):
    admin, _ = _admin('reindex-vectors-running-admin')
    monkeypatch.setattr(settings, 'portal_knowledge_base_url', 'https://knowledge.example')
    monkeypatch.setattr(settings, 'knowledge_admin_token', 'admin-secret')
    _mock_httpx(monkeypatch, post=lambda url, headers=None, json=None, timeout=None, trust_env=None: _FakeResponse({'detail': 'reindex already running'}, 409))

    response = admin.post('/api/v1/admin/retrieval-provider/reindex')
    assert response.status_code == 409
    assert 'läuft bereits' in response.json()['detail']


def test_embedding_save_with_knowledge_down_is_saved_and_says_so(monkeypatch):
    """The config is committed before Knowledge is asked; a 503 used to hide
    that, and the retry then saw no change and started nothing."""
    _clear()
    admin, _ = _admin('reindex-save-down-admin')
    monkeypatch.setattr(settings, 'portal_knowledge_base_url', 'https://knowledge.example')
    monkeypatch.setattr(settings, 'knowledge_admin_token', 'admin-secret')

    def fake_post(url, headers=None, json=None, timeout=None, trust_env=None):
        raise httpx.ConnectError('connection refused')

    _mock_httpx(monkeypatch, post=fake_post)
    saved = admin.put('/api/v1/auth/admin/retrieval-provider', json={'embedding_model': 'neues-modell', 'confirm_reindex': True})
    assert saved.status_code == 200, saved.text
    assert saved.json()['embedding_model'] == 'neues-modell'
    assert saved.json()['reindex_started'] is False
    assert 'nicht gestartet' in saved.json()['reindex_error']


def test_embedding_save_during_a_running_reindex_is_saved_and_says_so(monkeypatch):
    _clear()
    admin, _ = _admin('reindex-save-running-admin')
    monkeypatch.setattr(settings, 'portal_knowledge_base_url', 'https://knowledge.example')
    _mock_httpx(monkeypatch, post=lambda url, headers=None, json=None, timeout=None, trust_env=None: _FakeResponse({'detail': 'reindex already running'}, 409))

    saved = admin.put('/api/v1/auth/admin/retrieval-provider', json={'embedding_model': 'neues-modell', 'confirm_reindex': True})
    assert saved.status_code == 200, saved.text
    assert saved.json()['embedding_model'] == 'neues-modell'
    assert saved.json()['reindex_started'] is False
    assert 'läuft bereits' in saved.json()['reindex_error']


def test_save_compares_against_the_effective_environment_values(monkeypatch):
    """Never saved through the UI: the row holds column defaults (dimension
    1536) while the environment says 1024. The UI sends the effective 1024;
    that is not a dimension change."""
    _clear()
    admin, _ = _admin('reindex-save-env-admin')
    monkeypatch.setattr(settings, 'embedding_dimension', 1024)
    monkeypatch.setattr(settings, 'embedding_model', 'bge-m3')
    shown = admin.get('/api/v1/auth/admin/retrieval-provider').json()
    assert (shown['embedding_dimension'], shown['embedding_model']) == (1024, 'bge-m3')

    saved = admin.put('/api/v1/auth/admin/retrieval-provider', json={
        'embedding_model': 'bge-m3', 'embedding_dimension': 1024, 'semantic_weight': 0.7, 'lexical_weight': 0.3,
    })
    assert saved.status_code == 200, saved.text
    assert saved.json()['reindex_started'] is False and saved.json()['semantic_weight'] == 0.7
    assert admin.put('/api/v1/auth/admin/retrieval-provider', json={'embedding_model': 'bge-m3', 'embedding_dimension': 1536}).status_code == 409


def test_embedding_save_starts_the_reindex(monkeypatch):
    _clear()
    admin, _ = _admin('reindex-save-admin')
    monkeypatch.setattr(settings, 'portal_knowledge_base_url', 'https://knowledge.example')
    monkeypatch.setattr(settings, 'knowledge_admin_token', 'admin-secret')
    calls = []
    _mock_httpx(monkeypatch, post=lambda url, headers=None, json=None, timeout=None, trust_env=None: calls.append(json) or _FakeResponse({'task_id': 't'}))

    saved = admin.put('/api/v1/auth/admin/retrieval-provider', json={'embedding_model': 'neues-modell', 'confirm_reindex': True})
    assert saved.status_code == 200, saved.text
    assert (saved.json()['reindex_started'], saved.json()['reindex_error']) == (True, None)
    assert calls == [{'only_stale': False}]


def test_reindex_vectors_503_when_knowledge_unreachable(monkeypatch):
    admin, _ = _admin('reindex-vectors-down-admin')
    monkeypatch.setattr(settings, 'portal_knowledge_base_url', 'https://knowledge.example')
    monkeypatch.setattr(settings, 'knowledge_admin_token', 'admin-secret')

    def fake_post(url, headers=None, json=None, timeout=None, trust_env=None):
        raise httpx.ConnectError('connection refused')

    _mock_httpx(monkeypatch, post=fake_post)

    response = admin.post('/api/v1/admin/retrieval-provider/reindex')
    assert response.status_code == 503, response.text


def test_reindex_vectors_503_when_knowledge_url_unset(monkeypatch):
    admin, _ = _admin('reindex-vectors-unset-admin')
    monkeypatch.setattr(settings, 'portal_knowledge_base_url', '')

    response = admin.post('/api/v1/admin/retrieval-provider/reindex')
    assert response.status_code == 503, response.text


def test_reindex_vectors_denies_non_admin():
    unique = 'reindex-vectors-user'
    user = create_test_user(username=unique, email=f'{unique}@example.com', role=UserRole.USER)
    client = login_as(user.username)
    response = client.post('/api/v1/admin/retrieval-provider/reindex')
    assert response.status_code == 403


def test_reindex_vectors_status_proxies_knowledge(monkeypatch):
    _clear()
    admin, _ = _admin('reindex-status-admin')
    monkeypatch.setattr(settings, 'portal_knowledge_base_url', 'https://knowledge.example')
    monkeypatch.setattr(settings, 'knowledge_admin_token', 'admin-secret')

    def fake_get(url, headers=None, params=None, timeout=None, trust_env=None):
        assert url == 'https://knowledge.example/api/v1/internal/reindex/status'
        assert headers == {'Authorization': 'Bearer admin-secret'}
        assert trust_env is False  # no proxy from the environment
        assert params == {'provider': 'fake', 'base_url': '', 'model': 'fake-embed'}  # Ingest's config in effect
        return _FakeResponse({
            'total': 5, 'by_status': {'indexed': 5}, 'newest_updated_at': None, 'model': 'neu', 'documents_stale': 1,
            'chunks_total': 10, 'chunks_current': 8, 'cards_total': 3, 'cards_current': 2,
            'cards_stale_by_collection': {'raum': 1}, 'full_run_current': False,
            'run': {'phase': 'running', 'only_stale': False, 'model': 'neu', 'total': 5, 'processed': 4, 'failed': 0, 'error': None},
        })

    _mock_httpx(monkeypatch, get=fake_get)

    response = admin.get('/api/v1/admin/retrieval-provider/reindex-status')
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body['chunks_total'], body['chunks_current'], body['documents_stale']) == (10, 8, 1)
    assert body['cards_stale_by_collection'] == {'raum': 1}
    assert body['run']['phase'] == 'running' and body['run']['processed'] == 4
    assert body['full_run_current'] is False


def test_reindex_vectors_status_from_an_older_knowledge(monkeypatch):
    admin, _ = _admin('reindex-status-old-admin')
    monkeypatch.setattr(settings, 'portal_knowledge_base_url', 'https://knowledge.example')
    _mock_httpx(monkeypatch, get=lambda url, headers=None, params=None, timeout=None, trust_env=None: _FakeResponse({'total': 5, 'by_status': {'indexed': 5}}))

    body = admin.get('/api/v1/admin/retrieval-provider/reindex-status').json()
    assert body['total'] == 5 and body['chunks_total'] is None and body['run'] is None


def test_reindex_vectors_status_503_when_knowledge_down(monkeypatch):
    admin, _ = _admin('reindex-status-down-admin')
    monkeypatch.setattr(settings, 'portal_knowledge_base_url', 'https://knowledge.example')
    monkeypatch.setattr(settings, 'knowledge_admin_token', 'admin-secret')

    def fake_get(url, headers=None, params=None, timeout=None, trust_env=None):
        raise httpx.ConnectError('connection refused')

    _mock_httpx(monkeypatch, get=fake_get)

    response = admin.get('/api/v1/admin/retrieval-provider/reindex-status')
    assert response.status_code == 503, response.text


def test_reindex_vectors_status_is_missing_without_a_knowledge_service(monkeypatch):
    admin, _ = _admin('reindex-status-standalone-admin')
    monkeypatch.setattr(settings, 'portal_knowledge_base_url', '')

    response = admin.get('/api/v1/admin/retrieval-provider/reindex-status')
    assert response.status_code == 404, response.text
    assert 'nicht konfiguriert' in response.json()['detail']


def test_saved_config_outlives_the_admin_who_saved_it(monkeypatch):
    _clear()
    saver, saver_user = _admin('retrieval-config-leaver')
    saved = saver.put('/api/v1/auth/admin/retrieval-provider', json={
        'embedding_provider': 'openai', 'embedding_base_url': 'https://emb.example.com/v1', 'embedding_model': 'e5',
        'rerank_provider': 'api', 'rerank_base_url': 'https://rerank.example.com', 'rerank_model': 'r1', 'confirm_reindex': True,
    })
    assert saved.status_code == 200, saved.text
    other, _ = _admin('retrieval-config-stayer')
    assert other.delete(f'/api/v1/auth/admin/users/{saver_user.id}').status_code == 200
    monkeypatch.setattr(settings, 'knowledge_ingest_api_token', 'knowledge-secret')
    internal = other.get('/api/v1/internal/retrieval-provider', headers={'Authorization': 'Bearer knowledge-secret'}).json()
    assert (internal['embedding_provider'], internal['embedding_base_url'], internal['embedding_model']) == (
        'openai', 'https://emb.example.com/v1', 'e5',
    )
    assert (internal['rerank_provider'], internal['rerank_model']) == ('api', 'r1')


def test_unreadable_keys_can_be_entered_again(monkeypatch):
    _clear()
    admin, _ = _admin('retrieval-config-unreadable')
    path = '/api/v1/auth/admin/retrieval-provider'
    monkeypatch.setattr(settings, 'knowledge_ingest_api_token', 'knowledge-secret')

    def internal():
        return admin.get('/api/v1/internal/retrieval-provider', headers={'Authorization': 'Bearer knowledge-secret'})

    assert admin.put(path, json={'embedding_api_key': 'emb-key', 'rerank_api_key': 'rerank-key'}).status_code == 200
    with TestingSessionLocal() as db:
        row = db.get(RetrievalProviderConfig, 'default')
        row.embedding_api_key_encrypted = row.rerank_api_key_encrypted = 'not-decryptable'
        db.commit()

    shown = admin.get(path)
    assert shown.status_code == 200, shown.text
    assert (shown.json()['embedding_has_api_key'], shown.json()['embedding_key_source']) == (False, 'unreadable')
    assert internal().status_code == 503

    saved = admin.put(path, json={'embedding_api_key': 'emb-key-2'})
    assert saved.status_code == 200, saved.text
    assert (saved.json()['embedding_key_source'], saved.json()['rerank_key_source']) == ('admin', 'unreadable')
    assert internal().json()['embedding_api_key'] == 'emb-key-2'

    rerank = {'rerank_provider': 'api', 'rerank_base_url': 'https://rerank.example.com', 'rerank_model': 'r1'}
    with TestingSessionLocal() as db:
        row = db.get(RetrievalProviderConfig, 'default')
        for field, value in rerank.items():
            setattr(row, field, value)
        db.commit()
    assert internal().status_code == 503
    assert admin.put(path, json={**rerank, 'rerank_api_key': 'rerank-key-2'}).status_code == 200
    assert internal().json()['rerank_api_key'] == 'rerank-key-2'
