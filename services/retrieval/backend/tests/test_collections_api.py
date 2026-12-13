"""HTTP-level tests for GET /api/v1/collections: auth gating (same
require_service_token dependency as POST /api/v1/search, see
tests/test_search_api.py's own auth-gating section) and the `team`/`user`
query params' effect on which rows come back (app/services/collections.py's
own readable_collections() unit tests cover the underlying logic in
isolation).
"""

import pytest

from app.models.models import Collection, Document, DocumentStatus
from tests.conftest import AUTH_HEADERS, TestingSessionLocal, client, make_collection, make_document


def _seed(*collections: Collection) -> None:
    db = TestingSessionLocal()
    try:
        db.add_all(collections)
        db.commit()
    finally:
        db.close()


def _cleanup() -> None:
    db = TestingSessionLocal()
    try:
        db.query(Collection).delete()
        db.commit()
    finally:
        db.close()


# --- auth gating --------------------------------------------------------------


def test_collections_without_token_is_401():
    resp = client.get('/api/v1/collections')
    assert resp.status_code == 401


def test_collections_with_wrong_token_is_401():
    resp = client.get('/api/v1/collections', headers={'Authorization': 'Bearer wrong-token'})
    assert resp.status_code == 401


# --- team parameter --------------------------------------------------------------


def test_collections_without_team_returns_only_public():
    _seed(
        make_collection(slug='public-docs', name='Public Docs', read_teams=[]),
        make_collection(slug='eng-docs', name='Engineering Docs', visibility='restricted', read_teams=['Engineering']),
    )
    try:
        resp = client.get('/api/v1/collections', headers=AUTH_HEADERS)
        assert resp.status_code == 200
        body = resp.json()
        assert body == [{'slug': 'public-docs', 'name': 'Public Docs', 'description': None, 'public': True, 'chat_only': False}]
    finally:
        _cleanup()


def test_collections_with_team_returns_public_plus_team_restricted():
    _seed(
        make_collection(slug='public-docs', name='Public Docs', read_teams=[]),
        make_collection(slug='eng-docs', name='Engineering Docs', visibility='restricted', read_teams=['Engineering']),
        make_collection(slug='support-docs', name='Support Docs', visibility='restricted', read_teams=['Kundenservice']),
    )
    try:
        resp = client.get('/api/v1/collections', params={'team': 'Engineering'}, headers=AUTH_HEADERS)
        assert resp.status_code == 200
        body = resp.json()
        slugs = {c['slug'] for c in body}
        assert slugs == {'public-docs', 'eng-docs'}

        eng_entry = next(c for c in body if c['slug'] == 'eng-docs')
        assert eng_entry['public'] is False
        public_entry = next(c for c in body if c['slug'] == 'public-docs')
        assert public_entry['public'] is True
    finally:
        _cleanup()


def test_collections_with_unknown_team_returns_only_public():
    _seed(
        make_collection(slug='public-docs', name='Public Docs', read_teams=[]),
        make_collection(slug='eng-docs', name='Engineering Docs', visibility='restricted', read_teams=['Engineering']),
    )
    try:
        resp = client.get('/api/v1/collections', params={'team': 'NoSuchTeam'}, headers=AUTH_HEADERS)
        assert resp.status_code == 200
        assert {c['slug'] for c in resp.json()} == {'public-docs'}
    finally:
        _cleanup()


def test_collections_includes_description_when_set():
    _seed(make_collection(slug='public-docs', name='Public Docs', description='Alles fuer alle.', read_teams=[]))
    try:
        resp = client.get('/api/v1/collections', headers=AUTH_HEADERS)
        assert resp.status_code == 200
        assert resp.json()[0]['description'] == 'Alles fuer alle.'
    finally:
        _cleanup()


# --- user parameter --------------------------------------------------------------


def test_collections_with_user_returns_public_plus_person_shared():
    _seed(
        make_collection(slug='public-docs', name='Public Docs', read_teams=[]),
        make_collection(
            slug='shared-with-me', name='Shared With Me', visibility='restricted', read_teams=[], read_users=['user-123']
        ),
    )
    try:
        resp = client.get('/api/v1/collections', params={'user': 'user-123'}, headers=AUTH_HEADERS)
        assert resp.status_code == 200
        assert {c['slug'] for c in resp.json()} == {'public-docs', 'shared-with-me'}
    finally:
        _cleanup()


def test_collections_public_field_reflects_visibility_not_empty_read_teams():
    """Key regression test: a `restricted` collection with empty
    `read_teams` used to be indistinguishable from a public one (the old
    "empty read_teams = public" sentinel). Now `public` in the response
    reflects `visibility` directly, so this one must report `public: False`
    even though `read_teams` is empty -- it's only visible here because
    `read_users` grants it.
    """
    _seed(
        make_collection(
            slug='shared-with-me', name='Shared With Me', visibility='restricted', read_teams=[], read_users=['user-123']
        )
    )
    try:
        resp = client.get('/api/v1/collections', params={'user': 'user-123'}, headers=AUTH_HEADERS)
        assert resp.status_code == 200
        body = resp.json()
        assert body == [{'slug': 'shared-with-me', 'name': 'Shared With Me', 'description': None, 'public': False, 'chat_only': False}]
    finally:
        _cleanup()


# --- release -> collection lookup (Weave-API's portal-artifact read check) --------


def test_release_collection_resolves_the_documents_space():
    release_id = '0b6c1f9e-2a4d-4a7e-9a55-6f0f3c2d1e10'
    db = TestingSessionLocal()
    try:
        db.add(make_document(
            collection_slug='vorstand', frontmatter={'_weave_release_id': release_id, 'collection': 'vorstand'},
            status=DocumentStatus.INDEXED,
        ))
        db.add(make_document(
            collection_slug='other', frontmatter={'_weave_release_id': 'another-release'}, status=DocumentStatus.INDEXED
        ))
        db.commit()

        resp = client.get(f'/api/v1/releases/{release_id}/collection', headers=AUTH_HEADERS)
        assert resp.status_code == 200
        assert resp.json() == {'collection': 'vorstand'}

        assert client.get('/api/v1/releases/unknown-release/collection', headers=AUTH_HEADERS).status_code == 404
        assert client.get(f'/api/v1/releases/{release_id}/collection').status_code == 401
    finally:
        db.query(Document).delete()
        db.commit()
        db.close()


@pytest.mark.parametrize('status', [DocumentStatus.PENDING, DocumentStatus.BLOCKED, DocumentStatus.FAILED])
def test_release_collection_does_not_resolve_a_release_that_is_not_indexed(status):
    """Weave-API opens a release's artifacts to readers of the
    space this lookup names. A pending, failed or quality-blocked release is
    never searchable, so it must not resolve (404) either."""
    release_id = '7d1e2f3a-4b5c-4d6e-8f70-81a2b3c4d5e6'
    db = TestingSessionLocal()
    try:
        db.add(make_document(collection_slug='vorstand', frontmatter={'_weave_release_id': release_id}, status=status))
        db.commit()
        assert client.get(f'/api/v1/releases/{release_id}/collection', headers=AUTH_HEADERS).status_code == 404
    finally:
        db.query(Document).delete()
        db.commit()
        db.close()


# --- explicit parameter ----------------------------------------------------------


def test_collections_explicit_returns_only_spaces_naming_the_caller():
    """`explicit=true` ignores the public rule: only an actual team or person
    grant counts -- also on a public space that additionally names the team."""
    _seed(
        make_collection(slug='public-docs', name='Public Docs', read_teams=[]),
        make_collection(slug='public-with-team', name='Public With Team', read_teams=['Engineering']),
        make_collection(slug='eng-docs', name='Eng Docs', visibility='restricted', read_teams=['Engineering']),
        make_collection(
            slug='shared-with-me', name='Shared With Me', visibility='restricted', read_teams=[], read_users=['user-123']
        ),
    )
    try:
        resp = client.get(
            '/api/v1/collections', params={'team': 'Engineering', 'explicit': 'true'}, headers=AUTH_HEADERS
        )
        assert resp.status_code == 200
        assert {c['slug'] for c in resp.json()} == {'public-with-team', 'eng-docs'}

        resp = client.get('/api/v1/collections', params={'user': 'user-123', 'explicit': 'true'}, headers=AUTH_HEADERS)
        assert {c['slug'] for c in resp.json()} == {'shared-with-me'}

        resp = client.get('/api/v1/collections', params={'team': 'Nobody', 'explicit': 'true'}, headers=AUTH_HEADERS)
        assert resp.json() == []
    finally:
        _cleanup()


# --- stale permission mirror -----------------------------------------------------


def _stale_at():
    from datetime import datetime, timedelta, timezone

    from app.services.collections import MIRROR_MAX_AGE

    return datetime.now(timezone.utc) - MIRROR_MAX_AGE - timedelta(minutes=1)


def test_collections_explicit_on_a_stale_mirror_is_503_not_an_empty_list():
    """A lagging Weave-Knowledge sync must not read as "no grant": the
    caller's grant sits on a stale row (dropped, fail closed), so the
    explicit lookup answers 503 and Weave-API reports "authority
    unavailable" instead of its 403 "no knowledge access"."""
    _seed(
        make_collection(
            slug='eng-docs', name='Eng Docs', visibility='restricted', read_teams=['Engineering'], synced_at=_stale_at()
        )
    )
    try:
        resp = client.get(
            '/api/v1/collections', params={'team': 'Engineering', 'explicit': 'true'}, headers=AUTH_HEADERS
        )
        assert resp.status_code == 503
        assert resp.json()['detail'] == 'Collection registry mirror is stale'

        # Non-explicit reads stay fail-closed and keep answering 200 [].
        resp = client.get('/api/v1/collections', params={'team': 'Engineering'}, headers=AUTH_HEADERS)
        assert resp.status_code == 200
        assert resp.json() == []
    finally:
        _cleanup()


def test_collections_explicit_on_a_fresh_mirror_keeps_answering_200():
    _seed(make_collection(slug='eng-docs', name='Eng Docs', visibility='restricted', read_teams=['Engineering']))
    try:
        resp = client.get(
            '/api/v1/collections', params={'team': 'Engineering', 'explicit': 'true'}, headers=AUTH_HEADERS
        )
        assert resp.status_code == 200
        assert [c['slug'] for c in resp.json()] == ['eng-docs']

        # Fresh mirror, no grant naming the caller: a real "no access".
        resp = client.get('/api/v1/collections', params={'team': 'Nobody', 'explicit': 'true'}, headers=AUTH_HEADERS)
        assert resp.status_code == 200
        assert resp.json() == []
    finally:
        _cleanup()


def test_collections_explicit_on_an_empty_mirror_is_an_empty_list():
    """A fresh install with no spaces is not a stale mirror: the empty
    answer stays, so Weave-API keeps its legitimate 403."""
    _cleanup()
    resp = client.get('/api/v1/collections', params={'team': 'Engineering', 'explicit': 'true'}, headers=AUTH_HEADERS)
    assert resp.status_code == 200
    assert resp.json() == []


def test_collections_leave_chat_only_spaces_out_unless_asked():
    """"Nur im Chat": a chat-only space is never listed for the search API,
    MCP or tool REST (no `include_chat_only`), even to a caller holding a
    grant on it -- only the chat's own callers ask for it explicitly."""
    _seed(
        make_collection(slug='handbook', name='Handbook', visibility='restricted', read_teams=['Engineering']),
        make_collection(
            slug='internal', name='Internal', visibility='restricted', read_teams=['Engineering'], chat_only=True
        ),
        make_collection(slug='public-internal', name='Public Internal', chat_only=True),
    )
    try:
        resp = client.get('/api/v1/collections', params={'team': 'Engineering'}, headers=AUTH_HEADERS)
        assert resp.status_code == 200
        assert {c['slug'] for c in resp.json()} == {'handbook'}

        resp = client.get(
            '/api/v1/collections', params={'team': 'Engineering', 'include_chat_only': 'true'}, headers=AUTH_HEADERS
        )
        rows = {c['slug']: c for c in resp.json()}
        assert set(rows) == {'handbook', 'internal', 'public-internal'}
        assert rows['internal']['chat_only'] is True
        assert rows['handbook']['chat_only'] is False

        # The grant still decides: include_chat_only never widens access.
        resp = client.get(
            '/api/v1/collections', params={'team': 'Nobody', 'include_chat_only': 'true'}, headers=AUTH_HEADERS
        )
        assert {c['slug'] for c in resp.json()} == {'public-internal'}
    finally:
        _cleanup()
