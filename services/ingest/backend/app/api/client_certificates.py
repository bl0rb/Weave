"""Central client-certificate store for mTLS on Weave-Tools' MCP surface.

Admins upload the PUBLIC certificate of an external MCP client here and
select it per connection (technical identity, see
app/api/technical_identities.py). The edge proxy in front of Weave-Tools
verifies that the client holds the matching private key; Weave-Tools
forwards the certificate's SHA-256 fingerprint to the introspection
endpoint, which matches it against `fingerprint_sha256`.

Same router-level gate as the technical identities: an admin with a
browser session only (require_session_admin + origin_guard). Creation and
deletion are audited in technical_identity_audit with identity_id NULL.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.serialization import Encoding
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import origin_guard, require_admin, require_session_admin
from app.database.session import get_db
from app.models.models import ClientCertificate, TechnicalIdentity, TechnicalIdentityAudit, User
from app.schemas.client_certificates import (
    ClientCertificateCreateRequest,
    ClientCertificateListResponse,
    ClientCertificateResponse,
    ClientCertificateUpdateRequest,
    ClientCertificateUsage,
)
from app.services.security import enforce_rate_limit

router_admin = APIRouter(
    prefix='/api/v1/auth/admin/client-certificates',
    tags=['client-certificates-admin'],
    dependencies=[Depends(require_session_admin), Depends(origin_guard)],
)

_PEM_BLOCK_RE = re.compile(r'-----BEGIN ([A-Z0-9 ]+)-----')


def _invalid(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=detail)


def parse_certificate(pem: str) -> x509.Certificate:
    """Exactly one PEM certificate and nothing else. A private key is
    rejected outright: it must never leave the external client, and storing
    it here would turn this public store into a secret store."""
    blocks = _PEM_BLOCK_RE.findall(pem)
    if any('PRIVATE KEY' in label for label in blocks):
        raise _invalid(
            'Die Eingabe enthält einen privaten Schlüssel. Lade nur das öffentliche Zertifikat hoch; '
            'der private Schlüssel bleibt beim Client.'
        )
    if not blocks:
        raise _invalid('Kein PEM-Zertifikat gefunden (erwartet: -----BEGIN CERTIFICATE-----).')
    if blocks != ['CERTIFICATE']:
        raise _invalid('Lade genau ein Zertifikat hoch, keine Kette und keine weiteren PEM-Blöcke.')
    try:
        return x509.load_pem_x509_certificate(pem.encode('utf-8'))
    except ValueError:
        raise _invalid('Das Zertifikat konnte nicht gelesen werden.') from None


def fingerprint_sha256(certificate: x509.Certificate) -> str:
    return certificate.fingerprint(hashes.SHA256()).hex()


def _usage(db: Session, certificate_ids: list[str]) -> dict[str, list[ClientCertificateUsage]]:
    usage: dict[str, list[ClientCertificateUsage]] = {cid: [] for cid in certificate_ids}
    if not certificate_ids:
        return usage
    rows = db.scalars(
        select(TechnicalIdentity)
        .where(TechnicalIdentity.client_certificate_id.in_(certificate_ids))
        .order_by(TechnicalIdentity.name)
    ).all()
    for identity in rows:
        usage[identity.client_certificate_id].append(
            ClientCertificateUsage(id=identity.id, name=identity.name, auth_mode=identity.auth_mode)
        )
    return usage


def _response(certificate: ClientCertificate, in_use_by: list[ClientCertificateUsage]) -> ClientCertificateResponse:
    return ClientCertificateResponse(
        id=certificate.id,
        name=certificate.name,
        description=certificate.description,
        fingerprint_sha256=certificate.fingerprint_sha256,
        subject=certificate.subject,
        issuer=certificate.issuer,
        serial_number=certificate.serial_number,
        not_before=certificate.not_before,
        not_after=certificate.not_after,
        created_at=certificate.created_at,
        updated_at=certificate.updated_at,
        created_by=certificate.created_by,
        in_use_by=in_use_by,
    )


def _get_or_404(db: Session, certificate_id: str) -> ClientCertificate:
    certificate = db.get(ClientCertificate, certificate_id)
    if certificate is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Client certificate not found')
    return certificate


@router_admin.get('', response_model=ClientCertificateListResponse)
def list_client_certificates(request: Request, db: Session = Depends(get_db)) -> ClientCertificateListResponse:
    enforce_rate_limit(request)
    items = db.scalars(select(ClientCertificate).order_by(ClientCertificate.created_at.desc())).all()
    usage = _usage(db, [item.id for item in items])
    return ClientCertificateListResponse(items=[_response(item, usage[item.id]) for item in items])


@router_admin.post('', response_model=ClientCertificateResponse, status_code=status.HTTP_201_CREATED)
def create_client_certificate(
    payload: ClientCertificateCreateRequest,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
) -> ClientCertificateResponse:
    enforce_rate_limit(request)
    certificate = parse_certificate(payload.certificate_pem.strip())
    not_after = certificate.not_valid_after_utc
    if not_after <= datetime.now(timezone.utc):
        raise _invalid('Das Zertifikat ist bereits abgelaufen.')
    fingerprint = fingerprint_sha256(certificate)
    if db.scalar(select(ClientCertificate.id).where(ClientCertificate.fingerprint_sha256 == fingerprint)):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='Dieses Zertifikat ist bereits hinterlegt.')

    row = ClientCertificate(
        name=payload.name.strip(),
        description=(payload.description or '').strip() or None,
        certificate_pem=certificate.public_bytes(Encoding.PEM).decode('ascii'),
        fingerprint_sha256=fingerprint,
        subject=certificate.subject.rfc4514_string()[:1024],
        issuer=certificate.issuer.rfc4514_string()[:1024],
        serial_number=format(certificate.serial_number, 'x')[:64],
        not_before=certificate.not_valid_before_utc,
        not_after=not_after,
        created_by=user.id,
    )
    db.add(row)
    db.flush()
    db.add(TechnicalIdentityAudit(
        identity_id=None, event='certificate_created', actor=user.username,
        details={'certificate_id': row.id, 'name': row.name, 'fingerprint_sha256': fingerprint},
    ))
    db.commit()
    return _response(row, [])


@router_admin.put('/{certificate_id}', response_model=ClientCertificateResponse)
def update_client_certificate(
    certificate_id: str,
    payload: ClientCertificateUpdateRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> ClientCertificateResponse:
    enforce_rate_limit(request)
    certificate = _get_or_404(db, certificate_id)
    if payload.name is not None:
        certificate.name = payload.name.strip()
    if payload.description is not None:
        certificate.description = payload.description.strip() or None
    db.commit()
    return _response(certificate, _usage(db, [certificate.id])[certificate.id])


@router_admin.delete('/{certificate_id}', status_code=status.HTTP_204_NO_CONTENT)
def delete_client_certificate(
    certificate_id: str,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
) -> Response:
    enforce_rate_limit(request)
    certificate = _get_or_404(db, certificate_id)
    if _usage(db, [certificate.id])[certificate.id]:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail='Das Zertifikat ist noch einer Anbindung zugeordnet.',
        )
    db.add(TechnicalIdentityAudit(
        identity_id=None, event='certificate_deleted', actor=user.username,
        details={
            'certificate_id': certificate.id, 'name': certificate.name,
            'fingerprint_sha256': certificate.fingerprint_sha256,
        },
    ))
    db.delete(certificate)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
