"""Weave-Ingest administration CLI.

Run from `backend/` as:

    python -m app.cli backup export --out FILE
    python -m app.cli backup import --file FILE --admin-username NAME [--force]
    python -m app.cli storage status
    python -m app.cli storage migrate --to {db,s3} [--batch-size N]
    python -m app.cli storage sweep [--min-age-seconds N]

`storage` moves originals, artifacts and generated markdown between
PostgreSQL and S3 (app/services/storage_migration.py).

Both `backup` subcommands read the export/import passphrase from the
WEAVE_BACKUP_PASSPHRASE environment variable rather than a --passphrase
flag or a settings field, so it never appears in a process listing, a
shell history file, or a log line -- see app/services/backup.py's module
docstring for the disaster-recovery engine these subcommands drive.

This is the same engine the admin UI's "Sicherung & Wiederherstellung" tab
drives through app/api/backup.py; the CLI exists as the documented
fallback for when the API itself is unreachable -- most importantly, right
after a fresh install, before anyone has logged in through the browser to
use the UI (see docs/betrieb.md's disaster-recovery runbook).
"""

import argparse
import json
import logging
import os
import sys
from pathlib import Path

from sqlalchemy import select

from app.database.session import SessionLocal
from app.models.models import User, UserRole
from app.services import backup, object_store, storage_migration

_PASSPHRASE_ENV_VAR = 'WEAVE_BACKUP_PASSPHRASE'
_INCOMPLETE_BACKUP_EXIT_CODE = 3


def _require_passphrase() -> str | None:
    passphrase = os.environ.get(_PASSPHRASE_ENV_VAR)
    if not passphrase:
        print(f'error: {_PASSPHRASE_ENV_VAR} is not set', file=sys.stderr)
        return None
    return passphrase


def run_backup_export(*, out: str) -> int:
    """Export every included table + the on-disk upload/result trees to
    `out`. Fails with exit code 1 on any BackupError; exit code 3 means the
    archive was written, but stored objects are in it without their content."""
    passphrase = _require_passphrase()
    if passphrase is None:
        return 1
    if len(passphrase) < backup.MIN_PASSPHRASE_LENGTH:
        print(
            f'error: {_PASSPHRASE_ENV_VAR} must be at least {backup.MIN_PASSPHRASE_LENGTH} characters long',
            file=sys.stderr,
        )
        return 1
    db = SessionLocal()
    try:
        out_path = Path(out).resolve()
        manifest = backup.export_backup(db, passphrase=passphrase, out_path=out_path)
        db.commit()
        row_total = sum(manifest.get('tables', {}).values())
        table_total = len(manifest.get('tables', {}))
        print(f'export written to {out_path} ({row_total} rows across {table_total} tables)')
        for warning in manifest.get('warnings', []):
            print(f'warning: {warning}', file=sys.stderr)
        return _INCOMPLETE_BACKUP_EXIT_CODE if manifest.get('missing_objects') else 0
    except backup.BackupError as exc:
        db.rollback()
        print(f'error: {exc.detail}', file=sys.stderr)
        return 1
    finally:
        db.close()


def run_backup_import(*, file: str, admin_username: str, force: bool) -> int:
    """Restore `file` onto this database. `admin_username` must be an
    existing ADMIN on this target (e.g. the admin created from
    BOOTSTRAP_ADMIN_* on a fresh install) -- it is the importing admin whose
    identity the engine's admin-identity policy applies (see
    app/services/backup.py's module docstring). The whole archive is first
    decrypted and authenticated into a private temp file under
    BACKUP_DIR/incoming (as large as the archive), removed afterwards. Fails
    with exit code 1 on any BackupError, including a changed archive, a
    format-1 archive or a non-fresh target without --force."""
    passphrase = _require_passphrase()
    if passphrase is None:
        return 1
    db = SessionLocal()
    archive = None
    try:
        admin = db.scalar(select(User).where(User.username == admin_username))
        if admin is None:
            print(
                f'error: user {admin_username!r} not found on this target -- create it first '
                '(e.g. via the normal first-run setup) before importing',
                file=sys.stderr,
            )
            return 1
        if admin.role != UserRole.ADMIN:
            print(f'error: user {admin_username!r} is not an administrator', file=sys.stderr)
            return 1
        admin_id = admin.id
        db.rollback()  # no transaction open across the decryption

        archive = backup.open_archive(Path(file).resolve(), passphrase)
        # Commits itself, or rolls everything back.
        report = backup.import_backup(db, archive=archive, importing_admin_id=admin_id, force=force)

        row_total = sum(report['tables'].values())
        print(
            f'import finished: {row_total} rows across {len(report["tables"])} tables, '
            f'{report["files_restored"]} files restored, {report["requeued_releases"]} releases '
            're-queued for index rebuild'
        )
        for warning in report.get('warnings', []):
            print(f'warning: {warning}')
        if report.get('requires_relogin'):
            print('note: every existing session was invalidated by this import -- log in again')
        print(f'note: {report["indexing_note"]}')
        return 0
    except backup.TargetNotFreshError as exc:
        print(f'error: {exc.detail}', file=sys.stderr)
        for reason in exc.reasons:
            print(f'  - {reason}', file=sys.stderr)
        return 1
    except backup.BackupError as exc:
        print(f'error: {exc.detail}', file=sys.stderr)
        return 1
    finally:
        if archive is not None:
            archive.discard()
        db.close()


def run_storage(args) -> int:
    try:
        return _run_storage(args)
    except object_store.ObjectStorageConfigError as exc:
        print(f'storage {args.storage_command}: S3 is not configured ({exc})', file=sys.stderr)
        return 1


def _run_storage(args) -> int:
    with SessionLocal() as db:
        if args.storage_command == 'status':
            print(json.dumps(storage_migration.status(db), indent=2))
            return 0
        if args.storage_command == 'migrate':
            try:
                result = storage_migration.migrate(db, to=args.to, batch_size=args.batch_size)
            except storage_migration.MigrationRefused as exc:
                print(f'storage migrate refused: {exc}', file=sys.stderr)
                return 1
            print(json.dumps(result))
            print(json.dumps(storage_migration.status(db), indent=2))
            return 0
        print(json.dumps({'deleted': storage_migration.sweep_s3_orphans(db, min_age_seconds=args.min_age_seconds)}))
        return 0


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog='app.cli', description='Weave-Ingest administration CLI')
    subparsers = parser.add_subparsers(dest='command', required=True)

    backup_parser = subparsers.add_parser('backup', help='Disaster-recovery export/import (see app/services/backup.py)')
    backup_subparsers = backup_parser.add_subparsers(dest='backup_command', required=True)

    export_parser = backup_subparsers.add_parser(
        'export', help='Export all Ingest data to an encrypted .weave-backup archive',
        epilog='Exit code 0: complete archive. 1: failed, no archive. 3: archive written, but stored objects are in it '
        'without their content (listed on stderr).',
    )
    export_parser.add_argument('--out', required=True, help='Path to write the archive to')

    import_parser = backup_subparsers.add_parser('import', help='Import an archive, restoring all Ingest data')
    import_parser.add_argument('--file', required=True, help='Path to a .weave-backup archive (format 2)')
    import_parser.add_argument(
        '--admin-username',
        required=True,
        help='Username of the already-existing admin performing the import (see the admin-identity policy '
        'in app/services/backup.py)',
    )
    import_parser.add_argument('--force', action='store_true', help='Wipe and overwrite a non-fresh target')

    storage_parser = subparsers.add_parser(
        'storage', help='Object storage (PostgreSQL/S3) status and migration (see app/services/storage_migration.py)'
    )
    storage_subparsers = storage_parser.add_subparsers(dest='storage_command', required=True)
    storage_subparsers.add_parser('status', help='Objects and markdown per backend')
    migrate_parser = storage_subparsers.add_parser(
        'migrate', help='Move all objects and markdown to the configured OBJECT_STORAGE_BACKEND'
    )
    migrate_parser.add_argument('--to', required=True, choices=storage_migration.BACKENDS)
    migrate_parser.add_argument('--batch-size', type=int, default=100)
    sweep_parser = storage_subparsers.add_parser(
        'sweep', help='Delete S3 keys no stored object references (S3_KEY_PREFIX must belong to this instance alone)'
    )
    sweep_parser.add_argument('--min-age-seconds', type=int, default=3600)

    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s %(message)s')
    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    if args.command == 'backup' and args.backup_command == 'export':
        return run_backup_export(out=args.out)
    if args.command == 'backup' and args.backup_command == 'import':
        return run_backup_import(file=args.file, admin_username=args.admin_username, force=args.force)
    if args.command == 'storage':
        return run_storage(args)

    parser.error(f'unknown command {args.command!r}')  # argparse exits itself here
    return 2  # pragma: no cover -- unreachable, parser.error() calls sys.exit


if __name__ == '__main__':
    sys.exit(main())
