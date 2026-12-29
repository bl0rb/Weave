// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { ApiError, apiJson } from '@/lib/api';
import { SourceForm } from './source-form';

vi.mock('@/lib/api', async importOriginal => ({ ...await importOriginal<typeof import('@/lib/api')>(), apiJson: vi.fn() }));
// The website / API setup dialogs gate the private-target release on the role.
const auth = vi.hoisted(() => ({ user: { role: 'user', advanced_options_enabled: false } }));
vi.mock('@/lib/auth-context', () => ({ useAuth: () => auth }));
const api = vi.mocked(apiJson);
const space = { collection_id: 'area', name: 'Service', visibility: 'restricted', grants: [], can_manage: true };
beforeEach(() => {
  auth.user = { role: 'user', advanced_options_enabled: false };
  api.mockReset();
  api.mockImplementation(async path => path === '/api/v1/collections' ? { items: [space] }
    : path === '/api/v1/paddle/settings' ? { default_profile: 'ppocrv6_tiny' }
    : path === '/api/v1/paddle/capabilities' ? { profiles: [
      { value: 'ppocrv6_tiny_structurev3', label: 'Tiny', description: 'Tiny', kind: 'ocr' },
      { value: 'ppocrv6_medium_structurev3', label: 'Medium', description: 'Medium', kind: 'ocr' },
      { value: 'ppocrv6_small', label: 'Small', description: 'Hidden here', kind: 'ocr' },
      { value: 'vl:vision', label: 'VL: Vision Team', description: 'vision-model — vision-language connection', kind: 'vl' },
    ] }
    : path.endsWith('/upload') ? { job_id: 'job' } : {});
});
afterEach(cleanup);

async function upload() {
  const { container } = render(<SourceForm initialCollection="area" />);
  await screen.findByRole('button', { name: 'Hochladen und verarbeiten' });
  await screen.findByRole('radio', { name: /Standard – schnell/ });
  const file = new File(['From: a@example.com\n\nTest'], 'nachricht.eml', { type: 'message/rfc822' });
  const picker = container.querySelector('input[type="file"]') as HTMLInputElement;
  expect(picker.accept).toContain('.eml');
  fireEvent.change(picker, { target: { files: [file] } });
  // jsdom cannot populate the native file-picker validity state from a FileList.
  fireEvent.submit(screen.getByRole('button', { name: 'Hochladen und verarbeiten' }).closest('form')!);
  return container;
}

it('replaces the upload form with next steps and keeps the selected area for more sources', async () => {
  const container = await upload();
  await screen.findByRole('heading', { name: 'Upload abgeschlossen' });
  expect(container.querySelector('input[type="file"]')).toBeNull();
  expect(screen.getByText(/einige Minuten dauern/)).toBeTruthy();
  expect(screen.getByRole('link', { name: 'Zum Wissensbereich' }).getAttribute('href')).toBe('/knowledge/area');
  expect(screen.getByRole('link', { name: 'Verarbeitung ansehen' }).getAttribute('href')).toBe('/documents?stand=processing');
  const uploadCall = api.mock.calls.find(([path]) => path === '/api/v1/collections/area/upload');
  expect((uploadCall?.[1]?.body as FormData).get('profile_id')).toBe('ppocrv6_tiny_structurev3');
  // A few files are waited for -- the interactive OCR lane.
  expect((uploadCall?.[1]?.body as FormData).get('interactive')).toBe('true');
  expect(api.mock.calls.some(([path]) => path.endsWith('/restart'))).toBe(false);
  expect(api.mock.calls.some(([path]) => path.includes('/mail/'))).toBe(false);
  fireEvent.click(screen.getByRole('button', { name: 'Weitere Quellen hinzufügen' }));
  expect((screen.getByRole('combobox', { name: 'Wohin gehört die Quelle?' }) as HTMLSelectElement).value).toBe('area');
  expect(container.querySelector('input[type="file"]')).toBeTruthy();
  expect(screen.queryByRole('heading', { name: 'Upload abgeschlossen' })).toBeNull();
});

it('adds files and whole folders, skips unsupported formats and uploads each with its folder path', async () => {
  const { container } = render(<SourceForm initialCollection="area" />);
  await screen.findByRole('radio', { name: /Standard – schnell/ });
  const [filePicker, folderPicker] = Array.from(container.querySelectorAll('input[type="file"]')) as HTMLInputElement[];
  expect(folderPicker.webkitdirectory).toBe(true);
  const inFolder = (name: string, path: string) => Object.defineProperty(new File(['x'], name), 'webkitRelativePath', { value: path });
  fireEvent.change(filePicker, { target: { files: [new File(['pdf'], 'Einzeln.pdf')] } });
  fireEvent.change(folderPicker, { target: { files: [
    inFolder('b.docx', 'Handbuch/Kapitel 1/b.docx'), inFolder('b.docx', 'Handbuch/Kapitel 2/b.docx'),
    inFolder('notizen.txt', 'Handbuch/notizen.txt'), inFolder('.DS_Store', 'Handbuch/.DS_Store'),
  ] } });
  expect(screen.getByText('3 Datei(en) ausgewählt')).toBeTruthy();
  expect(screen.getByText('1 Datei(en) in nicht unterstütztem Format übersprungen.')).toBeTruthy();
  expect(screen.getByText('Handbuch/Kapitel 2/b.docx')).toBeTruthy();
  fireEvent.click(screen.getByRole('button', { name: 'Einzeln.pdf entfernen' }));
  expect(screen.getByText('2 Datei(en) ausgewählt')).toBeTruthy();
  fireEvent.submit(screen.getByRole('button', { name: 'Hochladen und verarbeiten' }).closest('form')!);
  await screen.findByRole('heading', { name: 'Upload abgeschlossen' });
  const uploads = api.mock.calls.filter(([path]) => path === '/api/v1/collections/area/upload').map(([, options]) => ((options?.body as FormData).get('file') as File).name);
  expect(uploads).toEqual(['Handbuch/Kapitel 1/b.docx', 'Handbuch/Kapitel 2/b.docx']);
});

it('sends the tags, normalised, with every file and offers the tags of the space', async () => {
  const normal = api.getMockImplementation()!;
  api.mockImplementation(async (path, options) => path === '/api/v1/portal/collections/area/tags'
    ? { items: [{ name: 'vertrag', count: 4 }, { name: 'vertrieb, marketing', count: 3 }, { name: 'preise', count: 2 }] } : normal(path, options));
  const { container } = render(<SourceForm initialCollection="area" />);
  await screen.findByRole('radio', { name: /Standard – schnell/ });
  const tags = screen.getByLabelText('Tags (optional)') as HTMLInputElement;
  await waitFor(() => expect([...container.querySelectorAll('#source-form-tags option')].map(option => (option as HTMLOptionElement).value)).toEqual(['vertrag', 'preise']));
  expect(tags.getAttribute('list')).toBe('source-form-tags');
  expect(screen.getByText(/Tags werden kleingeschrieben, je höchstens 64 Zeichen/)).toBeTruthy();
  // The suggestions complete the last tag and leave out the ones already typed.
  fireEvent.change(tags, { target: { value: ' Vertrag, Fristen,, vertrag, ' } });
  expect([...container.querySelectorAll('#source-form-tags option')].map(option => (option as HTMLOptionElement).value)).toEqual([' Vertrag, Fristen,, vertrag, preise']);
  fireEvent.change(container.querySelector('input[type="file"]')!, { target: { files: [new File(['a'], 'a.pdf'), new File(['b'], 'b.pdf')] } });
  fireEvent.submit(screen.getByRole('button', { name: 'Hochladen und verarbeiten' }).closest('form')!);
  await screen.findByRole('heading', { name: 'Upload abgeschlossen' });
  const sent = api.mock.calls.filter(([path]) => path === '/api/v1/collections/area/upload').map(([, options]) => (options?.body as FormData).get('tags'));
  expect(sent).toEqual(['vertrag,fristen', 'vertrag,fristen']);
});

it('sends no tags when the field is empty and stays usable when suggestions fail', async () => {
  const normal = api.getMockImplementation()!;
  api.mockImplementation(async (path, options) => {
    if (path.endsWith('/tags')) throw new ApiError(404, 'Not Found');
    return normal(path, options);
  });
  const container = await upload();
  await screen.findByRole('heading', { name: 'Upload abgeschlossen' });
  expect(api.mock.calls.some(([path]) => path === '/api/v1/portal/collections/area/tags')).toBe(true);
  expect(container.querySelector('datalist')).toBeNull();
  const uploadCall = api.mock.calls.find(([path]) => path === '/api/v1/collections/area/upload');
  expect((uploadCall?.[1]?.body as FormData).has('tags')).toBe(false);
});

it('keeps a failed start actionable instead of reporting upload success', async () => {
  const normal = api.getMockImplementation()!;
  api.mockImplementation(async (path, options) => {
    if (path.endsWith('/upload')) return { job_id: 'job', status: 'PENDING', start_error: 'Processing could not be queued' };
    return normal(path, options);
  });
  await upload();
  await screen.findByRole('heading', { name: 'Die Verarbeitung konnte nicht gestartet werden' });
  expect(screen.getByRole('link', { name: 'Auftrag prüfen' }).getAttribute('href')).toBe('/jobs/job');
  expect(screen.queryByRole('heading', { name: 'Upload abgeschlossen' })).toBeNull();
  await waitFor(() => expect(screen.getByRole('button', { name: 'Weitere Quellen hinzufügen' })).toBeTruthy());
});

it('offers the two structure presets and configured vision models, forwarding the selected model', async () => {
  const { container } = render(<SourceForm initialCollection="area" />);
  const vision = await screen.findByRole('radio', { name: /Vision Team/ });
  expect(screen.getByRole('radiogroup', { name: 'Wie sollen die Dokumente aufbereitet werden?' })).toBeTruthy();
  expect((screen.getByRole('radio', { name: /Standard – schnell/ }) as HTMLInputElement).checked).toBe(true);
  expect(screen.getByRole('radio', { name: /Gründlich – komplexe Dokumente/ })).toBeTruthy();
  expect(screen.queryByRole('radio', { name: /Small/ })).toBeNull();
  fireEvent.click(vision);
  expect(vision.closest('label')?.className).toBe('selected');
  fireEvent.change(container.querySelector('input[type="file"]')!, { target: { files: [new File(['pdf'], 'Datei.pdf', { type: 'application/pdf' })] } });
  fireEvent.submit(screen.getByRole('button', { name: 'Hochladen und verarbeiten' }).closest('form')!);
  await screen.findByRole('heading', { name: 'Upload abgeschlossen' });
  const uploadCall = api.mock.calls.find(([path]) => path === '/api/v1/collections/area/upload');
  expect((uploadCall?.[1]?.body as FormData).get('profile_id')).toBe('vl:vision');
});

it('offers every server profile under Advanced with the personal advanced options setting', async () => {
  auth.user = { role: 'user', advanced_options_enabled: true };
  const { container } = render(<SourceForm initialCollection="area" />);
  const small = await screen.findByRole('radio', { name: /Small/ });
  expect(screen.getByRole('radio', { name: /Standard – schnell/ })).toBeTruthy();
  expect(screen.getByRole('radio', { name: /Vision Team/ })).toBeTruthy();
  expect(screen.getByRole('heading', { name: 'Erweitert' })).toBeTruthy();
  expect(screen.getByText('Hidden here')).toBeTruthy();
  fireEvent.click(small);
  fireEvent.change(container.querySelector('input[type="file"]')!, { target: { files: [new File(['pdf'], 'Datei.pdf', { type: 'application/pdf' })] } });
  fireEvent.submit(screen.getByRole('button', { name: 'Hochladen und verarbeiten' }).closest('form')!);
  await screen.findByRole('heading', { name: 'Upload abgeschlossen' });
  const uploadCall = api.mock.calls.find(([path]) => path === '/api/v1/collections/area/upload');
  expect((uploadCall?.[1]?.body as FormData).get('profile_id')).toBe('ppocrv6_small');
});

it('applies the selected profile to Confluence attachments, not to the page text', async () => {
  const normal = api.getMockImplementation()!;
  api.mockImplementation(async (path, options) => {
    if (path === '/api/v1/import/sources') return { items: [{ id: 'wiki', name: 'Firmenwiki', server_kind: 'server' }] };
    if (path === '/api/v1/import/runs') return { id: 'run', status: 'pending' };
    return normal(path, options);
  });
  render(<SourceForm initialCollection="area" />);
  fireEvent.click(await screen.findByRole('radio', { name: /Gründlich – komplexe Dokumente/ }));
  fireEvent.click(screen.getByRole('radio', { name: /Confluence verbinden/ }));
  await screen.findByRole('option', { name: 'Firmenwiki' });
  fireEvent.change(screen.getByRole('combobox', { name: 'Deine Confluence-Verbindung' }), { target: { value: 'wiki' } });
  fireEvent.change(screen.getByRole('textbox', { name: 'Confluence-Seite' }), { target: { value: 'https://wiki.example/page' } });
  fireEvent.click(screen.getByRole('checkbox', { name: /Ich prüfe die Berechtigten/ }));
  fireEvent.click(screen.getByRole('button', { name: 'Import starten' }));
  await screen.findByRole('heading', { name: 'Confluence-Import gestartet' });
  const mutation = api.mock.calls.find(([path]) => path === '/api/v1/import/runs');
  expect(JSON.parse(mutation?.[1]?.body as string).options).toEqual({ collection_id: 'area', include_attachments: true, ocr_attachments: true, ocr_profile_id: 'ppocrv6_medium_structurev3', auto_release: false });
  expect(JSON.parse(mutation?.[1]?.body as string).sync).toEqual({ enabled: true, interval_seconds: 86400 });
});

it('starts the Confluence setup right away when Confluence is chosen without a connection, then selects it', async () => {
  const normal = api.getMockImplementation()!;
  api.mockImplementation(async (path, options) => {
    if (path === '/api/v1/import/sources' && options?.method === 'POST') return { id: 'new-source', name: 'Mein Wiki', server_kind: '' };
    if (path === '/api/v1/import/sources/new-source/test') return { ok: true, detail: null, server_kind: 'server' };
    if (path === '/api/v1/import/sources') return { items: [] };
    return normal(path, options);
  });
  render(<SourceForm initialCollection="area" initialKind="confluence" />);
  await screen.findByRole('heading', { name: 'Confluence-Verbindung hinzufügen' });
  expect(screen.getByText(/noch keine Confluence-Verbindung/)).toBeTruthy();
  fireEvent.change(screen.getByRole('textbox', { name: 'Basis-URL' }), { target: { value: 'https://confluence.example.com' } });
  fireEvent.change(screen.getByPlaceholderText('Confluence-PAT'), { target: { value: 'pat-token' } });
  fireEvent.click(screen.getByRole('button', { name: 'Verbindung hinzufügen' }));
  await waitFor(() => expect((screen.getByRole('combobox', { name: 'Deine Confluence-Verbindung' }) as HTMLSelectElement).value).toBe('new-source'));
  expect(screen.queryByRole('heading', { name: 'Confluence-Verbindung hinzufügen' })).toBeNull();
});

it('keeps a failed connection test visible, retries it and blocks the import while the connection is untested', async () => {
  const normal = api.getMockImplementation()!;
  let ok = false;
  api.mockImplementation(async (path, options) => {
    if (path === '/api/v1/import/sources' && options?.method === 'POST') return { id: 'new-source', name: 'Mein Wiki', server_kind: '' };
    if (path === '/api/v1/import/sources/new-source/test') return ok ? { ok: true, detail: null, server_kind: 'server' } : { ok: false, detail: 'HTTP 401', server_kind: null };
    if (path === '/api/v1/import/sources') return { items: [] };
    return normal(path, options);
  });
  render(<SourceForm initialCollection="area" initialKind="confluence" />);
  await screen.findByRole('heading', { name: 'Confluence-Verbindung hinzufügen' });
  fireEvent.change(screen.getByRole('textbox', { name: 'Basis-URL' }), { target: { value: 'https://confluence.example.com' } });
  fireEvent.change(screen.getByPlaceholderText('Confluence-PAT'), { target: { value: 'pat-token' } });
  fireEvent.click(screen.getByRole('button', { name: 'Verbindung hinzufügen' }));
  await screen.findByText(/Verbindung fehlgeschlagen: HTTP 401/);
  expect(api.mock.calls.filter(([path, o]) => path === '/api/v1/import/sources' && o?.method === 'POST')).toHaveLength(1);
  expect(screen.queryByRole('button', { name: 'Verbindung hinzufügen' })).toBeNull();
  // Keep the untested connection: the form flags it and refuses to start the import.
  fireEvent.click(screen.getByRole('button', { name: 'Ohne Prüfung speichern' }));
  await screen.findByText(/noch nicht erfolgreich geprüft/);
  expect((screen.getByRole('button', { name: 'Import starten' }) as HTMLButtonElement).disabled).toBe(true);
  ok = true;
  fireEvent.click(screen.getByRole('button', { name: 'Verbindung prüfen' }));
  await waitFor(() => expect(screen.queryByText(/noch nicht erfolgreich geprüft/)).toBeNull());
});

it('hands an already created connection to the form even when the dialog is simply closed', async () => {
  const normal = api.getMockImplementation()!;
  api.mockImplementation(async (path, options) => {
    if (path === '/api/v1/import/sources' && options?.method === 'POST') return { id: 'new-source', name: 'Mein Wiki', server_kind: '' };
    if (path === '/api/v1/import/sources/new-source/test') return { ok: false, detail: 'HTTP 401', server_kind: null };
    if (path === '/api/v1/import/sources') return { items: [] };
    return normal(path, options);
  });
  render(<SourceForm initialCollection="area" initialKind="confluence" />);
  await screen.findByRole('heading', { name: 'Confluence-Verbindung hinzufügen' });
  fireEvent.change(screen.getByRole('textbox', { name: 'Basis-URL' }), { target: { value: 'https://confluence.example.com' } });
  fireEvent.change(screen.getByPlaceholderText('Confluence-PAT'), { target: { value: 'pat-token' } });
  fireEvent.click(screen.getByRole('button', { name: 'Verbindung hinzufügen' }));
  await screen.findByText(/Verbindung fehlgeschlagen: HTTP 401/);
  fireEvent.click(screen.getByRole('button', { name: 'Dialog schließen' }));
  await waitFor(() => expect((screen.getByRole('combobox', { name: 'Deine Confluence-Verbindung' }) as HTMLSelectElement).value).toBe('new-source'));
  expect(screen.queryByRole('heading', { name: 'Confluence-Verbindung hinzufügen' })).toBeNull();
});

it('imports a catalog entry: creates and tests a credential-less website connection, then starts a url-scoped run', async () => {
  const normal = api.getMockImplementation()!;
  const entry = { id: 'cat-1', title: 'VwVfG', description: 'Verwaltungsverfahrensgesetz', category: 'legal', publisher: 'BMJ', kind: 'website', start_url: 'https://www.gesetze-im-internet.de/vwvfg/', crawl_scope: 'prefix', include_linked_documents: false, max_pages: 150, interval_seconds: 604800, legal_source: true, host: 'www.gesetze-im-internet.de', created_at: '2026-01-01T00:00:00Z', updated_at: '2026-01-01T00:00:00Z' };
  api.mockImplementation(async (path, options) => {
    if (path.startsWith('/api/v1/source-catalog')) return { items: [entry], can_manage: false };
    if (path === '/api/v1/import/sources' && options?.method === 'POST') return { id: 'web-1', name: 'www.gesetze-im-internet.de', kind: 'website', base_url: 'https://www.gesetze-im-internet.de', server_kind: '', auth_type: 'none' };
    if (path === '/api/v1/import/sources') return { items: [{ id: 'wiki', name: 'Firmenwiki', kind: 'confluence', server_kind: 'server' }] };
    if (path === '/api/v1/import/sources/web-1/test') return { ok: true, detail: 'Reachable (HTTP 200)', server_kind: 'website' };
    if (path === '/api/v1/import/runs') return { id: 'run-1', kind: 'website', status: 'pending', scope_type: 'url', scope_value: entry.start_url };
    return normal(path, options);
  });
  render(<SourceForm initialCollection="area" initialKind="catalog" initialCatalogEntryId="cat-1" />);
  await screen.findByRole('radio', { name: /Standard – schnell/ });
  await screen.findByText(/wird beim Start automatisch eine Website-Verbindung/);
  // The entry's recommended scope and options are prefilled -- by an effect after the catalog
  // loads, so wait for it rather than racing it (it lost on a slow CI runner).
  await waitFor(() => expect((screen.getByRole('checkbox', { name: /Rechtsquelle/ }) as HTMLInputElement).checked).toBe(true));
  expect(screen.getByRole('button', { name: 'Dieser Bereich (Unterpfad)' }).getAttribute('aria-pressed')).toBe('true');
  fireEvent.click(screen.getByRole('button', { name: 'Nur diese Seite' }));
  fireEvent.click(screen.getByRole('checkbox', { name: /Ich prüfe die Berechtigten/ }));
  fireEvent.submit(screen.getByRole('button', { name: 'Import starten' }).closest('form')!);
  await screen.findByRole('heading', { name: 'Website-Import gestartet' });
  const created = api.mock.calls.find(([path, init]) => path === '/api/v1/import/sources' && init?.method === 'POST');
  expect(JSON.parse(created?.[1]?.body as string)).toMatchObject({ kind: 'website', base_url: 'https://www.gesetze-im-internet.de', auth_type: 'none' });
  expect(api.mock.calls.some(([path]) => path === '/api/v1/import/sources/web-1/test')).toBe(true);
  const run = api.mock.calls.find(([path]) => path === '/api/v1/import/runs');
  expect(JSON.parse(run?.[1]?.body as string)).toEqual({
    source_id: 'web-1',
    scope: { type: 'url', value: entry.start_url },
    options: { collection_id: 'area', include_attachments: false, ocr_attachments: false, ocr_profile_id: 'ppocrv6_tiny_structurev3', crawl_scope: 'page', legal_source: true, catalog_entry_id: 'cat-1', max_pages: 150 },
    sync: { enabled: true, interval_seconds: 604800 },
  });
});

it('imports a website through an existing tested connection with the chosen scope and refresh', async () => {
  const normal = api.getMockImplementation()!;
  api.mockImplementation(async (path, options) => {
    if (path === '/api/v1/import/sources') return { items: [{ id: 'wiki', name: 'Firmenwiki', kind: 'confluence', server_kind: 'server' }, { id: 'intra', name: 'Intranet', kind: 'website', base_url: 'https://intranet.example.com', server_kind: 'website', auth_type: 'none' }] };
    if (path === '/api/v1/import/runs') return { id: 'run-2', kind: 'website', status: 'pending', scope_type: 'url', scope_value: 'https://intranet.example.com/handbuch/' };
    return normal(path, options);
  });
  render(<SourceForm initialCollection="area" initialKind="website" initialSourceId="intra" />);
  await screen.findByRole('radio', { name: /Standard – schnell/ });
  const connection = await screen.findByRole('combobox', { name: 'Deine Website-Verbindung' }) as HTMLSelectElement;
  expect(connection.value).toBe('intra');
  expect(screen.queryByRole('option', { name: 'Firmenwiki' })).toBeNull();
  fireEvent.change(screen.getByRole('textbox', { name: 'Startadresse' }), { target: { value: 'https://intranet.example.com/handbuch/' } });
  fireEvent.click(screen.getByRole('button', { name: 'Gesamte Website' }));
  fireEvent.click(screen.getByRole('checkbox', { name: /Verlinkte Dokumente/ }));
  fireEvent.change(screen.getByRole('combobox', { name: 'Aktualisierungsrhythmus' }), { target: { value: '0' } });
  fireEvent.click(screen.getByRole('checkbox', { name: /Ich prüfe die Berechtigten/ }));
  fireEvent.submit(screen.getByRole('button', { name: 'Import starten' }).closest('form')!);
  await screen.findByRole('heading', { name: 'Website-Import gestartet' });
  const run = api.mock.calls.find(([path]) => path === '/api/v1/import/runs');
  expect(JSON.parse(run?.[1]?.body as string)).toEqual({
    source_id: 'intra',
    scope: { type: 'url', value: 'https://intranet.example.com/handbuch/' },
    options: { collection_id: 'area', include_attachments: true, ocr_attachments: true, ocr_profile_id: 'ppocrv6_tiny_structurev3', crawl_scope: 'host', legal_source: false, catalog_entry_id: null },
    sync: { enabled: false, interval_seconds: null },
  });
});

it('does not carry a Confluence connection over to the website form', async () => {
  sessionStorage.clear();
  const normal = api.getMockImplementation()!;
  api.mockImplementation(async (path, options) => {
    if (path === '/api/v1/import/sources') return { items: [{ id: 'wiki', name: 'Firmenwiki', kind: 'confluence', server_kind: '' }, { id: 'intra', name: 'Intranet', kind: 'website', base_url: 'https://intranet.example.com', server_kind: 'website', auth_type: 'none' }] };
    return normal(path, options);
  });
  render(<SourceForm initialCollection="area" initialKind="confluence" initialSourceId="wiki" />);
  await screen.findByText(/noch nicht erfolgreich geprüft/);
  fireEvent.click(screen.getByRole('radio', { name: /Website/ }));
  await screen.findByRole('option', { name: /Intranet/ });
  expect(screen.queryByText(/noch nicht erfolgreich geprüft/)).toBeNull();
  fireEvent.change(screen.getByRole('textbox', { name: 'Startadresse' }), { target: { value: 'https://intranet.example.com/a/' } });
  fireEvent.click(screen.getByRole('checkbox', { name: /Ich prüfe die Berechtigten/ }));
  expect((screen.getByRole('button', { name: 'Import starten' }) as HTMLButtonElement).disabled).toBe(true);
});

it('does not send a catalog entry\'s page limit with a plain website import', async () => {
  sessionStorage.clear();
  const normal = api.getMockImplementation()!;
  const entry = { id: 'cat-1', title: 'VwVfG', description: '', category: 'legal', publisher: 'BMJ', kind: 'website', start_url: 'https://www.gesetze-im-internet.de/vwvfg/', crawl_scope: 'prefix', include_linked_documents: false, max_pages: 150, interval_seconds: 604800, legal_source: true, host: 'www.gesetze-im-internet.de', created_at: '2026-01-01T00:00:00Z', updated_at: '2026-01-01T00:00:00Z' };
  api.mockImplementation(async (path, options) => {
    if (path.startsWith('/api/v1/source-catalog')) return { items: [entry], can_manage: false };
    if (path === '/api/v1/import/sources') return { items: [{ id: 'intra', name: 'Intranet', kind: 'website', base_url: 'https://intranet.example.com', server_kind: 'website', auth_type: 'none' }] };
    if (path === '/api/v1/import/runs') return { id: 'run-3', kind: 'website', status: 'pending', scope_type: 'url', scope_value: 'https://intranet.example.com/a/' };
    return normal(path, options);
  });
  render(<SourceForm initialCollection="area" initialKind="catalog" initialCatalogEntryId="cat-1" />);
  await screen.findByRole('radio', { name: /Standard – schnell/ });
  await screen.findByText(/Verbindung: Intranet|wird beim Start automatisch/);
  fireEvent.click(screen.getByRole('radio', { name: /Website/ }));
  fireEvent.change(await screen.findByRole('combobox', { name: 'Deine Website-Verbindung' }), { target: { value: 'intra' } });
  fireEvent.change(screen.getByRole('textbox', { name: 'Startadresse' }), { target: { value: 'https://intranet.example.com/a/' } });
  fireEvent.click(screen.getByRole('checkbox', { name: /Ich prüfe die Berechtigten/ }));
  fireEvent.submit(screen.getByRole('button', { name: 'Import starten' }).closest('form')!);
  await screen.findByRole('heading', { name: 'Website-Import gestartet' });
  const run = api.mock.calls.find(([path]) => path === '/api/v1/import/runs');
  expect(JSON.parse(run?.[1]?.body as string).options).not.toHaveProperty('max_pages');
});

it('keeps adjusted catalog options when switching away and back, and imports the entry\'s own address', async () => {
  sessionStorage.clear();
  const normal = api.getMockImplementation()!;
  const entry = { id: 'cat-1', title: 'VwVfG', description: '', category: 'legal', publisher: 'BMJ', kind: 'website', start_url: 'https://www.gesetze-im-internet.de/vwvfg/', crawl_scope: 'prefix', include_linked_documents: false, max_pages: null, interval_seconds: 604800, legal_source: true, host: 'www.gesetze-im-internet.de', created_at: '2026-01-01T00:00:00Z', updated_at: '2026-01-01T00:00:00Z' };
  api.mockImplementation(async (path, options) => {
    // A fresh copy per request, like a real reload of the catalog.
    if (path.startsWith('/api/v1/source-catalog')) return { items: [{ ...entry }], can_manage: false };
    if (path === '/api/v1/import/sources') return { items: [{ id: 'gii', name: 'GII', kind: 'website', base_url: 'https://www.gesetze-im-internet.de', server_kind: 'website', auth_type: 'none' }] };
    if (path === '/api/v1/import/runs') return { id: 'run-4', kind: 'website', status: 'pending', scope_type: 'url', scope_value: entry.start_url };
    return normal(path, options);
  });
  render(<SourceForm initialCollection="area" initialKind="catalog" initialCatalogEntryId="cat-1" />);
  await screen.findByRole('radio', { name: /Standard – schnell/ });
  await screen.findByText('Verbindung: GII');
  fireEvent.click(screen.getByRole('button', { name: 'Nur diese Seite' }));
  fireEvent.click(screen.getByRole('radio', { name: /Website/ }));
  fireEvent.change(await screen.findByRole('textbox', { name: 'Startadresse' }), { target: { value: 'https://www.gesetze-im-internet.de/andere/' } });
  fireEvent.click(screen.getByRole('radio', { name: /Quellenkatalog/ }));
  await waitFor(() => expect(api.mock.calls.filter(([path]) => path.startsWith('/api/v1/source-catalog')).length).toBe(2));
  await screen.findByText('Verbindung: GII');
  expect(screen.getByRole('button', { name: 'Nur diese Seite' }).getAttribute('aria-pressed')).toBe('true');
  fireEvent.click(screen.getByRole('checkbox', { name: /Ich prüfe die Berechtigten/ }));
  fireEvent.submit(screen.getByRole('button', { name: 'Import starten' }).closest('form')!);
  await screen.findByRole('heading', { name: 'Website-Import gestartet' });
  const run = api.mock.calls.find(([path]) => path === '/api/v1/import/runs');
  const body = JSON.parse(run?.[1]?.body as string);
  expect(body.scope).toEqual({ type: 'url', value: entry.start_url });
  expect(body.options.crawl_scope).toBe('page');
});

const sabioEndpoint = {
  preset: 'serviceware_knowledge',
  list: {
    request: { method: 'POST', path: '/text/search', query: {}, body: { query: '*', fields: ['id', 'title'] }, headers: {} },
    pagination: { type: 'offset', location: 'body', offset_param: 'start', size_param: 'limit', page_size: 100, total_path: 'data.total' },
    items_path: 'data.result', id_path: 'id', title_path: 'title', version_path: null,
  },
  detail: { request: { method: 'GET', path: '/text/{id}', query: { mode: 'view' }, body: null, headers: {} }, skip_statuses: [403, 404, 410] },
  record_path: 'data.result', title_path: 'title', content_paths: ['fragments[*].content'], content_format: 'html',
  updated_path: null, tags_path: 'fragments[*].tags[*]', metadata: [{ key: 'language', path: 'branches[*].language' }], link_template: null, success_path: 'success',
  attachments: { enabled: true, html_attribute: 'data-sabio-file-id', download: { method: 'POST', path: '/fm/resource/{id}', query: { download: 'true' } }, download_url_path: 'data.result.relativeUrl' },
  max_items: null,
};
const sabioPreset = { id: 'serviceware_knowledge', label: 'Serviceware Knowledge (sabio)', description: null, docs_url: null, base_url_hint: null, auth_types: ['api_key'], default_auth_type: 'api_key', connection: {}, endpoint: sabioEndpoint };
const apiSources = [
  { id: 'wiki', name: 'Firmenwiki', kind: 'confluence', server_kind: 'server' },
  { id: 'intra', name: 'Intranet', kind: 'website', base_url: 'https://intranet.example.com', server_kind: 'website', auth_type: 'none' },
  { id: 'kb', name: 'Wissensdatenbank', kind: 'api', base_url: 'https://kb.example.com/sabio-web/services', server_kind: 'api', auth_type: 'api_key', api_config: { preset: 'serviceware_knowledge' } },
  { id: 'crm', name: 'CRM', kind: 'api', base_url: 'https://crm.example.com/api', server_kind: 'api', auth_type: 'bearer', api_config: { preset: null } },
];

it('imports API records with the preset endpoint, previews them and sends the exact run body', async () => {
  sessionStorage.clear();
  const normal = api.getMockImplementation()!;
  api.mockImplementation(async (path, options) => {
    if (path === '/api/v1/import/sources') return { items: apiSources };
    if (path === '/api/v1/import/api-presets') return [sabioPreset];
    if (path === '/api/v1/import/sources/kb/api-preview') return {
      ok: true, detail: null, total: 1234, items_on_first_page: 10,
      samples: [{ id: '42', title: 'Passwort zurücksetzen', version: '2026-10-01', source_url: null, markdown: '# Passwort zurücksetzen\n\nSo geht es.', metadata: { language: 'de' }, tags: ['Konto'], attachments: [{ id: 'f1', filename: 'anleitung.pdf', media_type: 'application/pdf' }], error: null }],
    };
    if (path === '/api/v1/import/runs') return { id: 'run-5', kind: 'api', status: 'pending', scope_type: 'api', scope_value: 'POST /text/search #0123456789ab' };
    return normal(path, options);
  });
  render(<SourceForm initialCollection="area" initialKind="api" initialSourceId="kb" />);
  await screen.findByRole('radio', { name: /Standard – schnell/ });
  const connection = await screen.findByRole('combobox', { name: 'Deine API-Verbindung' }) as HTMLSelectElement;
  expect(connection.value).toBe('kb');
  // Only API connections are offered.
  expect(screen.getByRole('option', { name: /CRM/ })).toBeTruthy();
  expect(screen.queryByRole('option', { name: 'Firmenwiki' })).toBeNull();
  expect(screen.queryByRole('option', { name: /Intranet/ })).toBeNull();
  // The editor starts from the connection's preset.
  expect((await screen.findByRole('textbox', { name: /Pfad der Listenabfrage/ }) as HTMLInputElement).value).toBe('/text/search');
  expect((screen.getByRole('textbox', { name: /Pfad der Detailabfrage/ }) as HTMLInputElement).value).toBe('/text/{id}');
  expect(screen.getByText(/Maximum laut API, Sabio: 100/)).toBeTruthy();
  fireEvent.change(screen.getByRole('textbox', { name: /Link-Vorlage/ }), { target: { value: 'https://kb.example.com/text/{id}' } });
  const expectedApi = { ...sabioEndpoint, link_template: 'https://kb.example.com/text/{id}' };

  fireEvent.click(screen.getByRole('button', { name: 'Vorschau' }));
  const result = await screen.findByRole('region', { name: 'Vorschau der Datensätze' });
  const preview = api.mock.calls.find(([path]) => path === '/api/v1/import/sources/kb/api-preview');
  expect(preview?.[1]?.method).toBe('POST');
  expect(JSON.parse(preview?.[1]?.body as string)).toEqual({ api: expectedApi });
  expect(result.textContent).toContain('1234 Datensätze insgesamt');
  expect(result.textContent).toContain('Passwort zurücksetzen');
  expect(result.querySelector('pre')?.textContent).toBe('# Passwort zurücksetzen\n\nSo geht es.');
  expect(result.textContent).toContain('language');
  expect(result.textContent).toContain('Schlagwörter: Konto');
  expect(result.textContent).toContain('anleitung.pdf (application/pdf)');

  fireEvent.click(screen.getByRole('checkbox', { name: /Ich prüfe die Berechtigten/ }));
  fireEvent.submit(screen.getByRole('button', { name: 'Import starten' }).closest('form')!);
  await screen.findByRole('heading', { name: 'API-Import gestartet' });
  const run = api.mock.calls.find(([path]) => path === '/api/v1/import/runs');
  expect(JSON.parse(run?.[1]?.body as string)).toEqual({
    source_id: 'kb',
    scope: { type: 'api', value: 'POST /text/search' },
    options: { collection_id: 'area', api: expectedApi, include_attachments: true, ocr_attachments: true, ocr_profile_id: 'ppocrv6_tiny_structurev3', auto_release: false },
    sync: { enabled: true, interval_seconds: 86400 },
  });
});

it('validates the endpoint JSON on blur, keeps the import blocked while it is wrong and applies a valid edit to the fields', async () => {
  sessionStorage.clear();
  const normal = api.getMockImplementation()!;
  api.mockImplementation(async (path, options) => {
    if (path === '/api/v1/import/sources') return { items: apiSources };
    if (path === '/api/v1/import/api-presets') return [];
    if (path === '/api/v1/import/runs') return { id: 'run-6', kind: 'api', status: 'pending', scope_type: 'api', scope_value: 'GET /articles #0123456789ab' };
    return normal(path, options);
  });
  render(<SourceForm initialCollection="area" initialKind="api" initialSourceId="crm" />);
  await screen.findByRole('radio', { name: /Standard – schnell/ });
  // No preset: the generic default (with its required detail call) applies.
  expect((await screen.findByRole('textbox', { name: /Pfad der Listenabfrage/ }) as HTMLInputElement).value).toBe('/items');
  expect((screen.getByRole('textbox', { name: /Pfad der Detailabfrage/ }) as HTMLInputElement).value).toBe('/items/{id}');
  fireEvent.click(screen.getByRole('checkbox', { name: /Ich prüfe die Berechtigten/ }));
  const submit = screen.getByRole('button', { name: 'Import starten' }) as HTMLButtonElement;
  expect(submit.disabled).toBe(false);

  const json = screen.getByLabelText('Endpunkt-Konfiguration (JSON)') as HTMLTextAreaElement;
  const config = JSON.parse(json.value);
  fireEvent.change(json, { target: { value: '{"list":' } });
  fireEvent.blur(json);
  await screen.findByText(/Kein gültiges JSON/);
  expect(submit.disabled).toBe(true);

  fireEvent.change(json, { target: { value: JSON.stringify({ ...config, list: { ...config.list, request: { ...config.list.request, headers: { 'X-Api-Key': 'abc' } } } }) } });
  fireEvent.blur(json);
  await screen.findByText(/nach Zugangsdaten aussieht/);
  expect(submit.disabled).toBe(true);

  fireEvent.change(json, { target: { value: JSON.stringify({ ...config, detail: undefined }) } });
  fireEvent.blur(json);
  await screen.findByText(/gültige Detailabfrage/);

  const edited = { ...config, list: { ...config.list, request: { ...config.list.request, path: '/articles' } }, detail: { request: { method: 'GET', path: '/articles/{id}' } }, content_paths: ['body', 'summary'] };
  fireEvent.change(json, { target: { value: JSON.stringify(edited) } });
  fireEvent.blur(json);
  await waitFor(() => expect((screen.getByRole('textbox', { name: /Pfad der Listenabfrage/ }) as HTMLInputElement).value).toBe('/articles'));
  expect((screen.getByRole('textbox', { name: /Pfade zum Inhalt/ }) as HTMLTextAreaElement).value).toBe('body\nsummary');
  expect(submit.disabled).toBe(false);
  fireEvent.submit(submit.closest('form')!);
  await screen.findByRole('heading', { name: 'API-Import gestartet' });
  const run = api.mock.calls.find(([path]) => path === '/api/v1/import/runs');
  const body = JSON.parse(run?.[1]?.body as string);
  expect(body.scope).toEqual({ type: 'api', value: 'GET /articles' });
  expect(body.options.api).toEqual(edited);
  expect(body.options).toMatchObject({ include_attachments: false, ocr_attachments: false });
});

it('blocks preview and import while enabled attachments have no source or download method, pointing to the JSON editor', async () => {
  sessionStorage.clear();
  const normal = api.getMockImplementation()!;
  api.mockImplementation(async (path, options) => {
    if (path === '/api/v1/import/sources') return { items: apiSources };
    if (path === '/api/v1/import/api-presets') return [];
    return normal(path, options);
  });
  render(<SourceForm initialCollection="area" initialKind="api" initialSourceId="crm" />);
  await screen.findByRole('radio', { name: /Standard – schnell/ });
  await screen.findByRole('textbox', { name: /Pfad der Listenabfrage/ });
  fireEvent.click(screen.getByRole('checkbox', { name: /Ich prüfe die Berechtigten/ }));
  const submit = screen.getByRole('button', { name: 'Import starten' }) as HTMLButtonElement;
  const preview = screen.getByRole('button', { name: 'Vorschau' }) as HTMLButtonElement;
  expect(submit.disabled).toBe(false);

  // The generic config has no attachment source: ticking the box alone cannot work.
  fireEvent.click(screen.getByRole('checkbox', { name: /Anhänge und referenzierte Dateien/ }));
  expect(screen.getByRole('alert').textContent).toContain('„JSON bearbeiten“');
  expect(submit.disabled).toBe(true);
  expect(preview.disabled).toBe(true);

  const json = screen.getByLabelText('Endpunkt-Konfiguration (JSON)') as HTMLTextAreaElement;
  const config = JSON.parse(json.value);
  fireEvent.change(json, { target: { value: JSON.stringify({ ...config, attachments: { enabled: true, items_path: 'files[*]' } }) } });
  fireEvent.blur(json);
  await waitFor(() => expect(screen.getAllByText(/Für Anhänge fehlt noch/).length).toBeGreaterThan(0));
  expect(submit.disabled).toBe(true);

  fireEvent.change(json, { target: { value: JSON.stringify({ ...config, attachments: { enabled: true, items_path: 'files[*]', url_path: 'url' } }) } });
  fireEvent.blur(json);
  await waitFor(() => expect(screen.queryByText(/Für Anhänge fehlt noch/)).toBeNull());
  expect(submit.disabled).toBe(false);
  expect(preview.disabled).toBe(false);
});

it('drops the preview of the previous connection when another API connection is chosen', async () => {
  sessionStorage.clear();
  const normal = api.getMockImplementation()!;
  api.mockImplementation(async (path, options) => {
    if (path === '/api/v1/import/sources') return { items: apiSources };
    if (path === '/api/v1/import/api-presets') return [sabioPreset];
    if (path === '/api/v1/import/sources/kb/api-preview') return {
      ok: true, detail: null, total: 1, items_on_first_page: 1,
      samples: [{ id: '42', title: 'Passwort zurücksetzen', version: null, source_url: null, markdown: '# Passwort', metadata: {}, tags: [], attachments: [], error: null }],
    };
    return normal(path, options);
  });
  render(<SourceForm initialCollection="area" initialKind="api" initialSourceId="kb" />);
  await screen.findByRole('radio', { name: /Standard – schnell/ });
  await screen.findByRole('textbox', { name: /Pfad der Listenabfrage/ });
  fireEvent.click(screen.getByRole('button', { name: 'Vorschau' }));
  await screen.findByRole('region', { name: 'Vorschau der Datensätze' });

  fireEvent.change(screen.getByRole('combobox', { name: 'Deine API-Verbindung' }), { target: { value: 'crm' } });
  await waitFor(() => expect((screen.getByRole('textbox', { name: /Pfad der Listenabfrage/ }) as HTMLInputElement).value).toBe('/items'));
  expect(screen.queryByRole('region', { name: 'Vorschau der Datensätze' })).toBeNull();
  expect(screen.queryByText('Passwort zurücksetzen')).toBeNull();
});

it('starts the API setup right away when API is chosen without an API connection', async () => {
  sessionStorage.clear();
  const normal = api.getMockImplementation()!;
  api.mockImplementation(async (path, options) => {
    if (path === '/api/v1/import/sources') return { items: [apiSources[0], apiSources[1]] };
    if (path === '/api/v1/import/api-presets') return [sabioPreset];
    return normal(path, options);
  });
  render(<SourceForm initialCollection="area" />);
  await screen.findByRole('radio', { name: /Standard – schnell/ });
  fireEvent.click(screen.getByRole('radio', { name: /API \/ Schnittstelle/ }));
  await screen.findByRole('heading', { name: 'API-Verbindung hinzufügen' });
  expect(screen.getByText(/noch keine API-Verbindung/)).toBeTruthy();
});

it('sends a larger batch on the bulk lane', async () => {
  // Earlier tests leave their chosen source kind in sessionStorage.
  sessionStorage.clear();
  const { container } = render(<SourceForm initialCollection="area" />);
  await screen.findByRole('radio', { name: /Standard – schnell/ });
  const picker = container.querySelector('input[type="file"]') as HTMLInputElement;
  fireEvent.change(picker, { target: { files: ['a', 'b', 'c', 'd'].map(name => new File(['pdf'], `${name}.pdf`)) } });
  fireEvent.submit(screen.getByRole('button', { name: 'Hochladen und verarbeiten' }).closest('form')!);
  await screen.findByRole('heading', { name: 'Upload abgeschlossen' }, { timeout: 5000 });
  const bodies = api.mock.calls.filter(([path]) => path === '/api/v1/collections/area/upload').map(([, options]) => options?.body as FormData);
  expect(bodies).toHaveLength(4);
  expect(bodies.every(body => body.get('interactive') === null)).toBe(true);
});

it('selects the requested space instead of the one in a leftover draft and asks for the access confirmation again', async () => {
  const other = { ...space, collection_id: 'other', name: 'Vertrieb' };
  const previous = api.getMockImplementation()!;
  const connection = { id: 'c', name: 'Wiki', base_url: 'https://wiki.example', server_kind: 'cloud', auth_type: 'cloud_basic', auth_username: 'a@example.com', has_credential: true };
  api.mockImplementation(async (path, init) => path === '/api/v1/collections' ? { items: [space, other] }
    : path === '/api/v1/import/sources' ? { items: [connection, { ...connection, id: 'c2', name: 'Wiki 2' }] } : previous(path, init));
  const target = () => screen.findByRole('combobox', { name: 'Wohin gehört die Quelle?' }) as Promise<HTMLSelectElement>;
  const confirmation = () => screen.getByRole('checkbox', { name: /^Ich prüfe die Berechtigten/ }) as HTMLInputElement;

  render(<SourceForm initialCollection="area" initialKind="confluence" initialSourceId="c" />);
  await target();
  fireEvent.click(confirmation());
  expect(confirmation().checked).toBe(true);
  fireEvent.change(await target(), { target: { value: 'other' } });
  expect(confirmation().checked).toBe(false);
  fireEvent.change(await target(), { target: { value: 'area' } });
  fireEvent.click(confirmation());
  cleanup();

  render(<SourceForm initialCollection="other" initialKind="confluence" initialSourceId="c" />);
  expect((await target()).value).toBe('other');
  expect(confirmation().checked).toBe(false);
  cleanup();

  render(<SourceForm />);
  expect((await target()).value).toBe('other');
});
