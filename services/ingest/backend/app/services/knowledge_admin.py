"""Credential for Weave-Ingest's calls to Weave-Knowledge's internal admin
routes (/api/v1/internal/{reindex, reindex/status, documents, stats,
memory/status, memory/rebuild}): `Authorization: Bearer KNOWLEDGE_ADMIN_TOKEN`
(contracts/technical-identities.md). Not the publication webhook
secret -- that one is only ever an HMAC key."""

from app.core.config import settings


def knowledge_admin_headers() -> dict[str, str]:
    return {'Authorization': f'Bearer {settings.knowledge_admin_token}'}
