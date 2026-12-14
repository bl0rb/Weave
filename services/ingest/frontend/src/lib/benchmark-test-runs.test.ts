// Contract of the admin benchmark test run (app/api/benchmark_test_runs.py).
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { apiJson } from '@/lib/api';
import {
  ACTIVE_TEST_RUN_STATUSES,
  TEST_RUN_BASE,
  TEST_RUN_PROFILE_IDS,
  blockingChecks,
  cancelTestRun,
  isActiveTestRun,
  loadTestRunPreflight,
  loadTestRunSettings,
  loadTestRuns,
  plannedJobCount,
  saveTestRunSettings,
  startTestRun,
  type TestRun,
  type TestRunList,
  type TestRunPreflight,
  type TestRunSettings,
  type TestRunSettingsUpdate,
} from './benchmark-test-runs';

vi.mock('@/lib/api', async importOriginal => ({
  ...await importOriginal<typeof import('@/lib/api')>(),
  apiJson: vi.fn(),
}));
const jsonMock = vi.mocked(apiJson);

beforeEach(() => {
  jsonMock.mockReset();
  jsonMock.mockResolvedValue({});
});

describe('requests', () => {
  it('reads and saves the settings with PUT and a JSON body', async () => {
    await loadTestRunSettings();
    await saveTestRunSettings({ enabled: true, max_jobs_per_run: 60, daily_job_quota: 300 });
    expect(jsonMock.mock.calls[0]).toEqual([`${TEST_RUN_BASE}/settings`]);
    const [path, init] = jsonMock.mock.calls[1];
    expect(path).toBe(`${TEST_RUN_BASE}/settings`);
    expect(init?.method).toBe('PUT');
    expect(new Headers(init?.headers).get('Content-Type')).toBe('application/json');
    expect(JSON.parse(String(init?.body))).toEqual({ enabled: true, max_jobs_per_run: 60, daily_job_quota: 300 });
  });

  it('loads the preflight and the run list without caching', async () => {
    const signal = new AbortController().signal;
    await loadTestRunPreflight(signal);
    await loadTestRuns(5, signal);
    await loadTestRuns();
    expect(jsonMock.mock.calls).toEqual([
      [`${TEST_RUN_BASE}/preflight`, { signal, cache: 'no-store' }],
      [`${TEST_RUN_BASE}/runs?limit=5`, { signal, cache: 'no-store' }],
      [`${TEST_RUN_BASE}/runs?limit=10`, { signal: undefined, cache: 'no-store' }],
    ]);
  });

  it('starts a run as multipart with repeated fields and no own Content-Type', async () => {
    const files = [new File(['%PDF-1'], 'a.pdf'), new File(['x'], 'b.png')];
    await startTestRun({ profileIds: ['ppocrv6_tiny', 'ppocrv6_small_structurev3'], repetitions: 3, useTestSet: false, files });
    const [path, init] = jsonMock.mock.calls[0];
    expect(path).toBe(`${TEST_RUN_BASE}/runs`);
    expect(init?.method).toBe('POST');
    expect(init?.headers).toBeUndefined();
    const form = init?.body as FormData;
    expect(form).toBeInstanceOf(FormData);
    expect(form.getAll('profile_ids')).toEqual(['ppocrv6_tiny', 'ppocrv6_small_structurev3']);
    expect(form.get('repetitions')).toBe('3');
    expect(form.get('use_test_set')).toBe('false');
    expect((form.getAll('files') as File[]).map(file => file.name)).toEqual(['a.pdf', 'b.png']);
  });

  it('sends no file field when only the test set is used', async () => {
    await startTestRun({ profileIds: ['ppocrv6_tiny'], repetitions: 1, useTestSet: true, files: [] });
    const form = jsonMock.mock.calls[0][1]?.body as FormData;
    expect(form.get('use_test_set')).toBe('true');
    expect(form.has('files')).toBe(false);
  });

  it('encodes the run id when cancelling', async () => {
    await cancelTestRun('../x?y#z');
    expect(jsonMock).toHaveBeenCalledWith(`${TEST_RUN_BASE}/runs/..%2Fx%3Fy%23z/cancel`, { method: 'POST' });
  });
});

describe('rules mirrored from the backend', () => {
  it('lists the six CPU profiles in capability order', () => {
    expect(TEST_RUN_PROFILE_IDS).toEqual([
      'ppocrv6_tiny', 'ppocrv6_tiny_structurev3', 'ppocrv6_small',
      'ppocrv6_small_structurev3', 'ppocrv6_medium', 'ppocrv6_medium_structurev3',
    ]);
  });

  it('plans one job per profile, file and repetition', () => {
    expect(plannedJobCount(6, 4, 5)).toBe(120);
    expect(plannedJobCount(0, 4, 5)).toBe(0);
    expect(plannedJobCount(2, 0, 3)).toBe(0);
  });

  it('treats running and cancelling runs as active', () => {
    expect([...ACTIVE_TEST_RUN_STATUSES]).toEqual(['running', 'cancelling']);
    const run = (status: TestRun['status']) => ({ status }) as TestRun;
    expect(isActiveTestRun(run('running'))).toBe(true);
    expect(isActiveTestRun(run('cancelling'))).toBe(true);
    expect(isActiveTestRun(run('completed'))).toBe(false);
    expect(isActiveTestRun(run('cancelled'))).toBe(false);
  });

  it('names the checks that block a start', () => {
    const preflight = { checks: [
      { id: 'enabled', ok: true, detail: null },
      { id: 'quota', ok: false, detail: 'Kontingent erschöpft' },
      { id: 'ocr_worker', ok: false, detail: 'Kein OCR-Worker antwortet.' },
    ] } as TestRunPreflight;
    expect(blockingChecks(preflight).map(check => check.id)).toEqual(['quota', 'ocr_worker']);
  });
});

describe('types against contracts/openapi.json', () => {
  // Every field of every type, typed so tsc refuses a missing or unknown one.
  const settings: TestRunSettings = {
    enabled: true, max_jobs_per_run: 120, daily_job_quota: 240, updated_at: null,
    bounds: { max_jobs_per_run: { min: 1, max: 500 }, daily_job_quota: { min: 1, max: 2880 } },
  };
  const update: TestRunSettingsUpdate = { enabled: false, max_jobs_per_run: 1, daily_job_quota: 1 };
  const preflight: TestRunPreflight = {
    ready: false, checks: [{ id: 'quota', ok: false, detail: 'x' }], settings,
    quota: { limit: 240, used: 240, remaining: 0, window_hours: 24, next_release_at: '2026-12-15T10:00:00Z' },
    max_jobs_now: 0, profiles: [{ value: 'ppocrv6_tiny', label: 'Tiny', description: 'd', kind: 'ocr' }],
    test_set: [{ id: 'scan-a4', filename: 'scan-a4.pdf', description: 'A4', page_count: 1, size_bytes: 9 }],
    limits: { max_uploads: 5, max_upload_bytes: 1, allowed_suffixes: ['.pdf'], max_repetitions: 50, run_timeout_seconds: 21600 },
    active_run_id: null, checked_at: '2026-12-14T10:00:00Z',
  };
  const run: TestRun = {
    id: 'r', status: 'cancelled', cancel_reason: 'admin',
    options: { profile_ids: ['ppocrv6_tiny'], repetitions: 1, use_test_set: true, planned: 1,
      files: [{ source: 'test_set', filename: 'scan-a4.pdf', size_bytes: 9, page_count: 1 }] },
    counts: { planned: 1, waiting: 0, dispatched: 0, running: 0, finished: 0, failed: 0, cancelled: 1, deferred: 0 },
    report: { version: 1, generated_at: 't', min_jobs_per_profile: 20, memory_limit_factor: 1.3, m1_load_seconds: 2,
      m1_load_share: 0.1, profiles: [{
        profile_id: 'ppocrv6_tiny', label: 'Tiny', planned: 1, finished: 0, failed: 0, cancelled: 1, n: 0,
        sample_sufficient: false, wait_p50_s: null, wait_p95_s: null, duration_p50_s: null, duration_p95_s: null,
        pages_per_s: null, rss_peak_p95_mb: null, rss_peak_p99_mb: null, pipeline_loads: 0, pipeline_load_p50_s: null,
        losses: 0, fallback: 0, suggested_memory_limit_mb: null, m1: null,
      }] },
    created_by: 'admin', created_at: 't', updated_at: 't', deadline_at: 't',
    cancelled_at: 't', cancelled_by: 'admin', finalized_at: 't',
  };
  const list: TestRunList = { items: [run], active_run_id: null };
  const report = run.report!;
  const objects: [string, object][] = [
    ['BenchmarkTestRunSettings', settings], ['BenchmarkTestRunSettingsUpdate', update],
    ['BenchmarkTestRunSettingsBounds', settings.bounds], ['BenchmarkTestRunBound', settings.bounds.max_jobs_per_run],
    ['BenchmarkTestRunPreflight', preflight], ['BenchmarkTestRunCheck', preflight.checks[0]],
    ['BenchmarkTestRunQuota', preflight.quota], ['BenchmarkTestSetFile', preflight.test_set[0]],
    ['BenchmarkTestRunLimits', preflight.limits],
    ['BenchmarkTestRunResponse', run], ['BenchmarkTestRunOptions', run.options],
    ['BenchmarkTestRunFile', run.options.files[0]], ['BenchmarkTestRunCounts', run.counts],
    ['BenchmarkTestRunReport', report], ['BenchmarkTestRunProfileReport', report.profiles[0]],
    ['BenchmarkTestRunListResponse', list],
  ];
  const schemas = JSON.parse(readFileSync(resolve(__dirname, '../../../../../contracts/openapi.json'), 'utf8'))
    .components.schemas as Record<string, { properties: Record<string, { enum?: string[]; anyOf?: { enum?: string[] }[] }> }>;

  it.each(objects)('%s has the fields of the schema', (name, value) => {
    expect(Object.keys(value).sort()).toEqual(Object.keys(schemas[name].properties).sort());
  });

  it('offers profiles as the shared ProcessingProfile, a subset of PaddleOption', () => {
    expect(Object.keys(schemas.PaddleOption.properties)).toEqual(expect.arrayContaining(Object.keys(preflight.profiles[0])));
  });

  it('knows every status, cancel reason and check id', () => {
    const values = (schema: string, field: string) => {
      const property = schemas[schema].properties[field];
      return property.enum ?? property.anyOf?.flatMap(option => option.enum ?? []);
    };
    const statuses: TestRun['status'][] = ['running', 'cancelling', 'completed', 'cancelled'];
    const reasons: NonNullable<TestRun['cancel_reason']>[] = ['admin', 'timeout', 'disabled'];
    const checks: TestRunPreflight['checks'][number]['id'][] = [
      'enabled', 'profiles', 'active_test_run', 'reingest', 'restore', 'quota', 'ocr_worker'];
    expect(values('BenchmarkTestRunResponse', 'status')).toEqual(statuses);
    expect(values('BenchmarkTestRunResponse', 'cancel_reason')).toEqual(reasons);
    expect(values('BenchmarkTestRunCheck', 'id')).toEqual(checks);
  });

  it('starts with the form fields the server reads', () => {
    const body = Object.entries(schemas).find(([name]) => name.startsWith('Body_start_test_run'))?.[1];
    expect(Object.keys(body?.properties ?? {}).sort()).toEqual(['files', 'profile_ids', 'repetitions', 'use_test_set']);
  });
});
