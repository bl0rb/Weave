"""Tests for app/services/ingest_client.py: the released-snapshot fetch
(trusted local URL, Bearer auth, follow_redirects=False, trust_env=False,
hash check), the 401/403/404 -> permanent / 5xx+transport -> transient
classification, and _validate_markdown_url()'s hardened defense-in-depth
checks (confusable-prefix host, dot-segments, userinfo, query/fragment).
The event's own markdown_url is never fetched -- see test_index_task.py.
"""

import hashlib
import uuid
from unittest.mock import patch

import httpx
import pytest

from pydantic import ValidationError

from app.core.config import Settings, settings
from app.services import ingest_client
from app.services.ingest_client import (
    PermanentFetchError,
    TransientFetchError,
)


class _FakeResponse:
    def __init__(self, status_code: int, text: str = '') -> None:
        self.status_code = status_code
        self.text = text


def test_released_fetch_builds_local_target_and_checks_utf8_hash(monkeypatch):
    monkeypatch.setattr(settings, 'weave_ingest_base_url', 'https://weave.local')
    monkeypatch.setattr(settings, 'weave_ingest_api_token', 'pd_service_token')
    release_id = str(uuid.uuid4())
    markdown = '---\ntitle: Freigegeben\n---\n\nInhalt'
    expected_sha256 = hashlib.sha256(markdown.encode('utf-8')).hexdigest()

    with patch(
        'app.services.ingest_client.httpx.get', return_value=_FakeResponse(200, markdown)
    ) as mock_get:
        result = ingest_client.fetch_released_markdown(release_id, expected_sha256, timeout=7.0)

    assert result == markdown
    args, kwargs = mock_get.call_args
    assert args[0] == f'https://weave.local/api/v1/portal/releases/{release_id}/download'
    assert kwargs['headers']['Authorization'] == 'Bearer pd_service_token'
    assert kwargs['follow_redirects'] is False
    assert kwargs['timeout'] == 7.0
    assert kwargs['trust_env'] is False  # the token never goes to an env proxy


def test_released_fetch_rejects_invalid_target_before_network(monkeypatch):
    monkeypatch.setattr(settings, 'weave_ingest_base_url', 'https://weave.local')
    with patch('app.services.ingest_client.httpx.get') as mock_get:
        with pytest.raises(ValueError):
            ingest_client.fetch_released_markdown('../release', 'b' * 64)
    mock_get.assert_not_called()


def test_released_fetch_rejects_body_hash_tampering_without_returning_content(monkeypatch):
    monkeypatch.setattr(settings, 'weave_ingest_base_url', 'https://weave.local')
    release_id = str(uuid.uuid4())
    with patch(
        'app.services.ingest_client.httpx.get', return_value=_FakeResponse(200, 'tampered')
    ):
        with pytest.raises(PermanentFetchError, match='expected'):
            ingest_client.fetch_released_markdown(release_id, 'b' * 64)


# --- Permanent classification -----------------------------------------------------


@pytest.mark.parametrize('status_code', [401, 403, 404])
def test_auth_and_not_found_statuses_are_permanent(monkeypatch, status_code):
    monkeypatch.setattr(settings, 'weave_ingest_base_url', 'https://weave.local')
    with patch('app.services.ingest_client.httpx.get', return_value=_FakeResponse(status_code)):
        with pytest.raises(PermanentFetchError):
            ingest_client._fetch_url('https://weave.local/x', timeout=5.0)


def test_unexpected_4xx_is_permanent(monkeypatch):
    monkeypatch.setattr(settings, 'weave_ingest_base_url', 'https://weave.local')
    with patch('app.services.ingest_client.httpx.get', return_value=_FakeResponse(400)):
        with pytest.raises(PermanentFetchError):
            ingest_client._fetch_url('https://weave.local/x', timeout=5.0)


def test_redirect_status_is_permanent_not_followed(monkeypatch):
    monkeypatch.setattr(settings, 'weave_ingest_base_url', 'https://weave.local')
    with patch('app.services.ingest_client.httpx.get', return_value=_FakeResponse(302)):
        with pytest.raises(PermanentFetchError):
            ingest_client._fetch_url('https://weave.local/x', timeout=5.0)


# --- Transient classification -----------------------------------------------------


@pytest.mark.parametrize('status_code', [500, 502, 503])
def test_5xx_statuses_are_transient(monkeypatch, status_code):
    monkeypatch.setattr(settings, 'weave_ingest_base_url', 'https://weave.local')
    with patch('app.services.ingest_client.httpx.get', return_value=_FakeResponse(status_code)):
        with pytest.raises(TransientFetchError):
            ingest_client._fetch_url('https://weave.local/x', timeout=5.0)


def test_timeout_is_transient(monkeypatch):
    monkeypatch.setattr(settings, 'weave_ingest_base_url', 'https://weave.local')
    with patch('app.services.ingest_client.httpx.get', side_effect=httpx.ReadTimeout('timed out')):
        with pytest.raises(TransientFetchError):
            ingest_client._fetch_url('https://weave.local/x', timeout=5.0)


def test_connection_error_is_transient(monkeypatch):
    monkeypatch.setattr(settings, 'weave_ingest_base_url', 'https://weave.local')
    with patch('app.services.ingest_client.httpx.get', side_effect=httpx.ConnectError('refused')):
        with pytest.raises(TransientFetchError):
            ingest_client._fetch_url('https://weave.local/x', timeout=5.0)


# --- _validate_markdown_url: hardened defense-in-depth checks --------------------


def test_validate_accepts_clean_url_under_base():
    ingest_client._validate_markdown_url('https://weave.local/api/v1/jobs/x/download', 'https://weave.local')


def test_validate_rejects_foreign_host():
    with pytest.raises(ValueError):
        ingest_client._validate_markdown_url('https://evil.example.com/steal', 'https://weave.local')


def test_validate_rejects_confusable_prefix_host():
    """'https://weave.local.evil.com' must not pass a naive
    .startswith('https://weave.local') check."""
    with pytest.raises(ValueError):
        ingest_client._validate_markdown_url(
            'https://weave.local.evil.com/api/v1/jobs/x/download', 'https://weave.local'
        )


def test_validate_rejects_dot_segment_path():
    with pytest.raises(ValueError):
        ingest_client._validate_markdown_url(
            'https://weave.local/api/v1/jobs/x/download/../../../admin', 'https://weave.local'
        )


def test_validate_rejects_percent_encoded_dot_segment():
    with pytest.raises(ValueError):
        ingest_client._validate_markdown_url(
            'https://weave.local/api/v1/jobs/x/download/%2e%2e/%2e%2e/admin', 'https://weave.local'
        )


def test_validate_rejects_userinfo():
    with pytest.raises(ValueError):
        ingest_client._validate_markdown_url(
            'https://attacker@weave.local/api/v1/jobs/x/download', 'https://weave.local'
        )


def test_validate_rejects_query_string():
    with pytest.raises(ValueError):
        ingest_client._validate_markdown_url(
            'https://weave.local/api/v1/jobs/x/download?redirect=evil.example.com', 'https://weave.local'
        )


def test_validate_rejects_fragment():
    with pytest.raises(ValueError):
        ingest_client._validate_markdown_url(
            'https://weave.local/api/v1/jobs/x/download#fragment', 'https://weave.local'
        )


@pytest.mark.parametrize('value', [None, '', '  '])
def test_ingest_service_credential_required_at_start(monkeypatch, value):
    monkeypatch.delenv('WEAVE_INGEST_API_TOKEN', raising=False)
    if value is not None:
        monkeypatch.setenv('WEAVE_INGEST_API_TOKEN', value)
    with pytest.raises(ValidationError, match='weave_ingest_api_token'):
        Settings(_env_file=None)
