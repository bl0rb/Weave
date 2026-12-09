// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import { apiJson } from '@/lib/api';
import { PortalDocuments } from './documents';

vi.mock('next/navigation', () => ({ usePathname: () => '/documents' }));
vi.mock('@/lib/api', async importOriginal => ({
  ...await importOriginal<typeof import('@/lib/api')>(),
  apiFetch: vi.fn(),
  apiJson: vi.fn(),
}));

const json = vi.mocked(apiJson);
const area = { collection_id: 'area-1', slug: 'servicewissen', name: 'Servicewissen', can_manage: true, can_upload: true };
const document = { id: 'd1', original_filename: 'Handbuch.pdf', status: 'FINISHED', collection_id: 'area-1', collection_name: 'Servicewissen', created_at: '2026-09-01T12:00:00Z', quality_grade: 'A', quality_recommendation: 'allow', can_release: true, release: null, source: { kind: 'upload', label: 'Hochgeladen', path: null, url: null } };

function mockApi(space = area) {
  json.mockImplementation(async path => {
    if (path === '/api/v1/portal/documents/bulk') return { done: 1, errors: [] };
    if (typeof path === 'string' && path.startsWith('/api/v1/portal/documents')) return { items: [document], total: 1 };
    if (typeof path === 'string' && path.startsWith('/api/v1/portal/indexing-status')) return { items: [] };
    return { items: [space] };
  });
}

beforeEach(() => { json.mockReset(); mockApi(); });
afterEach(cleanup);

it('shows no page description and lets documents be selected for a bulk action', async () => {
  render(<PortalDocuments />);
  await screen.findByText('Handbuch.pdf');
  expect(screen.queryByText(/Der Weg jedes Dokuments/)).toBeNull();
  expect(screen.queryByRole('toolbar')).toBeNull();

  fireEvent.click(screen.getByRole('checkbox', { name: 'Handbuch.pdf auswählen' }));
  expect(screen.getByRole('toolbar')).toBeTruthy();
  fireEvent.click(screen.getByRole('checkbox', { name: /Ich habe die Inhalte geprüft/ }));
  fireEvent.click(screen.getByRole('button', { name: 'Freigeben' }));

  await waitFor(() => {
    const call = json.mock.calls.find(([path]) => path === '/api/v1/portal/documents/bulk');
    expect(JSON.parse(call?.[1]?.body as string)).toMatchObject({ job_ids: ['d1'], action: 'release' });
  });
  await waitFor(() => expect(screen.queryByRole('toolbar')).toBeNull());
});

it('offers no release-all and no header links; several documents are released through the selection', async () => {
  render(<PortalDocuments initial={{ bereich: 'servicewissen' }} />);
  await screen.findByText('Handbuch.pdf');
  expect(screen.queryByRole('button', { name: /Dokumente freigeben/ })).toBeNull();
  expect(screen.queryByRole('link', { name: /Verarbeitung|Importe/ })).toBeNull();
});

it('selects every filtered document, not just the current page, and shows more per page on request', async () => {
  const many = Array.from({ length: 25 }, (_, index) => ({ ...document, id: `d${index}`, original_filename: `Dok-${index}.pdf` }));
  json.mockImplementation(async path => {
    if (path === '/api/v1/portal/documents/bulk') return { done: 25, errors: [] };
    if (typeof path === 'string' && path.startsWith('/api/v1/portal/documents')) return { items: many, total: 25 };
    if (typeof path === 'string' && path.startsWith('/api/v1/portal/indexing-status')) return { items: [] };
    return { items: [area] };
  });
  render(<PortalDocuments />);
  await screen.findByText('Dok-0.pdf');
  expect(screen.queryByText('Dok-24.pdf')).toBeNull();

  fireEvent.click(screen.getByRole('checkbox', { name: 'Alle 25 Dokumente auswählen' }));
  expect(screen.getByText('25 ausgewählt')).toBeTruthy();

  fireEvent.change(screen.getByRole('combobox', { name: 'Pro Seite' }), { target: { value: '50' } });
  expect(screen.getByText('Dok-24.pdf')).toBeTruthy();
  expect(screen.getByText('25 ausgewählt')).toBeTruthy();
});

it('deletes a single released document from its row, withdrawing it first', async () => {
  const released = { ...document, release: { id: 'r1', created_at: document.created_at, status: 'sent', error_message: null, released_by: 'anna' } };
  json.mockImplementation(async path => {
    if (path === '/api/v1/portal/documents/bulk') return { done: 1, errors: [] };
    if (typeof path === 'string' && path.startsWith('/api/v1/portal/documents')) return { items: [released], total: 1 };
    if (typeof path === 'string' && path.startsWith('/api/v1/portal/indexing-status')) return { items: [] };
    return { items: [area] };
  });
  render(<PortalDocuments />);
  fireEvent.click(await screen.findByRole('button', { name: 'Handbuch.pdf löschen' }));
  expect(screen.getByText(/aus dem Wissen zurückgezogen/)).toBeTruthy();
  fireEvent.click(screen.getByRole('button', { name: 'Löschen' }));
  await waitFor(() => {
    const call = json.mock.calls.find(([path]) => path === '/api/v1/portal/documents/bulk');
    expect(JSON.parse(call?.[1]?.body as string)).toMatchObject({ job_ids: ['d1'], action: 'delete', withdraw_released: true });
  });
});

it('filters by Stand client-side and tells parked documents apart from those to review', async () => {
  const parked = { ...document, id: 'd2', original_filename: 'Geparkt.pdf', review_decision: 'parked' };
  json.mockImplementation(async path => {
    if (typeof path === 'string' && path.startsWith('/api/v1/portal/documents')) return { items: [document, parked], total: 2 };
    if (typeof path === 'string' && path.startsWith('/api/v1/portal/indexing-status')) return { items: [] };
    return { items: [area] };
  });
  render(<PortalDocuments />);
  await screen.findByText('Geparkt.pdf');
  const stand = screen.getByRole('combobox', { name: 'Stand' });
  fireEvent.change(stand, { target: { value: 'review' } });
  expect(screen.getByText('Handbuch.pdf')).toBeTruthy();
  expect(screen.queryByText('Geparkt.pdf')).toBeNull();
  fireEvent.change(stand, { target: { value: 'parked' } });
  expect(screen.getByText('Geparkt.pdf')).toBeTruthy();
  expect(screen.queryByText('Handbuch.pdf')).toBeNull();
  expect(window.location.search).toContain('stand=parked');
});

it('opens "Zu prüfen" by default and falls back to "Alle" when nothing waits for review', async () => {
  json.mockImplementation(async path => {
    if (typeof path === 'string' && path.startsWith('/api/v1/portal/documents')) return String(path).includes('review_state=review') ? { items: [], total: 0 } : { items: [document], total: 1 };
    if (typeof path === 'string' && path.startsWith('/api/v1/portal/indexing-status')) return { items: [] };
    return { items: [area] };
  });
  render(<PortalDocuments />);
  await screen.findByText('Handbuch.pdf');
  await waitFor(() => expect(screen.getByRole('button', { name: /^Alle/ }).getAttribute('aria-pressed')).toBe('true'));
  expect(screen.getByRole('button', { name: /Zu prüfen/ }).textContent).toBe('Zu prüfen0');
});

it('maps the view presets and the filter bar to the server-side filters and the URL', async () => {
  render(<PortalDocuments />);
  await screen.findByText('Handbuch.pdf');
  const lastListCall = () => String(json.mock.calls.map(([path]) => String(path)).filter(path => path.startsWith('/api/v1/portal/documents?') && path.includes('limit=200')).at(-1));

  fireEvent.click(screen.getByRole('button', { name: /Geparkt/ }));
  await waitFor(() => expect(lastListCall()).toContain('review_state=parked'));
  fireEvent.click(screen.getByRole('button', { name: /^Fehler/ }));
  await waitFor(() => expect(lastListCall()).toContain('review_state=failed'));
  fireEvent.click(screen.getByRole('button', { name: /^Im Chat/ }));
  await waitFor(() => expect(lastListCall()).toContain('review_state=in_chat'));
  fireEvent.click(screen.getByRole('button', { name: /^Von mir freigegeben/ }));
  await waitFor(() => expect(lastListCall()).toContain('released_by_me=true'));

  fireEvent.change(screen.getByRole('combobox', { name: 'Bewertung' }), { target: { value: 'none' } });
  fireEvent.change(screen.getByRole('combobox', { name: 'Quelle' }), { target: { value: 'confluence' } });
  fireEvent.change(screen.getByRole('searchbox', { name: 'Suche' }), { target: { value: 'Reise' } });
  await waitFor(() => expect(lastListCall()).toMatch(/quality_grade=none.*q=Reise.*source=confluence/));
  expect(window.location.search).toBe('?bewertung=none&quelle=confluence&q=Reise&ansicht=mine');
});

it('explains the statuses and "Ohne Bewertung"', async () => {
  render(<PortalDocuments />);
  await screen.findByText('Handbuch.pdf');
  expect(screen.queryByRole('link', { name: 'Technische Details' })).toBeNull();
  expect(screen.getByRole('link', { name: 'Prüfen' }).getAttribute('href')).toBe('/reviews/d1');

  const standHelp = screen.getByRole('button', { name: 'Was bedeuten die Stände?' });
  fireEvent.click(standHelp);
  expect(screen.getByRole('tooltip').textContent).toContain('Bewusst zurückgestellt');
  fireEvent.blur(standHelp);
  fireEvent.click(screen.getByRole('button', { name: 'Was bedeuten die Qualitätsstufen?' }));
  expect(screen.getByRole('tooltip').textContent).toContain('Keine automatische Prüfung durchgeführt');
});

it('hints that only the newest documents are loaded when the space holds more', async () => {
  const two = [document, { ...document, id: 'd2', original_filename: 'Zweit.pdf' }];
  const mockPage = (total: number) => json.mockImplementation(async path => {
    if (typeof path === 'string' && path.startsWith('/api/v1/portal/documents')) return { items: two, total };
    if (typeof path === 'string' && path.startsWith('/api/v1/portal/indexing-status')) return { items: [] };
    return { items: [area] };
  });
  mockPage(350);
  const { unmount } = render(<PortalDocuments />);
  expect(await screen.findByText(/Geladen sind die neuesten 2 von 350 Dokumenten/)).toBeTruthy();
  unmount();

  mockPage(2);
  render(<PortalDocuments />);
  await screen.findByText('Zweit.pdf');
  expect(screen.queryByText(/Geladen sind die neuesten/)).toBeNull();
});

it('counts every view and filters by a Confluence import scope linked from a space', async () => {
  json.mockImplementation(async path => {
    const url = String(path);
    if (url.startsWith('/api/v1/portal/collections/')) return { items: [{ value: 'space:FKI', scope_type: 'space', scope_value: 'FKI', label: 'Führungskräfte Info Guide', count: 1, latest_run_id: 'r1', edit_run_id: null, can_edit: false }], other_count: 0 };
    if (url.startsWith('/api/v1/portal/documents')) return { items: [document], total: url.includes('review_state=in_chat') ? 7 : url.includes('released_by_me=true') ? 3 : 1 };
    if (url.startsWith('/api/v1/portal/indexing-status')) return { items: [] };
    return { items: [area] };
  });
  render(<PortalDocuments initial={{ bereich: area.slug, import: 'space:FKI' }} />);
  await screen.findByText('Handbuch.pdf');
  await waitFor(() => expect(screen.getByRole('button', { name: /^Im Chat/ }).textContent).toBe('Im Chat7'));
  expect(screen.getByRole('button', { name: /^Von mir freigegeben/ }).textContent).toBe('Von mir freigegeben3');
  expect(screen.getByRole('button', { name: /^Alle/ }).getAttribute('aria-pressed')).toBe('true');
  const listCalls = json.mock.calls.map(([path]) => String(path)).filter(path => path.startsWith('/api/v1/portal/documents?'));
  expect(listCalls.every(path => path.includes('import_scope=space%3AFKI'))).toBe(true);
  expect((await screen.findByTestId('import-scope-filter')).textContent).toContain('Import: Führungskräfte Info Guide');
  expect(window.location.search).toContain('import=space%3AFKI');

  fireEvent.click(screen.getByRole('button', { name: 'Filter entfernen' }));
  expect(screen.queryByTestId('import-scope-filter')).toBeNull();
  expect(window.location.search).not.toContain('import=');
});

it('names the uploader under an uploaded document instead of a storage folder', async () => {
  const uploaded = { ...document, source: { kind: 'upload', label: 'Hochgeladen', path: null, url: null, uploaded_by: 'anna' } };
  json.mockImplementation(async path => {
    if (typeof path === 'string' && path.startsWith('/api/v1/portal/documents')) return { items: [uploaded], total: 1 };
    if (typeof path === 'string' && path.startsWith('/api/v1/portal/indexing-status')) return { items: [] };
    return { items: [area] };
  });
  render(<PortalDocuments />);
  expect(await screen.findByText('Hochgeladen von anna')).toBeTruthy();
  expect(screen.queryByText(/inbox/)).toBeNull();
});

function mockDocuments(items: unknown[], bulk: unknown = { done: 1, errors: [] }) {
  json.mockImplementation(async path => {
    if (path === '/api/v1/portal/documents/bulk') return bulk;
    if (typeof path === 'string' && path.startsWith('/api/v1/portal/documents')) return { items, total: items.length };
    if (typeof path === 'string' && path.startsWith('/api/v1/portal/indexing-status')) return { items: [] };
    return { items: [area] };
  });
}

const failed = { ...document, id: 'f1', original_filename: 'TKV_2026_Premium.pdf', status: 'FAILED', quality_grade: null, error_message: 'column users.advanced_options_enabled does not exist' };

it('processes a failed document again from its row instead of only offering delete', async () => {
  mockDocuments([failed, document]);
  render(<PortalDocuments initial={{ ansicht: 'all' }} />);
  await screen.findByText('Handbuch.pdf');
  expect(screen.queryByRole('button', { name: 'Handbuch.pdf erneut verarbeiten' })).toBeNull();

  fireEvent.click(await screen.findByRole('button', { name: 'TKV_2026_Premium.pdf erneut verarbeiten' }));

  await waitFor(() => {
    const call = json.mock.calls.find(([path]) => path === '/api/v1/portal/documents/bulk');
    expect(JSON.parse(call?.[1]?.body as string)).toMatchObject({ job_ids: ['f1'], action: 'retry' });
  });
  expect(await screen.findByText('TKV_2026_Premium.pdf wird erneut verarbeitet.')).toBeTruthy();
});

it('shows why a failed document could not be processed again', async () => {
  mockDocuments([failed], { done: 0, errors: [{ job_id: 'f1', reason: 'Passwortgeschützte Dokumente können nur einzeln neu verarbeitet werden' }] });
  render(<PortalDocuments initial={{ ansicht: 'all' }} />);
  fireEvent.click(await screen.findByRole('button', { name: 'TKV_2026_Premium.pdf erneut verarbeiten' }));
  expect(await screen.findByText('Passwortgeschützte Dokumente können nur einzeln neu verarbeitet werden')).toBeTruthy();
});

it('processes only the failed documents of a selection again', async () => {
  mockDocuments([failed, document], { done: 1, errors: [] });
  render(<PortalDocuments initial={{ ansicht: 'all' }} />);
  await screen.findByText('Handbuch.pdf');
  fireEvent.click(screen.getByRole('checkbox', { name: 'Handbuch.pdf auswählen' }));
  expect(screen.queryByRole('button', { name: /fehlgeschlagen/ })).toBeNull();

  fireEvent.click(screen.getByRole('checkbox', { name: 'TKV_2026_Premium.pdf auswählen' }));
  fireEvent.click(screen.getByRole('button', { name: '1 fehlgeschlagenes erneut verarbeiten' }));

  await waitFor(() => {
    const call = json.mock.calls.find(([path]) => path === '/api/v1/portal/documents/bulk');
    expect(JSON.parse(call?.[1]?.body as string)).toMatchObject({ job_ids: ['f1'], action: 'retry' });
  });
});
