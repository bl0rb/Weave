"""Release version of this installation's components.

Every image of one release carries the same WEAVE_VERSION (baked in at build
time, "dev" for local builds), so components that disagree point at a
half-finished update -- e.g. a backend one release behind its worker, whose
database then lacks the worker's newest migration.
"""

import os
import re
from functools import lru_cache
from pathlib import Path

_RELEASE = re.compile(r'^v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?$')
_REVISION_LINE = re.compile(r'''^revision(?:\s*:\s*str)?\s*=\s*['"]([^'"]+)['"]''', re.MULTILINE)
_MIGRATION_FILE = re.compile(r'^(\d+)_.*\.py$')
# app/core/version.py -> the backend root, which ships alembic/ next to app/.
_ALEMBIC_VERSIONS = Path(__file__).resolve().parents[2] / 'alembic' / 'versions'


def app_version() -> str | None:
    """WEAVE_VERSION of this process, read per call (tests set it late)."""
    value = os.environ.get('WEAVE_VERSION', '').strip()
    return value or None


def parse_release(value: str | None) -> tuple | None:
    """Sort key for a release version, None for anything else ("dev", a hash).

    A prerelease sorts below its release (0.7.39-rc.1 < 0.7.39); prerelease
    identifiers compare numerically where numeric, numbers before text.
    """
    match = _RELEASE.match(value.strip()) if isinstance(value, str) else None
    if not match:
        return None
    major, minor, patch, prerelease = match.groups()
    if prerelease is None:
        return (int(major), int(minor), int(patch), 1, ())
    identifiers = tuple((0, int(part), '') if part.isdigit() else (1, 0, part) for part in prerelease.split('.'))
    return (int(major), int(minor), int(patch), 0, identifiers)


def normalize(value: object) -> str | None:
    """A reported version as shown and compared: stripped, release without a leading "v"; None if empty."""
    if not isinstance(value, str) or not value.strip():
        return None
    value = value.strip()
    if parse_release(value) is not None and value.startswith('v'):
        return value[1:]
    return value


@lru_cache(maxsize=1)
def code_db_head() -> str | None:
    """Newest Alembic revision this backend's code ships (None if alembic/ is missing).

    Revisions are named NNNN_description and the file stem equals the
    revision id; the file with the highest NNNN is the head.
    """
    try:
        candidates = [
            (int(match.group(1)), path)
            for path in _ALEMBIC_VERSIONS.iterdir()
            if (match := _MIGRATION_FILE.match(path.name))
        ]
    except OSError:
        return None
    if not candidates:
        return None
    top = max(number for number, _ in candidates)
    newest_files = [path for number, path in candidates if number == top]
    if len(newest_files) != 1:
        # Two files share the highest number (as 0002 once did): the head is
        # ambiguous, better unknown than a false "database ahead".
        return None
    newest = newest_files[0]
    try:
        found = _REVISION_LINE.search(newest.read_text(encoding='utf-8'))
    except OSError:
        return None
    return found.group(1) if found else None
