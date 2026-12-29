// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { ApiError, apiJson } from '@/lib/api';
import type { DocumentTags } from '@/lib/document-freshness';
import { normalizeTags } from '@/lib/portal';
import { DocumentReviewPanel } from './document-review-panel';

vi.mock('@/lib/api', async importOriginal => ({ ...await importOriginal<typeof import('@/lib/api')>(), apiJson: vi.fn() }));
const api = vi.mocked(apiJson);

const tagged: DocumentTags = { tags: ['preise', 'vertrag'], can_edit: true };
let put: (body: { tags: string[] }) => unknown;
let suggestions: () => unknown;

beforeEach(() => {
  put = body => ({ tags: [...body.tags].sort(), can_edit: true });
  suggestions = () => ({ items: [{ name: 'vertrag', count: 3 }, { name: 'kündigung', count: 1 }] });
  api.mockReset();
  api.mockImplementation(async (path, init) => init?.method === 'PUT' ? put(JSON.parse(init.body as string))
    : path.endsWith('/tags') ? suggestions() : { items: [] });
});
afterEach(cleanup);

const puts = () => api.mock.calls.filter(([, init]) => init?.method === 'PUT');
const field = () => screen.getByLabelText('Tag hinzufügen') as HTMLInputElement;
const save = () => screen.getByRole('button', { name: 'Tags speichern' }) as HTMLButtonElement;
const chips = () => [...screen.getByRole('list', { name: 'Tags dieses Dokuments' }).querySelectorAll('li')].map(chip => chip.textContent);
const show = (tags: DocumentTags, { released = true, collectionId = 'area' as string | null } = {}) =>
  render(<DocumentReviewPanel jobId="doc/1" review={null} tags={tags} collectionId={collectionId} released={released} canManage />);

it('adds tags with Enter and a comma, normalised, and saves them for the document', async () => {
  show(tagged);
  expect(screen.getByRole('heading', { name: 'Tags' })).toBeTruthy();
  expect(chips()).toEqual(['preise', 'vertrag']);
  expect(save().disabled).toBe(true); // unchanged
  fireEvent.change(field(), { target: { value: '  Kündigung ' } });
  fireEvent.keyDown(field(), { key: 'Enter' });
  expect(field().value).toBe('');
  fireEvent.change(field(), { target: { value: 'Fristen, Vertrag,' } });
  expect(field().value).toBe('');
  expect(chips()).toEqual(['preise', 'vertrag', 'kündigung', 'fristen']);
  fireEvent.click(save());
  expect(await screen.findByText(/^Tags gespeichert\./)).toBeTruthy();
  expect(puts()).toHaveLength(1);
  expect(puts()[0][0]).toBe('/api/v1/portal/documents/doc%2F1/tags');
  expect(JSON.parse(puts()[0][1]!.body as string)).toEqual({ tags: ['preise', 'vertrag', 'kündigung', 'fristen'] });
  expect(chips()).toEqual(['fristen', 'kündigung', 'preise', 'vertrag']); // the backend's answer
  expect(save().disabled).toBe(true);
});

it('saves text typed but not yet added', async () => {
  show(tagged);
  fireEvent.change(field(), { target: { value: 'Neu' } });
  expect(save().disabled).toBe(false);
  fireEvent.click(save());
  await screen.findByText(/^Tags gespeichert\./);
  expect(JSON.parse(puts()[0][1]!.body as string)).toEqual({ tags: ['preise', 'vertrag', 'neu'] });
  expect(field().value).toBe('');
});

it('keeps a stored tag that contains a comma in one piece', async () => {
  show({ tags: ['HR', 'vertrieb, marketing'], can_edit: true });
  expect(save().disabled).toBe(true);
  fireEvent.change(field(), { target: { value: 'hr, Neu' } });
  expect(chips()).toEqual(['HR', 'vertrieb, marketing']);
  fireEvent.click(save());
  await screen.findByText(/^Tags gespeichert\./);
  expect(JSON.parse(puts()[0][1]!.body as string)).toEqual({ tags: ['HR', 'vertrieb, marketing', 'neu'] });
});

it('takes a picked suggestion that contains a comma as one tag', async () => {
  suggestions = () => ({ items: [{ name: 'vertrieb, marketing', count: 2 }] });
  const { container } = show({ tags: ['hr'], can_edit: true });
  await waitFor(() => expect(container.querySelectorAll('datalist option')).toHaveLength(1));
  fireEvent.change(field(), { target: { value: 'vertrieb, marketing' } });
  expect(chips()).toEqual(['hr', 'vertrieb, marketing']);
  expect(field().value).toBe('');
  fireEvent.click(save());
  await screen.findByText(/^Tags gespeichert\./);
  expect(JSON.parse(puts()[0][1]!.body as string)).toEqual({ tags: ['hr', 'vertrieb, marketing'] });
});

it('removes a tag and saves an empty list', async () => {
  show({ tags: ['vertrag'], can_edit: true });
  fireEvent.click(screen.getByRole('button', { name: 'Tag „vertrag“ entfernen' }));
  expect(screen.getByText('Keine Tags.')).toBeTruthy();
  fireEvent.click(save());
  await screen.findByText(/^Tags gespeichert\./);
  expect(JSON.parse(puts()[0][1]!.body as string)).toEqual({ tags: [] });
});

it('suggests the tags of the space that the document does not have yet', async () => {
  const { container } = show(tagged);
  await waitFor(() => expect(container.querySelectorAll('datalist option')).toHaveLength(1));
  expect(api.mock.calls.some(([path]) => path === '/api/v1/portal/collections/area/tags')).toBe(true);
  expect((container.querySelector('datalist option') as HTMLOptionElement).value).toBe('kündigung');
  expect(field().getAttribute('list')).toBe(container.querySelector('datalist')!.id);
});

it('stays usable without suggestions when they cannot be loaded or the space is unknown', async () => {
  suggestions = () => { throw new ApiError(404, 'Not Found'); };
  const { container } = show(tagged);
  await waitFor(() => expect(api.mock.calls.some(([path]) => path.endsWith('/tags'))).toBe(true));
  expect(container.querySelector('datalist')).toBeNull();
  expect(screen.queryByRole('alert')).toBeNull();
  fireEvent.change(field(), { target: { value: 'neu' } });
  expect(save().disabled).toBe(false);
  cleanup(); api.mockClear();
  show(tagged, { collectionId: null });
  await waitFor(() => expect(api).toHaveBeenCalled());
  expect(api.mock.calls.some(([path]) => path.endsWith('/tags'))).toBe(false);
});

it('is read-only for people who may not edit the document', async () => {
  show({ tags: ['vertrag'], can_edit: false });
  expect(chips()).toEqual(['vertrag']);
  expect(screen.queryByLabelText('Tag hinzufügen')).toBeNull();
  expect(screen.queryByRole('button', { name: 'Tag „vertrag“ entfernen' })).toBeNull();
  expect(screen.queryByRole('button', { name: 'Tags speichern' })).toBeNull();
  await waitFor(() => expect(api).toHaveBeenCalled());
  expect(api.mock.calls.some(([path]) => path.endsWith('/tags'))).toBe(false);
});

it('shows the section on a draft without review dates', async () => {
  show({ tags: [], can_edit: true }, { released: false });
  expect(screen.getByText('Keine Tags.')).toBeTruthy();
  expect(field()).toBeTruthy();
  expect(screen.queryByRole('heading', { name: 'Prüfung & Aktualität' })).toBeNull();
  await waitFor(() => expect(api).toHaveBeenCalled());
});

it.each([true, false])('turns a 409 into the superseded notice and becomes read-only (released: %s)', async released => {
  put = () => { throw new ApiError(409, 'A newer version of this document has been released'); };
  show(tagged, { released });
  fireEvent.change(field(), { target: { value: 'neu' } });
  fireEvent.click(save());
  expect(await screen.findByText(/Eine neuere Version dieses Dokuments wurde freigegeben/)).toBeTruthy();
  expect(screen.queryByLabelText('Tag hinzufügen')).toBeNull();
  expect(chips()).toEqual(['preise', 'vertrag']); // the stored tags, not the draft
  expect(screen.queryByRole('alert')).toBeNull();
});

it('shows a refusal and keeps the draft', async () => {
  put = () => { throw new ApiError(422, 'At most 50 tags'); };
  show(tagged);
  fireEvent.click(screen.getByRole('button', { name: 'Tag „preise“ entfernen' }));
  fireEvent.click(save());
  expect((await screen.findByRole('alert')).textContent).toContain('At most 50 tags');
  expect(chips()).toEqual(['vertrag']);
  expect(screen.queryByText(/^Tags gespeichert/)).toBeNull();
});

it('normalises like the backend: split, trimmed, lower case, 64 characters, no empty ones or duplicates', () => {
  expect(normalizeTags([' A, b ,,a\nC ', 'b', `${'x'.repeat(63)} y`])).toEqual(['a', 'b', 'c', 'x'.repeat(63)]);
  expect(normalizeTags(['Ä'.repeat(70)])).toEqual(['ä'.repeat(64)]);
});
