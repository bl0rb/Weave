"""Canonical portal snapshots and publication event payloads."""

from __future__ import annotations

import hashlib
import math
import re
from datetime import date, datetime, timezone
from urllib.parse import quote, unquote

import yaml

from app.core.config import settings
from app.core.yaml_errors import YAML_ERRORS
from app.models.models import Collection, Job, User
from app.services.technical_identity import identity_names
from app.services.webhooks import build_document_processed_payload


class PublicationValidationError(ValueError):
    """The current job result cannot be used as a portal snapshot."""


def _json_compatible(value, path: str = 'frontmatter'):
    """Normalize safe-loaded YAML into values accepted by JSON columns."""
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if value is None or isinstance(value, (str, int, bool)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise PublicationValidationError(f'Frontmatter contains a non-JSON number at {path}')
        return value
    if isinstance(value, (list, tuple)):
        return [_json_compatible(item, f'{path}[{index}]') for index, item in enumerate(value)]
    if isinstance(value, dict):
        normalized = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise PublicationValidationError(f'Frontmatter contains a non-string key at {path}')
            normalized[key] = _json_compatible(item, f'{path}.{key}')
        return normalized
    raise PublicationValidationError(f'Frontmatter contains a non-JSON value at {path}')


# Field shapes of contracts/frontmatter.schema.json, enforced on every
# portal snapshot -- preview digest, edit, release: an edited
# `source: 1` or `pages: viele` must not reach Knowledge and Retrieval, which
# rely on these types. The container ships no contracts/, so the table lives
# here and tests/test_frontmatter_contract.py keeps it equal to the schema.
# Required fields are not enforced: imported pages never carried the OCR
# fields (pages, profile, engine, ...).
_FRONTMATTER_FIELDS: dict[str, str] = {
    'source': 'string', 'original_filename': 'string', 'pages': 'integer', 'profile': 'string',
    'profile_id': 'string', 'mode': 'string', 'email': 'string', 'department': 'string', 'collection': 'string',
    'collection_name': 'string', 'job_id': 'string', 'document_version': 'integer', 'content_sha256': 'string',
    'previous_job_id': 'string', 'uploaded_by': 'string', 'uploaded_at': 'string', 'source_kind': 'string',
    'source_url': 'string', 'team': 'string', 'tags': 'strings', 'processed_at': 'string', 'engine': 'string',
    'used_fallback': 'true', 'title': 'string', 'confluence_page_id': 'string', 'confluence_version': 'integer',
    'imported_at': 'string', 'import_run': 'string', 'site': 'string', 'fetched_at': 'string',
    'api_source': 'string', 'external_id': 'string', 'external_version': 'string', 'content_hash': 'integer',
    'review_due': 'string', 'legal_status': 'string', 'space': 'string', 'confluence_path': 'strings',
    'parent_title': 'string', 'depth': 'integer', 'is_navigation': 'true',
    # The schema describes an object of title lists, but the Confluence
    # importer has always written a plain list of child titles
    # (import_tasks.add_frontmatter_keys); the check follows the producer.
    'children_titles': 'strings',
}
_FRONTMATTER_MINIMUM = {'pages': 1, 'document_version': 1, 'depth': 0}
_FRONTMATTER_ENUMS: dict[str, tuple[str, ...]] = {
    'mode': ('single', 'collection', 'import'),
    'source_kind': ('upload', 'confluence', 'website', 'api', 'mail'),
    # The contract's engines, including the text engines Ingest writes for
    # .md/.xml/.vtt/.docx/.pptx (paddle_service._TEXT_DOCUMENT_ENGINES).
    'engine': (
        'paddleocr', 'mail-eml', 'pypdf-fallback', 'spreadsheet-fallback', 'openai_vision',
        'text-md', 'text-xml', 'text-vtt', 'docx-native', 'pptx-native',
    ),
}


def _has_shape(value, shape: str) -> bool:
    if shape == 'string':
        return isinstance(value, str)
    if shape == 'integer':
        return isinstance(value, int) and not isinstance(value, bool)
    if shape == 'true':
        return value is True
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def check_frontmatter_contract(frontmatter: dict) -> None:
    """Raise PublicationValidationError for the first field that violates
    the contract's type, const, minimum or enum."""
    for key, shape in _FRONTMATTER_FIELDS.items():
        if key not in frontmatter:
            continue
        value = frontmatter[key]
        if not _has_shape(value, shape):
            expected = {'strings': 'a list of strings', 'true': 'true'}
            raise PublicationValidationError(
                f'Frontmatter field {key!r} must be {expected.get(shape, f"a {shape}")}, got {value!r}'[:300]
            )
        if key in _FRONTMATTER_MINIMUM and value < _FRONTMATTER_MINIMUM[key]:
            raise PublicationValidationError(f'Frontmatter field {key!r} must be at least {_FRONTMATTER_MINIMUM[key]}')
        if key in _FRONTMATTER_ENUMS and value not in _FRONTMATTER_ENUMS[key]:
            raise PublicationValidationError(
                f'Frontmatter field {key!r} must be one of {", ".join(_FRONTMATTER_ENUMS[key])}, got {value!r}'[:300]
            )


def publication_configured() -> bool:
    return bool(settings.portal_knowledge_base_url.strip() and settings.portal_knowledge_webhook_secret.strip())


def publication_url(release_id: str) -> str:
    return f'{settings.public_api_url.rstrip("/")}/api/v1/portal/releases/{release_id}/download'


_RELATIVE_ARTIFACT_IMAGE_RE = re.compile(r'!\[([^\]]*)\]\(artifacts/([^)\s]+)\)')


def rewrite_release_image_urls(snapshot: str, release_id: str) -> str:
    """Rewrite relative 'artifacts/<file>' image links into absolute release-artifact URLs.

    The stored snapshot must be resolvable outside the ingest UI (knowledge index,
    runtime, chat), so relative attachment links from the Confluence importer are
    turned into the public release-artifact endpoint. The pre-rewrite snapshot is
    still what gets hashed for the optimistic-concurrency digest.
    """
    base = f'{settings.public_api_url.rstrip("/")}/api/v1/portal/releases/{release_id}/artifacts'

    def _replace(match: re.Match) -> str:
        alt, filename = match.group(1), match.group(2)
        return f'![{alt}]({base}/{quote(filename)})'

    return _RELATIVE_ARTIFACT_IMAGE_RE.sub(_replace, snapshot)


def restore_relative_image_urls(markdown: str, release_id: str) -> str:
    """Inverse of rewrite_release_image_urls, for editing a released snapshot:
    the edited version carries its own copies of the artifacts."""
    base = re.escape(f'{settings.public_api_url.rstrip("/")}/api/v1/portal/releases/{release_id}/artifacts/')
    return re.sub(rf'!\[([^\]]*)\]\({base}([^)\s]+)\)', lambda m: f'![{m.group(1)}](artifacts/{unquote(m.group(2))})', markdown)


def _markdown_from_job(job: Job) -> str | None:
    return job.result_markdown


def _parse_frontmatter(markdown: str) -> tuple[dict, str]:
    if not markdown.startswith('---\n'):
        raise PublicationValidationError('Document has no valid YAML frontmatter')
    end = markdown.find('\n---\n', 4)
    if end < 0:
        raise PublicationValidationError('Document has no valid YAML frontmatter')
    try:
        frontmatter = yaml.safe_load(markdown[4:end + 1])
    except YAML_ERRORS as exc:
        raise PublicationValidationError('Document has invalid YAML frontmatter') from exc
    if not isinstance(frontmatter, dict):
        raise PublicationValidationError('Document has invalid YAML frontmatter')
    return frontmatter, markdown[end + len('\n---\n'):]


def canonical_snapshot(db, job: Job, collection: Collection) -> tuple[str, str, dict]:
    """Return the exact markdown/hash/frontmatter pair shown by the portal.

    Collection and uploader identity -- and the tags -- are taken from
    database rows so edited YAML cannot change the cross-service identity.
    YAML serialization is deterministic and the body remains byte-for-byte
    unchanged.
    """
    markdown = _markdown_from_job(job)
    if not markdown or not markdown.strip():
        raise PublicationValidationError('Document has no markdown result')
    frontmatter, body = _parse_frontmatter(markdown)
    frontmatter = _json_compatible(frontmatter)
    # Confluence attachments are processed with the internal job mode
    # 'import_attachment'; the contract (and its consumers) know them as
    # 'import' -- also for results converted before that mapping existed.
    if frontmatter.get('mode') == 'import_attachment':
        frontmatter['mode'] = 'import'
    frontmatter['collection'] = collection.slug
    frontmatter['collection_name'] = collection.name
    frontmatter['job_id'] = job.id
    frontmatter['document_version'] = job.document_version
    if isinstance(job.content_sha256, str) and len(job.content_sha256) == 64:
        frontmatter['content_sha256'] = job.content_sha256.lower()
    else:
        frontmatter.pop('content_sha256', None)
    if job.previous_job_id:
        frontmatter['previous_job_id'] = job.previous_job_id
    else:
        frontmatter.pop('previous_job_id', None)

    # Provenance for citations (source_kind/source_url/uploaded_at) comes from
    # the rows, like the identity above -- an edit cannot rewrite where a
    # document came from.
    info = job.processing_info if isinstance(job.processing_info, dict) else {}
    job_settings = info.get('settings') if isinstance(info.get('settings'), dict) else {}
    import_settings = job_settings.get('import') if isinstance(job_settings.get('import'), dict) else {}
    source_url = import_settings.get('source_url') if job.import_run_id else None
    import_kind = import_settings.get('source_kind') if job.import_run_id else None
    frontmatter['source_kind'] = (
        (import_kind if import_kind in ('confluence', 'website', 'api') else 'confluence') if job.import_run_id
        else 'mail' if job.mail_message_id else 'upload'
    )
    if isinstance(source_url, str) and source_url.startswith(('https://', 'http://')):
        frontmatter['source_url'] = source_url
    else:
        frontmatter.pop('source_url', None)
    # Website pages and API records: when they were fetched and, for legal
    # sources, the 'Rechtsstand' the page stated -- both from the import
    # rows, never the editable YAML.
    for key in ('fetched_at', 'legal_status'):
        value = import_settings.get(key) if job.import_run_id else None
        if isinstance(value, str) and value:
            frontmatter[key] = value
        else:
            frontmatter.pop(key, None)
    uploaded_at = info.get('source_uploaded_at')
    if not isinstance(uploaded_at, str) and job.created_at is not None:
        uploaded_at = job.created_at.isoformat()
    if isinstance(uploaded_at, str):
        frontmatter['uploaded_at'] = uploaded_at
    else:
        frontmatter.pop('uploaded_at', None)

    owner = db.get(User, job.owner_id) if job.owner_id else None
    if owner is not None:
        if owner.username:
            frontmatter['uploaded_by'] = owner.username
        else:
            frontmatter.pop('uploaded_by', None)
        # The owner's primary team id, never its name.
        if owner.team_id:
            frontmatter['team'] = owner.team_id
        else:
            frontmatter.pop('team', None)
    else:
        # A technical identity's upload carries its name, and never a team.
        identity_name = identity_names(db, [job.technical_identity_id]).get(job.technical_identity_id)
        if identity_name:
            frontmatter['uploaded_by'] = identity_name
        else:
            frontmatter.pop('uploaded_by', None)
        frontmatter.pop('team', None)

    # The lineage's tags (job_tags, see document_freshness.set_tags), never
    # the editable YAML: preview, snapshot and Knowledge show the same tags.
    tags = sorted(tag.name for tag in job.tags)
    if tags:
        frontmatter['tags'] = tags
    else:
        frontmatter.pop('tags', None)

    check_frontmatter_contract(frontmatter)
    dumped = yaml.safe_dump(frontmatter, default_flow_style=False, allow_unicode=True, sort_keys=False)
    snapshot = f'---\n{dumped}---\n{body}'
    digest = hashlib.sha256(snapshot.encode('utf-8')).hexdigest()
    return snapshot, digest, frontmatter


def build_release_payload(job: Job, release_id: str, snapshot_hash: str, frontmatter: dict) -> dict:
    """Freeze the existing processed payload into the released event shape."""
    payload = build_document_processed_payload(job)
    content_sha256 = payload.get('content_sha256')
    if not isinstance(content_sha256, str) or len(content_sha256) != 64 or any(
        character not in '0123456789abcdef' for character in content_sha256
    ):
        raise PublicationValidationError('Job has no valid content SHA-256')
    payload['event'] = 'document.released'
    payload['lineage_id'] = job.lineage_id
    payload['release_id'] = release_id
    payload['markdown_sha256'] = snapshot_hash
    payload['markdown_url'] = publication_url(release_id)
    payload['frontmatter'] = frontmatter
    if isinstance(frontmatter.get('engine'), str):
        payload['engine'] = frontmatter['engine']
    if not isinstance(payload.get('engine'), str) or not payload['engine']:
        raise PublicationValidationError('Document has no valid processing engine in its frontmatter')
    if isinstance(frontmatter.get('processed_at'), str):
        payload['processed_at'] = frontmatter['processed_at']
    return payload


def build_collection_registry_changed_payload(slug: str) -> dict:
    """Build the internal registry-invalidation nudge for Knowledge.

    The ACL itself is deliberately absent. Knowledge always re-fetches the
    admin-protected registry and treats this event only as a freshness hint.
    """
    return {
        'event': 'collection.updated',
        'timestamp': datetime.now(timezone.utc).isoformat(),
        'slug': slug,
    }


def release_endpoint() -> str:
    return f'{settings.portal_knowledge_base_url.rstrip("/")}/api/v1/events/ingest'
