import { apiJson } from '@/lib/api';
import type { ProcessingProfile } from '@/lib/portal-profiles';

// Test run of the admin Benchmark area: the types mirror
// app/schemas/benchmark_test_runs.py one to one (snake_case, datetimes as
// ISO strings, None as null).
//
// Refusals arrive as ApiError with a German `detail` (app/api/benchmark_test_runs.py):
// 409 switched off / another run / re-ingest / restore / quota too small,
// 503 no OCR worker, 422 invalid input, 413 too large, 404 unknown run,
// 429 only the rate limit. After 409 or 503 reload the preflight and the runs.
// Cancelling a run that already stopped answers 200 with the run.

export type TestRunStatus = 'running' | 'cancelling' | 'completed' | 'cancelled';
export type TestRunCancelReason = 'admin' | 'timeout' | 'disabled';
export type TestRunCheckId = 'enabled' | 'profiles' | 'active_test_run' | 'reingest' | 'restore' | 'quota' | 'ocr_worker';

export type TestRunBound = { min: number; max: number };
export type TestRunSettingsBounds = { max_jobs_per_run: TestRunBound; daily_job_quota: TestRunBound };
export type TestRunSettingsUpdate = { enabled: boolean; max_jobs_per_run: number; daily_job_quota: number };
/** `updated_at` null: never saved, the defaults apply. */
export type TestRunSettings = TestRunSettingsUpdate & { bounds: TestRunSettingsBounds; updated_at: string | null };

/** `detail` is German and always set when `ok` is false. */
export type TestRunCheck = { id: TestRunCheckId; ok: boolean; detail: string | null };
export type TestRunQuota = {
  limit: number;
  used: number;
  remaining: number;
  window_hours: number;
  next_release_at: string | null;
};
export type TestSetFile = { id: string; filename: string; description: string; page_count: number; size_bytes: number };
export type TestRunLimits = {
  max_uploads: number;
  max_upload_bytes: number;
  allowed_suffixes: string[];
  max_repetitions: number;
  run_timeout_seconds: number;
};
/** Advisory: the start checks everything again. `checks` always holds every check. */
export type TestRunPreflight = {
  ready: boolean;
  checks: TestRunCheck[];
  settings: TestRunSettings;
  quota: TestRunQuota;
  /** min(max_jobs_per_run, quota.remaining); 0 when test runs are off. */
  max_jobs_now: number;
  profiles: ProcessingProfile[];
  test_set: TestSetFile[];
  limits: TestRunLimits;
  active_run_id: string | null;
  checked_at: string;
};

export type TestRunFile = { source: 'test_set' | 'upload'; filename: string; size_bytes: number; page_count: number | null };
export type TestRunOptions = {
  profile_ids: string[];
  repetitions: number;
  use_test_set: boolean;
  files: TestRunFile[];
  planned: number;
};
/** planned = waiting + dispatched + running + finished + failed + cancelled; `deferred` counts withdrawn dispatches. */
/** A finalized run has waiting = dispatched = running = 0. */
export type TestRunCounts = {
  planned: number;
  waiting: number;
  dispatched: number;
  running: number;
  finished: number;
  failed: number;
  cancelled: number;
  deferred: number;
};
/**
 * Seconds, MiB and pages per second; null means no input value. Percentiles come from the server
 * (linear interpolation). planned = finished + failed + cancelled; losses count lost attempts.
 */
export type TestRunProfileReport = {
  profile_id: string;
  label: string;
  planned: number;
  finished: number;
  failed: number;
  cancelled: number;
  n: number;
  sample_sufficient: boolean;
  wait_p50_s: number | null;
  wait_p95_s: number | null;
  duration_p50_s: number | null;
  duration_p95_s: number | null;
  pages_per_s: number | null;
  rss_peak_p95_mb: number | null;
  rss_peak_p99_mb: number | null;
  pipeline_loads: number;
  pipeline_load_p50_s: number | null;
  losses: number;
  fallback: number;
  suggested_memory_limit_mb: number | null;
  m1: boolean | null;
};
export type TestRunReport = {
  version: 1;
  generated_at: string;
  min_jobs_per_profile: number;
  memory_limit_factor: number;
  m1_load_seconds: number;
  m1_load_share: number;
  profiles: TestRunProfileReport[];
};
export type TestRun = {
  id: string;
  status: TestRunStatus;
  cancel_reason: TestRunCancelReason | null;
  options: TestRunOptions;
  counts: TestRunCounts;
  /** Set once the run is finalized (completed or cancelled). */
  report: TestRunReport | null;
  created_by: string | null;
  created_at: string;
  updated_at: string;
  deadline_at: string;
  cancelled_at: string | null;
  cancelled_by: string | null;
  finalized_at: string | null;
};
export type TestRunList = { items: TestRun[]; active_run_id: string | null };
export type TestRunStart = { profileIds: string[]; repetitions: number; useTestSet: boolean; files: File[] };

export const TEST_RUN_BASE = '/api/v1/admin/benchmark/test-runs';
/** PROFILE_ALLOWLIST of app/services/benchmark_test_runs.py. */
export const TEST_RUN_PROFILE_IDS: readonly string[] = [
  'ppocrv6_tiny',
  'ppocrv6_tiny_structurev3',
  'ppocrv6_small',
  'ppocrv6_small_structurev3',
  'ppocrv6_medium',
  'ppocrv6_medium_structurev3',
];
/** Poll the run list only while a run is active. */
export const TEST_RUN_POLL_MS = 5000;
export const ACTIVE_TEST_RUN_STATUSES = ['running', 'cancelling'] as const;

export function loadTestRunSettings(): Promise<TestRunSettings> {
  return apiJson<TestRunSettings>(`${TEST_RUN_BASE}/settings`);
}

export function saveTestRunSettings(update: TestRunSettingsUpdate): Promise<TestRunSettings> {
  return apiJson<TestRunSettings>(`${TEST_RUN_BASE}/settings`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(update),
  });
}

/** Pings the OCR workers: load it on demand, never poll it. */
export function loadTestRunPreflight(signal?: AbortSignal): Promise<TestRunPreflight> {
  return apiJson<TestRunPreflight>(`${TEST_RUN_BASE}/preflight`, { signal, cache: 'no-store' });
}

export function loadTestRuns(limit = 10, signal?: AbortSignal): Promise<TestRunList> {
  return apiJson<TestRunList>(`${TEST_RUN_BASE}/runs?limit=${limit}`, { signal, cache: 'no-store' });
}

/** Multipart with repeated fields; the browser sets the Content-Type with its boundary. */
export function startTestRun(start: TestRunStart): Promise<TestRun> {
  const form = new FormData();
  for (const id of start.profileIds) form.append('profile_ids', id);
  form.append('repetitions', String(start.repetitions));
  form.append('use_test_set', start.useTestSet ? 'true' : 'false');
  for (const file of start.files) form.append('files', file);
  return apiJson<TestRun>(`${TEST_RUN_BASE}/runs`, { method: 'POST', body: form });
}

export function cancelTestRun(id: string): Promise<TestRun> {
  return apiJson<TestRun>(`${TEST_RUN_BASE}/runs/${encodeURIComponent(id)}/cancel`, { method: 'POST' });
}

export function plannedJobCount(profileCount: number, fileCount: number, repetitions: number): number {
  return profileCount * fileCount * repetitions;
}

export function isActiveTestRun(run: TestRun): boolean {
  return (ACTIVE_TEST_RUN_STATUSES as readonly string[]).includes(run.status);
}

export function blockingChecks(preflight: TestRunPreflight): TestRunCheck[] {
  return preflight.checks.filter(check => !check.ok);
}
