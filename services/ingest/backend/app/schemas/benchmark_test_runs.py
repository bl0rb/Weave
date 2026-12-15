"""Schemas of the admin benchmark test run (app/api/benchmark_test_runs.py).

A test run processes the committed synthetic test set and/or the admin's own
files with the chosen CPU OCR profiles, one job at a time on free OCR slots,
and reports the measured values per profile (docs/betrieb.md section 13.3).
"""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from app.schemas.jobs import PaddleOption
from app.services.benchmark_test_runs import DAILY_JOB_QUOTA_BOUNDS as _DAILY_JOB_QUOTA
from app.services.benchmark_test_runs import MAX_JOBS_PER_RUN_BOUNDS as _MAX_JOBS_PER_RUN

# running: jobs still to do. cancelling: stopped (by an admin, the 6-h
# timeout or switching test runs off), waiting jobs are cancelled and the one
# running job may still finish. completed/cancelled: finalized, the report is
# stored and no job waits, is dispatched or runs.
BenchmarkTestRunStatus = Literal['running', 'cancelling', 'completed', 'cancelled']
BenchmarkTestRunCancelReason = Literal['admin', 'timeout', 'disabled']
BenchmarkTestRunCheckId = Literal['enabled', 'profiles', 'active_test_run', 'reingest', 'restore', 'quota', 'ocr_worker']


class BenchmarkTestRunBound(BaseModel):
    min: int
    max: int


class BenchmarkTestRunSettingsBounds(BaseModel):
    max_jobs_per_run: BenchmarkTestRunBound
    daily_job_quota: BenchmarkTestRunBound


class BenchmarkTestRunSettingsUpdate(BaseModel):
    """PUT body, replaces all three values. The quota must cover one full run."""

    enabled: bool = Field(strict=True)
    max_jobs_per_run: int = Field(strict=True, ge=_MAX_JOBS_PER_RUN[0], le=_MAX_JOBS_PER_RUN[1])
    daily_job_quota: int = Field(strict=True, ge=_DAILY_JOB_QUOTA[0], le=_DAILY_JOB_QUOTA[1])


class BenchmarkTestRunSettings(BaseModel):
    enabled: bool
    max_jobs_per_run: int
    daily_job_quota: int
    bounds: BenchmarkTestRunSettingsBounds
    # None: never saved, the defaults apply.
    updated_at: datetime | None


class BenchmarkTestRunCheck(BaseModel):
    id: BenchmarkTestRunCheckId
    ok: bool
    # German; always set when ok is false, optional information otherwise.
    detail: str | None


class BenchmarkTestRunQuota(BaseModel):
    limit: int
    # Jobs of test runs started in the last window_hours that were not cancelled before running.
    used: int
    remaining: int
    window_hours: int
    # When the oldest counted run leaves the window; None when used is 0.
    next_release_at: datetime | None


class BenchmarkTestSetFile(BaseModel):
    """One file of the committed synthetic test set."""

    id: str = Field(pattern=r'^[a-z0-9][a-z0-9-]{0,63}$')
    filename: str
    description: str
    page_count: int = Field(ge=1)
    size_bytes: int = Field(ge=1)


class BenchmarkTestRunLimits(BaseModel):
    max_uploads: int
    max_upload_bytes: int
    allowed_suffixes: list[str]
    max_repetitions: int
    run_timeout_seconds: int


class BenchmarkTestRunPreflight(BaseModel):
    """Advisory: the start checks everything again."""

    ready: bool
    # Always every check, in the order of BenchmarkTestRunCheckId.
    checks: list[BenchmarkTestRunCheck]
    settings: BenchmarkTestRunSettings
    quota: BenchmarkTestRunQuota
    # min(max_jobs_per_run, quota.remaining); 0 when test runs are off.
    max_jobs_now: int
    profiles: list[PaddleOption]
    test_set: list[BenchmarkTestSetFile]
    limits: BenchmarkTestRunLimits
    active_run_id: str | None
    checked_at: datetime


class BenchmarkTestRunFile(BaseModel):
    source: Literal['test_set', 'upload']
    filename: str
    size_bytes: int
    # From the test set catalog; None for uploads.
    page_count: int | None


class BenchmarkTestRunOptions(BaseModel):
    profile_ids: list[str]
    repetitions: int
    use_test_set: bool
    # Test set files first, then the uploads in form order.
    files: list[BenchmarkTestRunFile]
    # len(profile_ids) * len(files) * repetitions
    planned: int


class BenchmarkTestRunCounts(BaseModel):
    """planned == waiting + dispatched + running + finished + failed + cancelled;
    finalized runs have waiting == dispatched == running == 0."""

    planned: int
    waiting: int
    dispatched: int
    running: int
    finished: int
    failed: int
    # Cancelled before a worker ran them.
    cancelled: int
    # Dispatches withdrawn because no worker claimed them in time; an event count, not a state.
    deferred: int


class BenchmarkTestRunProfileReport(BaseModel):
    """Seconds, MiB and pages per second; None means no input value, 0 a measured zero.
    planned == finished + failed + cancelled; losses are attempts a worker
    lost (a lost job retried can still finish), fallback counts finished jobs."""

    profile_id: str
    label: str
    planned: int
    finished: int
    failed: int
    cancelled: int
    # Jobs with a worker memory measurement.
    n: int
    sample_sufficient: bool
    wait_p50_s: float | None
    wait_p95_s: float | None
    duration_p50_s: float | None
    duration_p95_s: float | None
    pages_per_s: float | None
    rss_peak_p95_mb: float | None
    rss_peak_p99_mb: float | None
    # Jobs that loaded the pipeline (cache miss).
    pipeline_loads: int
    pipeline_load_p50_s: float | None
    losses: int
    fallback: int
    suggested_memory_limit_mb: int | None
    # Whether the pipeline load time reaches its threshold (docs/betrieb.md section 13.1); None outside the structure profiles or without data.
    m1: bool | None


class BenchmarkTestRunReport(BaseModel):
    version: Literal[1]
    generated_at: datetime
    # The thresholds the report was computed with.
    min_jobs_per_profile: int
    memory_limit_factor: float
    m1_load_seconds: float
    m1_load_share: float
    # One per options.profile_ids, same order.
    profiles: list[BenchmarkTestRunProfileReport]


class BenchmarkTestRunResponse(BaseModel):
    id: str
    status: BenchmarkTestRunStatus
    # Set exactly when cancelled_at is.
    cancel_reason: BenchmarkTestRunCancelReason | None
    options: BenchmarkTestRunOptions
    counts: BenchmarkTestRunCounts
    # Set exactly when finalized_at is.
    report: BenchmarkTestRunReport | None
    created_by: str | None
    created_at: datetime
    updated_at: datetime
    deadline_at: datetime
    cancelled_at: datetime | None
    # None when the run stopped itself (timeout, disabled).
    cancelled_by: str | None
    finalized_at: datetime | None


class BenchmarkTestRunListResponse(BaseModel):
    items: list[BenchmarkTestRunResponse]
    active_run_id: str | None
