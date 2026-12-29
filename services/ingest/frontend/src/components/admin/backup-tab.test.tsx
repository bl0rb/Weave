// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import { apiFetch, apiJson } from '@/lib/api';
import { BackupTab } from './backup-tab';

vi.mock('@/lib/api', async importOriginal => ({
  ...await importOriginal<typeof import('@/lib/api')>(),
  apiFetch: vi.fn(),
  apiJson: vi.fn(),
}));

vi.mock('@/lib/data-cache', () => ({ useVisiblePolling: vi.fn() }));

const auth = vi.hoisted(() => ({ user: { username: 'Ada', role: 'admin', has_password: false } }));
vi.mock('@/lib/auth-context', () => ({ useAuth: () => auth }));

const json = vi.mocked(apiJson);
const fetcher = vi.mocked(apiFetch);

const freshState = { fresh: true, reasons: [] as string[] };
const dirtyState = { fresh: false, reasons: ['Tabelle "jobs" enthält bereits 3 Zeile(n).'] };

const finishedExportRun = {
  id: 'run-1',
  kind: 'export',
  status: 'finished',
  file_name: '20260101T000000Z-run-1.weave-backup',
  size_bytes: 1024,
  progress: {},
  report: { tables: { users: 1, jobs: 3 } },
  error_message: null,
  created_by: 'admin-1',
  created_at: '2026-09-04T08:00:00Z',
  updated_at: '2026-09-04T08:00:05Z',
  started_at: '2026-09-04T08:00:00Z',
  finished_at: '2026-09-04T08:00:05Z',
};

function mockRuns(runs: unknown[] = []) {
  json.mockImplementation(async (path) => {
    if (path === '/api/v1/admin/backup/runs') return { runs };
    if (path === '/api/v1/admin/backup/target-state') return freshState;
    throw new Error(`unexpected request: ${path}`);
  });
}

beforeEach(() => {
  auth.user.has_password = false;
  json.mockReset();
  fetcher.mockReset();
  mockRuns([]);
  fetcher.mockResolvedValue({ ok: true } as Response);
});

afterEach(cleanup);

it('rejects a passphrase shorter than 12 characters', async () => {
  render(<BackupTab />);
  const passphraseInput = await screen.findByLabelText(/^Passphrase für die Sicherung/);
  fireEvent.change(passphraseInput, { target: { value: 'short' } });
  fireEvent.change(screen.getByLabelText('Passphrase wiederholen'), { target: { value: 'short' } });
  expect((screen.getByRole('button', { name: 'Sicherung erstellen' }) as HTMLButtonElement).disabled).toBe(true);
});

it('rejects mismatched passphrases', async () => {
  render(<BackupTab />);
  const passphraseInput = await screen.findByLabelText(/^Passphrase für die Sicherung/);
  fireEvent.change(passphraseInput, { target: { value: 'a-long-enough-passphrase' } });
  fireEvent.change(screen.getByLabelText('Passphrase wiederholen'), { target: { value: 'a-different-passphrase-value' } });
  expect((screen.getByRole('button', { name: 'Sicherung erstellen' }) as HTMLButtonElement).disabled).toBe(true);
  expect(screen.getByText('Stimmt nicht überein.')).toBeTruthy();
});

it('downloads the streamed export with a matching, long-enough passphrase', async () => {
  const blob = new Blob(['archive']);
  fetcher.mockResolvedValue({
    ok: true,
    status: 200,
    blob: async () => blob,
    headers: new Headers({ 'content-disposition': 'attachment; filename="20261002T000000Z-abcd1234.weave-backup"' }),
  } as unknown as Response);
  const createObjectURL = vi.fn(() => 'blob:archive');
  const revokeObjectURL = vi.fn();
  Object.assign(window.URL, { createObjectURL, revokeObjectURL });
  const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});

  render(<BackupTab />);
  const passphraseInput = await screen.findByLabelText(/^Passphrase für die Sicherung/);
  fireEvent.change(passphraseInput, { target: { value: 'a-long-enough-passphrase' } });
  fireEvent.change(screen.getByLabelText('Passphrase wiederholen'), { target: { value: 'a-long-enough-passphrase' } });
  fireEvent.click(screen.getByRole('button', { name: 'Sicherung erstellen' }));

  await waitFor(() => expect(click).toHaveBeenCalled());
  const call = fetcher.mock.calls.find(([path, init]) => path === '/api/v1/admin/backup/exports' && (init as { method?: string })?.method === 'POST');
  const body = JSON.parse((call?.[1] as { body?: string })?.body ?? '{}');
  expect(body.passphrase).toBe('a-long-enough-passphrase');
  expect(createObjectURL).toHaveBeenCalledWith(blob);
  click.mockRestore();
});

it('shows the server message when the export is refused', async () => {
  fetcher.mockResolvedValue({
    ok: false,
    status: 409,
    json: async () => ({ detail: 'Es läuft bereits eine Sicherung oder Wiederherstellung.' }),
  } as unknown as Response);
  render(<BackupTab />);
  const passphraseInput = await screen.findByLabelText(/^Passphrase für die Sicherung/);
  fireEvent.change(passphraseInput, { target: { value: 'a-long-enough-passphrase' } });
  fireEvent.change(screen.getByLabelText('Passphrase wiederholen'), { target: { value: 'a-long-enough-passphrase' } });
  fireEvent.click(screen.getByRole('button', { name: 'Sicherung erstellen' }));
  expect(await screen.findByText('Es läuft bereits eine Sicherung oder Wiederherstellung.')).toBeTruthy();
});

// The run history is an audit trail; rows cannot be deleted.
it('lists a finished export without any delete action', async () => {
  mockRuns([finishedExportRun]);
  render(<BackupTab />);
  expect(await screen.findByText(finishedExportRun.file_name)).toBeTruthy();
  expect(screen.queryByRole('button', { name: /löschen/ })).toBeNull();
});

it('asks for no account password when the account has none', async () => {
  render(<BackupTab />);
  await screen.findByLabelText(/^Passphrase für die Sicherung/);
  expect(screen.queryByLabelText(/^Ihr Anmeldepasswort/)).toBeNull();
});

// Export and restore re-confirm the admin's own password.
it('requires and sends the account password with an export', async () => {
  auth.user.has_password = true;
  fetcher.mockResolvedValue({
    ok: false,
    status: 403,
    json: async () => ({ detail: 'Das aktuelle Passwort ist falsch.' }),
  } as unknown as Response);
  render(<BackupTab />);
  const passphraseInput = await screen.findByLabelText(/^Passphrase für die Sicherung/);
  fireEvent.change(passphraseInput, { target: { value: 'a-long-enough-passphrase' } });
  fireEvent.change(screen.getByLabelText('Passphrase wiederholen'), { target: { value: 'a-long-enough-passphrase' } });
  const submit = screen.getByRole('button', { name: 'Sicherung erstellen' }) as HTMLButtonElement;
  expect(submit.disabled).toBe(true);

  // The export form comes first; the restore form below has its own field.
  const passwordInput = screen.getAllByLabelText(/^Ihr Anmeldepasswort/)[0] as HTMLInputElement;
  expect(passwordInput.type).toBe('password');
  expect(passwordInput.autocomplete).toBe('current-password');
  fireEvent.change(passwordInput, { target: { value: 'account-secret' } });
  expect(submit.disabled).toBe(false);
  fireEvent.click(submit);

  expect(await screen.findByText('Das aktuelle Passwort ist falsch.')).toBeTruthy();
  const call = fetcher.mock.calls.find(([path]) => path === '/api/v1/admin/backup/exports');
  expect(JSON.parse((call?.[1] as { body?: string })?.body ?? '{}')).toEqual({
    passphrase: 'a-long-enough-passphrase',
    current_password: 'account-secret',
  });
});

it('requires and sends the account password with an uploaded restore', async () => {
  auth.user.has_password = true;
  render(<BackupTab />);
  await screen.findByText(/ist frisch/);
  const file = new File(['data'], 'archive.weave-backup', { type: 'application/octet-stream' });
  fireEvent.change(screen.getByLabelText(/^Sicherungsarchiv/), { target: { files: [file] } });
  fireEvent.change(screen.getByLabelText(/^Passphrase des Archivs/), { target: { value: 'the-export-passphrase' } });
  const submit = screen.getByRole('button', { name: 'Wiederherstellung starten' }) as HTMLButtonElement;
  expect(submit.disabled).toBe(true);

  const passwordFields = screen.getAllByLabelText(/^Ihr Anmeldepasswort/);
  fireEvent.change(passwordFields[passwordFields.length - 1], { target: { value: 'account-secret' } });
  expect(submit.disabled).toBe(false);
  // jsdom cannot fill a required file input, so submit the form directly.
  fireEvent.submit(submit.closest('form')!);

  await waitFor(() => expect(fetcher.mock.calls.some(([path]) => path === '/api/v1/admin/backup/imports')).toBe(true));
  const body = fetcher.mock.calls.find(([path]) => path === '/api/v1/admin/backup/imports')?.[1]?.body as FormData;
  expect(body.get('current_password')).toBe('account-secret');
  expect(body.get('passphrase')).toBe('the-export-passphrase');
});

it('requires and sends the account password with an S3 restore', async () => {
  auth.user.has_password = true;
  const archive = { key: 'backups/a.weave-backup', file_name: 'a.weave-backup', size_bytes: 10, last_modified: null };
  json.mockImplementation(async (path) => {
    if (path === '/api/v1/admin/backup/runs') return { runs: [] };
    if (path === '/api/v1/admin/backup/target-state') return freshState;
    if (path === '/api/v1/admin/backup/s3') return { configured: true, location: 's3://bucket/backups', archives: [archive] };
    if (path === '/api/v1/admin/backup/s3/imports') return { id: 'run-3' };
    throw new Error(`unexpected request: ${path}`);
  });
  render(<BackupTab />);
  expect(await screen.findByText(archive.file_name)).toBeTruthy();
  const startButtons = screen.getAllByRole('button', { name: 'Wiederherstellung starten' });
  fireEvent.click(startButtons[startButtons.length - 1]);

  const passphraseFields = screen.getAllByLabelText(/^Passphrase des Archivs/);
  fireEvent.change(passphraseFields[passphraseFields.length - 1], { target: { value: 'the-export-passphrase' } });
  const passwordFields = screen.getAllByLabelText(/^Ihr Anmeldepasswort/);
  fireEvent.change(passwordFields[passwordFields.length - 1], { target: { value: 'account-secret' } });
  const submits = screen.getAllByRole('button', { name: 'Wiederherstellung starten' });
  fireEvent.click(submits[submits.length - 1]);

  await waitFor(() => expect(json.mock.calls.some(([path]) => path === '/api/v1/admin/backup/s3/imports')).toBe(true));
  const call = json.mock.calls.find(([path]) => path === '/api/v1/admin/backup/s3/imports');
  expect(JSON.parse(call?.[1]?.body as string)).toEqual({
    key: archive.key,
    passphrase: 'the-export-passphrase',
    force: false,
    current_password: 'account-secret',
  });
});

it('shows the force-overwrite checkbox only when the target is not fresh, and requires it', async () => {
  mockRuns([]);
  json.mockImplementation(async (path) => {
    if (path === '/api/v1/admin/backup/runs') return { runs: [] };
    if (path === '/api/v1/admin/backup/target-state') return dirtyState;
    throw new Error(`unexpected request: ${path}`);
  });
  render(<BackupTab />);
  expect(await screen.findByText(/nicht frisch/)).toBeTruthy();
  expect(screen.getByText(dirtyState.reasons[0])).toBeTruthy();

  const checkbox = screen.getByRole('checkbox', { name: 'Vorhandene Daten überschreiben' });
  const file = new File(['data'], 'archive.weave-backup', { type: 'application/octet-stream' });
  fireEvent.change(screen.getByLabelText(/^Sicherungsarchiv/), { target: { files: [file] } });
  fireEvent.change(screen.getByLabelText(/^Passphrase des Archivs/), { target: { value: 'the-export-passphrase' } });

  expect((screen.getByRole('button', { name: 'Wiederherstellung starten' }) as HTMLButtonElement).disabled).toBe(true);
  fireEvent.click(checkbox);
  expect((screen.getByRole('button', { name: 'Wiederherstellung starten' }) as HTMLButtonElement).disabled).toBe(false);
});

it('shows the import report after a finished restore, including the reindex hint', async () => {
  const finishedImportRun = {
    id: 'run-2',
    kind: 'import',
    status: 'finished',
    file_name: 'archive.weave-backup',
    size_bytes: 2048,
    progress: {},
    report: {
      tables: { users: 2 },
      files_restored: 5,
      warnings: [],
      skipped: [],
      requeued_releases: 3,
      requires_relogin: true,
      indexing_note: 'Der Wissensindex wird über die bestehende Publikations-Outbox neu aufgebaut, sobald ein Ingest-Worker läuft.',
    },
    error_message: null,
    created_by: 'admin-1',
    created_at: '2026-09-04T08:00:00Z',
    updated_at: '2026-09-04T08:00:05Z',
    started_at: '2026-09-04T08:00:00Z',
    finished_at: '2026-09-04T08:00:05Z',
  };
  mockRuns([finishedImportRun]);
  render(<BackupTab />);
  expect(await screen.findByText('Der Wissensindex wird jetzt automatisch neu aufgebaut.')).toBeTruthy();
  expect(screen.getByText(/Bitte neu anmelden/)).toBeTruthy();
  expect(screen.getByText(/3 Veröffentlichungen zur Neuindizierung eingereiht/)).toBeTruthy();
});

// Without a local password the step-up is a new sign-in at the IdP.
it('offers the identity-provider re-authentication to an account without a password', async () => {
  window.history.replaceState(null, '', '/admin?tab=backup');
  render(<BackupTab />);
  const link = (await screen.findByRole('link', { name: 'Beim Identitätsanbieter erneut anmelden' })) as HTMLAnchorElement;
  const url = new URL(link.href);
  expect(url.pathname).toBe('/api/v1/auth/oidc/reauth');
  expect(url.searchParams.get('return_to')).toBe('/admin?tab=backup');
});

it('shows no re-authentication link to an account with a password', async () => {
  auth.user.has_password = true;
  render(<BackupTab />);
  await screen.findByLabelText(/^Passphrase für die Sicherung/);
  expect(screen.queryByRole('link', { name: 'Beim Identitätsanbieter erneut anmelden' })).toBeNull();
});

it('shows the warnings of a finished export', async () => {
  const warning = '2 Objekt(e) fehlen im Objektspeicher und sind nur ohne Inhalt in der Sicherung: a, b';
  mockRuns([{ ...finishedExportRun, report: { tables: { users: 1 }, warnings: [warning], missing_objects: 2 } }]);
  render(<BackupTab />);
  expect(await screen.findByText(warning)).toBeTruthy();
  expect(screen.getByText('Unvollständig')).toBeTruthy();
  expect(screen.queryByText('Fertig')).toBeNull();
});

it.each([
  [0, 'Wiederherstellung abgeschlossen.'],
  [2, 'Wiederherstellung abgeschlossen, aber unvollständig: Inhalte fehlen.'],
])('shows whether a restore with %i missing objects is complete', async (missing, heading) => {
  const report = {
    tables: { users: 1 }, files_restored: 0, warnings: [], skipped: [], requeued_releases: 0, requires_relogin: false,
    indexing_note: '', missing_objects: missing,
  };
  mockRuns([{ ...finishedExportRun, kind: 'import', report }]);
  render(<BackupTab />);
  expect(await screen.findByText(heading)).toBeTruthy();
});
