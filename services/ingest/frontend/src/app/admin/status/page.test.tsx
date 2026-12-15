// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import { apiJson } from '@/lib/api';
import AdminStatusPage from './page';

vi.mock('@/lib/api', async importOriginal => ({
  ...await importOriginal<typeof import('@/lib/api')>(),
  apiJson: vi.fn(),
}));
vi.mock('@/lib/auth-context', () => ({ useAuth: () => ({ user: { username: 'Ada', role: 'admin' } }) }));

const api = vi.mocked(apiJson);
const status = {
  status: 'down', checked_at: '2026-09-28T10:00:00Z',
  areas: [{ key: 'portal', status: 'ok' }, { key: 'processing', status: 'ok' }, { key: 'chat', status: 'down' }],
  components: [
    { key: 'database', area: 'portal', status: 'ok', latency_ms: 2, detail: null, target: null },
    { key: 'ingest-worker', area: 'processing', status: 'ok', latency_ms: 40, detail: '1 worker', target: null },
    { key: 'retrieval', area: 'chat', status: 'down', latency_ms: 1001, detail: 'timeout', target: 'http://weave-retrieval:8000' },
    { key: 'future-service', area: 'chat', status: 'ok', latency_ms: 5, detail: null, target: null },
  ],
};

beforeEach(() => {
  api.mockReset();
  api.mockResolvedValue(status);
});
afterEach(cleanup);

it('lists every component per area with status, latency and address', async () => {
  render(<AdminStatusPage />);
  expect(await screen.findByText('Nicht alle Dienste laufen einwandfrei – 1 betroffen.')).toBeTruthy();
  expect(screen.getByRole('heading', { name: 'Chat & Suche' })).toBeTruthy();
  expect(screen.getByRole('rowheader', { name: /Retrieval \(Suche\)/ }).textContent).toContain('http://weave-retrieval:8000');
  expect(screen.getByText('Ausgefallen')).toBeTruthy();
  expect(screen.getByText('1001 ms')).toBeTruthy();
  expect(screen.getByText('Zeitüberschreitung')).toBeTruthy();
  // A component this UI does not know yet still shows up under its key.
  expect(screen.getByRole('rowheader', { name: 'future-service' })).toBeTruthy();
  expect(api).toHaveBeenCalledWith('/api/v1/auth/admin/system-status', expect.anything());
});

it('"Jetzt prüfen" bypasses the probe cache', async () => {
  render(<AdminStatusPage />);
  await screen.findByText('Nicht alle Dienste laufen einwandfrei – 1 betroffen.');
  fireEvent.click(screen.getByRole('button', { name: /Jetzt prüfen/ }));
  await waitFor(() => expect(api).toHaveBeenCalledWith('/api/v1/auth/admin/system-status?refresh=true', expect.anything()));
});

it('lists the reported versions and warns about outdated components and pending migrations', async () => {
  api.mockResolvedValue({
    ...status,
    versions: {
      expected: '0.7.38', mismatch: true,
      components: [
        { key: 'ingest-backend', instance: null, version: '0.7.37', state: 'outdated' },
        { key: 'ingest-frontend', instance: null, version: '0.7.38', state: 'ok' },
        { key: 'ingest-worker', instance: 'celery@worker-1', version: '0.7.38', state: 'ok' },
        { key: 'knowledge', instance: null, version: 'dev', state: 'dev' },
      ],
      database: { revision: '0071_glossary', head: '0072_user_locale', state: 'pending' },
    },
  });
  render(<AdminStatusPage />);
  const section = within((await screen.findByRole('heading', { name: 'Versionen' })).closest('section')!);
  expect(section.getByText('Erwartete Version: 0.7.38')).toBeTruthy();
  expect(section.getByRole('rowheader', { name: 'Verarbeitungs-Worker' }).closest('tr')?.textContent).toContain('celery@worker-1');
  expect(section.getByRole('rowheader', { name: 'Wissensportal-Backend' }).closest('tr')?.textContent).toContain('Veraltet');
  expect(section.getByRole('rowheader', { name: 'Datenbankschema' }).closest('tr')?.textContent)
    .toContain('Angewendet: 0071_glossary · erwartet: 0072_user_locale');
  expect(section.getByText('Migration ausstehend')).toBeTruthy();
  expect(section.getByText('Entwicklung')).toBeTruthy();

  const warning = screen.getByRole('alert');
  expect(warning.textContent).toContain('Die Versionen dieser Installation passen nicht zusammen.');
  expect(warning.textContent).toContain('Veraltet: Wissensportal-Backend (0.7.37).');
  expect(warning.textContent).toContain('ausstehende Migrationen (angewendet: 0071_glossary, erwartet: 0072_user_locale)');
  expect(warning.textContent).toContain('Bitte alle Komponenten mit Version 0.7.38 ausrollen.');
});

it('suspects an older backend when it sends no versions to a release frontend', async () => {
  window.__WEAVE_INGEST_ENV__ = { version: '0.7.38' };
  try {
    render(<AdminStatusPage />);
    expect((await screen.findByRole('alert')).textContent)
      .toContain('Das Wissensportal-Backend meldet keine Versionen – es ist vermutlich älter als diese Oberfläche (0.7.38).');
    expect(screen.getByText('Das Wissensportal-Backend meldet keine Versionen.')).toBeTruthy();
    expect(api).toHaveBeenCalledWith('/api/v1/auth/admin/system-status?frontend_version=0.7.38', expect.anything());
  } finally {
    delete window.__WEAVE_INGEST_ENV__;
  }
});

it('lists the broker queues with depth and the age of the oldest message', async () => {
  api.mockResolvedValue({
    ...status,
    queues: [
      { service: 'ingest', name: 'weave.ingest.ocr.interactive', depth: 0, oldest_age_seconds: null },
      { service: 'ingest', name: 'weave.ingest.ocr', depth: 5, oldest_age_seconds: 125 },
      { service: 'ingest', name: 'weave.ingest.default', depth: null, oldest_age_seconds: null },
      { service: 'knowledge', name: 'weave.knowledge.index', depth: 3, oldest_age_seconds: 4000 },
      { service: 'knowledge', name: 'weave.future', depth: 1, oldest_age_seconds: 42 },
    ],
    jobs: { running: 2, stale: 1 },
  });
  render(<AdminStatusPage />);
  const section = within((await screen.findByRole('heading', { name: 'Warteschlangen' })).closest('section')!);
  const row = (name: string | RegExp) => section.getByRole('rowheader', { name }).closest('tr')!;
  expect(row(/OCR \(Sammlungen\)/).textContent).toContain('weave.ingest.ocr');
  expect(row(/OCR \(Sammlungen\)/).textContent).toContain('5');
  expect(row(/OCR \(Sammlungen\)/).textContent).toContain('2 min');
  expect(row(/OCR \(Upload\)/).textContent).toContain('—');
  expect(row(/Importe & Zustellung/).textContent).toContain('unbekannt');
  expect(row(/Indexierung/).textContent).toContain('1 h 6 min');
  // A queue this UI does not know yet still shows up under its name.
  expect(row('weave.future').textContent).toContain('42 s');
  expect(section.getByText('Laufende Aufträge: 2 · davon ohne Lebenszeichen: 1')).toBeTruthy();
});

it('says when the running jobs cannot be counted and hides queues an older backend does not send', async () => {
  api.mockResolvedValue({ ...status, queues: [], jobs: null });
  const { unmount } = render(<AdminStatusPage />);
  const section = within((await screen.findByRole('heading', { name: 'Warteschlangen' })).closest('section')!);
  expect(section.getByText('Laufende Aufträge: nicht ermittelbar (Datenbank oder Abfrage gestört, siehe Backend-Log)')).toBeTruthy();
  unmount();

  api.mockResolvedValue(status);
  render(<AdminStatusPage />);
  await screen.findByText('Nicht alle Dienste laufen einwandfrei – 1 betroffen.');
  expect(screen.queryByRole('heading', { name: 'Warteschlangen' })).toBeNull();
});
