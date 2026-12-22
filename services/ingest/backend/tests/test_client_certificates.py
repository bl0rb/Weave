"""mTLS for external MCP connections (migration 0075): the central client-
certificate store (admin API), the per-connection auth_mode on technical
identities and the introspection matrix Weave-Tools relies on.
"""

from datetime import datetime, timedelta, timezone

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from fastapi.testclient import TestClient
from sqlalchemy import delete

from app.core.config import settings
from app.models.models import ClientCertificate, TechnicalIdentity, TechnicalIdentityAudit, UserRole
from app.services.security import rate_limiter
from conftest import TestingSessionLocal, create_test_user, login_as

CERTS_URL = '/api/v1/auth/admin/client-certificates'
IDENTITIES_URL = '/api/v1/auth/admin/technical-identities'
INTROSPECT_URL = '/api/v1/internal/technical-identities/introspect'
TOOLS_INTROSPECTION_TOKEN = 'test-tools-introspection-token'


@pytest.fixture(autouse=True)
def _reset_rate_limiter():
    rate_limiter.reset()
    yield


@pytest.fixture(autouse=True)
def _configured_introspection_token(monkeypatch):
    monkeypatch.setattr(settings, 'tools_introspection_token', TOOLS_INTROSPECTION_TOKEN)


def _clear_mtls_rows() -> None:
    with TestingSessionLocal() as db:
        for model in (TechnicalIdentityAudit, TechnicalIdentity, ClientCertificate):
            db.execute(delete(model))
        db.commit()


@pytest.fixture(autouse=True)
def _isolated_rows():
    """The suite shares one database: start and leave this module's tables
    empty, so neither these tests nor test_technical_identities.py's list
    assertions see the other's rows."""
    _clear_mtls_rows()
    yield
    _clear_mtls_rows()


def make_certificate(cn: str = 'mcp-agent', *, days: int = 365, start_days: int = -1) -> tuple[str, str, str]:
    """(certificate PEM, private key PEM, fingerprint) of a fresh self-signed
    certificate."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])
    now = datetime.now(timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now + timedelta(days=start_days))
        .not_valid_after(now + timedelta(days=days))
        .sign(key, hashes.SHA256())
    )
    cert_pem = certificate.public_bytes(serialization.Encoding.PEM).decode()
    key_pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()
    return cert_pem, key_pem, certificate.fingerprint(hashes.SHA256()).hex()


def admin_client(suffix: str) -> TestClient:
    create_test_user(username=f'cc-admin-{suffix}', email=f'cc-admin-{suffix}@example.com', role=UserRole.ADMIN)
    return login_as(f'cc-admin-{suffix}')


def upload(client: TestClient, pem: str, name: str = 'Agent') -> dict:
    resp = client.post(CERTS_URL, json={'name': name, 'certificate_pem': pem})
    assert resp.status_code == 201, resp.text
    return resp.json()


def create_identity(client: TestClient, **fields) -> dict:
    resp = client.post(IDENTITIES_URL, json={'name': 'connection', **fields})
    assert resp.status_code == 201, resp.text
    return resp.json()


def introspect(client: TestClient, **body) -> dict:
    resp = client.post(INTROSPECT_URL, json=body, headers={'Authorization': f'Bearer {TOOLS_INTROSPECTION_TOKEN}'})
    assert resp.status_code == 200, resp.text
    return resp.json()


# --- certificate store ------------------------------------------------------

def test_upload_stores_public_certificate_with_derived_metadata():
    client = admin_client('upload')
    pem, _, fingerprint = make_certificate('agent.example.org')
    created = upload(client, pem)
    assert created['fingerprint_sha256'] == fingerprint
    assert created['subject'] == 'CN=agent.example.org'
    assert created['issuer'] == 'CN=agent.example.org'
    assert created['in_use_by'] == []
    assert datetime.fromisoformat(created['not_after']) > datetime.now(timezone.utc)
    assert 'certificate_pem' not in created

    listed = client.get(CERTS_URL).json()['items']
    assert [item['id'] for item in listed] == [created['id']]
    with TestingSessionLocal() as db:
        row = db.get(ClientCertificate, created['id'])
        assert row.certificate_pem.startswith('-----BEGIN CERTIFICATE-----')
        audit = db.query(TechnicalIdentityAudit).filter_by(event='certificate_created').one()
        assert audit.identity_id is None
        assert audit.details['fingerprint_sha256'] == fingerprint


@pytest.mark.parametrize('variant', ['private_key_only', 'cert_with_key', 'two_certs', 'garbage', 'csr_like'])
def test_upload_rejects_anything_but_one_public_certificate(variant):
    client = admin_client(f'reject-{variant}')
    pem, key_pem, _ = make_certificate()
    other_pem, _, _ = make_certificate('other')
    payload = {
        'private_key_only': key_pem,
        'cert_with_key': pem + key_pem,
        'two_certs': pem + other_pem,
        'garbage': 'not a certificate',
        'csr_like': '-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n',
    }[variant]
    resp = client.post(CERTS_URL, json={'name': 'x', 'certificate_pem': payload})
    assert resp.status_code == 422, resp.text
    if variant in ('private_key_only', 'cert_with_key'):
        assert 'privaten Schlüssel' in resp.json()['detail']
    with TestingSessionLocal() as db:
        assert db.query(ClientCertificate).count() == 0


def test_upload_rejects_expired_certificate_and_duplicates():
    client = admin_client('expired-dup')
    expired_pem, _, _ = make_certificate(days=-1, start_days=-10)
    resp = client.post(CERTS_URL, json={'name': 'old', 'certificate_pem': expired_pem})
    assert resp.status_code == 422
    assert 'abgelaufen' in resp.json()['detail']

    pem, _, _ = make_certificate()
    upload(client, pem)
    resp = client.post(CERTS_URL, json={'name': 'again', 'certificate_pem': pem})
    assert resp.status_code == 409


def test_update_changes_metadata_only():
    client = admin_client('update')
    created = upload(client, make_certificate()[0])
    resp = client.put(f"{CERTS_URL}/{created['id']}", json={'name': 'Renamed', 'description': 'Prod agent'})
    assert resp.status_code == 200
    assert resp.json()['name'] == 'Renamed'
    assert resp.json()['fingerprint_sha256'] == created['fingerprint_sha256']


def test_delete_is_refused_while_a_connection_selects_the_certificate():
    client = admin_client('delete')
    cert = upload(client, make_certificate()[0])
    identity = create_identity(client, auth_mode='bearer_mtls', client_certificate_id=cert['id'])
    listed = client.get(CERTS_URL).json()['items'][0]
    assert listed['in_use_by'] == [{'id': identity['id'], 'name': 'connection', 'auth_mode': 'bearer_mtls'}]

    assert client.delete(f"{CERTS_URL}/{cert['id']}").status_code == 409
    assert client.put(f"{IDENTITIES_URL}/{identity['id']}", json={'auth_mode': 'bearer'}).status_code == 200
    assert client.delete(f"{CERTS_URL}/{cert['id']}").status_code == 204
    assert client.get(CERTS_URL).json()['items'] == []
    with TestingSessionLocal() as db:
        assert db.query(TechnicalIdentityAudit).filter_by(event='certificate_deleted').count() == 1


def test_certificate_store_is_admin_session_only():
    create_test_user(username='cc-user', email='cc-user@example.com', role=UserRole.USER)
    user = login_as('cc-user')
    assert user.get(CERTS_URL).status_code == 403
    assert user.post(CERTS_URL, json={'name': 'x', 'certificate_pem': make_certificate()[0]}).status_code == 403
    # An admin's personal API token cannot administer credentials either.
    admin = admin_client('token')
    token = admin.post('/api/v1/auth/tokens', json={'name': 'cli'}).json()['token']
    bearer = TestClient(admin.app, headers={'Authorization': f'Bearer {token}'})
    assert bearer.get(CERTS_URL).status_code == 403


# --- connection configuration -----------------------------------------------

def test_new_connections_default_to_bearer():
    client = admin_client('default')
    created = create_identity(client)
    assert created['auth_mode'] == 'bearer'
    assert created['client_certificate'] is None
    assert introspect(client, token=created['token'])['auth_mode'] == 'bearer'


def test_mtls_modes_require_a_known_valid_certificate():
    client = admin_client('require-cert')
    for mode in ('mtls', 'bearer_mtls'):
        resp = client.post(IDENTITIES_URL, json={'name': 'x', 'auth_mode': mode})
        assert resp.status_code == 422
        resp = client.post(IDENTITIES_URL, json={'name': 'x', 'auth_mode': mode, 'client_certificate_id': 'nope'})
        assert resp.status_code == 422
    resp = client.post(IDENTITIES_URL, json={'name': 'x', 'auth_mode': 'tls'})
    assert resp.status_code == 422


def test_one_mtls_only_connection_per_certificate_bearer_mtls_may_share():
    client = admin_client('unique')
    cert = upload(client, make_certificate()[0])
    first = create_identity(client, auth_mode='mtls', client_certificate_id=cert['id'])
    assert first['client_certificate']['fingerprint_sha256'] == cert['fingerprint_sha256']
    resp = client.post(IDENTITIES_URL, json={'name': 'dup', 'auth_mode': 'mtls', 'client_certificate_id': cert['id']})
    assert resp.status_code == 409
    create_identity(client, auth_mode='bearer_mtls', client_certificate_id=cert['id'])
    create_identity(client, auth_mode='bearer_mtls', client_certificate_id=cert['id'])
    # Once the first one is revoked, the certificate is free for a new one.
    client.post(f"{IDENTITIES_URL}/{first['id']}/revoke")
    create_identity(client, auth_mode='mtls', client_certificate_id=cert['id'])


def test_update_switches_mode_and_audits_it():
    client = admin_client('switch')
    cert = upload(client, make_certificate()[0])
    created = create_identity(client)
    resp = client.put(f"{IDENTITIES_URL}/{created['id']}", json={'auth_mode': 'mtls'})
    assert resp.status_code == 422
    resp = client.put(
        f"{IDENTITIES_URL}/{created['id']}", json={'auth_mode': 'mtls', 'client_certificate_id': cert['id']}
    )
    assert resp.status_code == 200
    assert (resp.json()['auth_mode'], resp.json()['client_certificate_id']) == ('mtls', cert['id'])
    # Another mode keeps the selected certificate.
    resp = client.put(f"{IDENTITIES_URL}/{created['id']}", json={'auth_mode': 'bearer_mtls'})
    assert (resp.json()['auth_mode'], resp.json()['client_certificate_id']) == ('bearer_mtls', cert['id'])
    resp = client.put(f"{IDENTITIES_URL}/{created['id']}", json={'auth_mode': 'bearer'})
    assert (resp.json()['auth_mode'], resp.json()['client_certificate']) == ('bearer', None)
    audit = client.get(f"{IDENTITIES_URL}/{created['id']}/audit").json()['items']
    modes = [row['details'].get('auth_mode') for row in audit if row['event'] == 'updated']
    assert modes == ['bearer', 'bearer_mtls', 'mtls']


# --- introspection matrix ---------------------------------------------------

def test_bearer_connection_ignores_any_fingerprint():
    client = admin_client('bearer-matrix')
    created = create_identity(client)
    assert introspect(client, token=created['token'])['active'] is True
    assert introspect(client, token=created['token'], client_cert_fingerprint='0' * 64)['active'] is True
    # A fingerprint alone never resolves a bearer connection.
    assert introspect(client, client_cert_fingerprint='0' * 64)['active'] is False


def test_bearer_mtls_needs_token_and_matching_certificate():
    client = admin_client('combined')
    cert = upload(client, make_certificate()[0])
    other = upload(client, make_certificate('other')[0], name='Other')
    created = create_identity(client, auth_mode='bearer_mtls', client_certificate_id=cert['id'])
    token, fingerprint = created['token'], cert['fingerprint_sha256']

    result = introspect(client, token=token, client_cert_fingerprint=fingerprint)
    assert result['active'] is True
    assert result['auth_mode'] == 'bearer_mtls'
    assert introspect(client, token=token)['active'] is False
    assert introspect(client, token=token, client_cert_fingerprint=other['fingerprint_sha256'])['active'] is False
    assert introspect(client, client_cert_fingerprint=fingerprint)['active'] is False

    audit = client.get(f"{IDENTITIES_URL}/{created['id']}/audit").json()['items']
    denied = [row['details'] for row in audit if row['event'] == 'introspected_denied']
    assert [(details['certificate_mismatch'], details['count']) for details in denied] == [(True, 2)]


def test_mtls_only_resolves_by_certificate_and_rejects_its_token():
    client = admin_client('mtls-only')
    cert = upload(client, make_certificate()[0])
    created = create_identity(client, auth_mode='mtls', client_certificate_id=cert['id'], allowed_collections=[])
    fingerprint = cert['fingerprint_sha256']

    result = introspect(client, client_cert_fingerprint=fingerprint)
    assert result['active'] is True
    assert result['identity_id'] == created['id']
    assert result['auth_mode'] == 'mtls'
    assert introspect(client, token=created['token'])['active'] is False
    assert introspect(client, token=created['token'], client_cert_fingerprint=fingerprint)['active'] is False
    audit = client.get(f"{IDENTITIES_URL}/{created['id']}/audit").json()['items']
    assert any(row['details'].get('auth_mode_mismatch') for row in audit if row['event'] == 'introspected_denied')


@pytest.mark.parametrize('state', ['disabled', 'revoked', 'expired'])
def test_inactive_mtls_connection_is_inactive(state):
    client = admin_client(f'inactive-{state}')
    cert = upload(client, make_certificate()[0])
    created = create_identity(client, auth_mode='mtls', client_certificate_id=cert['id'])
    if state == 'disabled':
        client.put(f"{IDENTITIES_URL}/{created['id']}", json={'enabled': False})
    elif state == 'revoked':
        client.post(f"{IDENTITIES_URL}/{created['id']}/revoke")
    else:
        with TestingSessionLocal() as db:
            db.get(TechnicalIdentity, created['id']).expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
            db.commit()
    assert introspect(client, client_cert_fingerprint=cert['fingerprint_sha256'])['active'] is False


def test_expired_certificate_is_inactive():
    client = admin_client('cert-expired')
    cert = upload(client, make_certificate()[0])
    created = create_identity(client, auth_mode='bearer_mtls', client_certificate_id=cert['id'])
    with TestingSessionLocal() as db:
        db.get(ClientCertificate, cert['id']).not_after = datetime.now(timezone.utc) - timedelta(seconds=1)
        db.commit()
    assert introspect(client, token=created['token'], client_cert_fingerprint=cert['fingerprint_sha256'])['active'] is False
    audit = client.get(f"{IDENTITIES_URL}/{created['id']}/audit").json()['items']
    assert any(row['details'].get('certificate_expired') for row in audit if row['event'] == 'introspected_denied')


def test_ambiguous_certificate_lookup_is_inactive():
    client = admin_client('ambiguous')
    cert = upload(client, make_certificate()[0])
    first = create_identity(client, auth_mode='mtls', client_certificate_id=cert['id'])
    second = create_identity(client, auth_mode='bearer_mtls', client_certificate_id=cert['id'])
    # Bypass the admin API's uniqueness check, as a manual DB edit would.
    with TestingSessionLocal() as db:
        db.get(TechnicalIdentity, second['id']).auth_mode = 'mtls'
        db.commit()
    assert introspect(client, client_cert_fingerprint=cert['fingerprint_sha256'])['active'] is False
    assert first['id'] != second['id']


@pytest.mark.parametrize('body', [{}, {'client_cert_fingerprint': 'A' * 64}, {'client_cert_fingerprint': 'abc'}])
def test_introspection_rejects_malformed_requests(body):
    client = admin_client(f'malformed-{len(body)}-{len(str(body))}')
    resp = client.post(INTROSPECT_URL, json=body, headers={'Authorization': f'Bearer {TOOLS_INTROSPECTION_TOKEN}'})
    assert resp.status_code == 422


def test_certificate_only_introspection_still_needs_the_service_token():
    client = admin_client('gate')
    resp = client.post(INTROSPECT_URL, json={'client_cert_fingerprint': '0' * 64})
    assert resp.status_code == 401
