"""Schemas for the central client-certificate store (app/api/
client_certificates.py): public certificates that external MCP connections
(technical identities) present via mTLS. Never a private key."""

from datetime import datetime

from pydantic import BaseModel, Field

# A single PEM certificate is 1-3 KiB; 16 KiB leaves room for long subjects
# and extensions without accepting arbitrary blobs.
MAX_CERTIFICATE_PEM_CHARS = 16 * 1024


class ClientCertificateCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=2000)
    certificate_pem: str = Field(min_length=1, max_length=MAX_CERTIFICATE_PEM_CHARS)


class ClientCertificateUpdateRequest(BaseModel):
    """Metadata only: the certificate itself is immutable (a replacement is
    a new entry, so a connection never silently starts trusting another
    certificate)."""

    name: str | None = Field(default=None, min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=2000)


class ClientCertificateUsage(BaseModel):
    id: str
    name: str
    auth_mode: str


class ClientCertificateResponse(BaseModel):
    id: str
    name: str
    description: str | None
    fingerprint_sha256: str
    subject: str
    issuer: str
    serial_number: str
    not_before: datetime
    not_after: datetime
    created_at: datetime
    updated_at: datetime
    created_by: str | None
    # Technical identities that select this certificate (a certificate in
    # use cannot be deleted).
    in_use_by: list[ClientCertificateUsage]


class ClientCertificateListResponse(BaseModel):
    items: list[ClientCertificateResponse]


class ClientCertificateSummary(BaseModel):
    """Embedded in TechnicalIdentityResponse."""

    id: str
    name: str
    fingerprint_sha256: str
    not_after: datetime
