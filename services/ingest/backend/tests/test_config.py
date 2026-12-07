"""Start validation of security-relevant settings: the
service refuses to start instead of running with an insecure value."""

import pytest
from pydantic import ValidationError

from app.core.config import Settings, _build_database_url, _resolve_secret_key, insecure_secret_key_reason


@pytest.mark.parametrize(
    'field', ['vl_private_host_allowlist', 'chat_llm_private_host_allowlist',
              'import_private_host_allowlist', 'webhook_private_host_allowlist'],
)
def test_private_host_allowlists_reject_entries_without_port(field: str) -> None:
    assert getattr(Settings(**{field: ['wiki.corp.internal:8090', '[fd00::5]:443']}), field)
    with pytest.raises(ValidationError, match='host:port'):
        Settings(**{field: ['wiki.corp.internal']})


@pytest.mark.parametrize('origin', ['*', 'null', 'https://app.example/path', 'app.example', 'https://*.example',
                                    'https://example/#tag', 'https://example#tag', 'https://u@example'])
def test_cors_origins_must_be_explicit(origin: str) -> None:
    with pytest.raises(ValidationError, match='CORS origins'):
        Settings(cors_origins=[origin])


@pytest.mark.parametrize('entry', ['10.0.0.300', 'ingress', '10.0.0.0/33'])
def test_trusted_proxy_entries_must_be_addresses(entry: str) -> None:
    assert Settings(trusted_proxy_ips=['10.0.0.1', '10.42.0.0/16', 'fd00::/8']).trusted_proxy_ips
    with pytest.raises(ValidationError, match='TRUSTED_PROXY_IPS'):
        Settings(trusted_proxy_ips=[entry])


def test_trusted_proxy_hops_must_be_positive() -> None:
    with pytest.raises(ValidationError):
        Settings(trusted_proxy_hops=0)


@pytest.mark.parametrize(
    'key, reason',
    [
        ('', 'shorter than'),
        ('a' * 31, 'shorter than'),
        ('ab' * 20, 'distinct'),
        ('generate-me-with-openssl-rand-hex-32', 'placeholder'),  # services/ingest/.env.example
        ('dev-only-insecure-secret-key-do-not-use-in-production', 'placeholder'),  # former built-in default
    ],
)
def test_weak_or_placeholder_secret_key_is_refused(key: str, reason: str) -> None:
    assert reason in insecure_secret_key_reason(key)
    with pytest.raises(RuntimeError, match='SECRET_KEY'):
        _resolve_secret_key(Settings(secret_key=key))


def test_generated_secret_key_is_accepted() -> None:
    key = '3f9c0a7be41d58c26e7f19a0b3d4c5e6f708192a3b4c5d6e7f8091a2b3c4d5e6'
    assert insecure_secret_key_reason(key) is None
    assert _resolve_secret_key(Settings(secret_key=key)) == key


def test_no_silent_sqlite_fallback() -> None:
    with pytest.raises(RuntimeError, match='DATABASE_URL'):
        _build_database_url(Settings(database_url='', postgres_host='', postgres_db='', postgres_user=''))
