/**
 * Customer glossary in the source catalog (/api/v1/glossary) and a knowledge
 * space's selection (/api/v1/collections/{id}/glossary). Field names mirror
 * backend/app/schemas/glossary.py exactly.
 */

import { apiJson } from '@/lib/api';
import { jsonBody } from '@/lib/portal';

export type GlossaryStatus = 'proposed' | 'approved' | 'rejected';

export type GlossaryEntry = {
  id: string;
  term: string;
  meaning: string;
  note: string;
  status: GlossaryStatus;
  own: boolean;
  proposed_by_name: string;
  reviewed_at: string | null;
  created_at: string;
  updated_at: string;
};

export type GlossaryListResponse = { items: GlossaryEntry[]; can_review: boolean };

export type GlossaryEntryInput = { term: string; meaning: string; note: string; approve?: boolean };

export type SpaceGlossaryItem = {
  entry_id: string;
  term: string;
  meaning: string;
  note: string;
  override_meaning: string | null;
  effective_meaning: string;
};

export type SpaceGlossaryResponse = { items: SpaceGlossaryItem[]; can_edit: boolean };

export type SpaceGlossarySelection = { entry_id: string; override_meaning: string | null };

export function loadGlossary(params: { status?: GlossaryStatus } = {}, signal?: AbortSignal): Promise<GlossaryListResponse> {
  const suffix = params.status ? `?${new URLSearchParams({ status: params.status })}` : '';
  return apiJson<GlossaryListResponse>(`/api/v1/glossary${suffix}`, { cache: 'no-store', signal });
}

export function saveGlossaryEntry(input: GlossaryEntryInput, id?: string): Promise<GlossaryEntry> {
  return id
    ? apiJson<GlossaryEntry>(`/api/v1/glossary/${encodeURIComponent(id)}`, { ...jsonBody({ term: input.term, meaning: input.meaning, note: input.note }), method: 'PATCH' })
    : apiJson<GlossaryEntry>('/api/v1/glossary', jsonBody(input));
}

export function reviewGlossaryEntry(id: string, action: 'approve' | 'reject'): Promise<GlossaryEntry> {
  return apiJson<GlossaryEntry>(`/api/v1/glossary/${encodeURIComponent(id)}/${action}`, { method: 'POST' });
}

export function loadSpaceGlossary(collectionId: string, signal?: AbortSignal): Promise<SpaceGlossaryResponse> {
  return apiJson<SpaceGlossaryResponse>(`/api/v1/collections/${encodeURIComponent(collectionId)}/glossary`, { cache: 'no-store', signal });
}

export function saveSpaceGlossary(collectionId: string, items: SpaceGlossarySelection[]): Promise<SpaceGlossaryResponse> {
  return apiJson<SpaceGlossaryResponse>(`/api/v1/collections/${encodeURIComponent(collectionId)}/glossary`, { ...jsonBody({ items }), method: 'PUT' });
}
