"""Admin benchmark test run: settings and the rules the API contract fixes.

A test run processes the committed synthetic test set and/or the admin's own
files with the chosen CPU OCR profiles, one job at a time on free OCR slots,
and reports the measured values per profile. The settings are changed in the
UI and stored in runtime_settings (like the default OCR profile,
app/services/paddle_service.py), so every API and worker process reads the
same values. They are read fresh on every call: switching test runs off must
reach the dispatching tick at once, not after a cache lifetime.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.models import RuntimeSetting, User

SETTINGS_KEY = 'benchmark_test_runs'

MAX_JOBS_PER_RUN_BOUNDS = (1, 500)
# At most one dispatch per 30-s publication tick: 2880 a day.
DAILY_JOB_QUOTA_BOUNDS = (1, 2880)
# Off until an admin switches it on: a run loads the production OCR workers.
# 120 jobs are 6 profiles x 20 documents (20 jobs per profile).
DEFAULT_SETTINGS: dict[str, Any] = {'enabled': False, 'max_jobs_per_run': 120, 'daily_job_quota': 240}

# Static CPU presets only, in the order of paddle_service.get_paddle_capabilities.
# VL profiles (paid, external calls) never run in a test run.
PROFILE_ALLOWLIST = (
    'ppocrv6_tiny',
    'ppocrv6_tiny_structurev3',
    'ppocrv6_small',
    'ppocrv6_small_structurev3',
    'ppocrv6_medium',
    'ppocrv6_medium_structurev3',
)
MAX_UPLOADS = 5
MAX_REPETITIONS = 50
# Only formats that go through OCR; the others would measure nothing.
ALLOWED_UPLOAD_SUFFIXES = ('.pdf', '.png', '.jpg', '.jpeg')
RUN_TIMEOUT_SECONDS = 6 * 3600
QUOTA_WINDOW_HOURS = 24

audit_logger = logging.getLogger('app.audit')

_BOUNDS = {'max_jobs_per_run': MAX_JOBS_PER_RUN_BOUNDS, 'daily_job_quota': DAILY_JOB_QUOTA_BOUNDS}


def bounds() -> dict[str, dict[str, int]]:
    return {name: {'min': low, 'max': high} for name, (low, high) in _BOUNDS.items()}


def parse_settings(value: Any) -> dict[str, Any]:
    """The stored value, each field falling back to its default when it is
    missing, of the wrong type or out of bounds. A malformed `enabled` reads
    as off; a quota below one full run is raised to it."""
    stored = value if isinstance(value, dict) else {}
    enabled = stored.get('enabled')
    result: dict[str, Any] = {'enabled': enabled if isinstance(enabled, bool) else DEFAULT_SETTINGS['enabled']}
    for name, (low, high) in _BOUNDS.items():
        number = stored.get(name)
        valid = isinstance(number, int) and not isinstance(number, bool) and low <= number <= high
        result[name] = number if valid else DEFAULT_SETTINGS[name]
    result['daily_job_quota'] = max(result['daily_job_quota'], result['max_jobs_per_run'])
    return result


def settings_row(db: Session) -> RuntimeSetting | None:
    return db.get(RuntimeSetting, SETTINGS_KEY)


def load_settings(db: Session) -> dict[str, Any]:
    row = settings_row(db)
    return parse_settings(row.value if row is not None else None)


def update_settings(db: Session, admin: User, *, enabled: bool, max_jobs_per_run: int, daily_job_quota: int) -> RuntimeSetting:
    """Stores all three values (validated by the caller) and commits.
    Switching off while a run is active only stores the value; the
    dispatching tick then cancels the run."""
    payload = {'enabled': enabled, 'max_jobs_per_run': max_jobs_per_run, 'daily_job_quota': daily_job_quota}
    row = _store(db, payload)
    audit(
        'settings', 'ok', admin=admin,
        detail=' '.join(f'{name}={value}' for name, value in payload.items()),
    )
    return row


def _store(db: Session, payload: dict[str, Any]) -> RuntimeSetting:
    """Upsert and commit. updated_at is the time of the save, also when the
    values did not change (the JSON column then emits no UPDATE). Of two
    first saves at once, the loser overwrites the winner's row."""

    def upsert() -> RuntimeSetting:
        row = settings_row(db)
        if row is None:
            row = RuntimeSetting(key=SETTINGS_KEY, value=payload)
            db.add(row)
        else:
            row.value = payload
            row.updated_at = datetime.now(timezone.utc)
        return row

    row = upsert()
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        row = upsert()
        db.commit()
    db.refresh(row)
    return row


def audit(action: str, outcome: str, *, admin: User | None, reason: str = '-', run_id: str | None = None,
          detail: str = '') -> None:
    """One line per settings change; 5C adds start, refusal, cancel and finish."""
    audit_logger.info(
        'benchmark_test_run_audit action=%s outcome=%s reason=%s run_id=%s user_id=%s username=%s%s',
        action, outcome, reason, run_id, admin.id if admin is not None else None,
        admin.username if admin is not None else None, f' {detail}' if detail else '',
    )
