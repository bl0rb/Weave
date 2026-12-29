"""Disaster-recovery export/import engine for all of Ingest's persisted data.

Produces and consumes a single `.weave-backup` archive (format 2, see
"Archive format" below): every table
in `app.models.models.Base.metadata` except a short, named exclusion list of
transient state (see `EXCLUDED_TABLES`), every `*_encrypted` column
re-encrypted under a passphrase-derived key instead of the server's own
`SECRET_KEY` (see `ENCRYPTED_COLUMNS`), and every large binary column as
its own `blobs/<table>/<pk>.bin` archive entry (see `LargeBinary` handling
below) -- which includes every original upload and artifact, stored as
`stored_object_chunks` rows. Objects in S3 (backend 's3', see
app/services/object_store.py) are exported as `objects/<id>/<n>.bin` parts
and restored into the target's configured backend, so an archive is
self-contained either way. There is no file tree to export: Ingest keeps
no data on disk.

Deliberately NOT exported: the knowledge/retrieval index itself (there is
nothing to export -- Knowledge is a separate service with its own storage);
`import_backup` instead re-queues every still-live `DocumentRelease` through
the existing publication outbox so Knowledge re-indexes everything on its
own once a worker is running, and best-effort dispatches
`notify_collection_registry_changed` for every affected collection (see
`_requeue_releases_for_index_rebuild`).

Admin identity policy (see `_is_admin_identity_match` and
`import_backup`): every exported user (including former admins) is restored
with its original id, role and password hash. If any exported user's
username OR e-mail (case-insensitive, matching `ix_users_email_lower')
matches the importing admin's own account, that exported row's role is
forced to admin and its password hash is overwritten with the importing
admin's *current* hash, so the person keeps working with the credentials
they just used to log in -- its id is otherwise left untouched. Otherwise
the importing admin's pre-import account is inserted alongside the restored
data as an additional admin. An importing admin without a password keeps the
link to the identity provider instead, if the archive has that provider (same
issuer and client); an archived password hash then stays, and without the
provider or a matching user the import is refused. Either way, `import_backup` always wipes the
`users` table before re-populating it (see below), which -- in a real
Postgres deployment -- cascades to `sessions` and `api_tokens` even though
neither table is itself in the import's table list. Chasing the narrower
"keep this one session alive across the wipe" behavior would mean converting
the wipe into a diff instead of a full DELETE-then-INSERT for a purely
cosmetic win, so this engine picks the smaller, safe option instead: every
import invalidates every existing session, and `report['requires_relogin']`
is always `True` -- the API/UI must tell the importing admin to log in
again afterwards.

Table ordering: `Base.metadata.sorted_tables` already gives a valid
dependency order (parents before children) for every foreign key in this
schema except `jobs.previous_job_id`, which self-references `jobs`. Rather
than disabling foreign-key enforcement for the whole import (which needs
superuser rights on Postgres and cannot be toggled mid-transaction on
SQLite), self-referential columns are nulled on first insert and fixed up
with a second UPDATE pass once every row of that table exists -- see
`_self_referential_columns`.

Archive format 2 (hard cut, format 1
`.weave-backup.tar.gz` archives are refused, never rewritten or deleted):
the whole archive is encrypted and authenticated. A short clear prefix --
magic `WEAVEBK2`, a 4-byte big-endian length and a JSON header with the
fixed parameters, the random salt and nonce prefix and a key check value --
is followed by the STREAM construction over AES-256-GCM (`cryptography`'s
AESGCM): the plaintext is cut into 1 MiB segments, each sealed with nonce
= nonce prefix (7 bytes) || segment counter (4 bytes) || final flag (1
byte) and the whole prefix as associated data, so reordering, dropping,
truncating, appending or editing anything -- header included -- fails
authentication. Keys come from PBKDF2-HMAC-SHA256 (600,000 iterations,
fixed) over the passphrase, split by HKDF into the archive key, the key
check value and the Fernet key of the secret columns. The plaintext is an
uncompressed tar: manifest.json first, gzip-compressed table JSONL members,
raw blob/object members. A restore first decrypts and authenticates the
WHOLE archive into a private temp file (`decrypt_archive`) and only then
touches the database, reading that seekable plain tar with direct member
access (no repeated decompression).
"""

from __future__ import annotations

import base64
import binascii
import gzip
import hmac
import io
import json
import logging
import os
import struct
import tarfile
import tempfile
import threading
import uuid
import zlib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from collections.abc import Iterator
from typing import BinaryIO, Callable

from cryptography.exceptions import InvalidTag
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from sqlalchemy import DateTime, LargeBinary, Table, and_, delete, exists, func, select, text, update
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from app.api.deps import aware_utc
from app.core.config import settings
from app.models.models import (
    Base,
    BotGrant,
    BotRole,
    Collection,
    DocumentRelease,
    ImportPageState,
    ImportRun,
    ImportRunStatus,
    Job,
    KnowledgeWithdrawal,
    StoredObject,
    StoredObjectChunk,
    Team,
    User,
    UserRole,
)
from app.services import document_freshness, object_store, security
from app.services.collection_access import backfill_legacy_grants
from app.services.import_syncs import backfill_import_syncs
from app.services.quality_tasks import redact_shared_excerpts
from app.workers import publication_tasks

logger = logging.getLogger(__name__)

FORMAT_VERSION = 2
ARCHIVE_SUFFIX = '.weave-backup'
# Fixed parameters of format 2 (see the module docstring). An archive whose
# header names anything else is refused -- they are never read as settings.
_MAGIC = b'WEAVEBK2'
_CIPHER = 'aes-256-gcm-stream'
_SEGMENT_BYTES = 1024 * 1024
_TAG_BYTES = 16
_KDF_ALGORITHM = 'pbkdf2-hmac-sha256'
PBKDF2_ITERATIONS = 600_000
_SALT_BYTES = 16
_NONCE_PREFIX_BYTES = 7
_KEY_CHECK_BYTES = 32
_MAX_HEADER_BYTES = 4096
_MAX_SEGMENTS = 2**32  # the 4-byte segment counter of the nonce
# Same minimum as BackupExportRequest (app/schemas/backup.py) and the UI.
MIN_PASSPHRASE_LENGTH = 12

# Fixed advisory-lock keys (PostgreSQL). _IMPORT_LOCK_KEY: transaction lock
# of a running restore, whoever started it (API on any pod, CLI).
# RUN_HOLDER_LOCK_KEY: session lock held by the process executing the one
# active backup run, see "Run liveness" below.
_IMPORT_LOCK_KEY = 7302000103
RUN_HOLDER_LOCK_KEY = 7302000102

_V1_DETAIL = (
    'Das Archiv hat nicht das Sicherungsformat 2. Archive im alten Format (.weave-backup.tar.gz) werden '
    'nicht mehr eingespielt; sie lassen sich nur mit dem vorherigen Release wiederherstellen (siehe '
    'docs/betrieb.md, Abschnitt Sicherung und Wiederherstellung).'
)
_TAMPERED_DETAIL = (
    'Das Archiv ist beschädigt oder wurde verändert und wird nicht eingespielt. Es wurden keine Daten geändert.'
)

_ROW_BATCH_SIZE = 500

# Reading budgets. They still apply after authentication (an
# archive is only as trustworthy as whoever knew its passphrase), and members
# are read whole: the member count, the manifest, every single member and
# every (decompressed) JSONL line are capped; object metadata from the archive is checked before it drives
# a loop (chunk_bytes 0 never ended rechunk).
_MAX_MANIFEST_BYTES = 1024 * 1024
# Above any object chunk or blob (mail originals are capped by the upload limit).
_MAX_MEMBER_BYTES = 256 * 1024 * 1024
_MIN_CHUNK_BYTES = 64 * 1024  # object_store never writes smaller chunks


class BackupError(Exception):
    """Base for every recoverable disaster-recovery engine error.

    `detail` is always a German, user-facing message -- the API layer is
    expected to surface it verbatim (design requirement: "all errors German
    and specific").
    """

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


class WrongPassphraseError(BackupError):
    pass


class IncompatibleArchiveError(BackupError):
    pass


class ArchiveTooLargeError(BackupError):
    pass


class TargetNotFreshError(BackupError):
    def __init__(self, detail: str, reasons: list[str]) -> None:
        super().__init__(detail)
        self.reasons = reasons


# --- Table policy -------------------------------------------------------

# Transient state excluded from every export/import cycle, one reason each
# (project convention: a one-line "why" per exclusion-list entry). Notably
# NOT here: a "lockouts" or "rate limit" table -- neither exists in this
# schema (lockout fields are three plain columns on `users`; rate limiting
# is Redis-only) -- and `alembic_version`, which is structurally excluded
# already because it isn't part of `Base.metadata` at all.
EXCLUDED_TABLES: dict[str, str] = {
    'sessions': (
        'login session cookies are worthless outside the process that '
        'issued them, and every import invalidates existing sessions '
        'anyway by wiping `users` (see this module\'s docstring)'
    ),
    'login_handoff_codes': (
        'single-use, ~1 minute TTL cross-service login codes -- always '
        'expired by the time any archive could realistically be restored'
    ),
    'backup_runs': (
        'a backup must not contain a record of the run that produced it, '
        'or resurrect another archive/target\'s own run history'
    ),
    'reingest_runs': (
        'admin re-ingest history of this installation (app/services/reingest.py); '
        'an archive must not resurrect another target\'s runs'
    ),
    'reingest_items': 'work list of a re-ingest run -- same reason as reingest_runs',
}

# table -> {column_name: (decrypt_fn, encrypt_fn)} for every `*_encrypted`
# column, reusing the existing purpose-bound Fernet helpers in
# app/services/security.py. `embedding_api_key_encrypted` and
# `rerank_api_key_encrypted` intentionally share one HKDF key domain/helper
# pair -- confirmed at their call sites in app/api/retrieval_provider.py,
# not an oversight.
ENCRYPTED_COLUMNS: dict[str, dict[str, tuple[Callable[[str], str], Callable[[str], str]]]] = {
    'auth_providers': {
        'client_secret_encrypted': (security.decrypt_client_secret, security.encrypt_client_secret),
    },
    'import_sources': {
        'credential_encrypted': (security.decrypt_import_credential, security.encrypt_import_credential),
    },
    'vl_connections': {
        'api_key_encrypted': (security.decrypt_vl_api_key, security.encrypt_vl_api_key),
    },
    'chat_provider_config': {
        'api_key_encrypted': (security.decrypt_chat_provider_api_key, security.encrypt_chat_provider_api_key),
    },
    'collection_llm_access': {
        'api_key_encrypted': (security.decrypt_chat_provider_api_key, security.encrypt_chat_provider_api_key),
    },
    'retrieval_provider_config': {
        'embedding_api_key_encrypted': (
            security.decrypt_retrieval_provider_api_key, security.encrypt_retrieval_provider_api_key,
        ),
        'rerank_api_key_encrypted': (
            security.decrypt_retrieval_provider_api_key, security.encrypt_retrieval_provider_api_key,
        ),
    },
    'managed_bots': {
        'auth_token_encrypted': (security.decrypt_managed_bot_auth_token, security.encrypt_managed_bot_auth_token),
    },
    'webhook_connections': {
        'secret_encrypted': (security.decrypt_webhook_secret, security.encrypt_webhook_secret),
    },
}

def backups_dir() -> Path:
    """Where export archives (and incoming import uploads) belong."""
    return settings.backup_dir


# --- Archive encryption (format 2) -----------------------------------------

@dataclass(frozen=True)
class _ArchiveKeys:
    archive: bytes
    check: bytes
    secret_columns: Fernet


def _derive_keys(passphrase: str, salt: bytes) -> _ArchiveKeys:
    master = PBKDF2HMAC(
        algorithm=hashes.SHA256(), length=32, salt=salt, iterations=PBKDF2_ITERATIONS,
    ).derive(passphrase.encode('utf-8'))

    def expand(info: bytes) -> bytes:
        return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=info).derive(master)

    return _ArchiveKeys(
        archive=expand(b'weave-backup-v2 archive'),
        check=expand(b'weave-backup-v2 key check'),
        secret_columns=Fernet(base64.urlsafe_b64encode(expand(b'weave-backup-v2 secret columns'))),
    )


def _segment_nonce(nonce_prefix: bytes, counter: int, final: bool) -> bytes:
    return nonce_prefix + struct.pack('>IB', counter, 1 if final else 0)


class _ArchiveEncryptor:
    """STREAM over AES-256-GCM (module docstring). `prefix` goes first;
    update() returns the sealed segments that are complete, finalize() the
    final segment. A segment is only sealed once more data follows it, so
    the final one -- possibly full-size, possibly empty -- carries the flag."""

    def __init__(self, passphrase: str) -> None:
        salt = os.urandom(_SALT_BYTES)
        self._nonce_prefix = os.urandom(_NONCE_PREFIX_BYTES)
        self.keys = _derive_keys(passphrase, salt)
        header = {
            'format_version': FORMAT_VERSION,
            'cipher': _CIPHER,
            'chunk_bytes': _SEGMENT_BYTES,
            'kdf': {
                'algorithm': _KDF_ALGORITHM,
                'iterations': PBKDF2_ITERATIONS,
                'salt': base64.b64encode(salt).decode('ascii'),
            },
            'nonce_prefix': base64.b64encode(self._nonce_prefix).decode('ascii'),
            'key_check': base64.b64encode(self.keys.check).decode('ascii'),
        }
        header_bytes = json.dumps(header, separators=(',', ':')).encode('utf-8')
        self.prefix = _MAGIC + struct.pack('>I', len(header_bytes)) + header_bytes
        self._aead = AESGCM(self.keys.archive)
        self._counter = 0
        self._buffer = bytearray()

    def _seal(self, data: bytes, final: bool) -> bytes:
        if self._counter >= _MAX_SEGMENTS:
            raise BackupError('Das Archiv ist zu groß.')
        nonce = _segment_nonce(self._nonce_prefix, self._counter, final)
        self._counter += 1
        return self._aead.encrypt(nonce, data, self.prefix)

    def update(self, data: bytes) -> bytes:
        self._buffer += data
        out = bytearray()
        while len(self._buffer) > _SEGMENT_BYTES:
            out += self._seal(bytes(self._buffer[:_SEGMENT_BYTES]), False)
            del self._buffer[:_SEGMENT_BYTES]
        return bytes(out)

    def finalize(self) -> bytes:
        sealed = self._seal(bytes(self._buffer), True)
        self._buffer.clear()
        return sealed


def _read_exact(source: BinaryIO, size: int) -> bytes:
    """Up to `size` bytes; fewer only at the end of the stream."""
    parts = []
    remaining = size
    while remaining:
        piece = source.read(remaining)
        if not piece:
            break
        parts.append(piece)
        remaining -= len(piece)
    return b''.join(parts)


class _CappedReader:
    """Counts what is read; ArchiveTooLargeError above `limit` bytes."""

    def __init__(self, source: BinaryIO, limit: int | None) -> None:
        self._source = source
        self._limit = limit
        self.bytes_read = 0

    def read(self, size: int) -> bytes:
        data = self._source.read(size)
        self.bytes_read += len(data)
        if self._limit is not None and self.bytes_read > self._limit:
            raise ArchiveTooLargeError('Das Archiv ist zu groß.')
        return data


def _b64_field(value, size: int) -> bytes:
    if not isinstance(value, str):
        raise ValueError(value)
    raw = base64.b64decode(value.encode('ascii'), validate=True)
    if len(raw) != size:
        raise ValueError(value)
    return raw


def _read_prefix(source: BinaryIO, passphrase: str) -> tuple[bytes, _ArchiveKeys, bytes]:
    """Read and check the clear prefix; the passphrase is checked against
    its key check value. Returns (prefix bytes, keys, nonce prefix). The
    prefix is authenticated later, as associated data of every segment."""
    if _read_exact(source, len(_MAGIC)) != _MAGIC:
        raise IncompatibleArchiveError(_V1_DETAIL)
    raw_length = _read_exact(source, 4)
    if len(raw_length) != 4:
        raise IncompatibleArchiveError(_TAMPERED_DETAIL)
    (length,) = struct.unpack('>I', raw_length)
    if not 0 < length <= _MAX_HEADER_BYTES:
        raise IncompatibleArchiveError(_TAMPERED_DETAIL)
    header_bytes = _read_exact(source, length)
    if len(header_bytes) != length:
        raise IncompatibleArchiveError(_TAMPERED_DETAIL)
    try:
        header = json.loads(header_bytes.decode('utf-8'))
        kdf = header['kdf']
        if not (
            isinstance(header, dict)
            and set(header) == {'format_version', 'cipher', 'chunk_bytes', 'kdf', 'nonce_prefix', 'key_check'}
            and header['format_version'] == FORMAT_VERSION and not isinstance(header['format_version'], bool)
            and header['cipher'] == _CIPHER
            and header['chunk_bytes'] == _SEGMENT_BYTES and not isinstance(header['chunk_bytes'], bool)
            and isinstance(kdf, dict) and set(kdf) == {'algorithm', 'iterations', 'salt'}
            and kdf['algorithm'] == _KDF_ALGORITHM
            and kdf['iterations'] == PBKDF2_ITERATIONS and not isinstance(kdf['iterations'], bool)
        ):
            raise ValueError('parameters')
        salt = _b64_field(kdf['salt'], _SALT_BYTES)
        nonce_prefix = _b64_field(header['nonce_prefix'], _NONCE_PREFIX_BYTES)
        key_check = _b64_field(header['key_check'], _KEY_CHECK_BYTES)
    except (ValueError, KeyError, TypeError, UnicodeDecodeError, binascii.Error) as exc:
        raise IncompatibleArchiveError(
            'Das Archiv hat einen ungültigen Kopf oder nicht unterstützte Verschlüsselungsparameter.'
        ) from exc
    keys = _derive_keys(passphrase, salt)
    if not hmac.compare_digest(keys.check, key_check):
        raise WrongPassphraseError('Die Passphrase ist falsch.')
    return _MAGIC + raw_length + header_bytes, keys, nonce_prefix


@dataclass
class VerifiedArchive:
    """The plaintext tar of a fully authenticated archive, in a private
    temp file under backups_dir()/incoming. `discard()` removes it; every
    caller does so once it is done with it, success or not."""

    path: Path
    manifest: dict
    secret_fernet: Fernet
    source_bytes: int

    def discard(self) -> None:
        self.path.unlink(missing_ok=True)


def incoming_dir() -> Path:
    return backups_dir() / 'incoming'


def clear_incoming() -> int:
    """Delete every leftover file in incoming/: it is per-pod
    scratch, and in a freshly started process no run can still use one."""
    removed = 0
    directory = incoming_dir()
    if not directory.is_dir():
        return 0
    for entry in directory.iterdir():
        if entry.is_file() or entry.is_symlink():
            entry.unlink(missing_ok=True)
            removed += 1
    return removed


def decrypt_archive(source: BinaryIO, passphrase: str, *, max_bytes: int | None = None) -> VerifiedArchive:
    """Decrypt and authenticate a whole format-2 archive from `source` into
    a private (0600) temp file, BEFORE anything else looks at its content.
    Wrong passphrase -> WrongPassphraseError; any other format, a changed,
    reordered, truncated or extended archive -> IncompatibleArchiveError;
    more than `max_bytes` of input -> ArchiveTooLargeError. The temp file is
    removed on every failure."""
    reader = _CappedReader(source, max_bytes)
    prefix, keys, nonce_prefix = _read_prefix(reader, passphrase)
    aead = AESGCM(keys.archive)
    directory = incoming_dir()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f'{uuid.uuid4()}.tar'
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, 'wb') as out:
            sealed_size = _SEGMENT_BYTES + _TAG_BYTES
            counter = 0
            current = _read_exact(reader, sealed_size)
            while True:
                following = _read_exact(reader, sealed_size) if len(current) == sealed_size else b''
                final = not following
                if len(current) < _TAG_BYTES or counter >= _MAX_SEGMENTS:
                    raise IncompatibleArchiveError(_TAMPERED_DETAIL)
                try:
                    out.write(aead.decrypt(_segment_nonce(nonce_prefix, counter, final), current, prefix))
                except InvalidTag as exc:
                    raise IncompatibleArchiveError(_TAMPERED_DETAIL) from exc
                counter += 1
                if final:
                    break
                current = following
            if reader.read(1):
                raise IncompatibleArchiveError(_TAMPERED_DETAIL)
        try:
            with _ArchiveTar.open(path, 'r:') as tar:
                manifest = _read_manifest(tar)
        except tarfile.TarError as exc:
            raise IncompatibleArchiveError('Das Archiv ist kein gültiges Sicherungsarchiv.') from exc
        _validate_format(manifest)
        return VerifiedArchive(path=path, manifest=manifest, secret_fernet=keys.secret_columns, source_bytes=reader.bytes_read)
    except BaseException:
        path.unlink(missing_ok=True)
        raise


class _ArchiveTar(tarfile.TarFile):
    _members_by_name: dict[str, tarfile.TarInfo] | None = None

    def getmember(self, name: str) -> tarfile.TarInfo:
        if self._members_by_name is None:
            self._members_by_name = {member.name: member for member in self.getmembers()}
        return self._members_by_name[name]


def open_archive(path: Path, passphrase: str) -> VerifiedArchive:
    """decrypt_archive for an archive file (CLI, tests)."""
    with Path(path).open('rb') as source:
        return decrypt_archive(source, passphrase)


def _read_member(tar: tarfile.TarFile, name: str, limit: int | None = None) -> bytes | None:
    """A whole member, refused above `limit` (default _MAX_MEMBER_BYTES);
    None for a non-file entry, KeyError when absent (like tar.extractfile)."""
    member = tar.getmember(name)
    if member.size > (_MAX_MEMBER_BYTES if limit is None else limit):
        raise IncompatibleArchiveError(f'Der Archiveintrag {name} ist zu groß.')
    extracted = tar.extractfile(member)
    return extracted.read() if extracted is not None else None


def _jsonl_rows(fileobj) -> Iterator[dict]:
    while True:
        try:
            raw_line = fileobj.readline(_MAX_MEMBER_BYTES + 1)
        except (OSError, EOFError, zlib.error) as exc:  # gzip member damaged
            raise IncompatibleArchiveError('Das Archiv enthält eine beschädigte Tabelle.') from exc
        if not raw_line:
            return
        if len(raw_line) > _MAX_MEMBER_BYTES:
            raise IncompatibleArchiveError('Das Archiv enthält eine zu große Tabellenzeile.')
        line = raw_line.strip()
        if line:
            yield json.loads(line)


def _table_member(tar: tarfile.TarFile, table_name: str):
    """The gzip-compressed JSONL of one table as a line-readable stream, or
    None when the archive has none."""
    try:
        raw = tar.extractfile(f'tables/{table_name}.jsonl.gz')
    except KeyError:
        return None
    return gzip.GzipFile(fileobj=raw, mode='rb') if raw is not None else None


def _max_members(manifest: dict, archive_bytes: int) -> int:
    tables = manifest.get('tables', {})
    if not isinstance(tables, dict) or not all(
        isinstance(rows, int) and not isinstance(rows, bool) and rows >= 0 for rows in tables.values()
    ):
        raise IncompatibleArchiveError('Die manifest.json des Archivs ist ungültig.')
    full_object_parts = archive_bytes // _MIN_CHUNK_BYTES
    return 1 + len(tables) + sum(tables.values()) + full_object_parts


def _read_manifest(tar: tarfile.TarFile) -> dict:
    first = tar.next()
    data = None
    if first is not None and first.name == 'manifest.json':
        if first.size > _MAX_MANIFEST_BYTES:
            raise IncompatibleArchiveError('Der Archiveintrag manifest.json ist zu groß.')
        extracted = tar.extractfile(first)
        data = extracted.read() if extracted is not None else None
    if data is None:
        raise IncompatibleArchiveError(
            'Das Archiv enthält keine manifest.json und ist kein gültiges Sicherungsarchiv.'
        )
    manifest = json.loads(data.decode('utf-8'))
    if not isinstance(manifest, dict):
        raise IncompatibleArchiveError('Die manifest.json des Archivs ist ungültig.')
    # Counted before any lookup reads every member header, so a flood of
    # tiny members fails before it fills memory.
    limit = _max_members(manifest, os.fstat(tar.fileobj.fileno()).st_size)
    for count, _member in enumerate(tar, start=1):
        if count > limit:
            raise IncompatibleArchiveError(f'Das Archiv enthält mehr als {limit} Einträge.')
    return manifest


def _validate_format(manifest: dict) -> None:
    if manifest.get('format_version') != FORMAT_VERSION:
        raise IncompatibleArchiveError(
            f'Nicht unterstützte Archivversion: {manifest.get("format_version")!r} '
            f'(erwartet: {FORMAT_VERSION}).'
        )


def _current_alembic_revision(db: Session) -> str | None:
    """The target's own currently-applied Alembic revision, used as a proxy
    for "head" on both sides of the compatibility check (see module
    docstring's design-doc discrepancy note): avoids loading an Alembic
    `Config`/`ScriptDirectory` inside the running API process, and after a
    normal startup (migrations run once before the app serves traffic) the
    applied revision already equals head anyway. Returns None if the table
    doesn't exist yet (e.g. a test database created via
    `Base.metadata.create_all` rather than real Alembic migrations) -- the
    compatibility check is skipped rather than failing closed in that case.
    """
    try:
        return db.execute(text('SELECT version_num FROM alembic_version')).scalar()
    except Exception:
        return None


def _revision_ordinal(revision: str | None) -> int | None:
    """This repo's revisions are named `NNNN_description` in strictly
    increasing numeric order (see e.g. 0031_backup_runs's own docstring) --
    the leading number is a total order good enough for "is the archive
    older than or equal to the target", without needing an Alembic
    `ScriptDirectory` walk."""
    if not revision:
        return None
    prefix = revision.split('_', 1)[0]
    return int(prefix) if prefix.isdigit() else None


def _check_alembic_compatible(archive_revision: str | None, target_revision: str | None) -> None:
    archive_ordinal = _revision_ordinal(archive_revision)
    target_ordinal = _revision_ordinal(target_revision)
    if archive_ordinal is None or target_ordinal is None:
        logger.warning(
            'could not compare alembic revisions (archive=%r, target=%r); skipping the compatibility check',
            archive_revision, target_revision,
        )
        return
    if archive_ordinal > target_ordinal:
        raise IncompatibleArchiveError(
            f'Das Archiv stammt von einer neueren Datenbank-Version (Migration {archive_revision}) als '
            f'dieses Ziel (Migration {target_revision}). Bitte zuerst die Ziel-Installation aktualisieren.'
        )


# --- Target freshness ------------------------------------------------------

def target_state(db: Session) -> dict:
    """{'fresh': bool, 'reasons': [German strings]} -- whether `import_backup`
    would refuse this target without `force=True`.

    Freshness must match exactly what `import_backup`'s wipe step touches --
    every table in `_exported_tables()` -- not just a hand-picked subset of
    "interesting" models, or a target with real pre-existing data in a table
    outside that subset (e.g. a configured `AuthProvider`) would be reported
    'fresh' and get silently wiped without `force=True`. The single
    exception is the bootstrap admin's own row in `users`, which is expected
    to exist on every freshly-installed target and is not itself a sign of
    non-freshness.
    """
    # Friendlier, specific wording for the tables an admin is most likely to
    # recognize; every other importable table still gets a generic reason
    # below so freshness always matches the wipe exactly.
    friendly_reasons = {
        'jobs': 'Es sind bereits Dokumente (Jobs) vorhanden.',
        'collections': 'Es sind bereits Sammlungen vorhanden.',
        'import_sources': 'Es sind bereits Confluence-Quellen vorhanden.',
        'managed_bots': 'Es sind bereits verwaltete Bots vorhanden.',
        'technical_identities': 'Es sind bereits technische Identitäten vorhanden.',
        'client_certificates': 'Es sind bereits Client-Zertifikate vorhanden.',
    }
    reasons: list[str] = []
    for table in _exported_tables():
        count = db.scalar(select(func.count()).select_from(table)) or 0
        if table.name == 'users':
            if count > 1:
                reasons.append(
                    f'Es sind bereits {count} Benutzerkonten vorhanden (mehr als der Bootstrap-Administrator).'
                )
            continue
        if count > 0:
            reasons.append(friendly_reasons.get(table.name, f'Tabelle "{table.name}" enthält bereits {count} Zeile(n).'))
    return {'fresh': not reasons, 'reasons': reasons}


# --- Table helpers ----------------------------------------------------------

def _backfill_legacy_bot_grants(db: Session, legacy: dict[str, list[str]]) -> None:
    """Restore counterpart of migration 0036: every known team name of an
    archived bot becomes a user grant; unknown names are skipped."""
    team_id_by_name = {name: team_id for team_id, name in db.execute(select(Team.id, Team.name)).all()}
    for bot_id, teams in legacy.items():
        for team_id in dict.fromkeys(team_id_by_name[name] for name in teams if name in team_id_by_name):
            db.add(BotGrant(bot_id=bot_id, team_id=team_id, role=BotRole.USER))
    db.flush()


def _job_settings(processing_info) -> dict:
    info = processing_info if isinstance(processing_info, dict) else {}
    return info.get('settings') if isinstance(info.get('settings'), dict) else {}


def _scope_legacy_page_states(db: Session) -> None:
    """Restore counterpart of migration 0040: an archive from before it kept
    one Confluence page state per (source, page). Each row moves to the
    knowledge space of its job (and goes with a deleted space; it stays
    without a space only when its job has none), and each space that had
    lost its row to another space gets one back from its newest still
    imported page job -- otherwise a sync would chain onto or skip against
    another space's copy of the page (ADR 0008)."""
    states = ImportPageState.__table__
    collection_ids = set(db.scalars(select(Collection.id)).all())
    jobs = db.execute(
        select(Job.id, Job.import_run_id, Job.original_filename, Job.processing_info).order_by(Job.created_at.asc())
    ).all()
    space_of_job = {}
    for job in jobs:
        value = _job_settings(job.processing_info).get('collection_id')
        space_of_job[job.id] = value if isinstance(value, str) and value else None

    for state_id, job_id in db.execute(select(states.c.id, states.c.job_id).where(states.c.job_id.is_not(None))).all():
        collection_id = space_of_job.get(job_id)
        if collection_id is None:
            continue
        if collection_id in collection_ids:
            db.execute(states.update().where(states.c.id == state_id).values(collection_id=collection_id))
        else:
            db.execute(states.delete().where(states.c.id == state_id))

    source_by_run = dict(
        db.execute(select(ImportRun.id, ImportRun.source_id).where(ImportRun.source_id.is_not(None))).all()
    )
    withdrawn = set(db.scalars(select(KnowledgeWithdrawal.job_id)).all())
    latest: dict[tuple, tuple] = {}
    for job in jobs:
        job_settings = _job_settings(job.processing_info)
        import_info = job_settings.get('import') if isinstance(job_settings.get('import'), dict) else {}
        page_id = import_info.get('source_page_id')
        source_id = source_by_run.get(job.import_run_id)
        collection_id = space_of_job[job.id]
        if (
            source_id is None or job.id in withdrawn or job_settings.get('mode') != 'import'
            or not isinstance(page_id, str) or not page_id
            or not isinstance(import_info.get('source_page_version'), int)
            or (collection_id is not None and collection_id not in collection_ids)
        ):
            continue
        latest[(source_id, collection_id, page_id)] = (job, import_info)  # ascending created_at: last wins

    tracked = {tuple(row) for row in db.execute(select(states.c.source_id, states.c.collection_id, states.c.page_id))}
    now = datetime.now(timezone.utc)
    for (source_id, collection_id, page_id), (job, import_info) in latest.items():
        if (source_id, collection_id, page_id) in tracked:
            continue
        db.execute(states.insert().values(
            id=str(uuid.uuid4()), source_id=source_id, collection_id=collection_id, page_id=page_id,
            page_version=import_info['source_page_version'], job_id=job.id, title=job.original_filename,
            url=str(import_info.get('source_url') or '')[:2048], updated_at=now,
        ))


def _exported_tables() -> list[Table]:
    return [t for t in Base.metadata.sorted_tables if t.name not in EXCLUDED_TABLES]


def _self_referential_columns(table: Table) -> list[str]:
    names = []
    for column in table.columns:
        for fk in column.foreign_keys:
            if fk.column.table is table:
                names.append(column.name)
    return names


def _pk_values(table: Table, row: dict) -> dict:
    return {column.name: row[column.name] for column in table.primary_key.columns}


def _add_bytes(tar: tarfile.TarFile, arcname: str, data: bytes) -> None:
    info = tarfile.TarInfo(name=arcname)
    info.size = len(data)
    info.mtime = int(datetime.now(timezone.utc).timestamp())
    tar.addfile(info, io.BytesIO(data))


# --- Objects in S3 ---------------------------------------------------------------

_OBJECT_PARTS_KEY = '$object_parts'
_OBJECT_MISSING_KEY = '$object_missing'
_MAX_LISTED_IDS = 20


def _id_list(ids: list[str]) -> str:
    return ', '.join(ids[:_MAX_LISTED_IDS]) + (' …' if len(ids) > _MAX_LISTED_IDS else '')


def _objects_without_chunks(db: Session) -> list[str]:
    return list(db.scalars(
        select(StoredObject.id)
        .where(
            StoredObject.backend == 'db', StoredObject.size_bytes > 0,
            ~exists().where(StoredObjectChunk.object_id == StoredObject.id),
        )
        .order_by(StoredObject.id)
    ))


def _iter_object_parts(tar: tarfile.TarFile, object_id: str, parts: int) -> Iterator[bytes]:
    for seq in range(parts):
        try:
            data = _read_member(tar, f'objects/{object_id}/{seq}.bin')
        except KeyError as exc:
            raise IncompatibleArchiveError(
                'Das Archiv ist unvollständig oder beschädigt (fehlender Objekt-Eintrag).'
            ) from exc
        yield data or b''


def _check_object_metadata(row: dict, parts) -> None:
    """stored_objects values from the archive drive rechunk and every later
    chunked read: they must be integers in range."""
    def bounded(value, low: int, high: int) -> bool:
        return isinstance(value, int) and not isinstance(value, bool) and low <= value <= high

    if not (
        bounded(row.get('chunk_bytes'), _MIN_CHUNK_BYTES, _MAX_MEMBER_BYTES)
        and bounded(row.get('size_bytes'), 0, 2**63 - 1)
        and (parts is None or bounded(parts, 0, row['size_bytes']))
    ):
        raise IncompatibleArchiveError('Das Archiv ist beschädigt (ungültige Objekt-Metadaten).')


def _restore_s3_object(tar: tarfile.TarFile, row: dict, parts: int | None) -> Iterator[bytes] | None:
    """Put an archived S3 object into the target's configured backend and
    point `row` at it. Returns the chunks to insert after the row for the
    'db' backend, None when the bytes went to S3. A fresh key, never the
    source's: the source instance may use the same bucket. Keys of a
    rolled-back import stay behind for `python -m app.cli storage sweep`."""
    if parts is None:
        raise IncompatibleArchiveError('Das Archiv ist unvollständig oder beschädigt (fehlender Objekt-Eintrag).')
    chunks = _iter_object_parts(tar, row['id'], parts)
    if settings.object_storage_backend == 's3':
        row['storage_key'] = object_store.new_s3_key()
        object_store.s3_upload_file(
            io.BufferedReader(object_store.IterReader(chunks)), row['storage_key'], row.get('content_type')
        )
        return None
    row['backend'] = 'db'
    row['storage_key'] = None
    return object_store.rechunk(chunks, row['chunk_bytes'])


# --- Row <-> JSONL encoding ---------------------------------------------------

def _encode_row(table: Table, mapping, tar: tarfile.TarFile, export_fernet: Fernet) -> dict:
    data: dict = {}
    for column in table.columns:
        value = mapping[column.name]
        if isinstance(column.type, LargeBinary):
            if value is None:
                data[column.name] = None
            else:
                pk = '-'.join(str(mapping[c.name]) for c in table.primary_key.columns)
                member_path = f'blobs/{table.name}/{pk}.bin'
                _add_bytes(tar, member_path, value)
                data[column.name] = {'$blob': member_path}
            continue
        if isinstance(value, datetime):
            data[column.name] = value.isoformat()
            continue
        data[column.name] = value

    for column_name, (decrypt_fn, _encrypt_fn) in ENCRYPTED_COLUMNS.get(table.name, {}).items():
        if data.get(column_name):
            try:
                plaintext = decrypt_fn(data[column_name])
            except ValueError as exc:
                raise BackupError(
                    f'Feld {table.name}.{column_name} konnte mit dem aktuellen Schlüssel nicht entschlüsselt '
                    'werden -- Export abgebrochen.'
                ) from exc
            data[column_name] = export_fernet.encrypt(plaintext.encode('utf-8')).decode('utf-8')

    return data


def _decode_row(
    table: Table,
    data: dict,
    tar: tarfile.TarFile,
    archive_fernet: Fernet,
    warnings: list[str],
) -> dict:
    known_columns = {column.name for column in table.columns}
    for key in data:
        if key not in known_columns:
            message = f'Tabelle {table.name}: unbekannte Spalte "{key}" im Archiv wurde ignoriert.'
            if message not in warnings:
                warnings.append(message)

    row: dict = {}
    for column in table.columns:
        if column.name not in data:
            continue  # column default / server_default applies
        raw = data[column.name]
        if isinstance(column.type, LargeBinary):
            if raw is None:
                row[column.name] = None
            elif isinstance(raw, dict) and '$blob' in raw:
                try:
                    row[column.name] = _read_member(tar, raw['$blob'])
                except KeyError as exc:
                    raise IncompatibleArchiveError(
                        'Das Archiv ist unvollständig oder beschädigt (fehlender Blob-Eintrag).'
                    ) from exc
            else:
                row[column.name] = None
            continue
        if isinstance(column.type, DateTime) and isinstance(raw, str):
            row[column.name] = datetime.fromisoformat(raw)
            continue
        row[column.name] = raw

    for column_name, (_decrypt_fn, encrypt_fn) in ENCRYPTED_COLUMNS.get(table.name, {}).items():
        if row.get(column_name):
            try:
                plaintext = archive_fernet.decrypt(row[column_name].encode('utf-8')).decode('utf-8')
            except InvalidToken as exc:
                raise WrongPassphraseError(
                    'Ein verschlüsseltes Feld konnte mit dieser Passphrase nicht entschlüsselt werden.'
                ) from exc
            row[column_name] = encrypt_fn(plaintext)

    return row


# --- Export -------------------------------------------------------------

class _ChunkSink:
    """Write target of a streaming tarfile: collects what tarfile writes so
    the export generator can hand it out piece by piece."""

    def __init__(self) -> None:
        self._buffer = bytearray()

    def write(self, data: bytes) -> int:
        self._buffer += data
        return len(data)

    def take(self) -> bytes:
        data = bytes(self._buffer)
        self._buffer.clear()
        return data

    # Not __len__: an empty sink would be falsy, and tarfile.open() treats a
    # falsy fileobj as "nothing to open".
    @property
    def size(self) -> int:
        return len(self._buffer)


# Yield to the caller (HTTP response, file) whenever this much compressed
# output has piled up.
_STREAM_CHUNK_BYTES = 1024 * 1024


def _begin_consistent_snapshot(db: Session) -> None:
    """Read every table from ONE point in time. On PostgreSQL the export
    runs in a REPEATABLE READ, READ ONLY transaction: without it each table
    would be read at its own moment, and a document uploaded meanwhile could
    land in the archive with its job row but without its stored object --
    the import would then fail on the foreign key. Must run before the
    session's first query. SQLite (tests, local development) has a single
    writer anyway."""
    if db.get_bind().dialect.name != 'postgresql':
        return
    db.connection(execution_options={'isolation_level': 'REPEATABLE READ'})
    db.execute(text('SET TRANSACTION READ ONLY'))


def iter_export_backup(
    db: Session,
    *,
    passphrase: str,
    progress_cb: Callable[[str, int], None] | None = None,
    manifest_out: dict | None = None,
) -> Iterator[bytes]:
    """See _iter_export_backup. S3 is not part of the database snapshot, so
    the whole export holds object_store.s3_deletion_lock (shared): no S3 key
    of a row the snapshot still sees is deleted until it is done."""
    with object_store.s3_deletion_lock(db, shared=True):
        yield from _iter_export_backup(
            db, passphrase=passphrase, progress_cb=progress_cb, manifest_out=manifest_out
        )


def _iter_export_backup(
    db: Session,
    *,
    passphrase: str,
    progress_cb: Callable[[str, int], None] | None = None,
    manifest_out: dict | None = None,
) -> Iterator[bytes]:
    """Generate an encrypted, authenticated archive of every included table, piece by
    piece, from one consistent snapshot (see _begin_consistent_snapshot).
    Nothing is stored: the caller streams the pieces to an HTTP response or
    a file. `manifest_out`, if given, receives the manifest written into the
    archive and, at the end, the `warnings` and the number of
    `missing_objects` of the export.

    Table rows are fetched from the database in batches (`yield_per`, see
    `_ROW_BATCH_SIZE`) rather than loaded all at once; each table's JSONL is
    staged to a temp file and then streamed into the tar via `tarfile.add`
    (which reads it back in chunks), so no single table's serialized text
    needs to be held in memory as one block. The one bounded exception is a
    large-blob column's bytes (`stored_object_chunks.data`, at most one
    object chunk; `mail_messages.raw_content`): one row's blob is held in
    memory for the duration of writing its own archive entry. The encryptor
    holds at most one 1 MiB segment.
    """
    _begin_consistent_snapshot(db)
    from app.services.reingest import active_run as active_reingest_run

    if active_reingest_run(db) is not None:
        # Jobs mid-re-ingest carry state only the re-ingest restores
        # (settings.reingest); an archive must not freeze them like that.
        raise BackupError(
            'Es läuft gerade ein Re-Ingest. Bitte warten Sie, bis er abgeschlossen ist, oder brechen Sie ihn ab.'
        )
    progress_cb = progress_cb or (lambda table, rows_done: None)
    tables = _exported_tables()

    encryptor = _ArchiveEncryptor(passphrase)
    export_fernet = encryptor.keys.secret_columns

    manifest = {
        'format_version': FORMAT_VERSION,
        'created_at': datetime.now(timezone.utc).isoformat(),
        'source': {
            'alembic_revision': _current_alembic_revision(db),
            'instance_name': settings.app_name,
        },
        'tables': {table.name: (db.scalar(select(func.count()).select_from(table)) or 0) for table in tables},
    }
    if manifest_out is not None:
        manifest_out.update(manifest)

    missing_objects = _objects_without_chunks(db)
    s3_objects = s3_missing = 0
    sink = _ChunkSink()

    def sealed() -> bytes:
        return encryptor.update(sink.take())

    yield encryptor.prefix
    with tempfile.TemporaryDirectory(prefix='weave-backup-export-') as stage_dir:
        stage = Path(stage_dir)
        with tarfile.open(fileobj=sink, mode='w|') as tar:
            _add_bytes(tar, 'manifest.json', json.dumps(manifest, indent=2).encode('utf-8'))

            for table in tables:
                rows_done = 0
                jsonl_path = stage / f'{table.name}.jsonl.gz'
                with gzip.open(jsonl_path, 'wt', encoding='utf-8') as handle:
                    result = db.execute(select(table), execution_options={'yield_per': _ROW_BATCH_SIZE})
                    for mapping in result.mappings():
                        data = _encode_row(table, mapping, tar, export_fernet)
                        if table.name == 'stored_objects' and mapping['backend'] == 's3':
                            # Part by part, handing out the sink in between,
                            # so a large object is never buffered whole.
                            parts = 0
                            s3_objects += 1
                            try:
                                for part in object_store.s3_iter(mapping['storage_key'], mapping['chunk_bytes']):
                                    _add_bytes(tar, f"objects/{mapping['id']}/{parts}.bin", part)
                                    parts += 1
                                    if sink.size >= _STREAM_CHUNK_BYTES and (piece := sealed()):
                                        yield piece
                                data[_OBJECT_PARTS_KEY] = parts
                            except object_store.ObjectNotFoundError as exc:
                                logger.warning('backup export: object %s has no content: %s', mapping['id'], exc)
                                missing_objects.append(mapping['id'])
                                s3_missing += 1
                                data[_OBJECT_MISSING_KEY] = True
                        handle.write(json.dumps(data, ensure_ascii=False))
                        handle.write('\n')
                        rows_done += 1
                        if rows_done % _ROW_BATCH_SIZE == 0:
                            progress_cb(table.name, rows_done)
                        if sink.size >= _STREAM_CHUNK_BYTES and (piece := sealed()):
                            yield piece
                if table.name == 'stored_objects' and s3_objects and s3_missing == s3_objects:
                    raise BackupError(
                        f'Keines der {s3_objects} Objekte im S3-Speicher wurde gefunden. Bitte Bucket und Endpunkt '
                        '(S3_BUCKET, S3_ENDPOINT_URL) prüfen. Es wurde keine Sicherung erstellt.'
                    )
                tar.add(str(jsonl_path), arcname=f'tables/{table.name}.jsonl.gz')
                jsonl_path.unlink(missing_ok=True)
                progress_cb(table.name, rows_done)
                if sink.size >= _STREAM_CHUNK_BYTES and (piece := sealed()):
                    yield piece
    if manifest_out is not None:
        manifest_out['missing_objects'] = len(missing_objects)
        manifest_out['warnings'] = [
            f'{len(missing_objects)} Objekt(e) fehlen im Objektspeicher und sind nur ohne Inhalt in der Sicherung: '
            f'{_id_list(missing_objects)}'
        ] if missing_objects else []
    # Closing the tar above flushed its last blocks; the final segment
    # seals the rest (always present, possibly empty).
    yield sealed() + encryptor.finalize()


def export_backup(
    db: Session,
    *,
    passphrase: str,
    out_path: Path,
    progress_cb: Callable[[str, int], None] | None = None,
) -> dict:
    """Write the archive of iter_export_backup to `out_path` (the CLI's
    path). Returns the manifest that was written into it, plus `warnings` and
    `missing_objects`."""
    manifest: dict = {}
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = out_path.with_name(out_path.name + '.part')
    with tmp_out.open('wb') as handle:
        for chunk in iter_export_backup(db, passphrase=passphrase, progress_cb=progress_cb, manifest_out=manifest):
            handle.write(chunk)
    tmp_out.replace(out_path)
    return manifest


# --- Inspect (validate without importing) ------------------------------------

def inspect_backup(path: Path, passphrase: str) -> dict:
    """Decrypt and authenticate an archive file WITHOUT importing anything
    and return its manifest; the temp plaintext is removed again."""
    archive = open_archive(path, passphrase)
    archive.discard()
    return archive.manifest


# --- Admin identity policy ---------------------------------------------------

def _is_admin_identity_match(row: dict, importing_admin: dict) -> bool:
    """See module docstring's "Admin identity policy" section. True if `row`
    is an exported user whose username OR e-mail (case-insensitive) matches
    the importing admin's own account."""
    username = row.get('username')
    email = row.get('email')
    same_username = isinstance(username, str) and username.strip().lower() == importing_admin['username'].strip().lower()
    same_email = isinstance(email, str) and email.strip().lower() == importing_admin['email'].strip().lower()
    return same_username or same_email or _is_same_sso_identity(row, importing_admin)


def _is_same_sso_identity(row: dict, importing_admin: dict) -> bool:
    sso = importing_admin['sso']
    return bool(sso) and all(row.get(key) == sso[key] for key in ('oidc_provider_id', 'oidc_subject'))


def _archived_sso_identity(tar: tarfile.TarFile, admin: User) -> dict:
    provider = admin.oidc_provider
    archived = _table_member(tar, 'auth_providers')
    if admin.password_hash is not None or provider is None or not admin.oidc_subject or archived is None:
        return {}
    for row in _jsonl_rows(archived):
        if (
            row.get('enabled') and row.get('client_id') == provider.client_id
            and str(row.get('issuer_url')).rstrip('/') == provider.issuer_url.rstrip('/')
        ):
            return {
                'oidc_provider_id': row['id'],
                'oidc_subject': admin.oidc_subject,
                'oidc_object_id': admin.oidc_object_id,
                'oidc_validated_at': admin.oidc_validated_at,
                'oidc_assignment_pending': False,
            }
    return {}


def _require_admin_sign_in(tar: tarfile.TarFile, importing_admin: dict) -> None:
    if importing_admin['password_hash'] is not None or importing_admin['sso']:
        return
    users = _table_member(tar, 'users')
    if users is None or not any(_is_admin_identity_match(row, importing_admin) for row in _jsonl_rows(users)):
        raise BackupError(
            'Ihr Konto hat kein lokales Passwort, und das Archiv enthält weder dieses Konto noch einen aktiven '
            'Eintrag seines Identitätsanbieters. Nach der Wiederherstellung könnten Sie sich nicht mehr anmelden. '
            'Bitte verwenden Sie ein Administratorkonto mit lokalem Passwort. Es wurden keine Daten geändert.'
        )


# --- Transient/lease state reset --------------------------------------------

def _reset_running_import_runs(db: Session) -> None:
    """A restored ImportRun that was RUNNING has no live worker resuming it
    -- mark it FAILED with a note instead of leaving a run stuck "running"
    forever. FINISHED/FAILED/CANCELLED/PENDING rows are left untouched."""
    table = ImportRun.__table__
    db.execute(
        table.update()
        .where(table.c.status == ImportRunStatus.RUNNING.value)
        .values(
            status=ImportRunStatus.FAILED.value,
            error_message='Abgebrochen durch Wiederherstellung aus einer Sicherung.',
        )
    )


def _backfill_legacy_job_lineage(db: Session) -> None:
    """Archive from before 0068_job_lineage: same derivation as that
    migration (lineage = first version of the previous_job_id chain), and the
    same refusal of an ambiguous chain -- a cycle or one version held by
    several jobs of a lineage -- instead of guessing a head."""
    rows = db.execute(select(Job.id, Job.previous_job_id, Job.document_version)).all()
    children: dict[str, list[str]] = {}
    roots = []
    for job_id, previous_job_id, _version in rows:
        if previous_job_id is None:
            roots.append(job_id)
        else:
            children.setdefault(previous_job_id, []).append(job_id)
    lineage: dict[str, str] = {}
    for root in roots:
        stack = [root]
        while stack:
            current = stack.pop()
            lineage[current] = root
            stack.extend(children.get(current, ()))
    versions: dict[tuple[str, int], int] = {}
    for job_id, _previous, version in rows:
        if job_id in lineage:
            versions[(lineage[job_id], version)] = versions.get((lineage[job_id], version), 0) + 1
    if len(lineage) != len(rows) or any(count > 1 for count in versions.values()):
        raise IncompatibleArchiveError(
            'Die Versionsketten der Dokumente im Archiv sind nicht eindeutig (Zyklus oder doppelte '
            'Versionsnummer in einer Kette). Bitte die Ketten in der Quellinstallation korrigieren '
            '(docs/betrieb.md Abschnitt 6.3) und erneut sichern.'
        )
    for job_id, root in lineage.items():
        if job_id != root:
            db.execute(update(Job).where(Job.id == job_id).values(lineage_id=root))


def requeue_releases_for_index_rebuild(db: Session) -> int:
    """Re-queue delivery for every DocumentRelease whose job has NOT been
    withdrawn from Knowledge, through the existing publication outbox (see
    app/services/publications.py, app/workers/publication_tasks.py) -- the
    stored event payload/markdown snapshot digest is left untouched, only
    the outbox state (`status`, `attempts`, `error_message`, `next_attempt_at`) is reset, so
    Knowledge re-indexes everything the next time a worker processes the
    outbox with no separate rebuild code path.

    Every restored release's lease belonged to a worker process that no
    longer exists, so lease fields are cleared unconditionally -- including
    for withdrawn releases, which are intentionally left out of the
    status/attempts reset below.

    This only sets DB rows to pending; it does NOT call
    `reconcile_due_releases()` or dispatch a Celery task itself. Actual
    redelivery still needs a running ingest worker -- see this function's
    caller for the report note the API/UI must surface when no worker is
    running (the harness's own local stack does not run one). It DOES,
    however, best-effort dispatch `notify_collection_registry_changed` for
    every collection with a requeued release -- same
    `publication_configured()`-guarded, try/except-wrapped Celery `.delay`
    pattern as every other call site (see app/api/routes.py,
    app/api/auth.py) -- so Knowledge's own registry cache is nudged
    immediately instead of only picking up the change on its next periodic
    poll (an already-documented fallback, not this function's job to rely
    on when a cheap nudge is just as easy to send).
    """
    releases = DocumentRelease.__table__
    db.execute(releases.update().values(lease_token=None, lease_until=None))
    withdrawn_job_ids = select(KnowledgeWithdrawal.job_id)
    # Only the version Knowledge should serve: a release whose lineage has a
    # newer release is superseded and never delivered again.
    superseded_job_ids = select(Job.id).where(document_freshness.newer_release_exists())
    eligible = and_(releases.c.job_id.not_in(withdrawn_job_ids), releases.c.job_id.not_in(superseded_job_ids))

    collection_slugs: set[str] = set()
    for (payload,) in db.execute(select(releases.c.payload).where(eligible)):
        if isinstance(payload, dict):
            slug = (payload.get('frontmatter') or {}).get('collection')
            if isinstance(slug, str) and slug:
                collection_slugs.add(slug)

    result = db.execute(
        releases.update()
        .where(eligible)
        .values(status='pending', attempts=0, error_message=None, next_attempt_at=datetime.now(timezone.utc))
    )
    # A document Knowledge still has ignores the repeated release, its
    # restored classification and review dates included.
    document_freshness.queue_metadata_update(db, ~document_freshness.newer_release_exists())

    if collection_slugs and publication_tasks.publication_configured():
        for slug in sorted(collection_slugs):
            try:
                publication_tasks.notify_collection_registry_changed.delay(slug)
            except Exception:  # pragma: no cover - notification must never break the import
                logger.exception('Knowledge registry notification failed for collection %s during import', slug)

    return result.rowcount or 0


# Public alias reused by app/api/knowledge_maintenance.py's manual
# "Index aus Freigaben neu aufbauen" admin action -- the leading-underscore
# name stays as an alias for this module's own existing callers/tests
# rather than being renamed everywhere for a purely cosmetic churn.
_requeue_releases_for_index_rebuild = requeue_releases_for_index_rebuild


def requeue_collection_releases_for_reindex(
    db: Session, collection_id: str, user_id: str | None = None,
) -> list[str]:
    """Re-queue delivery for every non-withdrawn DocumentRelease of one
    collection and mark each for a forced re-index (2026-09-22 incident
    follow-up: 'Wissensbereich neu indizieren').

    Kept as a separate function rather than an optional filter on
    `requeue_releases_for_index_rebuild` above, so that function's tested,
    single-statement bulk UPDATE (used by disaster-recovery import) stays
    untouched. Unlike that function, this one also sets
    `payload['reindex'] = True` on each matched release (see
    contracts/events/document.released.md) so Knowledge replaces already-
    indexed chunks instead of skipping them as a duplicate delivery -- a
    JSON dict merge, which needs a per-row Python loop rather than a single
    UPDATE, since this codebase's tests run against both SQLite and
    Postgres (see `_load_visible_job`'s FOR UPDATE comment in
    app/api/portal.py).

    Returns the requeued release ids (not just a count) so the caller can
    best-effort dispatch `deliver_release.delay` for each one without a
    second query.
    """
    collection_id_expr = Job.processing_info['settings']['collection_id'].as_string()
    withdrawn_job_ids = select(KnowledgeWithdrawal.job_id)
    releases = db.scalars(
        select(DocumentRelease)
        .join(Job, Job.id == DocumentRelease.job_id)
        .where(
            collection_id_expr == collection_id,
            DocumentRelease.job_id.not_in(withdrawn_job_ids),
            ~document_freshness.newer_release_exists(),
        )
    ).all()
    now = datetime.now(timezone.utc)
    for release in releases:
        # Only clear a lease that has already expired (or was never set) -- same
        # guard as reindex_portal_document -- so we don't wipe an in-flight
        # worker's active lease token out from under it mid-delivery.
        if release.lease_until is None or aware_utc(release.lease_until) <= now:
            release.lease_token = None
            release.lease_until = None
        release.status = 'pending'
        release.attempts = 0
        release.next_attempt_at = now
        # Clear a stale error from a prior failure, matching reindex_portal_document
        # and retry_release's outbox resets.
        document_freshness.reset_release_error(release, user_id)
        payload = release.payload if isinstance(release.payload, dict) else {}
        payload['reindex'] = True
        release.payload = payload
        flag_modified(release, 'payload')
    return [release.id for release in releases]


# --- Import -------------------------------------------------------------

def import_backup(
    db: Session,
    *,
    archive: VerifiedArchive,
    importing_admin_id: str,
    force: bool = False,
    progress_cb: Callable[[str, int], None] | None = None,
) -> dict:
    """Restore an authenticated archive (decrypt_archive) onto `db` in ONE
    transaction and commit it; any failure rolls everything back, so a
    failed restore leaves the target exactly as it was. The commit happens
    while object_store.s3_deletion_lock (shared) is still held: restored S3
    objects belong to rows that are not committed yet, and `storage sweep`
    must not take them for orphans until they are. The caller
    still discards `archive`."""
    with object_store.s3_deletion_lock(db, shared=True):
        try:
            report = _import_backup(
                db, archive=archive, importing_admin_id=importing_admin_id, force=force, progress_cb=progress_cb,
            )
            db.commit()
        except BaseException:
            db.rollback()
            raise
    return report


def _lock_import(db: Session) -> None:
    """At most one restore at a time, whoever runs it (API on any pod, CLI):
    a transaction-level advisory lock, released by the commit/rollback."""
    if db.get_bind().dialect.name != 'postgresql':
        return  # SQLite (tests, local development): one writer anyway
    if not db.scalar(text('SELECT pg_try_advisory_xact_lock(:key)'), {'key': _IMPORT_LOCK_KEY}):
        raise BackupError('Es läuft bereits eine Wiederherstellung.')


def _import_backup(
    db: Session,
    *,
    archive: VerifiedArchive,
    importing_admin_id: str,
    force: bool = False,
    progress_cb: Callable[[str, int], None] | None = None,
) -> dict:
    """Restore `archive` onto `db`. See this module's docstring for the
    admin-identity and session-invalidation rules, and
    `_requeue_releases_for_index_rebuild` for the index-rebuild step.
    Everything runs inside the caller's transaction (import_backup).
    """
    progress_cb = progress_cb or (lambda table, rows_done: None)
    _lock_import(db)

    # A plain, seekable tar: every member is read directly at its offset.
    with _ArchiveTar.open(archive.path, 'r:') as tar:
        manifest = _read_manifest(tar)
        _validate_format(manifest)
        archive_fernet = archive.secret_fernet

        target_revision = _current_alembic_revision(db)
        _check_alembic_compatible(manifest.get('source', {}).get('alembic_revision'), target_revision)

        from app.services.reingest import active_run as active_reingest_run

        if active_reingest_run(db) is not None:
            raise BackupError(
                'Es läuft gerade ein Re-Ingest. Bitte warten Sie, bis er abgeschlossen ist, oder brechen Sie ihn ab.'
            )

        state = target_state(db)
        if not state['fresh'] and not force:
            raise TargetNotFreshError(
                'Das Ziel enthält bereits Daten. Setzen Sie "Vorhandene Daten überschreiben", um fortzufahren.',
                state['reasons'],
            )

        importing_admin = db.get(User, importing_admin_id)
        if importing_admin is None:
            raise BackupError('Der durchführende Administrator wurde nicht gefunden.')
        importing_admin_snapshot = {
            'id': importing_admin.id,
            'username': importing_admin.username,
            'email': importing_admin.email,
            'password_hash': importing_admin.password_hash,
            'sso': _archived_sso_identity(tar, importing_admin),
        }
        _require_admin_sign_in(tar, importing_admin_snapshot)

        report: dict = {
            'tables': {},
            # Archives carry no file tree any more (everything is in the
            # tables); the key stays for the API/CLI report shape.
            'files_restored': 0,
            'warnings': [],
            'skipped': [],
            'requeued_releases': 0,
            'requires_relogin': True,
            'indexing_note': (
                'Der Wissensindex wird über die bestehende Publikations-Outbox neu aufgebaut, sobald ein '
                'Ingest-Worker läuft -- ohne laufenden Worker bleibt die Neuindizierung ausstehend.'
            ),
        }

        tables = _exported_tables()
        table_names = {table.name for table in tables}
        for archived_name in manifest.get('tables', {}):
            if archived_name not in table_names and archived_name not in EXCLUDED_TABLES:
                report['skipped'].append(archived_name)
                report['warnings'].append(
                    f'Tabelle "{archived_name}" ist im Archiv enthalten, aber auf diesem Ziel unbekannt, und '
                    'wurde übersprungen.'
                )

        # Archives from before 0035_collection_grants carry access rights as
        # `owner_id`/`read_teams`/`read_users` on each collection row; keep
        # them aside and convert them into grants once users/teams exist.
        legacy_collection_acl: dict[str, dict] | None = (
            {} if 'collection_grants' not in manifest.get('tables', {}) else None
        )
        # Same for bots before 0036_bot_grants: `teams` (names, empty = all).
        legacy_bot_teams: dict[str, list[str]] | None = (
            {} if 'bot_grants' not in manifest.get('tables', {}) else None
        )
        # And Confluence page states before 0040_space_scoped_page_states:
        # rows without `collection_id` are moved into spaces once jobs exist.
        legacy_page_states = False
        # And Confluence import configurations before 0050_import_syncs: one
        # sync per distinct scope of the restored runs (see import_syncs.py).
        legacy_import_syncs = 'import_syncs' not in manifest.get('tables', {})
        # And jobs before 0068_job_lineage: no lineage_id; derived from the
        # restored version chains once every job exists.
        legacy_job_lineage = False

        # 1. Wipe every included table in reverse dependency order. A no-op
        # set of DELETEs when the target is already fresh, so the force and
        # fresh-target paths share this one code path.
        for table in reversed(tables):
            db.execute(delete(table))

        # 2. Import each table forward, in dependency order.
        admin_row_written = False
        for table in tables:
            fileobj = _table_member(tar, table.name)

            rows_done = 0
            self_fk_columns = _self_referential_columns(table)
            deferred_updates: list[tuple[dict, dict]] = []

            if fileobj is not None and table.name == 'users':
                # Decode every row first so at most one archived user can be
                # promoted to admin with the importing admin's overwritten
                # password hash: streaming row-by-row would independently
                # promote every row that matches by username OR e-mail, even
                # when two unrelated archived accounts each match on a
                # different field (see module docstring). Prefer the row
                # that is literally the importing admin's own pre-import
                # account (matching identity at the provider or id); otherwise the first match in
                # archive order; any other matching row keeps its own
                # archived role/hash unmodified.
                decoded_rows = []
                for data in _jsonl_rows(fileobj):
                    decoded_rows.append(_decode_row(table, data, tar, archive_fernet, report['warnings']))

                matched_indices = [
                    i for i, row in enumerate(decoded_rows)
                    if _is_admin_identity_match(row, importing_admin_snapshot)
                ]
                chosen_index = None
                if matched_indices:
                    chosen_index = min(matched_indices, key=lambda i: (
                        not _is_same_sso_identity(decoded_rows[i], importing_admin_snapshot),
                        decoded_rows[i].get('id') != importing_admin_snapshot['id'],
                    ))
                    if len(matched_indices) > 1:
                        report['warnings'].append(
                            f'{len(matched_indices)} archivierte Benutzerkonten stimmen im Benutzernamen oder in '
                            'der E-Mail-Adresse mit dem durchführenden Administrator überein; nur eines wurde als '
                            'Administrator mit dem aktuellen Passwort übernommen, die übrigen behalten ihre '
                            'ursprüngliche Rolle und ihr ursprüngliches Passwort.'
                        )

                for i, row in enumerate(decoded_rows):
                    if i == chosen_index:
                        row = dict(row)
                        row['role'] = UserRole.ADMIN.value
                        if importing_admin_snapshot['password_hash'] is not None:
                            row['password_hash'] = importing_admin_snapshot['password_hash']
                        row.update(importing_admin_snapshot['sso'])
                        # The archived row may be a formerly deactivated or
                        # lockout-throttled account -- reset these alongside
                        # role/password_hash so it can never block the
                        # importing admin's own login after the wipe.
                        row['is_active'] = True
                        row['locked_until'] = None
                        row['failed_login_count'] = 0
                        admin_row_written = True
                    for column_name in self_fk_columns:
                        if row.get(column_name) is not None:
                            deferred_updates.append((_pk_values(table, row), {column_name: row[column_name]}))
                            row[column_name] = None
                    db.execute(table.insert().values(**row))
                    rows_done += 1
                    if rows_done % _ROW_BATCH_SIZE == 0:
                        progress_cb(table.name, rows_done)
            elif fileobj is not None:
                for data in _jsonl_rows(fileobj):
                    if table.name == 'collections' and legacy_collection_acl is not None:
                        legacy_collection_acl[data.get('id')] = {
                            key: data.pop(key, None) for key in ('owner_id', 'read_teams', 'read_users')
                        }
                    if table.name == 'managed_bots' and legacy_bot_teams is not None:
                        teams = data.pop('teams', None) or []
                        legacy_bot_teams[data.get('id')] = teams
                        data.setdefault('public', not teams)
                    object_parts = data.pop(_OBJECT_PARTS_KEY, None)
                    object_missing = data.pop(_OBJECT_MISSING_KEY, False)
                    row = _decode_row(table, data, tar, archive_fernet, report['warnings'])
                    restore_chunks = None
                    if table.name == 'stored_objects':
                        _check_object_metadata(row, object_parts)
                    if table.name == 'stored_objects' and object_missing:
                        row['backend'] = 'db'
                        row['storage_key'] = None
                    elif table.name == 'stored_objects' and row.get('backend') == 's3':
                        restore_chunks = _restore_s3_object(tar, row, object_parts)
                    if table.name == 'collections' and 'visibility' not in row:
                        # Archive from before 0032_collection_visibility: same
                        # derivation as that migration's backfill, never the
                        # model's fail-closed default for a formerly public row.
                        legacy_acl = (legacy_collection_acl or {}).get(row.get('id')) or {}
                        row['visibility'] = 'restricted' if legacy_acl.get('read_teams') else 'public'
                    if table.name == 'retrieval_provider_config' and 'managed' not in row:
                        row['managed'] = any(
                            row.get(name) not in (None, '', unsaved) for name, unsaved in (
                                ('updated_by_id', None), ('embedding_api_key_encrypted', None), ('rerank_api_key_encrypted', None),
                                ('embedding_provider', 'fake'), ('embedding_base_url', ''), ('embedding_model', 'fake-embed'),
                                ('rerank_provider', 'none'), ('rerank_base_url', ''), ('rerank_model', ''),
                            )
                        )
                    if table.name == 'import_page_states' and 'collection_id' not in row:
                        legacy_page_states = True
                    if table.name == 'jobs' and not row.get('lineage_id'):
                        # Placeholder until _backfill_legacy_job_lineage below.
                        row['lineage_id'] = row['id']
                        legacy_job_lineage = True
                    for column_name in self_fk_columns:
                        if row.get(column_name) is not None:
                            deferred_updates.append((_pk_values(table, row), {column_name: row[column_name]}))
                            row[column_name] = None
                    db.execute(table.insert().values(**row))
                    if restore_chunks is not None:
                        for seq, chunk in enumerate(restore_chunks):
                            object_store.insert_chunk(db, row['id'], seq, chunk)
                    rows_done += 1
                    if rows_done % _ROW_BATCH_SIZE == 0:
                        progress_cb(table.name, rows_done)

            if table.name == 'users' and not admin_row_written:
                # No exported user matched the importing admin's identity --
                # keep their own account as an additional admin (see module
                # docstring).
                db.execute(table.insert().values(
                    id=importing_admin_snapshot['id'],
                    username=importing_admin_snapshot['username'],
                    email=importing_admin_snapshot['email'],
                    password_hash=importing_admin_snapshot['password_hash'],
                    role=UserRole.ADMIN.value,
                    **importing_admin_snapshot['sso'],
                ))
                rows_done += 1

            for pk, values in deferred_updates:
                stmt = table.update()
                for pk_column, pk_value in pk.items():
                    stmt = stmt.where(table.c[pk_column] == pk_value)
                db.execute(stmt.values(**values))

            progress_cb(table.name, rows_done)
            report['tables'][table.name] = rows_done
            expected = manifest.get('tables', {}).get(table.name)
            if expected is not None and expected != rows_done:
                report['warnings'].append(
                    f'Tabelle {table.name}: {rows_done} Zeile(n) importiert, {expected} im Archiv erwartet.'
                )

        missing_objects = _objects_without_chunks(db)
        report['missing_objects'] = len(missing_objects)
        if missing_objects:
            report['warnings'].append(
                f'{len(missing_objects)} Objekt(e) fehlten schon bei der Sicherung und wurden ohne Inhalt '
                f'wiederhergestellt: {_id_list(missing_objects)}'
            )
        if legacy_collection_acl:
            backfill_legacy_grants(db, legacy_collection_acl)
        if legacy_bot_teams:
            _backfill_legacy_bot_grants(db, legacy_bot_teams)
        if legacy_page_states:
            _scope_legacy_page_states(db)
        if legacy_import_syncs:
            backfill_import_syncs(db.connection())
        if legacy_job_lineage:
            _backfill_legacy_job_lineage(db)
        redact_shared_excerpts(db.connection())

    # 3. Reset transient/lease state that must not resume unattended and
    # re-queue index delivery -- after the tar is closed, they only touch
    # the database. backup_runs rows whose creator the users wipe removed
    # keep created_by NULL (FK ON DELETE SET NULL): the history is never
    # re-attributed to the importing admin; the audit log (app/api/backup.py)
    # keeps who ran what.
    _reset_running_import_runs(db)
    report['requeued_releases'] = _requeue_releases_for_index_rebuild(db)

    return report


# --- Run liveness -----------------------------------------------------------------

# Which backup run (export or import, at most one at a time) is still being
# executed. On PostgreSQL the executing process holds the
# session-level advisory lock RUN_HOLDER_LOCK_KEY on a connection detached
# from the pool for the run's whole duration: when the process (pod) dies,
# its server session ends and the lock with it, so a QUEUED/RUNNING row
# without a holder is a lost run -- no time-based staleness, no heartbeat
# writes. SQLite (tests, local development) has one process: the in-process
# set below is the holder.
_live_runs: set[str] = set()
_live_runs_lock = threading.Lock()


class RunHolder:
    def __init__(self, run_id: str, connection) -> None:
        self.run_id = run_id
        self._connection = connection

    def release(self) -> None:
        """Idempotent. Unlocks the advisory lock explicitly, then closes the
        detached connection. Closing alone also releases it, but only once
        the server has ended the session, which happens after close()
        returns: a check right afterwards on another connection could still
        see the run as live."""
        with _live_runs_lock:
            _live_runs.discard(self.run_id)
        connection, self._connection = self._connection, None
        if connection is not None:
            try:
                connection.execute(text('SELECT pg_advisory_unlock(:key)'), {'key': RUN_HOLDER_LOCK_KEY})
                connection.commit()
            except Exception:  # noqa: BLE001 -- closing the session below releases it anyway
                logger.warning('unlocking the backup run holder failed', exc_info=True)
            try:
                connection.close()
            except Exception:  # noqa: BLE001 -- the lock goes with the session anyway
                logger.warning('closing the backup run holder connection failed', exc_info=True)


def acquire_run_holder(db: Session, run_id: str) -> RunHolder | None:
    """Become the executing process of `run_id`; None if another process
    already executes a run (PostgreSQL)."""
    connection = None
    bind = db.get_bind()
    if bind.dialect.name == 'postgresql':
        connection = bind.connect()
        connection.detach()  # never back into the pool: close() must end the session
        try:
            held = bool(connection.scalar(text('SELECT pg_try_advisory_lock(:key)'), {'key': RUN_HOLDER_LOCK_KEY}))
            connection.commit()
        except BaseException:
            connection.close()
            raise
        if not held:
            connection.close()
            return None
    with _live_runs_lock:
        _live_runs.add(run_id)
    return RunHolder(run_id, connection)


def run_is_live(db: Session, run_id: str) -> bool:
    """Whether a QUEUED/RUNNING run is still executed by some process. On
    PostgreSQL that is "the holder lock is taken" -- there is only ever one
    active run, so the lock answers for it."""
    with _live_runs_lock:
        if run_id in _live_runs:
            return True
    if db.get_bind().dialect.name != 'postgresql':
        return False
    if db.scalar(text('SELECT pg_try_advisory_lock(:key)'), {'key': RUN_HOLDER_LOCK_KEY}):
        db.execute(text('SELECT pg_advisory_unlock(:key)'), {'key': RUN_HOLDER_LOCK_KEY})
        return False
    return True
