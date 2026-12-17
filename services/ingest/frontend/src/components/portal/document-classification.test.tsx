// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { ApiError, apiJson } from '@/lib/api';
import type { DocumentClassification } from '@/lib/document-freshness';
import { translate } from '@/i18n/messages';
import { DocumentReviewPanel } from './document-review-panel';

vi.mock('@/lib/api', async importOriginal => ({ ...await importOriginal<typeof import('@/lib/api')>(), apiJson: vi.fn() }));
const api = vi.mocked(apiJson);

const inherited: DocumentClassification = { classification: null, space_classification: 'internal', can_edit: true };
let put: (body: unknown) => unknown;

beforeEach(() => {
  put = body => ({ ...inherited, ...(body as object) });
  api.mockReset();
  api.mockImplementation(async (_path, init) => (init?.method === 'PUT' ? put(JSON.parse(init.body as string)) : { items: [] }));
});
afterEach(cleanup);

const puts = () => api.mock.calls.filter(([, init]) => init?.method === 'PUT');
const select = () => screen.getByLabelText('Einstufung dieses Dokuments') as HTMLSelectElement;
const save = () => screen.getByRole('button', { name: 'Einstufung speichern' }) as HTMLButtonElement;
const show = (classification: DocumentClassification, released = true) =>
  render(<DocumentReviewPanel jobId="doc/1" review={null} classification={classification} released={released} canManage />);

it('offers the value of the space and the three own values, and saves an exception', async () => {
  show(inherited);
  expect(screen.getByRole('heading', { name: 'Weitergabe an Kunden' })).toBeTruthy();
  expect(screen.getByText('Vorgabe des Wissensbereichs')).toBeTruthy();
  expect([...select().options].map(option => [option.value, option.text])).toEqual([
    ['', 'Wie im Wissensbereich (Nur intern)'], ['public', 'Darf Kunden gesagt werden'], ['internal', 'Nur intern'], ['confidential', 'Vertraulich'],
  ]);
  expect(select().value).toBe('');
  expect(save().disabled).toBe(true); // unchanged
  fireEvent.change(select(), { target: { value: 'confidential' } });
  fireEvent.click(save());
  expect(await screen.findByText(/^Einstufung gespeichert\./)).toBeTruthy();
  expect(puts()).toHaveLength(1);
  expect(puts()[0][0]).toBe('/api/v1/portal/documents/doc%2F1/classification');
  expect(JSON.parse(puts()[0][1]!.body as string)).toEqual({ classification: 'confidential' });
  expect(screen.getByText('Ausnahme für dieses Dokument')).toBeTruthy();
  expect(save().disabled).toBe(true);
});

it('goes back to the value of the space with an explicit null', async () => {
  show({ ...inherited, classification: 'public' });
  expect(select().value).toBe('public');
  fireEvent.change(select(), { target: { value: '' } });
  fireEvent.click(save());
  expect(await screen.findByText('Vorgabe des Wissensbereichs')).toBeTruthy();
  expect(JSON.parse(puts()[0][1]!.body as string)).toEqual({ classification: null });
});

it('keeps an exception equal to the value of the space apart from inheriting', () => {
  show({ ...inherited, classification: 'internal' });
  expect(select().value).toBe('internal');
  expect(screen.getByText('Ausnahme für dieses Dokument')).toBeTruthy();
});

it('is read-only for people who do not own the space, even when they manage the document', async () => {
  show({ classification: 'confidential', space_classification: 'public', can_edit: false });
  expect(screen.getByRole('button', { name: 'Als geprüft bestätigen' })).toBeTruthy();
  expect(screen.getByText('Vertraulich')).toBeTruthy();
  expect(screen.queryByLabelText('Einstufung dieses Dokuments')).toBeNull();
  expect(screen.queryByRole('button', { name: 'Einstufung speichern' })).toBeNull();
  await waitFor(() => expect(api).toHaveBeenCalled());
});

it('can be set on a draft, before it is released', async () => {
  show(inherited, false);
  expect(select()).toBeTruthy();
  expect(screen.queryByRole('heading', { name: 'Prüfung & Aktualität' })).toBeNull();
  await waitFor(() => expect(api).toHaveBeenCalled());
});

it.each([true, false])('turns a 409 into the superseded notice (released: %s)', async released => {
  put = () => { throw new ApiError(409, 'A newer version of this document has been released'); };
  show(inherited, released);
  fireEvent.change(select(), { target: { value: 'public' } });
  fireEvent.click(save());
  expect(await screen.findByText(/Eine neuere Version dieses Dokuments wurde freigegeben/)).toBeTruthy();
  expect(screen.queryByLabelText('Einstufung dieses Dokuments')).toBeNull();
  expect(screen.queryByRole('button', { name: 'Als geprüft bestätigen' })).toBeNull();
  expect(screen.queryByRole('alert')).toBeNull();
});

it('shows a refusal, keeps the choice and still shows the stored value', async () => {
  put = () => { throw new ApiError(403, 'Only a collection owner or an admin can do this'); };
  show(inherited);
  fireEvent.change(select(), { target: { value: 'public' } });
  fireEvent.click(save());
  expect(await screen.findByRole('alert')).toBeTruthy();
  expect(select().value).toBe('public');
  expect(screen.getByText('Vorgabe des Wissensbereichs')).toBeTruthy();
  expect(screen.queryByText(/^Einstufung gespeichert/)).toBeNull();
});

it.each(['de', 'en'] as const)('never names a classification like the access mode "public" (%s)', locale => {
  const accessMode = translate(locale, 'portal.access.dialog.modePublic.title').toLowerCase();
  for (const value of ['public', 'internal', 'confidential'] as const) {
    expect(translate(locale, `portal.classification.value.${value}`).toLowerCase()).not.toContain(accessMode);
  }
});
